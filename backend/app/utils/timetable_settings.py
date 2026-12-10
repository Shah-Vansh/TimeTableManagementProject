from flask import g, has_app_context
from app.database.mongo import db

# ──────────────────────────────────────────────
#  Timetable settings, stored in one document:
#  app_settings { _id: "timetable", slots_per_day, slot_times, class_slots }
#
#  slots_per_day : number of periods in the day for the WHOLE college.
#                  Every saved timetable array has this length, and
#                  "Time Slot N" is the same clock time everywhere.
#  class_slots   : {"<branch>|<sem>": N} — a branch + semester uses only
#                  the first N periods (N <= slots_per_day). Missing = all.
# ──────────────────────────────────────────────
SETTINGS_COLLECTION = "app_settings"
SETTINGS_ID         = "timetable"

DEFAULT_SLOTS_PER_DAY = 5
MIN_SLOTS_PER_DAY     = 1
MAX_SLOTS_PER_DAY     = 12

DEFAULT_SLOT_TIMES = [
    "9:00 - 10:00",
    "10:00 - 11:00",
    "11:45 - 12:45",
    "12:45 - 01:45",
    "02:00 - 03:00",
]

DAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat"]


def build_slot_times(slots_per_day, slot_times=None):
    """Return exactly `slots_per_day` time labels ('' when not set)."""
    times = list(slot_times if slot_times is not None else DEFAULT_SLOT_TIMES)
    times = [str(t).strip() for t in times][:slots_per_day]
    return times + [""] * (slots_per_day - len(times))


def class_slots_key(branch, sem):
    """Key used in class_slots, e.g. 'CSE(AIML)|3'."""
    return f"{str(branch).strip()}|{int(sem)}"


def clean_class_slots(raw, slots_per_day):
    """Keep only valid entries, capped at the college slots_per_day."""
    result = {}
    if not isinstance(raw, dict):
        return result
    for key, value in raw.items():
        try:
            value = int(value)
        except (TypeError, ValueError):
            continue
        if isinstance(key, str) and "|" in key and value >= MIN_SLOTS_PER_DAY:
            result[key] = min(value, slots_per_day)
    return result


def get_class_slots(branch, sem):
    """Number of periods a branch + semester uses (defaults to all)."""
    settings = get_timetable_settings()
    try:
        key = class_slots_key(branch, sem)
    except (TypeError, ValueError):
        return settings["slots_per_day"]
    return settings["class_slots"].get(key, settings["slots_per_day"])


def get_timetable_settings():
    """
    Read the settings document (cached for the current request).
    Falls back to defaults when nothing is stored yet.
    """
    if has_app_context() and "timetable_settings" in g:
        return g.timetable_settings

    doc = db[SETTINGS_COLLECTION].find_one({"_id": SETTINGS_ID}) or {}
    slots = doc.get("slots_per_day", DEFAULT_SLOTS_PER_DAY)
    try:
        slots = int(slots)
    except (TypeError, ValueError):
        slots = DEFAULT_SLOTS_PER_DAY
    slots = max(MIN_SLOTS_PER_DAY, min(slots, MAX_SLOTS_PER_DAY))

    settings = {
        "slots_per_day": slots,
        "slot_times":    build_slot_times(slots, doc.get("slot_times")),
        "class_slots":   clean_class_slots(doc.get("class_slots"), slots),
    }
    if has_app_context():
        g.timetable_settings = settings
    return settings


def clear_settings_cache():
    """Drop the per-request cache after the settings were changed."""
    if has_app_context():
        g.pop("timetable_settings", None)


def get_slots_per_day():
    return get_timetable_settings()["slots_per_day"]


def get_time_slot_keys():
    """['Time Slot 1', 'Time Slot 2', ...] for the configured slot count."""
    return [f"Time Slot {i + 1}" for i in range(get_slots_per_day())]


def time_slot_index(time_slot):
    """'Time Slot 3' -> 2. Returns None when invalid or out of range."""
    if not isinstance(time_slot, str) or not time_slot.startswith("Time Slot "):
        return None
    try:
        idx = int(time_slot[len("Time Slot "):]) - 1
    except ValueError:
        return None
    return idx if 0 <= idx < get_slots_per_day() else None


def normalize_slots(day_list, total_slots=None):
    """Pad with 'free' or trim so a day has exactly `total_slots` entries."""
    if total_slots is None:
        total_slots = get_slots_per_day()
    if not isinstance(day_list, list):
        return ["free"] * total_slots
    return (list(day_list) + ["free"] * total_slots)[:total_slots]


def empty_week(total_slots=None):
    """A full week of free slots."""
    if total_slots is None:
        total_slots = get_slots_per_day()
    return {day: ["free"] * total_slots for day in DAY_KEYS}
