import json
from flask import request, jsonify
from collections import defaultdict
from app.database.mongo import db
from app.utils.timetable_settings import (
    get_slots_per_day,
    get_time_slot_keys,
    time_slot_index,
    normalize_slots,
)
from datetime import datetime

# ===============================
# =         CONSTANTS           =   
# ===============================
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]

DAYS_MAP = {
    "Monday": "mon",
    "Tuesday": "tue",
    "Wednesday": "wed",
    "Thursday": "thu",
    "Friday": "fri",
    "Saturday": "sat"
}

ALLOWED_BRANCHES = ["CSE", "CSE(AIML)", "DS"]

# ===============================
# =          HELPERS            =
# ===============================
def normalize_day_slots(day_list, total_slots=None):
    """
    Ensures a day timetable always has fixed length.
    Pads with 'free' or trims safely.
    """
    if total_slots is None:
        total_slots = get_slots_per_day()

    if not isinstance(day_list, list):
        return ["free"] * total_slots

    if len(day_list) < total_slots:
        return day_list + ["free"] * (total_slots - len(day_list))

    return day_list[:total_slots]


def normalize_faculty_slots(day_list):
    """Ensure each day's timetable has exactly the configured number of slots."""
    return normalize_slots(day_list)


# ===============================
# =      MAIN CONTROLLER        =
# ===============================

# ----- / CREATE Functions /------

# POST: /api/timetable/
def save_timetable():
    try:
        sem = request.form.get("sem")
        branch = request.form.get("branch")
        class_name = request.form.get("class")
        schedule_raw = request.form.get("schedule")

        
        # BASIC VALIDATION
        if not sem or not branch or not class_name or not schedule_raw:
            return jsonify({"error": "Missing sem, branch, class or schedule"}), 400

        if branch not in ALLOWED_BRANCHES:
            return jsonify({"error": "Invalid branch"}), 400

        sem = int(sem)
        if sem < 1 or sem > 8:
            return jsonify({"error": "Invalid semester"}), 400

        schedule = json.loads(schedule_raw)

        classwise_col = db.classwise_faculty
        faculty_tt_col = db.faculty_timetable

        safe_branch = branch.lower().replace("(", "").replace(")", "")
        class_id = f"sem{sem}_{safe_branch}_{class_name.lower()}"

        
        # CHECK IF TIMETABLE EXISTS
        existing_class = classwise_col.find_one({"_id": class_id})
        is_new = existing_class is None

        
        # 1. GET OLD AND NEW FACULTY LISTS
        old_faculty = set(existing_class.get("allowed_faculty", [])) if existing_class else set()
        
        new_faculty = set()
        for day in schedule.values():
            for faculty in day.values():
                if faculty != "free":
                    new_faculty.add(faculty)

        # Faculty who are removed from this class (only relevant for edits)
        removed_faculty = old_faculty - new_faculty
        # Faculty who remain or are added
        active_faculty = new_faculty

        
        # 2. BUILD NEW FACULTY TABLES
        faculty_tables = defaultdict(lambda: {
            "mon": ["free"] * get_slots_per_day(),
            "tue": ["free"] * get_slots_per_day(),
            "wed": ["free"] * get_slots_per_day(),
            "thu": ["free"] * get_slots_per_day(),
            "fri": ["free"] * get_slots_per_day(),
            "sat": ["free"] * get_slots_per_day(),
        })

        for day_name, slots in schedule.items():
            day_key = DAYS_MAP.get(day_name)
            if not day_key or day_key == "sun":
                continue

            for time_slot, faculty in slots.items():
                if faculty == "free":
                    continue

                slot_index = time_slot_index(time_slot)
                if slot_index is None:
                    continue

                faculty_tables[faculty][day_key][slot_index] = (
                    f"{branch}-{class_name}-Sem{sem}-{time_slot}"
                )

        
        # 3. REMOVE OLD LECTURES FOR REMOVED FACULTY (only for edits)
        if not is_new:
            for faculty_id in removed_faculty:
                existing = faculty_tt_col.find_one({"_id": faculty_id})
                if not existing:
                    continue

                existing_tt = existing.get("timetable", {})
                normalized_tt = {
                    "mon": normalize_day_slots(existing_tt.get("mon")),
                    "tue": normalize_day_slots(existing_tt.get("tue")),
                    "wed": normalize_day_slots(existing_tt.get("wed")),
                    "thu": normalize_day_slots(existing_tt.get("thu")),
                    "fri": normalize_day_slots(existing_tt.get("fri")),
                    "sat": normalize_day_slots(existing_tt.get("sat")),
                }

                # Remove lectures matching this class pattern
                class_pattern = f"{branch}-{class_name}-Sem{sem}-"
                
                for day in normalized_tt:
                    for i in range(get_slots_per_day()):
                        if normalized_tt[day][i].startswith(class_pattern):
                            normalized_tt[day][i] = "free"

                faculty_tt_col.update_one(
                    {"_id": faculty_id},
                    {"$set": {"timetable": normalized_tt}},
                    upsert=True
                )

        
        # 4. UPDATE ACTIVE FACULTY TIMETABLES
        for faculty_id in active_faculty:
            existing = faculty_tt_col.find_one({"_id": faculty_id}) or {}
            existing_tt = existing.get("timetable", {})

            normalized_tt = {
                "mon": normalize_day_slots(existing_tt.get("mon")),
                "tue": normalize_day_slots(existing_tt.get("tue")),
                "wed": normalize_day_slots(existing_tt.get("wed")),
                "thu": normalize_day_slots(existing_tt.get("thu")),
                "fri": normalize_day_slots(existing_tt.get("fri")),
                "sat": normalize_day_slots(existing_tt.get("sat")),
            }

            # For edits, remove old lectures for this class first
            if not is_new:
                class_pattern = f"{branch}-{class_name}-Sem{sem}-"
                
                for day in normalized_tt:
                    for i in range(get_slots_per_day()):
                        if normalized_tt[day][i].startswith(class_pattern):
                            normalized_tt[day][i] = "free"

            # Now check for conflicts with new schedule
            new_tt = faculty_tables[faculty_id]
            
            for day in new_tt:
                for i in range(get_slots_per_day()):
                    new_val = new_tt[day][i]
                    old_val = normalized_tt[day][i]

                    # ❌ conflict with OTHER classes
                    if new_val != "free" and old_val != "free":
                        return jsonify({
                            "error": "Faculty lecture conflict",
                            "faculty": faculty_id,
                            "day": day,
                            "time_slot": f"Time Slot {i + 1}",
                            "existing_lecture": old_val
                        }), 409

            # NO CONFLICT → MERGE NEW SCHEDULE
            for day in new_tt:
                for i in range(get_slots_per_day()):
                    if new_tt[day][i] != "free":
                        normalized_tt[day][i] = new_tt[day][i]

            faculty_tt_col.update_one(
                {"_id": faculty_id},
                {
                    "$set": {
                        "_id": faculty_id,
                        "timetable": normalized_tt
                    }
                },
                upsert=True
            )

        # CALCULATE AVG LECTURES PER DAY (INTEGER)
        total_lectures = 0
        total_days = 0

        for day_name in schedule:
            day_slots = schedule[day_name]
            lecture_count = sum(
                1 for val in day_slots.values() if val != "free"
            )
            total_lectures += lecture_count
            total_days += 1   # Mon–Sat always counted

        avg_lectures_per_day = (
            total_lectures // total_days
        ) if total_days > 0 else 0
        
        # 5. UPDATE/INSERT CLASSWISE FACULTY
        classwise_col.update_one(
            {"_id": class_id},
            {
                "$set": {
                    "sem": sem,
                    "branch": branch,
                    "class": class_name,
                    "allowed_faculty": list(new_faculty),
                    "avg_lectures_per_day": avg_lectures_per_day
                }
            },
            upsert=True
        )

        action = "created" if is_new else "updated"
        
        return jsonify({
            "message": f"Timetable {action} successfully",
            "class_id": class_id,
            "action": action,
            "faculty_updated": list(active_faculty),
            "faculty_removed": list(removed_faculty) if not is_new else []
        }), 200

    except Exception as e:
        print("ERROR:", e)
        return jsonify({"error": "Internal server error"}), 500
    
# POST: /api/timetable/fullsave
def fullsave_timetable():
    try:
        sem = request.form.get("sem")
        branch = request.form.get("branch")
        class_name = request.form.get("class")
        schedule_raw = request.form.get("schedule")
        telegram_chat_ids_raw = request.form.getlist("telegram_chat_ids[]")

        # BASIC VALIDATION
        if not sem or not branch or not class_name or not schedule_raw:
            return jsonify({"error": "Missing sem, branch, class or schedule"}), 400

        if branch not in ALLOWED_BRANCHES:
            return jsonify({"error": "Invalid branch"}), 400

        sem = int(sem)
        if sem < 1 or sem > 8:
            return jsonify({"error": "Invalid semester"}), 400

        schedule = json.loads(schedule_raw)
        
        # Parse Telegram Chat IDs
        telegram_chat_ids = []
        if telegram_chat_ids_raw:
            telegram_chat_ids = [str(cid).strip() for cid in telegram_chat_ids_raw if str(cid).strip()]

        classwise_col = db.classwise_faculty
        faculty_tt_col = db.faculty_timetable

        safe_branch = branch.lower().replace("(", "").replace(")", "")
        class_id = f"sem{sem}_{safe_branch}_{class_name.lower()}"

        # CHECK IF TIMETABLE EXISTS
        existing_class = classwise_col.find_one({"_id": class_id})
        is_new = existing_class is None

        # 1. GET OLD AND NEW FACULTY LISTS
        old_faculty = set(existing_class.get("allowed_faculty", [])) if existing_class else set()
        
        new_faculty = set()
        schedule_details = {}
        
        # Parse schedule and extract faculty, subject, room
        for day_name, slots in schedule.items():
            day_key = DAYS_MAP.get(day_name)
            if not day_key or day_key == "sun":
                continue
                
            for time_slot, slot_data in slots.items():
                if isinstance(slot_data, dict):
                    # New format with subject and room
                    faculty = slot_data.get("faculty", "free")
                    subject = slot_data.get("subject", "").strip()
                    room = slot_data.get("room", "").strip()
                    
                    if faculty != "free":
                        new_faculty.add(faculty)
                        
                        # Store detailed information
                        schedule_details.setdefault(day_name, {})
                        schedule_details[day_name][time_slot] = {
                            "faculty": faculty,
                            "subject": subject,
                            "room": room
                        }
                else:
                    # Old format (backward compatibility)
                    faculty = slot_data
                    if faculty != "free":
                        new_faculty.add(faculty)
                        
                        schedule_details.setdefault(day_name, {})
                        schedule_details[day_name][time_slot] = {
                            "faculty": faculty,
                            "subject": "",
                            "room": ""
                        }

        # Faculty who are removed from this class
        removed_faculty = old_faculty - new_faculty if not is_new else set()
        active_faculty = new_faculty

        # 2. BUILD NEW FACULTY TABLES WITH SUBJECT AND ROOM
        faculty_tables = defaultdict(lambda: {
            "mon": ["free"] * get_slots_per_day(),
            "tue": ["free"] * get_slots_per_day(),
            "wed": ["free"] * get_slots_per_day(),
            "thu": ["free"] * get_slots_per_day(),
            "fri": ["free"] * get_slots_per_day(),
            "sat": ["free"] * get_slots_per_day(),
        })

        for day_name, slots in schedule_details.items():
            day_key = DAYS_MAP.get(day_name)
            if not day_key or day_key == "sun":
                continue

            for time_slot, details in slots.items():
                faculty = details["faculty"]
                if faculty == "free":
                    continue

                slot_index = time_slot_index(time_slot)
                if slot_index is None:
                    continue

                subject = details.get("subject", "")
                room = details.get("room", "")
                
                # Build the slot value with all information
                base_value = f"{branch}-{class_name}-Sem{sem}-{time_slot}"
                if subject:
                    base_value += f"-{subject}"
                if room:
                    base_value += f"-room {room}"
                
                faculty_tables[faculty][day_key][slot_index] = base_value

        # 3. REMOVE OLD LECTURES FOR REMOVED FACULTY
        if not is_new:
            for faculty_id in removed_faculty:
                existing = faculty_tt_col.find_one({"_id": faculty_id})
                if not existing:
                    continue

                existing_tt = existing.get("timetable", {})
                normalized_tt = {
                    "mon": normalize_day_slots(existing_tt.get("mon")),
                    "tue": normalize_day_slots(existing_tt.get("tue")),
                    "wed": normalize_day_slots(existing_tt.get("wed")),
                    "thu": normalize_day_slots(existing_tt.get("thu")),
                    "fri": normalize_day_slots(existing_tt.get("fri")),
                    "sat": normalize_day_slots(existing_tt.get("sat")),
                }

                # Remove lectures matching this class pattern
                class_pattern = f"{branch}-{class_name}-Sem{sem}-"
                
                for day in normalized_tt:
                    for i in range(get_slots_per_day()):
                        if normalized_tt[day][i].startswith(class_pattern):
                            normalized_tt[day][i] = "free"

                faculty_tt_col.update_one(
                    {"_id": faculty_id},
                    {"$set": {"timetable": normalized_tt}},
                    upsert=True
                )

        # 4. UPDATE ACTIVE FACULTY TIMETABLES
        for faculty_id in active_faculty:
            existing = faculty_tt_col.find_one({"_id": faculty_id}) or {}
            existing_tt = existing.get("timetable", {})

            # Get faculty name - use existing name or faculty ID as fallback
            faculty_name = existing.get("name")

            normalized_tt = {
                "mon": normalize_day_slots(existing_tt.get("mon")),
                "tue": normalize_day_slots(existing_tt.get("tue")),
                "wed": normalize_day_slots(existing_tt.get("wed")),
                "thu": normalize_day_slots(existing_tt.get("thu")),
                "fri": normalize_day_slots(existing_tt.get("fri")),
                "sat": normalize_day_slots(existing_tt.get("sat")),
            }

            # For edits, remove old lectures for this class first
            if not is_new:
                class_pattern = f"{branch}-{class_name}-Sem{sem}-"
                
                for day in normalized_tt:
                    for i in range(get_slots_per_day()):
                        if normalized_tt[day][i].startswith(class_pattern):
                            normalized_tt[day][i] = "free"

            # Check for conflicts with new schedule
            new_tt = faculty_tables[faculty_id]
            
            for day in new_tt:
                for i in range(get_slots_per_day()):
                    new_val = new_tt[day][i]
                    old_val = normalized_tt[day][i]

                    # Conflict check
                    if new_val != "free" and old_val != "free":
                        return jsonify({
                            "error": "Faculty lecture conflict",
                            "faculty": faculty_id,
                            "day": day,
                            "time_slot": f"Time Slot {i + 1}",
                            "existing_lecture": old_val
                        }), 409

            # Merge new schedule
            for day in new_tt:
                for i in range(get_slots_per_day()):
                    if new_tt[day][i] != "free":
                        normalized_tt[day][i] = new_tt[day][i]

            faculty_tt_col.update_one(
                {"_id": faculty_id},
                {
                    "$set": {
                        "_id": faculty_id,
                        "name": faculty_name,
                        "timetable": normalized_tt
                    }
                },
                upsert=True
            )

        # Calculate statistics
        total_lectures = 0
        total_subjects = set()
        total_rooms = set()
        
        for day_name, slots in schedule_details.items():
            for slot_data in slots.values():
                if slot_data["faculty"] != "free":
                    total_lectures += 1
                    if slot_data.get("subject"):
                        total_subjects.add(slot_data["subject"])
                    if slot_data.get("room"):
                        total_rooms.add(slot_data["room"])

        total_days = len(schedule_details)
        avg_lectures_per_day = (total_lectures // total_days) if total_days > 0 else 0
        
        # 5. UPDATE/INSERT CLASSWISE FACULTY
        classwise_doc = {
            "sem": sem,
            "branch": branch,
            "class": class_name,
            "allowed_faculty": list(new_faculty),
            "allowed_subjects": list(total_subjects),
            "avg_lectures_per_day": avg_lectures_per_day,
            "total_lectures": total_lectures,
            "total_subjects": len(total_subjects),
            "total_rooms": len(total_rooms)
        }
        
        # Add Telegram Chat IDs if provided
        if telegram_chat_ids:
            classwise_doc["telegram_chat_ids"] = telegram_chat_ids

        classwise_col.update_one(
            {"_id": class_id},
            {"$set": classwise_doc},
            upsert=True
        )

        action = "created" if is_new else "updated"
        
        return jsonify({
            "message": f"Complete timetable {action} successfully",
            "class_id": class_id,
            "action": action,
            "faculty_updated": list(active_faculty),
            "faculty_removed": list(removed_faculty) if not is_new else [],
            "statistics": {
                "total_lectures": total_lectures,
                "total_subjects": len(total_subjects),
                "total_rooms": len(total_rooms),
                "avg_lectures_per_day": avg_lectures_per_day
            }
        }), 200

    except Exception as e:
        print("ERROR:", e)
        return jsonify({"error": "Internal server error"}), 500
    
# ----- / READ Functions /------

# GET: /api/timetable/fetchtimetable/   
def fetch_timetable():
    try:
        sem = request.args.get("sem")
        branch = request.args.get("branch")
        class_name = request.args.get("class")

        # -------------------------------
        # Validation
        # -------------------------------
        if not sem or not branch or not class_name:
            return jsonify({"error": "Missing sem, branch, or class"}), 400

        sem = int(sem)
        safe_branch = branch.lower().replace("(", "").replace(")", "")
        class_id = f"sem{sem}_{safe_branch}_{class_name.lower()}"

        # -------------------------------
        # Fetch classwise faculty
        # -------------------------------
        classwise_doc = db.classwise_faculty.find_one({"_id": class_id})
        if not classwise_doc:
            return jsonify({"error": "Class not found"}), 404

        allowed_faculty = classwise_doc.get("allowed_faculty", [])
        
        # Get Telegram Chat IDs (support both old and new format)
        telegram_chat_ids = classwise_doc.get('telegram_chat_ids', [])
        # If it's a single string (old format), convert to array
        if isinstance(telegram_chat_ids, str):
            telegram_chat_ids = [telegram_chat_ids] if telegram_chat_ids.strip() else []
        # If it's None, use empty array
        elif telegram_chat_ids is None:
            telegram_chat_ids = []

        # -------------------------------
        # Fetch faculty timetables
        # -------------------------------
        faculty_tt_col = db.faculty_timetable

        # Initialize empty schedule
        schedule = {day: {slot: "free" for slot in get_time_slot_keys()} for day in DAYS}

        for faculty in allowed_faculty:
            doc = faculty_tt_col.find_one({"_id": faculty})
            if not doc:
                continue
            tt = doc.get("timetable", {})
            for day_name in DAYS:
                day_key = DAYS_MAP[day_name]
                slots = normalize_faculty_slots(tt.get(day_key, []))
                for i, val in enumerate(slots):
                    # Check if this faculty is assigned to this class in this slot
                    if val.startswith(f"{branch}-{class_name}-Sem{sem}"):
                        schedule[day_name][get_time_slot_keys()[i]] = faculty

        # Prepare response data
        response_data = {
            "sem": sem,
            "branch": branch,
            "class": class_name,
            "schedule": schedule
        }
        
        # Add Telegram Chat IDs if available
        if telegram_chat_ids:
            response_data["telegram_chat_ids"] = telegram_chat_ids

        return jsonify(response_data), 200

    except Exception as e:
        print("ERROR:", e)
        return jsonify({"error": "Internal server error"}), 500 
    
# GET: /api/timetable/fetchfulltimetable/
def fetch_full_timetable():
    try:
        sem = request.args.get("sem")
        branch = request.args.get("branch")
        class_name = request.args.get("class")

        # -------------------------------
        # Validation
        # -------------------------------
        if not sem or not branch or not class_name:
            return jsonify({"error": "Missing sem, branch, or class"}), 400

        sem = int(sem)
        safe_branch = branch.lower().replace("(", "").replace(")", "")
        class_id = f"sem{sem}_{safe_branch}_{class_name.lower()}"

        # -------------------------------
        # Fetch classwise faculty
        # -------------------------------
        classwise_doc = db.classwise_faculty.find_one({"_id": class_id})
        if not classwise_doc:
            return jsonify({"error": "Class not found"}), 404

        allowed_faculty = classwise_doc.get("allowed_faculty", [])
        
        # Get Telegram Chat IDs
        telegram_chat_ids = classwise_doc.get('telegram_chat_ids', [])
        if isinstance(telegram_chat_ids, str):
            telegram_chat_ids = [telegram_chat_ids] if telegram_chat_ids.strip() else []
        elif telegram_chat_ids is None:
            telegram_chat_ids = []

        # -------------------------------
        # Fetch faculty timetables with detailed info
        # -------------------------------
        faculty_tt_col = db.faculty_timetable

        # Initialize empty schedule with detailed structure
        schedule = {day: {slot: {"faculty": "free", "subject": "", "room": ""} for slot in get_time_slot_keys()} for day in DAYS}

        for faculty in allowed_faculty:
            doc = faculty_tt_col.find_one({"_id": faculty})
            if not doc:
                continue
                
            tt = doc.get("timetable", {})
            faculty_name = doc.get("name", faculty)  # Get faculty name if available
            
            for day_name in DAYS:
                day_key = DAYS_MAP[day_name]
                slots = normalize_faculty_slots(tt.get(day_key, []))
                
                for i, val in enumerate(slots):
                    # Check if this faculty is assigned to this class in this slot
                    target_class = f"{branch}-{class_name}-Sem{sem}"
                    if val.startswith(target_class):
                        # Parse the slot value for subject and room
                        parts = val.split('-')
                        
                        # Initialize subject and room as empty
                        subject = ""
                        room = ""
                        
                        # Parse based on the structure
                        if len(parts) >= 5:
                            subject = parts[4] if len(parts) > 4 else ""
                            
                        # Check for room information (format: "room XXX" or similar)
                        if len(parts) >= 6:
                            room = '-'.join(parts[5:])  # Get everything after subject
                        elif "room" in val.lower():
                            # Try to extract room if it's in the string
                            import re
                            room_match = re.search(r'room\s*(\w+)', val, re.IGNORECASE)
                            if room_match:
                                room = room_match.group(1)
                        
                        # Clean up room string
                        if room:
                            room = room.replace('room', '').replace('Room', '').strip()
                        
                        schedule[day_name][get_time_slot_keys()[i]] = {
                            "faculty": faculty_name,
                            "faculty_id": faculty,
                            "subject": subject,
                            "room": room,
                            "raw_slot": val  # Keep original for debugging
                        }

        # Prepare response data
        response_data = {
            "sem": sem,
            "branch": branch,
            "class": class_name,
            "schedule": schedule
        }
        
        # Add Telegram Chat IDs if available
        if telegram_chat_ids:
            response_data["telegram_chat_ids"] = telegram_chat_ids

        return jsonify(response_data), 200

    except Exception as e:
        print("ERROR:", e)
        return jsonify({"error": "Internal server error"}), 500
    
# GET: /api/timetable/
def get_all_timetables():
    docs = db.classwise_faculty.find()

    result = []
    for d in docs:
        result.append({
            "_id": d["_id"],
            "sem": d["sem"],
            "branch": d["branch"],
            "class": d["class"],
            "allowed_faculty": d.get("allowed_faculty", []),
            "periods_per_day": 8,
            "avg_lectures": d.get("avg_lectures_per_day", 0),
            "status": "active",
            "createdBy": "Admin",
            "updatedAt": datetime.utcnow().isoformat(),
            "color": "blue"
        })

    return jsonify(result)   

# ----- / DELETE Functions /------

# DELETE: /api/timetable/
def delete_timetable():
    try:
        sem = request.form.get("sem")
        branch = request.form.get("branch")
        class_name = request.form.get("class")

        
        #  BASIC VALIDATION
        
        if not sem or not branch or not class_name:
            return jsonify({"error": "Missing sem, branch or class"}), 400

        if branch not in ALLOWED_BRANCHES:
            return jsonify({"error": "Invalid branch"}), 400

        sem = int(sem)
        if sem < 1 or sem > 8:
            return jsonify({"error": "Invalid semester"}), 400

        safe_branch = branch.lower().replace("(", "").replace(")", "")
        class_id = f"sem{sem}_{safe_branch}_{class_name.lower()}"

        classwise_col = db.classwise_faculty
        faculty_tt_col = db.faculty_timetable

        
        # CHECK IF TIMETABLE EXISTS
        
        class_doc = classwise_col.find_one({"_id": class_id})
        if not class_doc:
            return jsonify({"error": "Timetable not found"}), 404

        allowed_faculty = class_doc.get("allowed_faculty", [])
        lecture_prefix = f"{branch}-{class_name}-Sem{sem}-"

        
        # REMOVE LECTURES FROM FACULTY TIMETABLES
        
        faculty_updated = []
        
        for faculty_id in allowed_faculty:
            faculty_doc = faculty_tt_col.find_one({"_id": faculty_id})
            if not faculty_doc:
                continue

            existing_tt = faculty_doc.get("timetable", {})
            
            # Normalize all days
            normalized_tt = {
                "mon": normalize_day_slots(existing_tt.get("mon")),
                "tue": normalize_day_slots(existing_tt.get("tue")),
                "wed": normalize_day_slots(existing_tt.get("wed")),
                "thu": normalize_day_slots(existing_tt.get("thu")),
                "fri": normalize_day_slots(existing_tt.get("fri")),
                "sat": normalize_day_slots(existing_tt.get("sat")),
            }

            updated = False

            # Remove lectures matching this class
            for day in normalized_tt:
                for i in range(get_slots_per_day()):
                    if normalized_tt[day][i].startswith(lecture_prefix):
                        normalized_tt[day][i] = "free"
                        updated = True

            # Only update if changes were made
            if updated:
                faculty_tt_col.update_one(
                    {"_id": faculty_id},
                    {"$set": {"timetable": normalized_tt}}
                )
                faculty_updated.append(faculty_id)

        
        # DELETE CLASSWISE FACULTY DOCUMENT
        
        classwise_col.delete_one({"_id": class_id})

        return jsonify({
            "message": "Timetable deleted successfully",
            "class_id": class_id,
            "faculty_updated": faculty_updated
        }), 200

    except Exception as e:
        print("ERROR:", e)
        return jsonify({"error": "Internal server error"}), 500

# GET: /api/timetable/classwise-faculty  
def fetch_allowed_faculty():
    """Fetch allowed faculty for one or multiple classes"""
    try:
        sem = request.args.get("sem")
        branch = request.args.get("branch")
        class_name = request.args.get("class")  # Single class
        classes_param = request.args.get("classes")  # Multiple classes (comma-separated)
        
        # Check if we're fetching for single class or multiple classes
        if class_name:
            
            # SINGLE CLASS FETCH
            
            if not sem or not branch or not class_name:
                return jsonify({"error": "Missing sem, branch, or class"}), 400
            
            sem = int(sem)
            safe_branch = branch.lower().replace("(", "").replace(")", "")
            class_id = f"sem{sem}_{safe_branch}_{class_name.lower()}"
            
            # Fetch classwise faculty document
            classwise_doc = db.classwise_faculty.find_one({"_id": class_id})
            
            if not classwise_doc:
                # Return empty faculty list but not an error - class might not have faculty assigned yet
                return jsonify({
                    "_id": class_id,
                    "class": class_name,
                    "sem": sem,
                    "branch": branch,
                    "allowed_faculty": [],
                    "exists": False
                }), 200
            
            # Return the document
            return jsonify({
                "_id": classwise_doc["_id"],
                "class": classwise_doc["class"],
                "sem": classwise_doc["sem"],
                "branch": classwise_doc["branch"],
                "allowed_faculty": classwise_doc.get("allowed_faculty", []),
                "exists": True
            }), 200
            
        elif classes_param:
            
            # MULTIPLE CLASSES FETCH (BATCH)
            
            if not sem or not branch:
                return jsonify({"error": "Missing sem or branch"}), 400
            
            sem = int(sem)
            classes = [c.strip() for c in classes_param.split(",") if c.strip()]
            
            if not classes:
                return jsonify({"error": "No classes provided"}), 400
            
            safe_branch = branch.lower().replace("(", "").replace(")", "")
            
            # Create list of class IDs to fetch
            class_ids = [f"sem{sem}_{safe_branch}_{c.lower()}" for c in classes]
            
            # Fetch all classwise faculty documents
            classwise_docs = db.classwise_faculty.find({"_id": {"$in": class_ids}})
            
            # Create faculty map
            faculty_map = {}
            for doc in classwise_docs:
                original_class_name = doc["class"]
                faculty_map[original_class_name] = doc.get("allowed_faculty", [])
            
            # Ensure all requested classes are in the map (even if empty)
            for class_name in classes:
                if class_name not in faculty_map:
                    faculty_map[class_name] = []
            
            # Get all unique faculty across all classes
            all_faculty = set()
            for faculty_list in faculty_map.values():
                for faculty in faculty_list:
                    all_faculty.add(faculty)
            
            return jsonify({
                "success": True,
                "sem": sem,
                "branch": branch,
                "facultyMap": faculty_map,
                "uniqueFaculty": list(all_faculty),
                "totalClasses": len(classes),
                "classesWithFaculty": len([f for f in faculty_map.values() if f])
            }), 200
            
        else:
            
            # BRANCH-WIDE FETCH
            
            if not sem or not branch:
                return jsonify({"error": "Missing sem or branch"}), 400
            
            sem = int(sem)
            safe_branch = branch.lower().replace("(", "").replace(")", "")
            
            # Find all classes for this branch and semester
            # Query using regex to match the pattern
            regex_pattern = f"^sem{sem}_{safe_branch}_"
            classwise_docs = db.classwise_faculty.find({
                "_id": {"$regex": regex_pattern, "$options": "i"}
            })
            
            # Process results
            faculty_map = {}
            all_faculty = set()
            classes_list = []
            
            for doc in classwise_docs:
                class_name = doc["class"]
                allowed_faculty = doc.get("allowed_faculty", [])
                
                faculty_map[class_name] = allowed_faculty
                classes_list.append(class_name)
                
                for faculty in allowed_faculty:
                    all_faculty.add(faculty)
            
            return jsonify({
                "success": True,
                "sem": sem,
                "branch": branch,
                "facultyMap": faculty_map,
                "uniqueFaculty": list(all_faculty),
                "totalClasses": len(classes_list),
                "classes": classes_list,
                "classesWithFaculty": len([f for f in faculty_map.values() if f])
            }), 200
            
    except ValueError as ve:
        return jsonify({"error": "Invalid semester value"}), 400
    except Exception as e:
        print("ERROR in fetch_allowed_faculty:", e)
        return jsonify({"error": "Internal server error", "details": str(e)}), 500
    
# GET: /api/timetable/classwise-subject  
def fetch_allowed_subjects():
    """Fetch allowed subjects for one or multiple classes"""
    try:
        sem = request.args.get("sem")
        branch = request.args.get("branch")
        class_name = request.args.get("class")  # Single class
        classes_param = request.args.get("classes")  # Multiple classes (comma-separated)
        
        # Check if we're fetching for single class or multiple classes
        if class_name:
            
            # SINGLE CLASS FETCH
            
            if not sem or not branch or not class_name:
                return jsonify({"error": "Missing sem, branch, or class"}), 400
            
            sem = int(sem)
            safe_branch = branch.lower().replace("(", "").replace(")", "")
            class_id = f"sem{sem}_{safe_branch}_{class_name.lower()}"
            
            # Fetch classwise subject document
            classwise_doc = db.classwise_subject.find_one({"_id": class_id})
            
            if not classwise_doc:
                # Return empty subject list but not an error - class might not have subjects assigned yet
                return jsonify({
                    "_id": class_id,
                    "class": class_name,
                    "sem": sem,
                    "branch": branch,
                    "allowed_subjects": [],
                    "exists": False
                }), 200
            
            # Return the document
            return jsonify({
                "_id": classwise_doc["_id"],
                "class": classwise_doc["class"],
                "sem": classwise_doc["sem"],
                "branch": classwise_doc["branch"],
                "allowed_subjects": classwise_doc.get("allowed_subjects", []),
                "exists": True
            }), 200
            
        elif classes_param:
            
            # MULTIPLE CLASSES FETCH (BATCH)
            
            if not sem or not branch:
                return jsonify({"error": "Missing sem or branch"}), 400
            
            sem = int(sem)
            classes = [c.strip() for c in classes_param.split(",") if c.strip()]
            
            if not classes:
                return jsonify({"error": "No classes provided"}), 400
            
            safe_branch = branch.lower().replace("(", "").replace(")", "")
            
            # Create list of class IDs to fetch
            class_ids = [f"sem{sem}_{safe_branch}_{c.lower()}" for c in classes]
            
            # Fetch all classwise subject documents
            classwise_docs = db.classwise_subject.find({"_id": {"$in": class_ids}})
            
            # Create subject map
            subject_map = {}
            for doc in classwise_docs:
                original_class_name = doc["class"]
                subject_map[original_class_name] = doc.get("allowed_subjects", [])
            
            # Ensure all requested classes are in the map (even if empty)
            for class_name in classes:
                if class_name not in subject_map:
                    subject_map[class_name] = []
            
            # Get all unique subjects across all classes
            all_subjects = set()
            for subject_list in subject_map.values():
                for subject in subject_list:
                    all_subjects.add(subject)
            
            return jsonify({
                "success": True,
                "sem": sem,
                "branch": branch,
                "subjectMap": subject_map,
                "uniqueSubjects": list(all_subjects),
                "totalClasses": len(classes),
                "classesWithSubjects": len([s for s in subject_map.values() if s])
            }), 200
            
        else:
            
            # BRANCH-WIDE FETCH
            
            if not sem or not branch:
                return jsonify({"error": "Missing sem or branch"}), 400
            
            sem = int(sem)
            safe_branch = branch.lower().replace("(", "").replace(")", "")
            
            # Find all classes for this branch and semester
            # Query using regex to match the pattern
            regex_pattern = f"^sem{sem}_{safe_branch}_"
            classwise_docs = db.classwise_subject.find({
                "_id": {"$regex": regex_pattern, "$options": "i"}
            })
            
            # Process results
            subject_map = {}
            all_subjects = set()
            classes_list = []
            
            for doc in classwise_docs:
                class_name = doc["class"]
                allowed_subjects = doc.get("allowed_subjects", [])
                
                subject_map[class_name] = allowed_subjects
                classes_list.append(class_name)
                
                for subject in allowed_subjects:
                    all_subjects.add(subject)
            
            return jsonify({
                "success": True,
                "sem": sem,
                "branch": branch,
                "subjectMap": subject_map,
                "uniqueSubjects": list(all_subjects),
                "totalClasses": len(classes_list),
                "classes": classes_list,
                "classesWithSubjects": len([s for s in subject_map.values() if s])
            }), 200
            
    except ValueError as ve:
        return jsonify({"error": "Invalid semester value"}), 400
    except Exception as e:
        print("ERROR in fetch_allowed_subjects:", e)
        return jsonify({"error": "Internal server error", "details": str(e)}), 500

# ===============================
# =        PDF EXPORT           =
# ===============================
def export_initials(text):
    words = [w for w in str(text).replace("&", " ").split() if w[:1].isalnum()]
    return "".join(w[0] for w in words).upper()[:6] or str(text)[:6].upper()


def build_subject_lookup():
    """subject token (code / name / slug, lower-case) -> subject info"""
    lookup = {}
    for s in db.subjects.find({}):
        info = {
            "code": str(s.get("_id", "")),
            "name": s.get("name") or str(s.get("_id", "")),
            "slug": s.get("slug") or export_initials(s.get("name") or s.get("_id", "")),
        }
        for key in (info["code"], s.get("name"), s.get("slug")):
            if key:
                lookup.setdefault(str(key).strip().lower(), info)
    return lookup


def build_room_lookup():
    """room name (lower-case) -> {floor, is_lab}"""
    lookup = {}
    for r in db.rooms.find({}):
        name = str(r.get("_id", "")).strip()
        lookup[name.lower()] = {
            "floor": r.get("floor"),
            "is_lab": bool(r.get("is_lab")) or str(r.get("type", "")).lower() == "lab",
        }
    return lookup


# GET: /api/timetable/export-data?branch=&sem=
def export_timetable_data():
    """Everything the PDF export needs for one branch + semester (all divisions)"""
    from app.utils.timetable_settings import get_timetable_settings, get_class_slots

    try:
        branch = (request.args.get("branch") or "").strip()
        sem = request.args.get("sem")
        if not branch or not sem:
            return jsonify({"success": False, "error": "Missing branch or sem"}), 400
        try:
            sem = int(sem)
        except ValueError:
            return jsonify({"success": False, "error": "sem must be a number"}), 400

        class_docs = list(db.classwise_faculty.find({"branch": branch, "sem": sem}))
        if not class_docs:
            return jsonify({"success": False, "error": f"No timetable found for {branch} Sem {sem}"}), 404

        class_docs.sort(key=lambda d: (len(str(d.get("class", ""))), str(d.get("class", ""))))

        settings = get_timetable_settings()
        slots = get_class_slots(branch, sem)
        slot_times = settings["slot_times"][:slots]

        subjects = build_subject_lookup()
        rooms = build_room_lookup()

        faculty_ids = sorted({f for d in class_docs for f in d.get("allowed_faculty", [])})
        faculty_docs = {f["_id"]: f for f in db.faculty_timetable.find({"_id": {"$in": faculty_ids}})}

        divisions = []
        legend = {}
        for class_doc in class_docs:
            class_name = class_doc.get("class", "")
            prefix = f"{branch}-{class_name}-Sem{sem}-"
            grid = {day: [None] * slots for day in DAYS_MAP.values()}

            for fac_id in class_doc.get("allowed_faculty", []):
                fac_doc = faculty_docs.get(fac_id)
                if not fac_doc:
                    continue
                for day in DAYS_MAP.values():
                    day_slots = (fac_doc.get("timetable") or {}).get(day) or []
                    for i in range(min(slots, len(day_slots))):
                        lecture = day_slots[i]
                        if not isinstance(lecture, str) or not lecture.startswith(prefix):
                            continue

                        parts = lecture.split("-")
                        token = parts[4].strip() if len(parts) > 4 else ""
                        room = "-".join(parts[5:]).strip() if len(parts) > 5 else ""
                        subject = subjects.get(token.lower()) or {
                            "code": "", "name": token or "-", "slug": export_initials(token) if token else "-",
                        }
                        room_info = rooms.get(room.lower(), {})

                        cell = grid[day][i]
                        if cell is None:
                            cell = grid[day][i] = {
                                "subject_code": subject["code"],
                                "subject_name": subject["name"],
                                "subject_slug": subject["slug"],
                                "faculty_ids": [],
                                "room": room,
                                "floor": room_info.get("floor"),
                                "is_lab": room_info.get("is_lab", room.upper().startswith("LAB")),
                            }
                        if fac_id not in cell["faculty_ids"]:
                            cell["faculty_ids"].append(fac_id)

                        entry = legend.setdefault(subject["slug"], {
                            "subject_code": subject["code"],
                            "subject_name": subject["name"],
                            "subject_slug": subject["slug"],
                            "faculty_ids": [],
                        })
                        if fac_id not in entry["faculty_ids"]:
                            entry["faculty_ids"].append(fac_id)

            divisions.append({"class": class_name, "timetable": grid})

        faculty_names = {fid: (faculty_docs.get(fid) or {}).get("name", fid) for fid in faculty_ids}
        legend_rows = sorted(legend.values(), key=lambda e: (e["subject_code"] or "~", e["subject_name"]))
        for row in legend_rows:
            row["faculty_names"] = [faculty_names.get(f, f) for f in row["faculty_ids"]]

        return jsonify({
            "success": True,
            "branch": branch,
            "sem": sem,
            "slots": slots,
            "slot_times": slot_times,
            "divisions": divisions,
            "legend": legend_rows,
        }), 200

    except Exception as e:
        print("ERROR:", e)
        return jsonify({"success": False, "error": "Internal server error"}), 500
