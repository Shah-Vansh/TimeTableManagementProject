from flask import request, jsonify
from collections import defaultdict
from itertools import groupby
import random
import time
from app.database.mongo import db

# ──────────────────────────────────────────────
#  CONSTANTS
# ──────────────────────────────────────────────
DAYS       = ["mon", "tue", "wed", "thu", "fri", "sat"]
TOTAL_SLOTS = 4
TIME_SLOTS  = [f"Time Slot {i + 1}" for i in range(TOTAL_SLOTS)]

# Maximum number of free lectures allowed in one day for one division
MAX_FREE_PER_DAY = 1

# How many times the repair loop may run per attempt. The loop also stops
# earlier as soon as one round makes no progress.
MAX_REPAIR_ROUNDS = 50

# Number of full generate + repair attempts. Stops early on a perfect result.
DEFAULT_MAX_ATTEMPTS = 200

# Hard time budget (seconds) for one generate() call so the request never hangs.
GENERATION_TIME_LIMIT = 30


# ──────────────────────────────────────────────
#  HELPERS
# ──────────────────────────────────────────────
def normalize_day_slots(day_data):
    if not day_data:
        return ["free"] * TOTAL_SLOTS
    result = list(day_data)
    if len(result) < TOTAL_SLOTS:
        result += ["free"] * (TOTAL_SLOTS - len(result))
    return result[:TOTAL_SLOTS]


def get_rooms_for_type(subject_type, rooms):
    """
    Room allocation rules:
      - practical : MUST use lab rooms (hard constraint).
                    Falls back to all rooms only if no labs exist in the pool.
      - theory    : PREFER classrooms, but can use ANY room including labs as
                    overflow. ("for theory no restrictions" per user requirement)
    Classrooms are listed before labs in the theory return so the generator
    fills classrooms first and only spills into labs when they are full.
    """
    if subject_type == "practical":
        labs = [r for r in rooms if "lab" in r.lower()]
        return labs if labs else rooms          # must use lab; fallback all

    # theory / any other type — no room restriction
    classrooms = [r for r in rooms if "lab" not in r.lower()]
    labs       = [r for r in rooms if "lab" in r.lower()]
    # classrooms first (preferred), labs as overflow
    return classrooms + labs if classrooms else rooms


def make_lecture_str(branch, cname, sem, slot_name, sname, room):
    return f"{branch}-{cname}-Sem{sem}-{slot_name}-{sname}-{room}"


def room_from_lecture(lec_str):
    """Room is always the last '-' separated part of a lecture string."""
    if not lec_str or lec_str == "free" or not isinstance(lec_str, str):
        return None
    room = lec_str.rsplit("-", 1)[-1].strip()
    return room or None


def is_paired(sub):
    """True when the frontend marked the subject as 'Paired'."""
    value = sub.get("schedule_in_pairs", False)
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "paired")
    return bool(value)


def max_lectures_per_day(sub):
    """
    Per-subject per-day limit:
      - unpaired (individual) : exactly one lecture per day at most
      - paired                : max(2, ceil(weekly_hours / n_days))
    """
    if not is_paired(sub):
        return 1
    return max(2, -(-int(sub["weekly_hours"]) // len(DAYS)))


def score_timetables(all_tts, all_divisions_subjects):
    """
    Score all timetables combined. Higher = better.

    Scoring priorities (in order of weight):
      1. Completeness   — every required hour must be scheduled           (+10/hr)
      2. Variety        — same subject in the same TIME SLOT across days  (-6 each)
                          same subject consecutively on adjacent days      (-3 each)
      3. Compactness    — free slots must fall at END of day              (-5/gap)
      4. Spread         — subjects spread across different days            (+1 each unique day)
    """
    score = 0
    for div, subjects in all_divisions_subjects.items():
        tt = all_tts.get(div, {})
        allocated  = defaultdict(int)

        # slot_subject[slot_idx] = list of subject names scheduled in that slot across days
        slot_subject_count = defaultdict(lambda: defaultdict(int))  # slot -> sname -> days count

        for day in DAYS:
            slots = tt.get(day, [])

            for slot_idx, slot_val in enumerate(slots):
                if slot_val != "free":
                    for sub in subjects:
                        sname = sub["subject_name"]
                        if sname in slot_val:
                            allocated[sname] += 1
                            slot_subject_count[slot_idx][sname] += 1

            # Compactness: no free gaps before the last lecture
            last_lec = max((i for i, s in enumerate(slots) if s != "free"), default=-1)
            if last_lec >= 0:
                gap_found = False
                for i in range(last_lec):
                    if slots[i] == "free":
                        score -= 5   # mid-day gap penalty
                        gap_found = True
                if not gap_found:
                    score += 2       # compact day bonus

        # Completeness
        for sub in subjects:
            diff = sub["weekly_hours"] - allocated[sub["subject_name"]]
            if diff <= 0:
                score += 10 * sub["weekly_hours"]
            else:
                score -= 8 * diff

        # Variety penalty: if the same subject appears in the same slot on many days
        # e.g. IP in slot 0 every single day = very bad
        for slot_idx, sname_counts in slot_subject_count.items():
            for sname, count in sname_counts.items():
                if count > 1:
                    score -= 6 * (count - 1)   # -6 for each "duplicate" slot appearance

        # Spread bonus: reward subject appearing on different days
        for sub in subjects:
            sname = sub["subject_name"]
            days_with_subject = sum(
                1 for day in DAYS
                for s in tt.get(day, [])
                if s != "free" and sname in s
            )
            score += 1 * days_with_subject   # reward spreading across days

        # Consecutive same-subject penalty: if same subject on adjacent days in same slot
        for slot_idx in range(TOTAL_SLOTS):
            prev_sub = None
            for day in DAYS:
                slots = tt.get(day, [])
                cur = None
                if slot_idx < len(slots) and slots[slot_idx] != "free":
                    for sub in subjects:
                        if sub["subject_name"] in slots[slot_idx]:
                            cur = sub["subject_name"]
                            break
                if cur and cur == prev_sub:
                    score -= 3   # same subject in same slot on consecutive days
                prev_sub = cur

    return score


# ══════════════════════════════════════════════
#  GLOBAL TIMETABLE GENERATOR
# ══════════════════════════════════════════════
class GlobalTimetableGenerator:
    """
    Schedules ALL divisions simultaneously to prevent any one division from
    monopolising shared faculty or rooms before other divisions get a chance.

    Key design decisions
    ────────────────────
    1. Everything is built in memory first (a "grid" dict per division/day/slot).
       Nothing touches the database until every division is complete and
       verified clash-free.

    2. Faculty AND room clashes are checked against the WHOLE database
       (faculty_timetable + every classwise_faculty timetable), not only
       against the divisions in this request.

    3. Work units (one per lecture-hour per subject per division) are sorted by
       faculty scarcity: subjects whose faculty teaches MORE total hours get
       scheduled first because they are hardest to fit.

    4. Per-subject per-day limit:
         - unpaired (individual) subjects → at most ONE lecture per day
         - paired subjects                → max(2, ceil(weekly_hours / n_days))

    5. At most MAX_FREE_PER_DAY free lectures per day per division.

    6. After the greedy pass a repair loop runs repeatedly while lectures are
       left and free slots exist. It can:
         - place a lecture directly in any free slot,
         - move a blocking lecture (faculty/room) of another division elsewhere,
         - swap with a lecture of the same division and re-home that lecture,
         - move lectures between days to respect the free-lecture limit.

    7. Multiple random-shuffle attempts are run; the best result is kept.
    """

    def __init__(self, db_conn, lectures_per_day=TOTAL_SLOTS, max_free_per_day=MAX_FREE_PER_DAY):
        self.db              = db_conn
        self.faculty_tt_col  = db_conn.faculty_timetable
        self.classwise_col   = db_conn.classwise_faculty
        self.LECTURES_PER_DAY = max(1, min(int(lectures_per_day), TOTAL_SLOTS))
        self.MAX_FREE_PER_DAY = max(0, int(max_free_per_day))
        self.MIN_LECTURES_PER_DAY = max(0, self.LECTURES_PER_DAY - self.MAX_FREE_PER_DAY)

        # Shared global clash trackers (DB state + lectures placed in this run)
        self.faculty_busy = defaultdict(lambda: defaultdict(set))
        self.room_busy    = defaultdict(lambda: defaultdict(set))

        # Owners of lectures placed in THIS run (these can be moved by repair).
        # Slots busy in the trackers but missing here come from the DB → locked.
        self.fac_owner  = {}   # (fid,  day, idx) -> class_name
        self.room_owner = {}   # (room, day, idx) -> class_name

        self._div_rooms  = {}
        self._base_snap  = None
        self._lost_units = []  # lectures that could not be put back during repair
        self._deadline   = float("inf")
        self.placements  = []  # final list of placements, used for verification

    # ── Load pre-existing faculty schedules from DB ─────────────
    def load_existing_faculty(self):
        for doc in self.faculty_tt_col.find({}):
            fid = doc["_id"]
            for day in DAYS:
                for idx, slot in enumerate(normalize_day_slots(doc.get("timetable", {}).get(day, []))):
                    if slot != "free":
                        self.faculty_busy[fid][day].add(idx)
                        # The lecture string also carries the room → lock it too
                        room = room_from_lecture(slot)
                        if room:
                            self.room_busy[room][day].add(idx)

    # ── Load pre-existing room usage from every class timetable ──
    def load_existing_rooms(self):
        """
        Lock every room slot already used by ANY saved class timetable,
        so no room clash is possible across the whole database.
        """
        for doc in self.classwise_col.find({}, {"timetable": 1}):
            tt = doc.get("timetable") or {}
            if not isinstance(tt, dict):
                continue
            for day in DAYS:
                for idx, slot in enumerate(normalize_day_slots(tt.get(day, []))):
                    if slot == "free":
                        continue
                    room = room_from_lecture(slot)
                    if room:
                        self.room_busy[room][day].add(idx)

    # ── Existence snapshot for rollback ─────────────────────────
    def _snap(self):
        fb = {fid: {d: set(s) for d, s in dm.items()}
              for fid, dm in self.faculty_busy.items()}
        rb = {room: {d: set(s) for d, s in dm.items()}
              for room, dm in self.room_busy.items()}
        return fb, rb

    def _restore(self, fb, rb):
        self.faculty_busy.clear()
        for fid, dm in fb.items():
            for d, s in dm.items():
                self.faculty_busy[fid][d] = set(s)
        self.room_busy.clear()
        for room, dm in rb.items():
            for d, s in dm.items():
                self.room_busy[room][d] = set(s)
        self.fac_owner  = {}
        self.room_owner = {}

    # ══════════════════════════════════════════════
    #  IN-MEMORY GRID OPERATIONS
    #  grid[cname][day][idx] = None | {"sub": subject_dict, "room": room}
    # ══════════════════════════════════════════════
    def _place(self, grid, cname, day, idx, sub, room):
        fid = sub["faculty_id"]
        grid[cname][day][idx] = {"sub": sub, "room": room}
        self.faculty_busy[fid][day].add(idx)
        self.room_busy[room][day].add(idx)
        self.fac_owner[(fid, day, idx)]   = cname
        self.room_owner[(room, day, idx)] = cname

    def _remove(self, grid, cname, day, idx):
        cell = grid[cname][day][idx]
        if cell is None:
            return None
        fid  = cell["sub"]["faculty_id"]
        room = cell["room"]
        grid[cname][day][idx] = None
        self.faculty_busy[fid][day].discard(idx)
        self.room_busy[room][day].discard(idx)
        self.fac_owner.pop((fid, day, idx), None)
        self.room_owner.pop((room, day, idx), None)
        return cell

    def _avail_rooms(self, cname, sub):
        return get_rooms_for_type(sub.get("subject_type", "theory"), self._div_rooms[cname])

    def _day_count(self, grid, cname, day):
        return sum(1 for c in grid[cname][day] if c is not None)

    def _sub_day_count(self, grid, cname, day, sname):
        return sum(1 for c in grid[cname][day]
                   if c is not None and c["sub"]["subject_name"] == sname)

    def _free_room(self, avail, day, idx):
        for room in avail:
            if idx not in self.room_busy[room][day]:
                return room
        return None

    def _can_place(self, grid, cname, day, idx, sub, avail=None):
        """Return a usable room if `sub` can go to (cname, day, idx), else None."""
        if idx >= self.LECTURES_PER_DAY:
            return None
        if grid[cname][day][idx] is not None:
            return None
        if self._day_count(grid, cname, day) >= self.LECTURES_PER_DAY:
            return None
        if self._sub_day_count(grid, cname, day, sub["subject_name"]) >= max_lectures_per_day(sub):
            return None
        if idx in self.faculty_busy[sub["faculty_id"]][day]:
            return None
        if avail is None:
            avail = self._avail_rooms(cname, sub)
        return self._free_room(avail, day, idx)

    def _relocate(self, grid, cname, day, idx):
        """
        Move the lecture at (cname, day, idx) to any other valid slot of the
        same division. Same day is tried first so daily counts stay intact.
        Returns True if moved, False if it was put back unchanged.
        """
        cell = self._remove(grid, cname, day, idx)
        if cell is None:
            return False
        sub   = cell["sub"]
        avail = self._avail_rooms(cname, sub)

        day_order = [day] + [d for d in DAYS if d != day]
        for d in day_order:
            for i in range(self.LECTURES_PER_DAY):
                if d == day and i == idx:
                    continue
                room = self._can_place(grid, cname, d, i, sub, avail)
                if room:
                    self._place(grid, cname, d, i, sub, room)
                    return True

        # Nothing found → put it back exactly where it was
        self._place(grid, cname, day, idx, sub, cell["room"])
        return False

    def _put_in_slot(self, grid, cname, day, idx, sub, allow_relocation):
        """
        Try to put `sub` into (cname, day, idx). When allow_relocation is True,
        lectures of THIS run that block the faculty or every room are moved
        elsewhere first. DB lectures are never moved.
        """
        if idx >= self.LECTURES_PER_DAY or grid[cname][day][idx] is not None:
            return False
        if self._day_count(grid, cname, day) >= self.LECTURES_PER_DAY:
            return False
        if self._sub_day_count(grid, cname, day, sub["subject_name"]) >= max_lectures_per_day(sub):
            return False

        fid   = sub["faculty_id"]
        avail = self._avail_rooms(cname, sub)

        # Faculty blocked?
        if idx in self.faculty_busy[fid][day]:
            if not allow_relocation:
                return False
            owner = self.fac_owner.get((fid, day, idx))
            if owner is None or owner == cname:
                return False          # locked by DB (or impossible state)
            if not self._relocate(grid, owner, day, idx):
                return False

        # Room blocked?
        room = self._free_room(avail, day, idx)
        if room is None and allow_relocation:
            for r in avail:
                owner = self.room_owner.get((r, day, idx))
                if owner is None:
                    continue          # locked by DB
                if self._relocate(grid, owner, day, idx):
                    room = r
                    break
        if room is None or idx in self.faculty_busy[fid][day]:
            return False

        self._place(grid, cname, day, idx, sub, room)
        return True

    def _ordered_slots(self, grid, cname):
        """(day, idx) pairs: least-loaded days first, earlier slots first."""
        days = list(DAYS)
        random.shuffle(days)
        days.sort(key=lambda d: self._day_count(grid, cname, d))
        return [(d, i) for d in days for i in range(self.LECTURES_PER_DAY)]

    # ── Repair strategies ───────────────────────────────────────
    def _place_anywhere(self, grid, cname, sub):
        for day, idx in self._ordered_slots(grid, cname):
            if self._put_in_slot(grid, cname, day, idx, sub, allow_relocation=False):
                return True
        return False

    def _place_with_relocation(self, grid, cname, sub):
        for day, idx in self._ordered_slots(grid, cname):
            if self._put_in_slot(grid, cname, day, idx, sub, allow_relocation=True):
                return True
        return False

    def _place_with_swap(self, grid, cname, sub):
        """
        Take an occupied slot of the same division, put `sub` there, and find
        a new home for the lecture that was there. Rolled back if it fails.
        """
        avail = self._avail_rooms(cname, sub)
        sname = sub["subject_name"]
        for day, idx in self._ordered_slots(grid, cname):
            cell = grid[cname][day][idx]
            if cell is None or cell["sub"]["subject_name"] == sname:
                continue

            old = self._remove(grid, cname, day, idx)
            if old is None:
                continue
            room = self._can_place(grid, cname, day, idx, sub, avail)
            if room:
                self._place(grid, cname, day, idx, sub, room)
                if self._place_anywhere(grid, cname, old["sub"]) or \
                   self._place_with_relocation(grid, cname, old["sub"]):
                    return True
                self._remove(grid, cname, day, idx)

            # rollback
            self._put_back(grid, cname, day, idx, old)
        return False

    def _put_back(self, grid, cname, day, idx, cell):
        """
        Roll a removed lecture back to its original slot. If a relocation
        took its faculty/room meanwhile, use another room or re-home it.
        As a last resort it is counted as 'left' again (never dropped).
        """
        sub = cell["sub"]
        fid = sub["faculty_id"]
        if grid[cname][day][idx] is None and idx not in self.faculty_busy[fid][day]:
            room = cell["room"]
            if idx in self.room_busy[room][day]:
                room = self._free_room(self._avail_rooms(cname, sub), day, idx)
            if room:
                self._place(grid, cname, day, idx, sub, room)
                return
        if self._place_anywhere(grid, cname, sub) or self._place_with_relocation(grid, cname, sub):
            return
        self._lost_units.append((cname, sub))

    def _balance_free_slots(self, grid):
        """
        Enforce MAX_FREE_PER_DAY: move lectures from days that have spare
        lectures to days that have too many free slots.
        Returns True if anything moved.
        """
        moved_any = False
        for cname in grid:
            for poor in DAYS:
                while self._day_count(grid, cname, poor) < self.MIN_LECTURES_PER_DAY:
                    moved = False
                    rich_days = sorted(
                        (d for d in DAYS
                         if d != poor and self._day_count(grid, cname, d) > self.MIN_LECTURES_PER_DAY),
                        key=lambda d: -self._day_count(grid, cname, d),
                    )
                    for allow_reloc in (False, True):
                        for rich in rich_days:
                            for i in range(self.LECTURES_PER_DAY):
                                cell = grid[cname][rich][i]
                                if cell is None:
                                    continue
                                old = self._remove(grid, cname, rich, i)
                                if old is None:
                                    continue
                                for j in range(self.LECTURES_PER_DAY):
                                    if self._put_in_slot(grid, cname, poor, j, old["sub"], allow_reloc):
                                        moved = True
                                        break
                                if moved:
                                    break
                                self._put_back(grid, cname, rich, i, old)
                            if moved:
                                break
                        if moved:
                            break
                    if not moved:
                        break
                    moved_any = True
        return moved_any

    def _free_violations(self, grid):
        """Total number of free lectures above the allowed per-day limit."""
        return sum(
            max(0, self.MIN_LECTURES_PER_DAY - self._day_count(grid, cname, day))
            for cname in grid for day in DAYS
        )

    def _repair(self, grid, rem, subjects_by_div):
        """
        Iterate repeatedly while any lecture is still left (and a free slot
        exists for it) or a day has too many free lectures.
        """
        for _ in range(MAX_REPAIR_ROUNDS):
            if time.time() > self._deadline:
                break
            progress = False

            # Units lost during balancing go back into the remaining pool
            while self._lost_units:
                cname, sub = self._lost_units.pop()
                rem[cname][sub["subject_name"]] += 1

            # 1. Place every remaining lecture
            for cname, subs in subjects_by_div.items():
                for sub in subs:
                    sname = sub["subject_name"]
                    while rem[cname][sname] > 0:
                        # Free slot must exist in this division
                        total_now = sum(self._day_count(grid, cname, d) for d in DAYS)
                        if total_now >= self.LECTURES_PER_DAY * len(DAYS):
                            break
                        if (self._place_anywhere(grid, cname, sub)
                                or self._place_with_relocation(grid, cname, sub)
                                or self._place_with_swap(grid, cname, sub)):
                            rem[cname][sname] -= 1
                            progress = True
                        else:
                            break

            # 2. Respect max free lectures per day
            if self._balance_free_slots(grid):
                progress = True

            left = sum(v for dr in rem.values() for v in dr.values())
            if left == 0 and self._free_violations(grid) == 0 and not self._lost_units:
                break
            if not progress:
                break

        while self._lost_units:
            cname, sub = self._lost_units.pop()
            rem[cname][sub["subject_name"]] += 1

        return grid, rem

    # ── Post-process: compact each day so free slots fall at the END ──
    def _compact_timetables(self, grid, divisions):
        """
        Slide lectures to the front of the day so free slots move to the end:
        [IP, free, OS, free] → [IP, OS, free, free].

        A lecture is only moved when BOTH its faculty and its room are free in
        the target slot (checked against the global DB + run trackers), so the
        clash-free guarantee is kept.
        """
        for div in divisions:
            cname = div["class_name"]
            for day in DAYS:
                changed = True
                while changed:
                    changed = False
                    for i in range(self.LECTURES_PER_DAY - 1):
                        if grid[cname][day][i] is None and grid[cname][day][i + 1] is not None:
                            cell = grid[cname][day][i + 1]
                            fid  = cell["sub"]["faculty_id"]
                            room = cell["room"]
                            if i in self.faculty_busy[fid][day]:
                                continue
                            if i not in self.room_busy[room][day]:
                                new_room = room
                            else:
                                new_room = self._free_room(self._avail_rooms(cname, cell["sub"]), day, i)
                                if new_room is None:
                                    continue
                            self._remove(grid, cname, day, i + 1)
                            self._place(grid, cname, day, i, cell["sub"], new_room)
                            changed = True
        return grid

    def _grid_to_tts(self, grid, branch, sem):
        tts = {}
        for cname, days in grid.items():
            tts[cname] = {}
            for day in DAYS:
                row = []
                for idx in range(TOTAL_SLOTS):
                    cell = days[day][idx]
                    if cell is None:
                        row.append("free")
                    else:
                        row.append(make_lecture_str(branch, cname, sem, TIME_SLOTS[idx],
                                                    cell["sub"]["subject_name"], cell["room"]))
                tts[cname][day] = row
        return tts

    # ── Core: one scheduling attempt ────────────────────────────
    def _attempt(self, branch, sem, divisions, shared_rooms):
        """
        Run one greedy scheduling pass over all divisions simultaneously,
        in memory only. Returns (grid, remaining_hours).

        For each work unit we pick a (day, slot) pair that:
          a) Is free for the faculty and has a free room (whole-DB check)
          b) Respects the per-subject per-day limit (1/day for unpaired)
          c) Prefers days where this subject has NOT appeared yet
          d) Prefers days that are still below the minimum lectures per day
          e) Prefers slots where this subject has NOT appeared yet across other days
          f) Respects the left-pack rule so free time falls at the end
        """
        # Build per-division room pools
        self._div_rooms = {}
        for div in divisions:
            cname = div["class_name"]
            self._div_rooms[cname] = list(dict.fromkeys(shared_rooms + div.get("rooms", [])))

        # Initialise grid and remaining counts
        grid = {div["class_name"]: {day: [None] * TOTAL_SLOTS for day in DAYS}
                for div in divisions}
        rem = {div["class_name"]: {sub["subject_name"]: sub["weekly_hours"]
                                   for sub in div["subjects"]}
               for div in divisions}

        # ── Faculty scarcity: total hours each faculty teaches across all divs ──
        fac_hours = defaultdict(int)
        for div in divisions:
            for sub in div["subjects"]:
                fac_hours[sub["faculty_id"]] += sub["weekly_hours"]

        # ── Build expanded work-unit list ──
        work = []
        for div in divisions:
            cname = div["class_name"]
            for sub in div["subjects"]:
                priority = fac_hours[sub["faculty_id"]]
                for _ in range(sub["weekly_hours"]):
                    work.append((priority, cname, sub))

        # Sort descending by priority, shuffle within equal-priority groups
        work.sort(key=lambda x: -x[0])
        shuffled = []
        for pri, grp in groupby(work, key=lambda x: x[0]):
            g = list(grp)
            random.shuffle(g)
            shuffled.extend(g)

        def slot_repeat_count(g, sname, idx):
            return sum(1 for d in DAYS
                       if g[d][idx] is not None and g[d][idx]["sub"]["subject_name"] == sname)

        # ── Place each work unit ──
        for (pri, cname, sub) in shuffled:
            sname = sub["subject_name"]
            if rem[cname][sname] <= 0:
                continue

            g     = grid[cname]
            avail = self._avail_rooms(cname, sub)
            used_days = {d for d in DAYS
                         if any(c is not None and c["sub"]["subject_name"] == sname for c in g[d])}

            candidates = []
            for day in DAYS:
                cur_lecs = self._day_count(grid, cname, day)
                for idx in range(self.LECTURES_PER_DAY):
                    room = self._can_place(grid, cname, day, idx, sub, avail)
                    if not room:
                        continue

                    variety = 0
                    if day not in used_days:
                        variety += 20                              # new day for subject
                    if cur_lecs < self.MIN_LECTURES_PER_DAY:
                        variety += 10                              # fill days below minimum
                    variety -= 8 * slot_repeat_count(g, sname, idx)  # slot repeats
                    variety -= idx * 2                             # left-pack
                    variety -= cur_lecs * 3                        # spread load
                    variety += random.uniform(-2, 2)               # jitter

                    candidates.append((variety, day, idx, room))

            if not candidates:
                continue  # left for the repair loop

            candidates.sort(key=lambda x: -x[0])
            _, best_day, best_idx, best_room = candidates[0]
            self._place(grid, cname, best_day, best_idx, sub, best_room)
            rem[cname][sname] -= 1

        return grid, rem

    # ── Quick capacity check against what is already in the DB ──
    def capacity_errors(self, divisions, shared_rooms):
        """
        Detect impossible requests before searching:
          - a faculty has more hours than free slots left in the DB
          - there are fewer free room-slots (labs / all rooms) than lectures
        Must be called after load_existing_faculty() and load_existing_rooms().
        """
        errors = []
        lpd = self.LECTURES_PER_DAY
        week_slots = [(d, i) for d in DAYS for i in range(lpd)]

        fac_hours = defaultdict(int)
        for div in divisions:
            for sub in div["subjects"]:
                fac_hours[sub["faculty_id"]] += sub["weekly_hours"]
        for fid, hrs in fac_hours.items():
            free = sum(1 for d, i in week_slots if i not in self.faculty_busy[fid][d])
            if hrs > free:
                errors.append(
                    f"Faculty '{fid}' needs {hrs} lecture(s) but has only {free} free slot(s) "
                    f"left after existing timetables."
                )

        all_rooms = set(shared_rooms)
        for div in divisions:
            all_rooms |= set(div.get("rooms", []))
        labs = {r for r in all_rooms if "lab" in r.lower()}

        def free_slots(rooms):
            return sum(1 for r in rooms for d, i in week_slots if i not in self.room_busy[r][d])

        need_all = sum(s["weekly_hours"] for div in divisions for s in div["subjects"])
        need_lab = sum(s["weekly_hours"] for div in divisions for s in div["subjects"]
                       if s.get("subject_type") == "practical")
        free_all = free_slots(all_rooms)
        if need_all > free_all:
            errors.append(
                f"Not enough free room slots: {need_all} lecture(s) needed but only {free_all} "
                f"room slot(s) are free after existing timetables. Add more rooms."
            )
        if labs:
            free_lab = free_slots(labs)
            if need_lab > free_lab:
                errors.append(
                    f"Not enough free lab slots: {need_lab} practical lecture(s) needed but only "
                    f"{free_lab} lab slot(s) are free after existing timetables. Add more lab rooms."
                )
        return errors

    # ── Main entry: multi-attempt best-of ───────────────────────
    def generate(self, branch, sem, divisions, shared_rooms, max_attempts=DEFAULT_MAX_ATTEMPTS,
                 time_limit=GENERATION_TIME_LIMIT):
        self._deadline = time.time() + time_limit
        base_snap = self._snap()   # state before ANY division is scheduled (DB only)
        self._base_snap = base_snap

        best = None
        best_key = None
        max_attempts = max(1, int(max_attempts))

        all_subjects = {div["class_name"]: div["subjects"] for div in divisions}

        for attempt in range(max_attempts):
            if attempt > 0 and time.time() > self._deadline:
                break
            self._restore(*base_snap)
            self._lost_units = []

            grid, rem = self._attempt(branch, sem, divisions, shared_rooms)
            grid, rem = self._repair(grid, rem, all_subjects)
            grid = self._compact_timetables(grid, divisions)

            tts   = self._grid_to_tts(grid, branch, sem)
            left  = sum(v for dr in rem.values() for v in dr.values())
            freev = self._free_violations(grid)
            sc    = score_timetables(tts, all_subjects)

            # Priority: fewest lectures left → fewest free-limit violations → best score
            key = (-left, -freev, sc)
            if best_key is None or key > best_key:
                best_key = key
                best = {
                    "tts": {c: {d: list(v) for d, v in tt.items()} for c, tt in tts.items()},
                    "rem": {c: dict(r) for c, r in rem.items()},
                    "placements": [
                        (c, d, i, cell["sub"]["faculty_id"], cell["room"])
                        for c, days in grid.items()
                        for d in DAYS
                        for i, cell in enumerate(days[d]) if cell is not None
                    ],
                    "day_counts": {c: {d: self._day_count(grid, c, d) for d in DAYS} for c in grid},
                    "sub_day_max": {
                        c: {
                            s["subject_name"]: max(self._sub_day_count(grid, c, d, s["subject_name"]) for d in DAYS)
                            for s in all_subjects[c]
                        } for c in grid
                    },
                }

            if left == 0 and freev == 0:
                break   # perfect solution found

        assert best is not None   # at least one attempt always runs

        # Replay best result onto global state
        self._restore(*base_snap)
        self.placements = best["placements"] if best else []
        for (c, d, i, fid, room) in self.placements:
            self.faculty_busy[fid][d].add(i)
            self.room_busy[room][d].add(i)

        # Build per-division results
        results     = {}
        all_success = True
        for div in divisions:
            cname    = div["class_name"]
            subjects = div["subjects"]
            tt       = best["tts"].get(cname, {day: ["free"] * TOTAL_SLOTS for day in DAYS})
            div_rem  = best["rem"].get(cname, {})
            alloc    = {s["subject_name"]: s["weekly_hours"] - div_rem.get(s["subject_name"], s["weekly_hours"])
                        for s in subjects}

            day_counts = best["day_counts"].get(cname, {})
            free_per_day = {d: self.LECTURES_PER_DAY - day_counts.get(d, 0) for d in DAYS}
            free_limit_violations = {d: f for d, f in free_per_day.items() if f > self.MAX_FREE_PER_DAY}

            daily_limit_violations = {
                s["subject_name"]: best["sub_day_max"][cname][s["subject_name"]]
                for s in subjects
                if best["sub_day_max"][cname][s["subject_name"]] > max_lectures_per_day(s)
            }

            success = (all(div_rem.get(s["subject_name"], 0) == 0 for s in subjects)
                       and not free_limit_violations
                       and not daily_limit_violations)

            results[cname] = {
                "timetable":              tt,
                "subject_allocation":     alloc,
                "subject_remaining":      div_rem,
                "free_per_day":           free_per_day,
                "free_limit_violations":  free_limit_violations,
                "daily_limit_violations": daily_limit_violations,
                "success":                success,
            }
            if not success:
                all_success = False

        return results, all_success

    # ── Verify the final result is clash-free against the whole DB ──
    def verify_clash_free(self):
        errors = []
        if self._base_snap is None:
            return errors
        fb, rb = self._base_snap
        fac_used  = defaultdict(lambda: defaultdict(set))
        room_used = defaultdict(lambda: defaultdict(set))
        for fid, dm in fb.items():
            for d, s in dm.items():
                fac_used[fid][d] |= s
        for room, dm in rb.items():
            for d, s in dm.items():
                room_used[room][d] |= s

        for (cname, day, idx, fid, room) in self.placements:
            if idx in fac_used[fid][day]:
                errors.append(f"{cname}: faculty '{fid}' clash on {day} slot {idx + 1}.")
            if idx in room_used[room][day]:
                errors.append(f"{cname}: room '{room}' clash on {day} slot {idx + 1}.")
            fac_used[fid][day].add(idx)
            room_used[room][day].add(idx)
        return errors

    # ── Validate ─────────────────────────────────────────────────
    def validate(self, results, divisions):
        errors, warnings = [], []
        req = {f"{div['class_name']}_{sub['subject_name']}": sub["weekly_hours"]
               for div in divisions for sub in div["subjects"]}

        for cname, result in results.items():
            if not result["success"]:
                errors.append(f"{cname}: Failed to generate a complete timetable.")
                for sname, hrs in result.get("subject_remaining", {}).items():
                    if hrs > 0:
                        errors.append(f"  -> {cname}: '{sname}' is short by {hrs} hour(s).")
                for day, free in result.get("free_limit_violations", {}).items():
                    errors.append(
                        f"  -> {cname}: {day} has {free} free lecture(s), "
                        f"max allowed is {self.MAX_FREE_PER_DAY}."
                    )
                for sname, cnt in result.get("daily_limit_violations", {}).items():
                    errors.append(f"  -> {cname}: '{sname}' has {cnt} lectures on one day (unpaired limit is 1).")
                continue

            tt = result["timetable"]
            for day in DAYS:
                slots    = tt[day]
                last_lec = max((i for i, s in enumerate(slots) if s != "free"), default=-1)
                for i in range(last_lec):
                    if slots[i] == "free":
                        warnings.append(f"{cname}: {day} has a gap at slot {i + 1}.")
                        break

            for sname, alloc in result.get("subject_allocation", {}).items():
                needed = req.get(f"{cname}_{sname}", 0)
                if alloc < needed:
                    errors.append(f"{cname}: '{sname}' allocated {alloc}/{needed} hours.")
                elif alloc > needed:
                    warnings.append(f"{cname}: '{sname}' over-allocated {alloc}/{needed}.")

        errors.extend(self.verify_clash_free())
        return errors, warnings

    # ── Statistics ───────────────────────────────────────────────
    def statistics(self, results):
        return {
            "total_divisions":      len(results),
            "successful_divisions": sum(1 for r in results.values() if r["success"]),
            "total_lectures":       sum(1 for r in results.values()
                                        for d in DAYS
                                        for s in r.get("timetable", {}).get(d, [])
                                        if s != "free"),
            "total_free_lectures":  sum(1 for r in results.values()
                                        for d in DAYS
                                        for s in r.get("timetable", {}).get(d, [])
                                        if s == "free"),
        }

    # ── Save to DB ───────────────────────────────────────────────
    def save(self, results, branch, sem, divisions):
        saved           = 0
        faculty_updated = set()
        safe_branch     = branch.lower().replace("(", "").replace(")", "")

        # Collect every faculty slot first, then write each faculty doc once
        faculty_slots = defaultdict(list)   # fid -> [(day, idx, lec_str)]
        placement_fid = {(c, d, i): fid for (c, d, i, fid, _room) in self.placements}

        for div in divisions:
            cname  = div["class_name"]
            result = results.get(cname)
            if not result or not result["success"]:
                continue

            tt       = result["timetable"]
            class_id = f"sem{sem}_{safe_branch}_{cname.lower()}"
            fac_ids  = list({sub["faculty_id"] for sub in div["subjects"]})
            total_lecs = sum(1 for d in DAYS for s in tt[d] if s != "free")

            # classwise_faculty
            self.classwise_col.update_one(
                {"_id": class_id},
                {"$set": {
                    "sem":                  sem,
                    "branch":               branch,
                    "class":                cname,
                    "allowed_faculty":      fac_ids,
                    "timetable":            tt,
                    "avg_lectures_per_day": total_lecs // len(DAYS),
                }},
                upsert=True,
            )

            for day in DAYS:
                for idx, lec_str in enumerate(tt[day]):
                    if lec_str == "free":
                        continue
                    fid = placement_fid.get((cname, day, idx))
                    if fid:
                        faculty_slots[fid].append((day, idx, lec_str))

            saved += 1

        # faculty_timetable — write full day arrays so slots stay a proper list
        for fid, slots in faculty_slots.items():
            doc = self.faculty_tt_col.find_one({"_id": fid}, {"timetable": 1}) or {}
            ftt = {day: normalize_day_slots((doc.get("timetable") or {}).get(day, [])) for day in DAYS}
            for day, idx, lec_str in slots:
                ftt[day][idx] = lec_str
            self.faculty_tt_col.update_one(
                {"_id": fid},
                {
                    "$set":         {f"timetable.{day}": ftt[day] for day in DAYS},
                    "$setOnInsert": {"name": fid},
                },
                upsert=True,
            )
            faculty_updated.add(fid)

        return saved, list(faculty_updated)


# ══════════════════════════════════════════════════════════════
#  ENDPOINT: POST /api/timetable/auto-generate-branch
# ══════════════════════════════════════════════════════════════
def auto_generate_branch_timetable():
    try:
        data = request.get_json()

        branch           = (data.get("branch") or "").strip()
        sem              = data.get("sem")
        divisions        = data.get("divisions", [])
        shared_rooms     = data.get("shared_rooms", [])
        lectures_per_day = int(data.get("lectures_per_day", TOTAL_SLOTS))

        # ── Basic validation ──────────────────────────────────
        missing = [f for f in ["branch", "sem", "divisions"] if not data.get(f)]
        if missing:
            return jsonify({"error": f"Missing required fields: {', '.join(missing)}"}), 400

        if not isinstance(divisions, list) or not divisions:
            return jsonify({"error": "divisions list is empty"}), 400

        if lectures_per_day < 1 or lectures_per_day > TOTAL_SLOTS:
            return jsonify({"error": f"lectures_per_day must be between 1 and {TOTAL_SLOTS}"}), 400

        for i, div in enumerate(divisions):
            for field in ("class_name", "subjects"):
                if field not in div:
                    return jsonify({"error": f"Division {i}: missing '{field}'"}), 400
            if not div["subjects"]:
                return jsonify({"error": f"Division {div.get('class_name', i)}: no subjects"}), 400
            for sub in div["subjects"]:
                for sf in ("subject_name", "weekly_hours", "subject_type", "faculty_id"):
                    if sf not in sub:
                        return jsonify({"error": f"Division {div['class_name']}: subject missing '{sf}'"}), 400
                sub.setdefault("schedule_in_pairs", False)
                sub["weekly_hours"] = int(sub["weekly_hours"])

        # ── Check if timetable already exists ─────────────────
        safe_branch = branch.lower().replace("(", "").replace(")", "")
        for div in divisions:
            cname    = div["class_name"]
            class_id = f"sem{sem}_{safe_branch}_{cname.lower()}"
            existing = db.classwise_faculty.find_one(
                {"_id": class_id, "timetable": {"$exists": True}}
            )
            if existing:
                tt = existing.get("timetable", {})
                has_lectures = any(
                    slot != "free"
                    for day in DAYS
                    for slot in tt.get(day, [])
                )
                if has_lectures:
                    return jsonify({
                        "error": (
                            f"Timetable for '{branch}' Semester {sem} Division '{cname}' "
                            f"already exists (id: {class_id}). "
                            f"Delete or reset it before regenerating."
                        )
                    }), 409

        # ── Hard feasibility check ────────────────────────────
        max_possible = len(DAYS) * lectures_per_day
        min_required = len(DAYS) * max(0, lectures_per_day - MAX_FREE_PER_DAY)
        for div in divisions:
            total_hrs = sum(sub["weekly_hours"] for sub in div["subjects"])
            if total_hrs > max_possible:
                return jsonify({
                    "error": (
                        f"Division {div['class_name']}: impossible schedule. "
                        f"Needs {total_hrs}h but only {max_possible} slots available "
                        f"({len(DAYS)} days x {lectures_per_day} slots/day). "
                        f"Reduce weekly hours or increase lectures_per_day."
                    )
                }), 400

            # Max one free lecture per day → need at least this many hours
            if total_hrs < min_required:
                return jsonify({
                    "error": (
                        f"Division {div['class_name']}: only {total_hrs}h of subjects, but at most "
                        f"{MAX_FREE_PER_DAY} free lecture(s) per day are allowed, so at least "
                        f"{min_required}h are needed ({len(DAYS)} days x "
                        f"{lectures_per_day - MAX_FREE_PER_DAY} lectures/day). "
                        f"Add weekly hours or reduce lectures_per_day."
                    )
                }), 400

            # Unpaired (individual) subjects → max one lecture per day
            for sub in div["subjects"]:
                limit = max_lectures_per_day(sub) * len(DAYS)
                if sub["weekly_hours"] > limit:
                    return jsonify({
                        "error": (
                            f"Division {div['class_name']}: '{sub['subject_name']}' needs "
                            f"{sub['weekly_hours']}h but as an unpaired (individual) subject it can "
                            f"have only one lecture per day ({limit}h/week max). "
                            f"Reduce weekly hours or mark it as paired."
                        )
                    }), 400

        # ── Room availability check ───────────────────────────
        if not shared_rooms:
            return jsonify({"error": "No shared rooms provided"}), 400

        # Separate lab vs classroom counts for a smarter feasibility check
        lab_rooms   = [r for r in shared_rooms if "lab" in r.lower()]
        class_rooms = [r for r in shared_rooms if "lab" not in r.lower()]

        total_practical_lecs = sum(
            sub["weekly_hours"]
            for div in divisions for sub in div["subjects"]
            if sub.get("subject_type") == "practical"
        )
        total_theory_lecs = sum(
            sub["weekly_hours"]
            for div in divisions for sub in div["subjects"]
            if sub.get("subject_type") != "practical"
        )

        lab_slots   = len(lab_rooms)   * len(DAYS) * lectures_per_day
        class_slots = len(class_rooms) * len(DAYS) * lectures_per_day
        # Theory can overflow into labs, so total usable for theory = all slots
        total_slots = len(shared_rooms) * len(DAYS) * lectures_per_day

        room_warnings = []

        # Hard check: practical lectures MUST fit in lab slots
        if lab_slots < total_practical_lecs:
            return jsonify({
                "error": (
                    f"Not enough lab rooms for practical subjects. "
                    f"{total_practical_lecs} practical lecture-hours needed but only "
                    f"{len(lab_rooms)} lab room(s) x {len(DAYS)} days x "
                    f"{lectures_per_day} slots = {lab_slots} lab-slots available. "
                    f"Please add more lab rooms from the Shared Rooms section."
                )
            }), 400

        # Soft check: total slots vs total lectures
        total_lecs_needed = total_practical_lecs + total_theory_lecs
        if total_slots < total_lecs_needed:
            room_warnings.append(
                f"Room slots are very tight: {len(shared_rooms)} room(s) x "
                f"{len(DAYS)} days x {lectures_per_day} slots = {total_slots} total, "
                f"but {total_lecs_needed} lectures needed. Adding more rooms will help."
            )

        # Info: theory overflow into labs
        if class_slots < total_theory_lecs and lab_rooms:
            overflow = total_theory_lecs - class_slots
            room_warnings.append(
                f"Note: {overflow} theory lecture(s) will be scheduled in lab rooms "
                f"(classrooms are insufficient). This is allowed by your configuration."
            )

        # ── Generate (fully in memory, clash-free across whole DB) ──
        gen = GlobalTimetableGenerator(db, lectures_per_day=lectures_per_day)
        gen.load_existing_faculty()
        gen.load_existing_rooms()

        cap_errors = gen.capacity_errors(divisions, shared_rooms)
        if cap_errors:
            return jsonify({"success": False, "error": cap_errors[0], "errors": cap_errors}), 400

        results, all_success = gen.generate(branch, sem, divisions, shared_rooms)
        errors, warnings     = gen.validate(results, divisions)
        stats                = gen.statistics(results)

        for rw in room_warnings:
            warnings.insert(0, rw)

        paired_count   = sum(1 for div in divisions for sub in div["subjects"] if is_paired(sub))
        unpaired_count = sum(1 for div in divisions for sub in div["subjects"] if not is_paired(sub))

        # ── Format response ───────────────────────────────────
        resp_divs = {}
        for cname, result in results.items():
            tt = result.get("timetable", {})
            resp_divs[cname] = {
                "timetable": tt,
                "success":   result["success"],
                "stats": {
                    "total_lectures":     sum(1 for d in DAYS for s in tt.get(d, []) if s != "free"),
                    "free_lectures":      sum(1 for d in DAYS for s in tt.get(d, []) if s == "free"),
                    "free_per_day":       result.get("free_per_day", {}),
                    "subject_allocation": result.get("subject_allocation", {}),
                },
            }

        # ── Save ONLY when every division is complete and clash-free ──
        if all_success and not errors:
            saved_count, faculty_updated = gen.save(results, branch, sem, divisions)
            resp = {
                "success":                 True,
                "message":                 f"Generated timetables for {len(divisions)} division(s)",
                "branch":                  branch,
                "semester":                sem,
                "total_divisions":         len(divisions),
                "successful_divisions":    stats["successful_divisions"],
                "saved_divisions":         saved_count,
                "faculty_update_count":    len(faculty_updated),
                "faculty_updated":         faculty_updated,
                "paired_subjects_count":   paired_count,
                "unpaired_subjects_count": unpaired_count,
                "divisions":               resp_divs,
                "stats":                   stats,
            }
            if warnings:
                resp["warnings"] = warnings
            return jsonify(resp), 200

        # Nothing is saved when any division could not be completed
        return jsonify({
            "success":         False,
            "errors":          errors or ["Could not generate a complete clash-free timetable."],
            "warnings":        warnings,
            "partial_results": resp_divs,
            "stats":           stats,
        }), 400

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({
            "error":     "Internal server error",
            "details":   str(e),
            "traceback": traceback.format_exc(),
        }), 500


# ══════════════════════════════════════════════════════════════
#  ENDPOINT: POST /api/timetable/auto-generate  (legacy single-div)
# ══════════════════════════════════════════════════════════════
def auto_generate_timetable():
    try:
        data = request.get_json()

        branch           = (data.get("branch") or "").strip()
        class_name       = (data.get("class") or "").strip()
        sem              = data.get("sem")
        rooms            = data.get("rooms", [])
        subjects         = data.get("subjects", [])
        lectures_per_day = int(data.get("lectures_per_day", TOTAL_SLOTS))

        missing = [f for f in ["branch", "class", "sem", "rooms", "subjects"] if not data.get(f)]
        if missing:
            return jsonify({"error": f"Missing required fields: {', '.join(missing)}"}), 400

        if lectures_per_day < 1 or lectures_per_day > TOTAL_SLOTS:
            return jsonify({"error": f"lectures_per_day must be between 1 and {TOTAL_SLOTS}"}), 400

        for sub in subjects:
            sub.setdefault("schedule_in_pairs", False)
            sub["weekly_hours"] = int(sub["weekly_hours"])

        total_hrs    = sum(s["weekly_hours"] for s in subjects)
        max_possible = len(DAYS) * lectures_per_day
        min_required = len(DAYS) * max(0, lectures_per_day - MAX_FREE_PER_DAY)
        if total_hrs > max_possible:
            return jsonify({
                "error": f"Impossible: needs {total_hrs}h but only {max_possible} slots available."
            }), 400
        if total_hrs < min_required:
            return jsonify({
                "error": (
                    f"Impossible: only {total_hrs}h of subjects but at least {min_required}h are "
                    f"needed to keep max {MAX_FREE_PER_DAY} free lecture(s) per day."
                )
            }), 400
        for sub in subjects:
            limit = max_lectures_per_day(sub) * len(DAYS)
            if sub["weekly_hours"] > limit:
                return jsonify({
                    "error": (
                        f"'{sub['subject_name']}' needs {sub['weekly_hours']}h but as an unpaired "
                        f"subject it can have only one lecture per day ({limit}h/week max)."
                    )
                }), 400

        gen = GlobalTimetableGenerator(db, lectures_per_day=lectures_per_day)
        gen.load_existing_faculty()
        gen.load_existing_rooms()

        divisions  = [{"class_name": class_name, "subjects": subjects, "rooms": []}]
        cap_errors = gen.capacity_errors(divisions, rooms)
        if cap_errors:
            return jsonify({"success": False, "error": cap_errors[0], "errors": cap_errors}), 400
        results, _ = gen.generate(branch, sem, divisions, rooms)
        result     = results.get(class_name, {})
        clash_errors = gen.verify_clash_free()

        if not result.get("success") or clash_errors:
            return jsonify({
                "success": False,
                "errors":  clash_errors or [f"Failed to schedule: {result.get('subject_remaining', {})}"],
                "partial_timetable":  result.get("timetable", {}),
                "stats": {
                    "total_lectures":     0,
                    "free_lectures":      len(DAYS) * TOTAL_SLOTS,
                    "subject_allocation": result.get("subject_allocation", {}),
                },
            }), 400

        gen.save(results, branch, sem, divisions)
        tt = result["timetable"]
        safe_branch = branch.lower().replace("(", "").replace(")", "")

        return jsonify({
            "success":         True,
            "message":         "Timetable generated successfully",
            "class_id":        f"sem{sem}_{safe_branch}_{class_name.lower()}",
            "class_timetable": tt,
            "stats": {
                "total_lectures":     sum(1 for d in DAYS for s in tt[d] if s != "free"),
                "free_lectures":      sum(1 for d in DAYS for s in tt[d] if s == "free"),
                "subject_allocation": result.get("subject_allocation", {}),
            },
        }), 200

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Internal server error", "details": str(e)}), 500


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
