from flask import request, jsonify
from app.database.mongo import db
from app.utils.timetable_settings import (
    SETTINGS_COLLECTION,
    SETTINGS_ID,
    MIN_SLOTS_PER_DAY,
    MAX_SLOTS_PER_DAY,
    DAY_KEYS,
    build_slot_times,
    get_timetable_settings,
    clear_settings_cache,
    class_slots_key,
)


# ===============================
# =          HELPERS            =
# ===============================
def find_lectures_beyond(new_slots):
    """
    Return descriptions of saved lectures that sit in a slot >= new_slots.
    Reducing slots_per_day would silently drop those lectures.
    """
    found = []
    sources = (
        ("class", db.classwise_faculty.find({}, {"timetable": 1})),
        ("faculty", db.faculty_timetable.find({}, {"timetable": 1})),
    )
    for kind, docs in sources:
        for doc in docs:
            tt = doc.get("timetable") or {}
            if not isinstance(tt, dict):
                continue
            for day in DAY_KEYS:
                slots = tt.get(day) or []
                if not isinstance(slots, list):
                    continue
                for idx in range(new_slots, len(slots)):
                    if slots[idx] != "free":
                        found.append(f"{kind} {doc['_id']}: {day} slot {idx + 1}")
                        break
            if len(found) >= 10:
                return found
    return found


def find_class_lectures_beyond(branch, sem, new_slots):
    """Saved lectures of one branch + semester that sit in a slot >= new_slots."""
    found = []
    for doc in db.classwise_faculty.find({"branch": branch, "sem": sem}, {"timetable": 1}):
        tt = doc.get("timetable") or {}
        for day in DAY_KEYS:
            slots = tt.get(day) if isinstance(tt.get(day), list) else []
            if any(s != "free" for s in slots[new_slots:]):
                found.append(f"class {doc['_id']}: {day} uses a slot after {new_slots}")
                break
    return found


def parse_class_slots(raw, slots_per_day):
    """
    Validate {"<branch>|<sem>": N}. Returns (dict, error_message).
    Each N must be between 1 and the college slots_per_day.
    """
    if raw is None:
        return {}, None
    if not isinstance(raw, dict):
        return None, "class_slots must be an object like {\"CSE|3\": 5}"
    result = {}
    for key, value in raw.items():
        if not isinstance(key, str) or key.count("|") != 1:
            return None, f"class_slots key '{key}' must look like 'BRANCH|SEM'"
        branch, sem = key.split("|")
        if not branch.strip() or not sem.strip().isdigit() or not 1 <= int(sem) <= 8:
            return None, f"class_slots key '{key}' must look like 'BRANCH|SEM' with SEM 1-8"
        if isinstance(value, bool) or not isinstance(value, int):
            return None, f"class_slots['{key}'] must be a whole number"
        if value < MIN_SLOTS_PER_DAY or value > slots_per_day:
            return None, (f"class_slots['{key}'] must be between {MIN_SLOTS_PER_DAY} "
                          f"and slots_per_day ({slots_per_day})")
        result[class_slots_key(branch, sem)] = value
    return result, None


def find_blocked_reductions(current, slots, class_slots):
    """Saved lectures that would fall outside the new college or class slot counts."""
    blocked = []
    if slots < current["slots_per_day"]:
        blocked.extend(find_lectures_beyond(slots))
    keys = set(current["class_slots"]) | set(class_slots)
    for key in keys:
        old_n = current["class_slots"].get(key, current["slots_per_day"])
        new_n = class_slots.get(key, slots)
        if new_n < old_n:
            branch, sem = key.split("|")
            blocked.extend(find_class_lectures_beyond(branch, int(sem), new_n))
    return blocked


def resize_saved_timetables(new_slots):
    """Pad or trim every saved timetable day to the new slot count."""
    for col in (db.classwise_faculty, db.faculty_timetable):
        for doc in col.find({}, {"timetable": 1}):
            tt = doc.get("timetable")
            if not isinstance(tt, dict):
                continue
            new_tt = {}
            for day in DAY_KEYS:
                slots = tt.get(day)
                if not isinstance(slots, list):
                    slots = []
                new_tt[day] = (slots + ["free"] * new_slots)[:new_slots]
            col.update_one(
                {"_id": doc["_id"]},
                {"$set": {f"timetable.{day}": new_tt[day] for day in DAY_KEYS}},
            )


# ===============================
# =      MAIN CONTROLLER        =
# ===============================

# GET: /api/settings/timetable
def get_settings():
    try:
        return jsonify({"success": True, "settings": get_timetable_settings()}), 200
    except Exception as e:
        print(f"Error fetching timetable settings: {str(e)}")
        return jsonify({"success": False, "error": "Failed to fetch timetable settings"}), 500


# PUT: /api/settings/timetable
def update_settings():
    """
    Expected JSON payload:
    {
        "slots_per_day": 8,                       (periods in the college day)
        "slot_times": ["9:00 - 10:00", ...],      (optional, one per period)
        "class_slots": {"CSE|3": 6, "DS|5": 5}    (optional, periods used by a branch + sem;
                                                   missing = all periods; replaces the whole map)
    }
    """
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"success": False, "error": "No data provided"}), 400

        current = get_timetable_settings()

        slots = data.get("slots_per_day", current["slots_per_day"])
        if isinstance(slots, bool) or not isinstance(slots, int):
            return jsonify({"success": False, "error": "slots_per_day must be a whole number"}), 400
        if slots < MIN_SLOTS_PER_DAY or slots > MAX_SLOTS_PER_DAY:
            return jsonify({
                "success": False,
                "error": f"slots_per_day must be between {MIN_SLOTS_PER_DAY} and {MAX_SLOTS_PER_DAY}",
            }), 400

        slot_times = data.get("slot_times", current["slot_times"])
        if not isinstance(slot_times, list) or not all(isinstance(t, str) for t in slot_times):
            return jsonify({"success": False, "error": "slot_times must be a list of text values"}), 400

        class_slots, error = parse_class_slots(data.get("class_slots", current["class_slots"]), slots)
        if error:
            return jsonify({"success": False, "error": error}), 400

        # Reducing the day (college-wide or for one class) must not drop any saved lecture
        blocked = find_blocked_reductions(current, slots, class_slots)
        if blocked:
            return jsonify({
                "success": False,
                "error": "Cannot reduce slots: lectures are saved in later slots. Move or delete them first.",
                "errors": blocked,
            }), 409

        new_settings = {
            "slots_per_day": slots,
            "slot_times":    build_slot_times(slots, slot_times),
            "class_slots":   class_slots,
        }
        db[SETTINGS_COLLECTION].update_one(
            {"_id": SETTINGS_ID}, {"$set": new_settings}, upsert=True
        )
        clear_settings_cache()

        if slots != current["slots_per_day"]:
            resize_saved_timetables(slots)

        return jsonify({
            "success":  True,
            "message":  "Timetable settings updated",
            "settings": new_settings,
        }), 200

    except Exception as e:
        print(f"Error updating timetable settings: {str(e)}")
        return jsonify({"success": False, "error": "Failed to update timetable settings"}), 500
