from flask import request, jsonify
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from uuid import uuid4
import random
import time
from pymongo.errors import DuplicateKeyError, PyMongoError
from app.database.mongo import db
from app.utils.timetable_settings import get_timetable_settings, normalize_slots, class_slots_key

# ──────────────────────────────────────────────
#  CONSTANTS
# ──────────────────────────────────────────────
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat"]

# Default max free lectures per day per division (can be changed per request)
DEFAULT_MAX_FREE_PER_DAY = 1

# Scopes the weekly free-lecture limit can apply to
FREE_LIMIT_SCOPES = ("division", "semester", "branch")

# How many times the repair loop may run per attempt. It also stops early
# as soon as one round makes no progress.
MAX_REPAIR_ROUNDS = 50

# Number of full generate + repair attempts. Stops early on a perfect result.
DEFAULT_MAX_ATTEMPTS = 200

# Hard time budget (seconds) for one generate() call so the request never hangs.
GENERATION_TIME_LIMIT = 30

# Only one generation may run at a time (across all server workers)
LOCK_COLLECTION      = "generation_locks"
LOCK_ID              = "auto_generate"
LOCK_TIMEOUT_SECONDS = 120   # a lock older than this is treated as abandoned


# ──────────────────────────────────────────────
#  SMALL HELPERS
# ──────────────────────────────────────────────
def room_key(room):
    """Rooms are compared without case and surrounding spaces."""
    return str(room).strip().upper()


def is_lab_room(room):
    return "lab" in str(room).lower()


def make_lecture_str(branch, cname, sem, slot_idx, sname, room):
    return f"{branch}-{cname}-Sem{sem}-Time Slot {slot_idx + 1}-{sname}-{room}"


def room_from_lecture(lec_str):
    """Room is always the last '-' separated part of a lecture string."""
    if not isinstance(lec_str, str) or lec_str == "free":
        return None
    room = lec_str.rsplit("-", 1)[-1].strip()
    return room or None


def parse_bool(value):
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "paired")
    return bool(value)


def parse_int(value, label, minimum=None, maximum=None):
    """Return (int, None) or (None, error). Accepts ints and digit strings."""
    if isinstance(value, bool) or value is None:
        return None, f"{label} must be a whole number"
    if isinstance(value, str):
        value = value.strip()
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None, f"{label} must be a whole number"
    if isinstance(value, float) and value != number:
        return None, f"{label} must be a whole number"
    if minimum is not None and number < minimum:
        return None, f"{label} must be at least {minimum}"
    if maximum is not None and number > maximum:
        return None, f"{label} must be at most {maximum}"
    return number, None


def parse_name(value, label):
    """
    Names end up inside lecture strings joined by '-', so a '-' inside a
    name would break parsing everywhere. Return (clean_name, error).
    """
    if not isinstance(value, str) or not value.strip():
        return None, f"{label} is required"
    value = value.strip()
    if "-" in value:
        return None, f"{label} '{value}' must not contain '-'"
    return value, None


def class_id_for(branch, sem, cname):
    safe_branch = branch.lower().replace("(", "").replace(")", "")
    return f"sem{sem}_{safe_branch}_{cname.lower()}"


# ──────────────────────────────────────────────
#  REQUEST PARSING
#  Returns a clean `params` dict or an error message (400).
# ──────────────────────────────────────────────
def parse_room_list(raw, label):
    """List of room names, de-duplicated by room_key (first spelling kept)."""
    if raw is None:
        return [], None
    if not isinstance(raw, list):
        return None, f"{label} must be a list"
    rooms, seen = [], set()
    for item in raw:
        name, error = parse_name(item, f"{label} room")
        if error:
            return None, error
        if room_key(name) not in seen:
            seen.add(room_key(name))
            rooms.append(name)
    return rooms, None


def parse_subject_hours(raw, label):
    """
    New format: lab_hours (W) + class_hours (Z).
    Old format: weekly_hours + subject_type (practical -> lab, else class).
    """
    if "lab_hours" in raw or "class_hours" in raw:
        lab, error = parse_int(raw.get("lab_hours", 0), f"{label}: lab_hours", minimum=0)
        if error:
            return None, None, error
        cls, error = parse_int(raw.get("class_hours", 0), f"{label}: class_hours", minimum=0)
        if error:
            return None, None, error
        return lab, cls, None
    if "weekly_hours" in raw:
        hours, error = parse_int(raw.get("weekly_hours"), f"{label}: weekly_hours", minimum=0)
        if error:
            return None, None, error
        if raw.get("subject_type") == "practical":
            return hours, 0, None
        return 0, hours, None
    return None, None, f"{label}: lab_hours / class_hours are required"


def parse_subject(raw, cname, lectures_per_day):
    if not isinstance(raw, dict):
        return None, f"Division {cname}: each subject must be an object"
    sname, error = parse_name(raw.get("subject_name"), f"Division {cname}: subject_name")
    if error or sname is None:
        return None, error
    label = f"Division {cname}: '{sname}'"

    faculty_id = raw.get("faculty_id")
    if not isinstance(faculty_id, str) or not faculty_id.strip():
        return None, f"{label}: faculty_id is required"

    lab, cls, error = parse_subject_hours(raw, label)
    if error or lab is None or cls is None:
        return None, error or f"{label}: invalid hours"
    if lab + cls == 0:
        return None, f"{label}: total hours must be more than 0"

    paired = parse_bool(raw.get("schedule_in_pairs", False))
    if paired:
        if lab % 2 or cls % 2:
            return None, (f"{label} is paired (2-lecture blocks), so lab hours and class hours "
                          f"must each be even. Got lab {lab}, class {cls}.")
        if lectures_per_day < 2:
            return None, f"{label} is paired but lectures_per_day is less than 2"

    # The subject can appear at most once per day (one lecture or one block)
    max_hours = len(DAYS) * (2 if paired else 1)
    if lab + cls > max_hours:
        kind = "paired (one 2-lecture block per day)" if paired else "unpaired (one lecture per day)"
        return None, (f"{label} needs {lab + cls}h but as a {kind} subject it can have "
                      f"at most {max_hours}h per week.")

    return {
        "subject_name": sname,
        "subject_code": raw.get("subject_code"),
        "faculty_id":   faculty_id.strip(),
        "lab_hours":    lab,
        "class_hours":  cls,
        "paired":       paired,
    }, None


def parse_division_subjects(raw_subjects, cname, params):
    if not isinstance(raw_subjects, list) or not raw_subjects:
        return None, f"Division {cname}: no subjects"
    subjects, seen = [], set()
    for raw in raw_subjects:
        sub, error = parse_subject(raw, cname, params["lectures_per_day"])
        if error or sub is None:
            return None, error
        key = sub["subject_name"].casefold()
        if key in seen:
            return None, f"Division {cname}: subject '{sub['subject_name']}' is listed more than once"
        seen.add(key)
        subjects.append(sub)
    return subjects, None


def check_division_hours(div, params):
    """Weekly total and room-type checks for one division."""
    cname = div["class_name"]
    lpd   = params["lectures_per_day"]
    total = sum(s["lab_hours"] + s["class_hours"] for s in div["subjects"])
    max_possible = len(DAYS) * lpd
    min_required = len(DAYS) * max(0, lpd - params["max_free_per_day"])
    if total > max_possible:
        return (f"Division {cname}: needs {total}h but only {max_possible} slots are available "
                f"({len(DAYS)} days x {lpd} lectures/day).")
    if total < min_required:
        return (f"Division {cname}: only {total}h of subjects, but at most "
                f"{params['max_free_per_day']} free lecture(s) per day are allowed, so at least "
                f"{min_required}h are needed.")
    if any(s["lab_hours"] for s in div["subjects"]) and not any(is_lab_room(r) for r in div["rooms"]):
        return f"Division {cname}: has lab hours but no lab room is available."
    if any(s["class_hours"] for s in div["subjects"]) and all(is_lab_room(r) for r in div["rooms"]):
        return f"Division {cname}: has class hours but no classroom is available."
    return None


def parse_divisions(raw_divisions, shared_rooms, params):
    if not isinstance(raw_divisions, list) or not raw_divisions:
        return None, "divisions list is empty"
    divisions, seen = [], set()
    for i, raw in enumerate(raw_divisions):
        if not isinstance(raw, dict):
            return None, f"Division {i}: must be an object"
        cname, error = parse_name(raw.get("class_name"), f"Division {i}: class_name")
        if error or cname is None:
            return None, error
        if cname.casefold() in seen:
            return None, f"Division '{cname}' is listed more than once"
        seen.add(cname.casefold())

        own_rooms, error = parse_room_list(raw.get("rooms", []), f"Division {cname}")
        if error or own_rooms is None:
            return None, error
        rooms, _ = parse_room_list(shared_rooms + own_rooms, "Division")

        subjects, error = parse_division_subjects(raw.get("subjects"), cname, params)
        if error:
            return None, error

        div = {"class_name": cname, "rooms": rooms, "subjects": subjects}
        error = check_division_hours(div, params)
        if error:
            return None, error
        divisions.append(div)
    return divisions, None


def parse_generation_settings(data, settings):
    branch = data.get("branch")
    if not isinstance(branch, str) or not branch.strip():
        return None, "branch is required"
    params = {"branch": branch.strip(), "slots_per_day": settings["slots_per_day"]}

    sem, error = parse_int(data.get("sem"), "sem", minimum=1, maximum=8)
    if error or sem is None:
        return None, error
    params["sem"] = sem

    # A branch + semester may use only the first N periods of the day
    class_slots = settings["class_slots"].get(class_slots_key(params["branch"], sem),
                                              settings["slots_per_day"])
    params["class_slots"] = class_slots
    lpd, error = parse_int(data.get("lectures_per_day", class_slots), "lectures_per_day",
                           minimum=1, maximum=class_slots)
    if error:
        return None, error
    params["lectures_per_day"] = lpd

    max_free, error = parse_int(data.get("max_free_per_day", DEFAULT_MAX_FREE_PER_DAY),
                                "max_free_per_day", minimum=0, maximum=lpd)
    if error:
        return None, error
    params["max_free_per_day"] = max_free

    weekly = data.get("max_free_per_week")
    if weekly is not None and weekly != "":
        weekly, error = parse_int(weekly, "max_free_per_week", minimum=0)
        if error:
            return None, error
    else:
        weekly = None
    params["max_free_per_week"] = weekly

    scope = data.get("free_limit_scope") or "division"
    if scope not in FREE_LIMIT_SCOPES:
        return None, f"free_limit_scope must be one of: {', '.join(FREE_LIMIT_SCOPES)}"
    params["free_limit_scope"] = scope
    return params, None


def parse_generation_request(data, settings):
    """Validate the whole request body. Returns (params, error_message)."""
    if not isinstance(data, dict):
        return None, "Request body must be JSON"
    params, error = parse_generation_settings(data, settings)
    if error or params is None:
        return None, error

    shared_rooms, error = parse_room_list(data.get("shared_rooms", []), "shared_rooms")
    if error or shared_rooms is None:
        return None, error
    if not shared_rooms and not any(isinstance(d, dict) and d.get("rooms") for d in data.get("divisions") or []):
        return None, "No shared rooms provided"
    params["shared_rooms"] = shared_rooms

    divisions, error = parse_divisions(data.get("divisions"), shared_rooms, params)
    if error:
        return None, error
    params["divisions"] = divisions
    return params, None


# ──────────────────────────────────────────────
#  DB CHECKS BEFORE GENERATION
# ──────────────────────────────────────────────
def find_existing_timetable(params):
    """Return an error message if any requested division already has lectures saved."""
    for div in params["divisions"]:
        class_id = class_id_for(params["branch"], params["sem"], div["class_name"])
        existing = db.classwise_faculty.find_one({"_id": class_id}, {"timetable": 1})
        tt = (existing or {}).get("timetable") or {}
        if any(slot != "free" for day in DAYS for slot in tt.get(day, []) or []):
            return (f"Timetable for '{params['branch']}' Semester {params['sem']} Division "
                    f"'{div['class_name']}' already exists (id: {class_id}). "
                    f"Delete or reset it before regenerating.")
    return None


def division_free_count(div, params):
    total = sum(s["lab_hours"] + s["class_hours"] for s in div["subjects"])
    return len(DAYS) * params["lectures_per_day"] - total


def saved_branch_free_count(params):
    """Free lectures already saved for other divisions of the same branch."""
    request_ids = {class_id_for(params["branch"], params["sem"], d["class_name"])
                   for d in params["divisions"]}
    total = 0
    for doc in db.classwise_faculty.find({"branch": params["branch"]},
                                         {"timetable": 1, "lectures_per_day": 1}):
        if doc["_id"] in request_ids:
            continue
        tt  = doc.get("timetable") or {}
        lpd = doc.get("lectures_per_day") or params["slots_per_day"]
        total += sum(1 for day in DAYS for s in normalize_slots(tt.get(day), lpd) if s == "free")
    return total


def free_week_errors(params):
    """Weekly free-lecture limit for the chosen scope."""
    limit = params["max_free_per_week"]
    if limit is None:
        return []
    scope = params["free_limit_scope"]
    if scope == "division":
        return [
            f"Division {d['class_name']}: {division_free_count(d, params)} free lectures per week, "
            f"limit is {limit}. Add weekly hours or reduce lectures_per_day."
            for d in params["divisions"] if division_free_count(d, params) > limit
        ]
    total = sum(division_free_count(d, params) for d in params["divisions"])
    if scope == "branch":
        total += saved_branch_free_count(params)
    if total > limit:
        return [f"{scope.capitalize()} would have {total} free lectures per week, limit is {limit}."]
    return []


# ──────────────────────────────────────────────
#  GENERATION LOCK (one generation at a time)
# ──────────────────────────────────────────────
def acquire_generation_lock():
    """Return a lock token, or None if another generation holds the lock."""
    token = uuid4().hex
    now   = datetime.now(timezone.utc)
    col   = db[LOCK_COLLECTION]
    try:
        col.insert_one({"_id": LOCK_ID, "token": token, "locked_at": now})
        return token
    except DuplicateKeyError:
        stale = now - timedelta(seconds=LOCK_TIMEOUT_SECONDS)
        taken = col.find_one_and_update(
            {"_id": LOCK_ID, "locked_at": {"$lt": stale}},
            {"$set": {"token": token, "locked_at": now}},
        )
        return token if taken else None


def release_generation_lock(token):
    db[LOCK_COLLECTION].delete_one({"_id": LOCK_ID, "token": token})


# ──────────────────────────────────────────────
#  WORK UNITS
#  One unit = one lecture (length 1) or one paired block (length 2)
#  of one part (lab / class) of one subject of one division.
# ──────────────────────────────────────────────
def build_units(divisions):
    units = []
    for div in divisions:
        for sub in div["subjects"]:
            length = 2 if sub["paired"] else 1
            for part, hours in (("lab", sub["lab_hours"]), ("class", sub["class_hours"])):
                for _ in range(hours // length):
                    units.append({
                        "id":     len(units),
                        "cname":  div["class_name"],
                        "sname":  sub["subject_name"],
                        "fid":    sub["faculty_id"],
                        "part":   part,
                        "length": length,
                    })
    return units


# ══════════════════════════════════════════════
#  GLOBAL TIMETABLE GENERATOR
# ══════════════════════════════════════════════
class GlobalTimetableGenerator:
    """
    Schedules ALL divisions of a request together, fully in memory.

    Rules enforced (see rules.md):
      • A faculty is in one place at a time, a room holds one division at a
        time — checked against this request AND everything saved in the DB.
      • Lab hours only in lab rooms, class hours only in classrooms.
      • A subject appears at most once per day in a division: one lecture
        (unpaired) or one 2-lecture block (paired).
      • Paired blocks start at odd slots: 1-2, 3-4, 5-6, ...
      • At most `max_free_per_day` free lectures per day per division.

    Steps: greedy placement → repeated repair (direct placement, moving
    blockers of other divisions, swapping inside the division, balancing
    days) → compaction (free slots to the end of the day). The best of
    several random attempts is kept. Saved lectures are never moved.
    """

    def __init__(self, db_conn, slots_per_day, lectures_per_day,
                 max_free_per_day=DEFAULT_MAX_FREE_PER_DAY):
        self.db               = db_conn
        self.faculty_tt_col   = db_conn.faculty_timetable
        self.classwise_col    = db_conn.classwise_faculty
        self.SLOTS_PER_DAY    = int(slots_per_day)
        self.LECTURES_PER_DAY = max(1, min(int(lectures_per_day), self.SLOTS_PER_DAY))
        self.MAX_FREE_PER_DAY = max(0, int(max_free_per_day))
        self.MIN_LECTURES_PER_DAY = max(0, self.LECTURES_PER_DAY - self.MAX_FREE_PER_DAY)

        # Global clash trackers: DB state + lectures placed in this run
        self.faculty_busy = defaultdict(lambda: defaultdict(set))   # fid  -> day -> {idx}
        self.room_busy    = defaultdict(lambda: defaultdict(set))   # room_key -> day -> {idx}

        self.faculty_limits = {}      # fid -> max_weekly_lectures (None = no limit)
        self.known_faculty  = set()

        self.base_snap  = None
        self.deadline   = float("inf")
        self.div_rooms  = {}
        self.reset_run_state()

    def reset_run_state(self):
        self.fac_owner  = {}   # (fid, day, idx)      -> pid   (only this run's lectures)
        self.room_owner = {}   # (room_key, day, idx) -> pid
        self.placements = {}   # pid -> {"unit", "day", "start", "room"}
        self.grid       = {}   # cname -> day -> [pid | None] * SLOTS_PER_DAY
        self.unplaced   = []
        self.next_pid   = 0

    # ── Load everything already saved in the DB ─────────────────
    def load_existing_faculty(self):
        """Faculty busy slots, weekly limits and the rooms their lectures use."""
        for doc in self.faculty_tt_col.find({}, {"timetable": 1, "max_weekly_lectures": 1}):
            fid = doc["_id"]
            self.known_faculty.add(fid)
            self.faculty_limits[fid] = doc.get("max_weekly_lectures")
            tt = doc.get("timetable") or {}
            for day in DAYS:
                for idx, slot in enumerate(normalize_slots(tt.get(day), self.SLOTS_PER_DAY)):
                    if slot == "free":
                        continue
                    self.faculty_busy[fid][day].add(idx)
                    room = room_from_lecture(slot)
                    if room:
                        self.room_busy[room_key(room)][day].add(idx)

    def load_existing_rooms(self):
        """
        Lock every room slot used by ANY saved class timetable. Class docs saved
        by this generator also carry `lecture_faculty` ({lecture, faculty_id}
        per slot), so faculty slots are locked even if the faculty timetable is
        out of sync. An entry is trusted only while the slot still holds the
        same lecture (a manual edit or swap makes it stale).
        """
        for doc in self.classwise_col.find({}, {"timetable": 1, "lecture_faculty": 1}):
            tt  = doc.get("timetable") or {}
            lfm = doc.get("lecture_faculty") or {}
            if not isinstance(tt, dict):
                continue
            for day in DAYS:
                fids = (lfm.get(day) or []) if isinstance(lfm, dict) else []
                for idx, slot in enumerate(normalize_slots(tt.get(day), self.SLOTS_PER_DAY)):
                    if slot == "free":
                        continue
                    room = room_from_lecture(slot)
                    if room:
                        self.room_busy[room_key(room)][day].add(idx)
                    entry = fids[idx] if idx < len(fids) else None
                    if isinstance(entry, dict) and entry.get("lecture") == slot and entry.get("faculty_id"):
                        self.faculty_busy[entry["faculty_id"]][day].add(idx)

    # ── Snapshot / restore of the DB-only state ─────────────────
    def snapshot(self):
        fb = {k: {d: set(s) for d, s in dm.items()} for k, dm in self.faculty_busy.items()}
        rb = {k: {d: set(s) for d, s in dm.items()} for k, dm in self.room_busy.items()}
        return fb, rb

    def restore(self, snap):
        fb, rb = snap
        self.faculty_busy.clear()
        self.room_busy.clear()
        for k, dm in fb.items():
            for d, s in dm.items():
                self.faculty_busy[k][d] = set(s)
        for k, dm in rb.items():
            for d, s in dm.items():
                self.room_busy[k][d] = set(s)

    def existing_load(self, fid):
        """Lectures this faculty already has in saved timetables."""
        fb, _ = self.base_snap if self.base_snap else self.snapshot()
        return sum(len(s) for s in fb.get(fid, {}).values())

    # ── Feasibility checks that need the DB state ───────────────
    def capacity_errors(self, params):
        """Missing faculty, weekly limits, free slots per faculty and per room type."""
        errors = []
        lpd = self.LECTURES_PER_DAY
        week_slots = [(d, i) for d in DAYS for i in range(lpd)]

        fac_hours = defaultdict(int)
        for div in params["divisions"]:
            for sub in div["subjects"]:
                fac_hours[sub["faculty_id"]] += sub["lab_hours"] + sub["class_hours"]

        for fid, hours in fac_hours.items():
            if fid not in self.known_faculty:
                errors.append(f"Faculty '{fid}' does not exist.")
                continue
            free = sum(1 for d, i in week_slots if i not in self.faculty_busy[fid][d])
            if hours > free:
                errors.append(f"Faculty '{fid}' needs {hours} lecture(s) but has only {free} "
                              f"free slot(s) left after existing timetables.")
            limit = self.faculty_limits.get(fid)
            if limit is not None and self.existing_load(fid) + hours > limit:
                errors.append(f"Faculty '{fid}' would teach {self.existing_load(fid) + hours} "
                              f"lectures per week, but their weekly limit is {limit}.")

        errors.extend(self.room_capacity_errors(params, week_slots))
        return errors

    def room_capacity_errors(self, params, week_slots):
        errors = []
        all_rooms = {room_key(r): r for div in params["divisions"] for r in div["rooms"]}
        for part, label in (("lab", "lab"), ("class", "classroom")):
            rooms = [k for k, r in all_rooms.items() if is_lab_room(r) == (part == "lab")]
            need  = sum(s[f"{part}_hours"] for div in params["divisions"] for s in div["subjects"])
            free  = sum(1 for k in rooms for d, i in week_slots if i not in self.room_busy[k][d])
            if need > free:
                errors.append(f"Not enough free {label} slots: {need} {part} lecture(s) needed "
                              f"but only {free} {label} slot(s) are free. Add more {label}s.")
        return errors

    # ══════════════════════════════════════════════
    #  GRID OPERATIONS
    # ══════════════════════════════════════════════
    def rooms_for(self, unit):
        return self.div_rooms[unit["cname"]][unit["part"]]

    def day_count(self, cname, day):
        return sum(1 for p in self.grid[cname][day][:self.LECTURES_PER_DAY] if p is not None)

    def subject_on_day(self, cname, day, sname):
        return any(p is not None and self.placements[p]["unit"]["sname"] == sname
                   for p in self.grid[cname][day])

    def unit_slots(self, unit, start):
        return range(start, start + unit["length"])

    def unit_starts(self, unit):
        step = unit["length"]
        return range(0, self.LECTURES_PER_DAY - unit["length"] + 1, step)

    def structural_ok(self, unit, day, start):
        """Slot range, alignment, empty grid, daily count and once-per-day subject."""
        length, cname = unit["length"], unit["cname"]
        if start < 0 or start + length > self.LECTURES_PER_DAY:
            return False
        if length == 2 and start % 2:
            return False
        if any(self.grid[cname][day][i] is not None for i in self.unit_slots(unit, start)):
            return False
        if self.day_count(cname, day) + length > self.LECTURES_PER_DAY:
            return False
        return not self.subject_on_day(cname, day, unit["sname"])

    def faculty_free(self, unit, day, start):
        busy = self.faculty_busy[unit["fid"]][day]
        return all(i not in busy for i in self.unit_slots(unit, start))

    def room_free(self, room, unit, day, start):
        busy = self.room_busy[room_key(room)][day]
        return all(i not in busy for i in self.unit_slots(unit, start))

    def free_room(self, unit, day, start):
        for room in self.rooms_for(unit):
            if self.room_free(room, unit, day, start):
                return room
        return None

    def can_place(self, unit, day, start):
        """Return a usable room if the unit fits at (day, start), else None."""
        if not self.structural_ok(unit, day, start) or not self.faculty_free(unit, day, start):
            return None
        return self.free_room(unit, day, start)

    def place(self, unit, day, start, room):
        pid = self.next_pid
        self.next_pid += 1
        rk = room_key(room)
        self.placements[pid] = {"unit": unit, "day": day, "start": start, "room": room}
        for i in self.unit_slots(unit, start):
            self.grid[unit["cname"]][day][i] = pid
            self.faculty_busy[unit["fid"]][day].add(i)
            self.room_busy[rk][day].add(i)
            self.fac_owner[(unit["fid"], day, i)] = pid
            self.room_owner[(rk, day, i)] = pid
        return pid

    def remove(self, pid):
        p = self.placements.pop(pid)
        unit, day, rk = p["unit"], p["day"], room_key(p["room"])
        for i in self.unit_slots(unit, p["start"]):
            self.grid[unit["cname"]][day][i] = None
            self.faculty_busy[unit["fid"]][day].discard(i)
            self.room_busy[rk][day].discard(i)
            self.fac_owner.pop((unit["fid"], day, i), None)
            self.room_owner.pop((rk, day, i), None)
        return p

    def ordered_positions(self, unit, first_day=None):
        """(day, start) pairs: optional first day, then least-loaded days, earlier slots first."""
        days = list(DAYS)
        random.shuffle(days)
        days.sort(key=lambda d: (d != first_day, self.day_count(unit["cname"], d)))
        return [(d, s) for d in days for s in self.unit_starts(unit)]

    def division_pids(self, cname):
        return list({p for day in DAYS for p in self.grid[cname][day] if p is not None})

    # ══════════════════════════════════════════════
    #  REPAIR STRATEGIES
    # ══════════════════════════════════════════════
    def relocate(self, pid, avoid_day, avoid_slots):
        """
        Move one placement of this run to another valid position of its own
        division, never back onto (avoid_day, avoid_slots). Same day first.
        Returns True if moved; otherwise it stays where it was.
        """
        p = self.remove(pid)
        unit = p["unit"]
        for day, start in self.ordered_positions(unit, first_day=p["day"]):
            if day == p["day"] and start == p["start"]:
                continue
            if day == avoid_day and set(self.unit_slots(unit, start)) & avoid_slots:
                continue
            room = self.can_place(unit, day, start)
            if room:
                self.place(unit, day, start, room)
                return True
        self.place(unit, p["day"], p["start"], p["room"])
        return False

    def clear_faculty_blockers(self, unit, day, start):
        """Move this run's lectures that block the unit's faculty. False if a DB lecture blocks."""
        slots = set(self.unit_slots(unit, start))
        for i in sorted(slots):
            if i not in self.faculty_busy[unit["fid"]][day]:
                continue
            owner = self.fac_owner.get((unit["fid"], day, i))
            if owner is None or not self.relocate(owner, day, slots):
                return False
        return True

    def clear_room_blockers(self, unit, day, start):
        """Find a room, moving this run's lectures out of it if needed."""
        room = self.free_room(unit, day, start)
        if room:
            return room
        slots = set(self.unit_slots(unit, start))
        for candidate in self.rooms_for(unit):
            rk = room_key(candidate)
            busy = [i for i in sorted(slots) if i in self.room_busy[rk][day]]
            owners = {self.room_owner.get((rk, day, i)) for i in busy}
            if None in owners:
                continue                      # a saved (DB) lecture uses this room
            if all(self.relocate(o, day, slots) for o in owners if o in self.placements):
                if self.room_free(candidate, unit, day, start):
                    return candidate
        return None

    def put_at(self, unit, day, start, allow_relocation):
        """Try to place the unit at (day, start). Returns pid or None."""
        if not self.structural_ok(unit, day, start):
            return None
        if allow_relocation:
            if not self.clear_faculty_blockers(unit, day, start):
                return None
            room = self.clear_room_blockers(unit, day, start)
        else:
            room = self.free_room(unit, day, start) if self.faculty_free(unit, day, start) else None
        if not room or not self.structural_ok(unit, day, start) \
                or not self.faculty_free(unit, day, start):
            return None
        return self.place(unit, day, start, room)

    def place_anywhere(self, unit, allow_relocation=False):
        for day, start in self.ordered_positions(unit):
            pid = self.put_at(unit, day, start, allow_relocation)
            if pid is not None:
                return pid
        return None

    def put_back(self, p):
        """
        Roll a removed placement back. If its spot was taken meanwhile, use
        another room or another position. Never drops it: as a last resort
        it goes back to the unplaced list.
        """
        unit, day, start = p["unit"], p["day"], p["start"]
        if self.structural_ok(unit, day, start) and self.faculty_free(unit, day, start):
            room = p["room"] if self.room_free(p["room"], unit, day, start) \
                else self.free_room(unit, day, start)
            if room:
                self.place(unit, day, start, room)
                return
        if self.place_anywhere(unit) is None and self.place_anywhere(unit, True) is None:
            self.unplaced.append(unit)

    def place_with_swap(self, unit):
        """Take a spot of another lecture of the same division and re-home that lecture."""
        pids = self.division_pids(unit["cname"])
        random.shuffle(pids)
        for pid in pids:
            if pid not in self.placements:
                continue
            p = self.remove(pid)
            new_pid = self.place_anywhere(unit)
            if new_pid is not None:
                if self.place_anywhere(p["unit"]) is not None \
                        or self.place_anywhere(p["unit"], True) is not None:
                    return True
                self.remove(new_pid)
            self.put_back(p)
        return False

    def balance_day(self, cname, poor):
        """Move one placement from a richer day into `poor`. True if moved."""
        for allow_relocation in (False, True):
            rich_days = sorted((d for d in DAYS if d != poor),
                               key=lambda d: -self.day_count(cname, d))
            for rich in rich_days:
                for pid in list({p for p in self.grid[cname][rich] if p is not None}):
                    length = self.placements[pid]["unit"]["length"]
                    if self.day_count(cname, rich) - length < self.MIN_LECTURES_PER_DAY:
                        continue
                    p = self.remove(pid)
                    for start in self.unit_starts(p["unit"]):
                        if self.put_at(p["unit"], poor, start, allow_relocation) is not None:
                            return True
                    self.put_back(p)
        return False

    def balance_free_slots(self):
        """Enforce max free lectures per day. True if anything moved."""
        moved = False
        for cname in self.grid:
            for poor in DAYS:
                while self.day_count(cname, poor) < self.MIN_LECTURES_PER_DAY:
                    if not self.balance_day(cname, poor):
                        break
                    moved = True
        return moved

    def free_violations(self):
        return sum(max(0, self.MIN_LECTURES_PER_DAY - self.day_count(c, d))
                   for c in self.grid for d in DAYS)

    def repair(self):
        """Repeat while lectures are left (and free slots exist) or a day has too many free slots."""
        for _ in range(MAX_REPAIR_ROUNDS):
            if time.time() > self.deadline:
                break
            progress = False
            pending, self.unplaced = self.unplaced, []
            pending.sort(key=lambda u: -u["length"])
            for unit in pending:
                if self.place_anywhere(unit) is not None \
                        or self.place_anywhere(unit, True) is not None \
                        or self.place_with_swap(unit):
                    progress = True
                else:
                    self.unplaced.append(unit)

            if self.balance_free_slots():
                progress = True
            if not self.unplaced and self.free_violations() == 0:
                break
            if not progress:
                break

    def compact(self):
        """Move lectures earlier in the day (free slots to the end) without clashes."""
        for cname in self.grid:
            for day in DAYS:
                starts = sorted({(self.placements[p]["start"], p)
                                 for p in self.grid[cname][day] if p is not None})
                for start, pid in starts:
                    p = self.remove(pid)
                    unit = p["unit"]
                    target = next(((t, r) for t in self.unit_starts(unit) if t < start
                                   for r in [self.can_place(unit, day, t)] if r), None)
                    if target:
                        self.place(unit, day, target[0], target[1])
                    else:
                        self.place(unit, day, start, p["room"])

    # ══════════════════════════════════════════════
    #  GREEDY PASS
    # ══════════════════════════════════════════════
    def sorted_units(self, units):
        """Blocks first, then busiest faculty first; random order within ties."""
        fac_load = defaultdict(int)
        for u in units:
            fac_load[u["fid"]] += u["length"]
        shuffled = list(units)
        random.shuffle(shuffled)
        return sorted(shuffled, key=lambda u: (-u["length"], -fac_load[u["fid"]]))

    def candidate_score(self, unit, day, start):
        cname = unit["cname"]
        count = self.day_count(cname, day)
        score = 0.0
        if count < self.MIN_LECTURES_PER_DAY:
            score += 10                                      # fill days below the minimum
        same_slot = sum(1 for d in DAYS
                        for p in [self.grid[cname][d][start]] if p is not None
                        and self.placements[p]["unit"]["sname"] == unit["sname"])
        score -= 8 * same_slot                               # vary the slot across days
        score -= start * 2                                   # left-pack
        score -= count * 3                                   # spread load across days
        return score + random.uniform(-2, 2)                 # jitter

    def greedy(self, units):
        for unit in self.sorted_units(units):
            best = None
            for day in DAYS:
                for start in self.unit_starts(unit):
                    room = self.can_place(unit, day, start)
                    if room:
                        sc = self.candidate_score(unit, day, start)
                        if best is None or sc > best[0]:
                            best = (sc, day, start, room)
            if best:
                self.place(unit, best[1], best[2], best[3])
            else:
                self.unplaced.append(unit)

    def grid_score(self):
        """Quality score: penalise mid-day gaps and the same subject in the same slot."""
        score = 0
        for cname, days in self.grid.items():
            slot_subjects = defaultdict(int)
            for day in DAYS:
                row  = days[day][:self.LECTURES_PER_DAY]
                last = max((i for i, p in enumerate(row) if p is not None), default=-1)
                score -= 5 * sum(1 for i in range(last) if row[i] is None)
                for i, p in enumerate(row):
                    if p is not None:
                        slot_subjects[(i, self.placements[p]["unit"]["sname"])] += 1
            score -= 6 * sum(c - 1 for c in slot_subjects.values() if c > 1)
        return score

    # ══════════════════════════════════════════════
    #  MAIN ENTRY
    # ══════════════════════════════════════════════
    def setup_divisions(self, divisions):
        self.div_rooms = {
            div["class_name"]: {
                "lab":   [r for r in div["rooms"] if is_lab_room(r)],
                "class": [r for r in div["rooms"] if not is_lab_room(r)],
            }
            for div in divisions
        }

    def run_attempt(self, units, divisions):
        self.restore(self.base_snap)
        self.reset_run_state()
        self.grid = {div["class_name"]: {day: [None] * self.SLOTS_PER_DAY for day in DAYS}
                     for div in divisions}
        self.greedy(units)
        self.repair()
        self.compact()

    def export_attempt(self):
        return {
            "placements": [dict(p) for p in self.placements.values()],
            "unplaced":   [dict(u) for u in self.unplaced],
        }

    def generate(self, divisions, max_attempts=DEFAULT_MAX_ATTEMPTS,
                 time_limit=GENERATION_TIME_LIMIT):
        """Run several attempts and keep the best. Returns the best attempt."""
        self.deadline  = time.time() + time_limit
        self.base_snap = self.snapshot()
        self.setup_divisions(divisions)
        units = build_units(divisions)

        best, best_key = None, None
        for attempt in range(max(1, int(max_attempts))):
            if attempt > 0 and time.time() > self.deadline:
                break
            self.run_attempt(units, divisions)
            left  = sum(u["length"] for u in self.unplaced)
            freev = self.free_violations()
            key   = (-left, -freev, self.grid_score())
            if best_key is None or key > best_key:
                best_key, best = key, self.export_attempt()
            if left == 0 and freev == 0:
                break

        self.restore(self.base_snap)
        return best

    # ══════════════════════════════════════════════
    #  RESULTS, VERIFICATION
    # ══════════════════════════════════════════════
    def build_results(self, best, params):
        """Per-division timetable strings, faculty map, stats and rule violations."""
        results = {}
        for div in params["divisions"]:
            results[div["class_name"]] = self.empty_result(div)

        for p in best["placements"]:
            unit, res = p["unit"], results[p["unit"]["cname"]]
            for i in self.unit_slots(unit, p["start"]):
                res["timetable"][p["day"]][i] = make_lecture_str(
                    params["branch"], unit["cname"], params["sem"], i, unit["sname"], p["room"])
                res["lecture_faculty"][p["day"]][i] = unit["fid"]
            res["subject_allocation"][unit["sname"]] += unit["length"]

        for unit in best["unplaced"]:
            results[unit["cname"]]["subject_remaining"][unit["sname"]] += unit["length"]

        for res in results.values():
            self.finish_result(res)
        return results

    def empty_result(self, div):
        return {
            "timetable":          {d: ["free"] * self.SLOTS_PER_DAY for d in DAYS},
            "lecture_faculty":    {d: [None] * self.SLOTS_PER_DAY for d in DAYS},
            "subject_allocation": {s["subject_name"]: 0 for s in div["subjects"]},
            "subject_remaining":  {s["subject_name"]: 0 for s in div["subjects"]},
        }

    def finish_result(self, res):
        lpd = self.LECTURES_PER_DAY
        res["free_per_day"] = {d: sum(1 for s in res["timetable"][d][:lpd] if s == "free")
                               for d in DAYS}
        res["free_limit_violations"] = {d: f for d, f in res["free_per_day"].items()
                                        if f > self.MAX_FREE_PER_DAY}
        res["success"] = (not any(res["subject_remaining"].values())
                          and not res["free_limit_violations"])

    def verify(self, best):
        """
        Independent re-check of the final result against the DB state:
        no faculty/room clash, valid alignment, subject once per day.
        """
        errors = []
        fb, rb = self.base_snap
        fac_used  = defaultdict(set, {(f, d): set(s) for f, dm in fb.items() for d, s in dm.items()})
        room_used = defaultdict(set, {(r, d): set(s) for r, dm in rb.items() for d, s in dm.items()})
        seen_subject_day = set()

        for p in best["placements"]:
            unit, day, start = p["unit"], p["day"], p["start"]
            cname = unit["cname"]
            if unit["length"] == 2 and start % 2:
                errors.append(f"{cname}: '{unit['sname']}' block on {day} is not aligned.")
            if (cname, unit["sname"], day) in seen_subject_day:
                errors.append(f"{cname}: '{unit['sname']}' appears more than once on {day}.")
            seen_subject_day.add((cname, unit["sname"], day))
            for i in self.unit_slots(unit, start):
                if i in fac_used[(unit["fid"], day)]:
                    errors.append(f"{cname}: faculty '{unit['fid']}' clash on {day} slot {i + 1}.")
                if i in room_used[(room_key(p["room"]), day)]:
                    errors.append(f"{cname}: room '{p['room']}' clash on {day} slot {i + 1}.")
                fac_used[(unit["fid"], day)].add(i)
                room_used[(room_key(p["room"]), day)].add(i)
        return errors

    def validate(self, results):
        errors = []
        for cname, res in results.items():
            for sname, hours in res["subject_remaining"].items():
                if hours > 0:
                    errors.append(f"{cname}: '{sname}' is short by {hours} hour(s).")
            for day, free in res["free_limit_violations"].items():
                errors.append(f"{cname}: {day} has {free} free lecture(s), "
                              f"max allowed is {self.MAX_FREE_PER_DAY}.")
        return errors

    # ══════════════════════════════════════════════
    #  SAVE (all or nothing)
    # ══════════════════════════════════════════════
    def snapshot_docs(self, class_ids, faculty_ids):
        snap = []
        for col, ids in ((self.classwise_col, class_ids), (self.faculty_tt_col, faculty_ids)):
            found = {d["_id"]: d for d in col.find({"_id": {"$in": list(ids)}})}
            snap.extend((col, doc_id, found.get(doc_id)) for doc_id in ids)
        return snap

    def rollback(self, snap):
        """Put every touched document back exactly as it was before save()."""
        for col, doc_id, doc in snap:
            if doc is None:
                col.delete_one({"_id": doc_id})
            else:
                col.replace_one({"_id": doc_id}, doc, upsert=True)

    def save(self, results, params):
        """Write class + faculty timetables; on any DB error restore the previous state."""
        class_ids = {cname: class_id_for(params["branch"], params["sem"], cname) for cname in results}
        faculty_slots = defaultdict(list)          # fid -> [(day, idx, lecture)]
        for res in results.values():
            for day in DAYS:
                for idx, fid in enumerate(res["lecture_faculty"][day]):
                    if fid:
                        faculty_slots[fid].append((day, idx, res["timetable"][day][idx]))

        snap = self.snapshot_docs(list(class_ids.values()), list(faculty_slots))
        try:
            for div in params["divisions"]:
                self.save_class(div, results[div["class_name"]], class_ids[div["class_name"]], params)
            for fid, slots in faculty_slots.items():
                self.save_faculty(fid, slots)
        except PyMongoError:
            self.rollback(snap)
            raise
        return len(results), list(faculty_slots)

    def save_class(self, div, res, class_id, params):
        total = sum(1 for d in DAYS for s in res["timetable"][d] if s != "free")
        self.classwise_col.update_one(
            {"_id": class_id},
            {"$set": {
                "sem":                  params["sem"],
                "branch":               params["branch"],
                "class":                div["class_name"],
                "allowed_faculty":      sorted({s["faculty_id"] for s in div["subjects"]}),
                "timetable":            res["timetable"],
                "lecture_faculty":      {
                    d: [{"lecture": res["timetable"][d][i], "faculty_id": fid} if fid else None
                        for i, fid in enumerate(res["lecture_faculty"][d])]
                    for d in DAYS
                },
                "lectures_per_day":     self.LECTURES_PER_DAY,
                "avg_lectures_per_day": total // len(DAYS),
            }},
            upsert=True,
        )

    def save_faculty(self, fid, slots):
        doc = self.faculty_tt_col.find_one({"_id": fid}, {"timetable": 1}) or {}
        tt  = {d: normalize_slots((doc.get("timetable") or {}).get(d), self.SLOTS_PER_DAY) for d in DAYS}
        for day, idx, lec in slots:
            tt[day][idx] = lec
        self.faculty_tt_col.update_one(
            {"_id": fid},
            {"$set": {f"timetable.{d}": tt[d] for d in DAYS}, "$setOnInsert": {"name": fid}},
            upsert=True,
        )


# ══════════════════════════════════════════════════════════════
#  SHARED GENERATION FLOW
# ══════════════════════════════════════════════════════════════
def format_divisions(results):
    out = {}
    for cname, res in results.items():
        tt = res["timetable"]
        out[cname] = {
            "timetable": tt,
            "success":   res["success"],
            "stats": {
                "total_lectures":     sum(1 for d in DAYS for s in tt[d] if s != "free"),
                "free_lectures":      sum(res["free_per_day"].values()),
                "free_per_day":       res["free_per_day"],
                "subject_allocation": res["subject_allocation"],
                "subject_remaining":  res["subject_remaining"],
            },
        }
    return out


def generation_stats(results):
    return {
        "total_divisions":      len(results),
        "successful_divisions": sum(1 for r in results.values() if r["success"]),
        "total_lectures":       sum(1 for r in results.values() for d in DAYS
                                    for s in r["timetable"][d] if s != "free"),
        "total_free_lectures":  sum(sum(r["free_per_day"].values()) for r in results.values()),
    }


def run_locked_generation(params):
    """Generate and save while holding the generation lock. Returns (body, status)."""
    conflict = find_existing_timetable(params)       # re-check inside the lock
    if conflict:
        return {"success": False, "error": conflict}, 409

    gen = GlobalTimetableGenerator(db, params["slots_per_day"], params["lectures_per_day"],
                                   params["max_free_per_day"])
    gen.load_existing_faculty()
    gen.load_existing_rooms()

    pre_errors = gen.capacity_errors(params) + free_week_errors(params)
    if pre_errors:
        return {"success": False, "error": pre_errors[0], "errors": pre_errors}, 400

    best    = gen.generate(params["divisions"])
    results = gen.build_results(best, params)
    errors  = gen.validate(results) + gen.verify(best)
    stats   = generation_stats(results)
    divs    = format_divisions(results)

    if errors or not all(r["success"] for r in results.values()):
        errors = errors or ["Could not generate a complete clash-free timetable."]
        return {"success": False, "error": errors[0], "errors": errors,
                "partial_results": divs, "stats": stats}, 400

    saved_count, faculty_updated = gen.save(results, params)
    subjects = [s for d in params["divisions"] for s in d["subjects"]]
    return {
        "success":                 True,
        "message":                 f"Generated timetables for {len(params['divisions'])} division(s)",
        "branch":                  params["branch"],
        "semester":                params["sem"],
        "total_divisions":         len(params["divisions"]),
        "successful_divisions":    stats["successful_divisions"],
        "saved_divisions":         saved_count,
        "faculty_update_count":    len(faculty_updated),
        "faculty_updated":         faculty_updated,
        "paired_subjects_count":   sum(1 for s in subjects if s["paired"]),
        "unpaired_subjects_count": sum(1 for s in subjects if not s["paired"]),
        "divisions":               divs,
        "stats":                   stats,
    }, 200


def generate_and_save(data):
    """Validate, lock, generate, save. Returns (body, status)."""
    settings = get_timetable_settings()
    params, error = parse_generation_request(data, settings)
    if error:
        return {"success": False, "error": error}, 400

    conflict = find_existing_timetable(params)
    if conflict:
        return {"success": False, "error": conflict}, 409

    token = acquire_generation_lock()
    if not token:
        return {"success": False,
                "error": "Another timetable generation is running. Try again in a moment."}, 409
    try:
        return run_locked_generation(params)
    finally:
        release_generation_lock(token)


def internal_error(e):
    import traceback
    traceback.print_exc()
    return jsonify({"success": False, "error": "Internal server error", "details": str(e)}), 500


# ══════════════════════════════════════════════════════════════
#  ENDPOINT: POST /api/timetable/auto-generate-branch
# ══════════════════════════════════════════════════════════════
def auto_generate_branch_timetable():
    """
    Expected JSON payload:
    {
        "branch": "CSE", "sem": 3,
        "lectures_per_day": 5,                 (<= periods this branch + sem uses)
        "max_free_per_day": 1,                 (optional, default 1)
        "max_free_per_week": 6,                (optional, no limit when missing)
        "free_limit_scope": "division",        (division | semester | branch)
        "shared_rooms": ["101", "LAB1"],
        "divisions": [{
            "class_name": "D1", "rooms": [],
            "subjects": [{
                "subject_name": "DBMS", "subject_code": "...", "faculty_id": "ABC",
                "lab_hours": 2, "class_hours": 4, "schedule_in_pairs": true
            }]
        }]
    }
    Old subjects with weekly_hours + subject_type are still accepted.
    """
    try:
        body, status = generate_and_save(request.get_json(silent=True))
        return jsonify(body), status
    except Exception as e:
        return internal_error(e)


# ══════════════════════════════════════════════════════════════
#  ENDPOINT: POST /api/timetable/auto-generate  (legacy single-div)
# ══════════════════════════════════════════════════════════════
def auto_generate_timetable():
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"success": False, "error": "Request body must be JSON"}), 400

        missing = [f for f in ["branch", "class", "sem", "rooms", "subjects"] if not data.get(f)]
        if missing:
            return jsonify({"success": False,
                            "error": f"Missing required fields: {', '.join(missing)}"}), 400

        branch_request = dict(data)
        branch_request["shared_rooms"] = data.get("rooms")
        branch_request["divisions"] = [{
            "class_name": data.get("class"), "rooms": [], "subjects": data.get("subjects"),
        }]
        body, status = generate_and_save(branch_request)
        if status != 200:
            return jsonify(body), status

        cname = next(iter(body["divisions"]))
        div   = body["divisions"][cname]
        return jsonify({
            "success":         True,
            "message":         "Timetable generated successfully",
            "class_id":        class_id_for(body["branch"], body["semester"], cname),
            "class_timetable": div["timetable"],
            "stats":           div["stats"],
        }), 200
    except Exception as e:
        return internal_error(e)


# ══════════════════════════════════════════════════════════════
#  ENDPOINT: GET /api/timetable/branch-divisions
# ══════════════════════════════════════════════════════════════
def get_branch_divisions():
    try:
        branch = (request.args.get("branch") or "").strip()
        sem    = (request.args.get("sem") or "").strip()
        if not branch or not sem:
            return jsonify({"error": "Missing branch or sem parameter"}), 400

        safe_branch = branch.lower().replace("(", "").replace(")", "")
        docs = list(db.classwise_faculty.find({"_id": {"$regex": f"^sem{sem}_{safe_branch}_"}}))

        return jsonify({
            "success":   True,
            "branch":    branch,
            "semester":  sem,
            "divisions": [{
                "class_name":           d.get("class", ""),
                "class_id":             d["_id"],
                "faculty_count":        len(d.get("allowed_faculty", [])),
                "avg_lectures_per_day": d.get("avg_lectures_per_day", 0),
            } for d in docs],
            "total": len(docs),
        }), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ══════════════════════════════════════════════════════════════
#  ENDPOINT: GET /api/faculties
# ══════════════════════════════════════════════════════════════
def get_all_faculties():
    try:
        faculties = list(db.faculty_timetable.find({}, {"password": 0}))
        return jsonify({
            "success":   True,
            "faculties": [{
                "id":        f["_id"],
                "name":      f.get("name", f["_id"]),
                "timetable": f.get("timetable", {}),
            } for f in faculties],
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
