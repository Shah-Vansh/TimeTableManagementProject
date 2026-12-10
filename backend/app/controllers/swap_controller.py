from flask import Blueprint, request, jsonify
from app.database.mongo import db
from app.utils.timetable_settings import get_slots_per_day, get_time_slot_keys
from datetime import datetime
from app.utils.telegram_messanger import send_telegram_message
from bson import ObjectId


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
    "Saturday": "sat",
}



# ===============================
# =          HELPERS            =
# ===============================

def send_telegram_notifications(
    class_message, faculty_message, class_chat_ids, faculty_chat_id, faculty_name
):
    """Send notifications to both class and faculty chat IDs"""

    class_sent = []
    faculty_sent = False

    # Send to class chat IDs
    if class_chat_ids:
        for chat_id in class_chat_ids:
            if chat_id and str(chat_id).strip():
                try:
                    send_telegram_message(class_message, str(chat_id).strip())
                    class_sent.append(str(chat_id).strip())
                except Exception as e:
                    print(f"Failed to send to class chat_id {chat_id}: {e}")

    # Send to faculty chat ID
    if faculty_chat_id and str(faculty_chat_id).strip():
        try:
            send_telegram_message(faculty_message, str(faculty_chat_id).strip())
            faculty_sent = True
        except Exception as e:
            print(
                f"Failed to send to faculty {faculty_name} (chat_id: {faculty_chat_id}): {e}"
            )

    return {
        "class_sent": class_sent,
        "faculty_sent": faculty_sent,
        "total_sent": len(class_sent) + (1 if faculty_sent else 0),
    }


def is_faculty_free(fac_id, day, lec_no, target_date):
    # 1. Check temp timetable FIRST
    temp = db.temp_faculty_timetable.find_one(
        {"faculty_id": fac_id, "date": target_date, "day": day, "lec_no": lec_no}
    )
    if temp:
        return False

    # 2. Check permanent timetable
    faculty_doc = db.faculty_timetable.find_one({"_id": fac_id})
    if not faculty_doc:
        return False

    timetable = faculty_doc.get("timetable", {})
    return (
        day in timetable
        and 0 <= lec_no < len(timetable[day])
        and timetable[day][lec_no] == "free"
    )

def get_faculty_info(fac_id):
    faculty = db.faculty_timetable.find_one({"_id": fac_id})

    if not faculty:
        return fac_id, None  # faculty not found

    name = faculty.get("name", fac_id)
    telegram_chat_id = faculty.get("telegram_chat_id")  # could be None
    return name, telegram_chat_id


def assign_temp(fac_id, day, lec_no, assignment, selected_date):
    db.temp_faculty_timetable.insert_one(
        {
            "faculty_id": fac_id,
            "date": selected_date,
            "day": day,
            "lec_no": lec_no,
            "assigned_to": assignment,
        }
    )

def class_prefix(branch, class_name, sem):
    return f"{branch}-{class_name}-Sem{sem}-"


def find_class_doc(branch, class_name, sem):
    class_doc = db.classwise_faculty.find_one(
        {"class": class_name, "sem": sem, "branch": branch}
    )
    if class_doc is None and isinstance(sem, str) and sem.isdigit():
        class_doc = db.classwise_faculty.find_one(
            {"class": class_name, "sem": int(sem), "branch": branch}
        )
    return class_doc


def get_class_lecture(branch, class_name, sem, day, lec_no):
    """Find the permanent lecture of a class at a slot -> {faculty_id, lecture} or None"""
    slot_str = f"{class_prefix(branch, class_name, sem)}Time Slot {lec_no + 1}"

    for faculty in db.faculty_timetable.find({}, {"timetable": 1}):
        slots = (faculty.get("timetable") or {}).get(day) or []
        if 0 <= lec_no < len(slots):
            lecture = slots[lec_no]
            if isinstance(lecture, str) and (lecture == slot_str or lecture.startswith(slot_str + "-")):
                return {"faculty_id": faculty["_id"], "lecture": lecture}
    return None


def find_class_slot_change(branch, class_name, sem, lec_no, target_date):
    """Temp change already made for this class slot on this date (or None)"""
    prefix = class_prefix(branch, class_name, sem)
    for change in db.temp_faculty_timetable.find({"date": target_date, "lec_no": lec_no}):
        if str(change.get("assigned_to", "")).startswith(prefix):
            return change
    return None


def has_temp_assignment(fac_id, day, lec_no, target_date):
    return (
        db.temp_faculty_timetable.find_one(
            {"faculty_id": fac_id, "date": target_date, "day": day, "lec_no": lec_no}
        )
        is not None
    )


def list_free_faculty(class_doc, day, lec_no, target_date, exclude=None):
    """All allowed faculty of a class who are free at the slot on the date"""
    free = []
    for fac_id in class_doc.get("allowed_faculty", []):
        if fac_id == exclude:
            continue
        if is_faculty_free(fac_id, day, lec_no, target_date):
            free.append(fac_id)
    return free


def parse_occupied_lecture(lecture):
    """'branch-class-SemX-Time Slot N[-subject-room]' -> dict or None"""
    parts = lecture.split("-")
    if len(parts) < 4 or not parts[2].startswith("Sem"):
        return None
    try:
        sem = int(parts[2].replace("Sem", ""))
    except ValueError:
        return None
    return {"branch": parts[0], "class": parts[1], "sem": sem}


def get_telegram_chat_ids(class_doc):
    chat_ids = (class_doc or {}).get("telegram_chat_ids", [])
    if isinstance(chat_ids, str):
        return [chat_ids] if chat_ids.strip() else []
    return chat_ids or []


def subject_info_for(lecture):
    code = extract_subject_code_from_assignment(lecture) if lecture and len(lecture.split("-")) >= 6 else None
    info = get_subject_info_from_code(code) if code else {"name": "Subject Not Found", "slug": "N/A"}
    return code, info


def read_swap_request(data, extra_fields=()):
    """Common request fields for replace / rearrange -> (params, error_response)"""
    if not isinstance(data, dict):
        return None, (jsonify({"success": False, "message": "Request body is required"}), 400)

    params = {
        "date":   data.get("date"),
        "day":    data.get("day"),
        "class":  data.get("class"),
        "sem":    data.get("sem"),
        "branch": data.get("branch"),
        "lec_no": data.get("lec_no"),
    }
    for field in extra_fields:
        params[field] = data.get(field)

    missing = [k for k, v in params.items() if v is None or v == ""]
    if missing:
        return None, (
            jsonify({"success": False, "message": f"Missing fields: {', '.join(missing)}"}),
            400,
        )

    try:
        params["lec_no"] = int(params["lec_no"])
    except (TypeError, ValueError):
        return None, (jsonify({"success": False, "message": "lec_no must be an integer"}), 400)

    if params["lec_no"] < 0 or params["lec_no"] >= get_slots_per_day():
        return None, (jsonify({"success": False, "message": "Invalid lecture number"}), 400)

    return params, None


def load_target_slot(params):
    """Class doc + its lecture at the slot, refusing slots already changed -> (class_doc, class_lecture, error_response)"""
    branch, class_name, sem = params["branch"], params["class"], params["sem"]

    class_doc = find_class_doc(branch, class_name, sem)
    if not class_doc:
        return None, None, (jsonify({"success": False, "message": "Class not found"}), 404)

    class_lecture = get_class_lecture(branch, class_name, sem, params["day"], params["lec_no"])
    if not class_lecture:
        return None, None, (
            jsonify({"success": False, "message": "No lecture is scheduled for this class at this slot"}),
            404,
        )

    change = find_class_slot_change(branch, class_name, sem, params["lec_no"], params["date"])
    if change:
        return None, None, (
            jsonify({
                "success": False,
                "message": f"This lecture is already changed on {params['date']} "
                           f"(assigned to {change.get('faculty_id')}). Delete that change first.",
            }),
            409,
        )

    return class_doc, class_lecture, None

def extract_subject_code_from_assignment(assignment):
    """Extract subject code from assignment string like 'CSE(AIML)-D1-Sem6-Time Slot 1-CS601-101'"""
    if not assignment or assignment == "free":
        return None
    
    parts = assignment.split("-")
    if len(parts) >= 5:
        # Subject code is the second-to-last element
        return parts[-2]
    return None

def get_subject_info_from_code(subject_code):
    """Get subject info (name, slug) from subjects collection using subject code (_id)"""
    if not subject_code:
        return {"name": "Subject Not Found", "slug": "N/A"}
    
    subject_doc = db.subjects.find_one({"_id": subject_code})
    if subject_doc:
        return {
            "name": subject_doc.get("name", subject_code),
            "slug": subject_doc.get("slug", subject_code[:6])  # Use slug if exists, otherwise use first 6 chars of code
        }
    return {"name": subject_code, "slug": subject_code[:6] if len(subject_code) > 6 else subject_code}

def get_room_number_from_assignment(assignment):
    """Extract room number from assignment string"""
    if not assignment or assignment == "free":
        return "Room Not Specified"
    
    parts = assignment.split("-")
    if len(parts) >= 6:
        # Room is the last element
        return parts[-1]
    return "Room Not Specified"

def get_subject_code_for_class(class_name, sem, branch, day, lec_no, faculty_id=None):
    """Get subject code for a class from faculty timetable"""
    if faculty_id:
        # Try to get from specific faculty's timetable first
        faculty_doc = db.faculty_timetable.find_one({"_id": faculty_id})
        if faculty_doc:
            timetable = faculty_doc.get("timetable", {})
            if day in timetable and lec_no < len(timetable[day]):
                slot = timetable[day][lec_no]
                if slot != "free":
                    subject_code = extract_subject_code_from_assignment(slot)
                    if subject_code:
                        return subject_code
    
    # If not found, try to find from any faculty teaching this class
    class_assignment = f"{branch}-{class_name}-Sem{sem}"
    
    # Search in faculty timetables for matching assignment
    faculty_cursor = db.faculty_timetable.find({})
    for faculty in faculty_cursor:
        timetable = faculty.get("timetable", {})
        if day in timetable and lec_no < len(timetable[day]):
            slot = timetable[day][lec_no]
            if slot != "free" and class_assignment in slot:
                subject_code = extract_subject_code_from_assignment(slot)
                if subject_code:
                    return subject_code
    
    return None


# ===============================
# =      MAIN CONTROLLER        =
# ===============================

# ----- / CREATE Functions /------


# POST: /api/assign-faculty/
def assign_faculty():
    """Replace: assign the selected free faculty to the lecture slot on a date"""
    if request.method == "OPTIONS":
        return "", 200

    params, error = read_swap_request(request.get_json(silent=True), ("faculty_id",))
    if error:
        return error

    return assign_faculty_to_slot(params)


def assign_faculty_to_slot(params):
    """Validate and save one replace (used by manual and auto replace)"""
    day, class_name, sem, branch = params["day"], params["class"], params["sem"], params["branch"]
    lec_no, faculty_id, target_date = params["lec_no"], params["faculty_id"], params["date"]

    class_doc, class_lecture, error = load_target_slot(params)
    if error:
        return error

    if faculty_id not in class_doc.get("allowed_faculty", []):
        return (
            jsonify({"success": False, "message": "Faculty not in allowed list for this class"}),
            403,
        )

    if not is_faculty_free(faculty_id, day, lec_no, target_date):
        return (
            jsonify({
                "success": False,
                "message": "Faculty is no longer available (may have been assigned to another lecture)",
            }),
            409,
        )

    # The class keeps its own lecture (subject + room), only the faculty changes
    assignment = class_lecture["lecture"]
    subject_code, subject_info = subject_info_for(assignment)
    subject_slug = subject_info["slug"]
    room = get_room_number_from_assignment(assignment)

    assign_temp(faculty_id, day, lec_no, assignment, target_date)

    faculty_name, faculty_chat_id = get_faculty_info(faculty_id)

    try:
        formatted_date = datetime.fromisoformat(target_date).strftime("%d/%m/%Y")
    except (TypeError, ValueError):
        formatted_date = target_date

    message = (
        f"@ {branch}_{class_name}\t"
        f"Change in Lecture\n\n"
        f"Date: {formatted_date}\n\n"
        f"Lecture no.: {lec_no+1}\n\n"
        f"Subject: {subject_slug}\n\n"
        f"Faculty: {faculty_id}\n\n"
        f"Location: Same as per timetable"
    )

    notification_result = send_telegram_notifications(
        class_message=message,
        faculty_message=message,
        class_chat_ids=get_telegram_chat_ids(class_doc),
        faculty_chat_id=faculty_chat_id,
        faculty_name=faculty_name,
    )

    return (
        jsonify({
            "success": True,
            "type": "replaced",
            "assigned_faculty": faculty_id,
            "faculty_name": faculty_name,
            "original_faculty": class_lecture["faculty_id"],
            "subject_code": subject_code,
            "subject_name": subject_info["name"],
            "subject_slug": subject_slug,
            "room": room,
            "assignment": assignment,
            "message": message,
            "notification_result": notification_result,
        }),
        200,
    )


# POST,OPTIONS: /api/execute-rearrange/
def execute_rearrange():
    """Rearrange: primary faculty leaves their class to take the target class,
    secondary faculty takes over the primary's class, on a specific date"""
    if request.method == "OPTIONS":
        return "", 200

    params, error = read_swap_request(
        request.get_json(silent=True), ("primary_faculty_id", "secondary_faculty_id")
    )
    if error:
        return error

    return rearrange_slot(params)


def rearrange_slot(params):
    """Validate and save one rearrangement (used by manual and auto rearrange)"""
    selected_date, day = params["date"], params["day"]
    class_name, sem, branch, lec_no = params["class"], params["sem"], params["branch"], params["lec_no"]
    primary_faculty_id = params["primary_faculty_id"]
    secondary_faculty_id = params["secondary_faculty_id"]

    if primary_faculty_id == secondary_faculty_id:
        return (
            jsonify({"success": False, "message": "Primary and secondary faculty must be different"}),
            400,
        )

    target_class_doc, class_lecture, error = load_target_slot(params)
    if error:
        return error

    if primary_faculty_id not in target_class_doc.get("allowed_faculty", []):
        return (
            jsonify({"success": False, "message": "Primary faculty not in allowed list for this class"}),
            403,
        )

    # Primary faculty's current lecture at this slot
    fac_doc = db.faculty_timetable.find_one({"_id": primary_faculty_id})
    if not fac_doc:
        return jsonify({"success": False, "message": "Primary faculty not found"}), 404

    slots = (fac_doc.get("timetable") or {}).get(day) or []
    if lec_no >= len(slots):
        return jsonify({"success": False, "message": "Invalid time slot"}), 400

    current_slot = slots[lec_no]
    if current_slot == "free":
        return (
            jsonify({"success": False, "message": "Primary faculty is free at this slot, use Replace instead"}),
            409,
        )

    if has_temp_assignment(primary_faculty_id, day, lec_no, selected_date):
        return (
            jsonify({"success": False, "message": "Primary faculty already has a change at this slot on this date"}),
            409,
        )

    occupied = parse_occupied_lecture(current_slot)
    if not occupied:
        return jsonify({"success": False, "message": "Could not parse current assignment"}), 400

    occupied_branch, occupied_class, occupied_sem = occupied["branch"], occupied["class"], occupied["sem"]

    if current_slot.startswith(class_prefix(branch, class_name, sem)):
        return (
            jsonify({"success": False, "message": "Primary faculty already teaches this class at this slot"}),
            409,
        )

    if find_class_slot_change(occupied_branch, occupied_class, occupied_sem, lec_no, selected_date):
        return (
            jsonify({
                "success": False,
                "message": f"{occupied_branch}-{occupied_class} lecture is already changed on this date",
            }),
            409,
        )

    occupied_class_doc = find_class_doc(occupied_branch, occupied_class, occupied_sem)
    if not occupied_class_doc or secondary_faculty_id not in occupied_class_doc.get("allowed_faculty", []):
        return (
            jsonify({
                "success": False,
                "message": f"Secondary faculty not in allowed list for {occupied_branch}-{occupied_class}",
            }),
            403,
        )

    if not is_faculty_free(secondary_faculty_id, day, lec_no, selected_date):
        return (
            jsonify({"success": False, "message": "Secondary faculty is no longer available"}),
            409,
        )

    occupied_subject_code, occupied_subject_info = subject_info_for(current_slot)
    occupied_subject_slug = occupied_subject_info["slug"]

    # The target class keeps its own lecture (subject + room)
    target_assignment = class_lecture["lecture"]
    target_subject_code, target_subject_info = subject_info_for(target_assignment)
    target_subject_slug = target_subject_info["slug"]

    # 1. Secondary takes over the occupied class
    assign_temp(secondary_faculty_id, day, lec_no, current_slot, selected_date)
    # 2. Primary takes the target class
    assign_temp(primary_faculty_id, day, lec_no, target_assignment, selected_date)

    primary_fac_name, primary_chat_id = get_faculty_info(primary_faculty_id)
    secondary_fac_name, secondary_chat_id = get_faculty_info(secondary_faculty_id)

    target_class_message = (
        f"@ {branch}_{class_name}\t"
        f"Change in Lecture\n\n"
        f"Date: {selected_date}\n\n"
        f"Lecture no.: {lec_no+1}\n\n"
        f"Subject: {target_subject_slug}\n\n"
        f"Faculty: {primary_faculty_id}\n\n"
        f"Location: Same as per timetable"
    )

    occupied_class_message = (
        f"@ {occupied_branch}_{occupied_class}\t"
        f"Change in Lecture\n\n"
        f"Date: {selected_date}\n\n"
        f"Lecture no.: {lec_no+1}\n\n"
        f"Subject: {occupied_subject_slug}\n\n"
        f"Faculty: {secondary_faculty_id}\n\n"
        f"Location: Same as per timetable"
    )

    target_notification_result = send_telegram_notifications(
        class_message=target_class_message,
        faculty_message=target_class_message,
        class_chat_ids=get_telegram_chat_ids(target_class_doc),
        faculty_chat_id=primary_chat_id,
        faculty_name=primary_fac_name,
    )

    occupied_notification_result = send_telegram_notifications(
        class_message=occupied_class_message,
        faculty_message=occupied_class_message,
        class_chat_ids=get_telegram_chat_ids(occupied_class_doc),
        faculty_chat_id=secondary_chat_id,
        faculty_name=secondary_fac_name,
    )

    return (
        jsonify({
            "success": True,
            "assigned_faculty": primary_faculty_id,
            "faculty_name": primary_fac_name,
            "secondary_faculty_id": secondary_faculty_id,
            "secondary_faculty_name": secondary_fac_name,
            "target_subject_code": target_subject_code,
            "target_subject_name": target_subject_info["name"],
            "target_subject_slug": target_subject_slug,
            "occupied_subject_code": occupied_subject_code,
            "occupied_subject_name": occupied_subject_info["name"],
            "occupied_subject_slug": occupied_subject_slug,
            "target_assignment": target_assignment,
            "occupied_assignment": current_slot,
            "type": "rearranged",
            "affected_classes": [
                {
                    "branch": branch,
                    "class": class_name,
                    "sem": sem,
                    "subject_code": target_subject_code,
                    "subject_name": target_subject_info["name"],
                    "subject_slug": target_subject_slug,
                    "assignment": target_assignment,
                    "message": target_class_message,
                    "new_faculty": primary_fac_name,
                    "previous_faculty": class_lecture["faculty_id"],
                    "notification_result": target_notification_result,
                },
                {
                    "branch": occupied_branch,
                    "class": occupied_class,
                    "sem": occupied_sem,
                    "subject_code": occupied_subject_code,
                    "subject_name": occupied_subject_info["name"],
                    "subject_slug": occupied_subject_slug,
                    "assignment": current_slot,
                    "message": occupied_class_message,
                    "new_faculty": secondary_fac_name,
                    "previous_faculty": primary_fac_name,
                    "notification_result": occupied_notification_result,
                },
            ],
            "message": "Rearrangement successful for both classes",
            "detailed_message": target_class_message,
            "notification_results": {
                "target_class": target_notification_result,
                "occupied_class": occupied_notification_result,
            },
        }),
        200,
    )


# [Auto Replace]
# POST,OPTIONS: /api/replace-lecture/
def replace_lecture():
    """Auto replace: assign the first free allowed faculty"""
    if request.method == "OPTIONS":
        return "", 200

    params, error = read_swap_request(request.get_json(silent=True))
    if error:
        return error

    class_doc, _, error = load_target_slot(params)
    if error:
        return error

    free_faculty = list_free_faculty(class_doc, params["day"], params["lec_no"], params["date"])
    if not free_faculty:
        return jsonify({"success": False, "message": "No faculty free"}), 409

    params["faculty_id"] = free_faculty[0]
    return assign_faculty_to_slot(params)


# [Auto rearrange]
# POST,OPTIONS: /api/rearrange-lecture/
def rearrange_lecture():
    """Auto rearrange: direct replace if anyone is free, else the first rearrange option"""
    if request.method == "OPTIONS":
        return "", 200

    params, error = read_swap_request(request.get_json(silent=True))
    if error:
        return error

    class_doc, class_lecture, error = load_target_slot(params)
    if error:
        return error

    # 1. FIRST TRY - normal replace
    free_faculty = list_free_faculty(class_doc, params["day"], params["lec_no"], params["date"])
    if free_faculty:
        params["faculty_id"] = free_faculty[0]
        body, status = assign_faculty_to_slot(params)
        result = body.get_json()
        if result.get("success"):
            result["type"] = "direct"
        return jsonify(result), status

    # 2. SECOND TRY - first rearrange option
    options = build_rearrange_options(params, class_doc, class_lecture)
    if not options:
        return (
            jsonify({"success": False, "message": "No free faculty and no possible rearrangement found"}),
            409,
        )

    params["primary_faculty_id"] = options[0]["primary_faculty"]["id"]
    params["secondary_faculty_id"] = options[0]["secondary_faculty"]["id"]
    return rearrange_slot(params)


# ----- / READ Functions /------


# POST: /api/get-available-faculty/
def get_available_faculty():
    """Replace options: every allowed faculty who is free at the slot on the date"""
    if request.method == "OPTIONS":
        return "", 200

    params, error = read_swap_request(request.get_json(silent=True))
    if error:
        return error

    class_doc, class_lecture, error = load_target_slot(params)
    if error:
        return error

    subject_code, subject_info = subject_info_for(class_lecture["lecture"])

    available_faculty = []
    for fac_id in list_free_faculty(class_doc, params["day"], params["lec_no"], params["date"]):
        faculty_doc = db.faculty_timetable.find_one({"_id": fac_id}) or {}
        available_faculty.append({
            "faculty_id": fac_id,
            "name": faculty_doc.get("name", fac_id),
            "department": faculty_doc.get("department", "N/A"),
        })

    if not available_faculty:
        return (
            jsonify({"success": False, "message": "No faculty available for this time slot"}),
            409,
        )

    return (
        jsonify({
            "success": True,
            "available_faculty": available_faculty,
            "count": len(available_faculty),
            "original_faculty": class_lecture["faculty_id"],
            "subject_code": subject_code,
            "subject_name": subject_info["name"],
            "subject_slug": subject_info["slug"],
            "room": get_room_number_from_assignment(class_lecture["lecture"]),
        }),
        200,
    )


# POST: /api/get-rearrange-options/
def get_rearrange_options():
    """Rearrange options: every (primary, secondary) pair where an allowed faculty
    busy in another class moves here and a free faculty takes over that class"""
    if request.method == "OPTIONS":
        return "", 200

    params, error = read_swap_request(request.get_json(silent=True))
    if error:
        return error

    class_doc, class_lecture, error = load_target_slot(params)
    if error:
        return error

    rearrange_options = build_rearrange_options(params, class_doc, class_lecture)

    if not rearrange_options:
        return (
            jsonify({"success": False, "message": "No possible rearrangement options found"}),
            409,
        )

    return (
        jsonify({
            "success": True,
            "count": len(rearrange_options),
            "options": rearrange_options,
            "original_faculty": class_lecture["faculty_id"],
            "message": f"Found {len(rearrange_options)} possible rearrangement option(s)",
        }),
        200,
    )


def build_rearrange_options(params, class_doc, class_lecture):
    """Every valid (primary, secondary) pair for the target slot"""
    selected_date, day, lec_no = params["date"], params["day"], params["lec_no"]
    class_name, sem, branch = params["class"], params["sem"], params["branch"]

    target_prefix = class_prefix(branch, class_name, sem)
    target_subject_code, target_subject_info = subject_info_for(class_lecture["lecture"])
    target_subject_slug = target_subject_info["slug"]

    rearrange_options = []
    for fac_id in class_doc.get("allowed_faculty", []):
        fac_doc = db.faculty_timetable.find_one({"_id": fac_id})
        if not fac_doc:
            continue

        slots = (fac_doc.get("timetable") or {}).get(day) or []
        if lec_no >= len(slots):
            continue

        current_slot = slots[lec_no]
        if current_slot == "free" or current_slot.startswith(target_prefix):
            continue
        if has_temp_assignment(fac_id, day, lec_no, selected_date):
            continue

        occupied = parse_occupied_lecture(current_slot)
        if not occupied:
            continue

        occupied_branch, occupied_class, occupied_sem = occupied["branch"], occupied["class"], occupied["sem"]
        if find_class_slot_change(occupied_branch, occupied_class, occupied_sem, lec_no, selected_date):
            continue

        occupied_class_doc = find_class_doc(occupied_branch, occupied_class, occupied_sem)
        if not occupied_class_doc:
            continue

        secondaries = list_free_faculty(occupied_class_doc, day, lec_no, selected_date, exclude=fac_id)
        if not secondaries:
            continue

        primary_fac_name, _ = get_faculty_info(fac_id)
        occupied_subject_code, occupied_subject_info = subject_info_for(current_slot)
        occupied_subject_slug = occupied_subject_info["slug"]
        occupied_label = f"{occupied_branch}-{occupied_class}-Sem{occupied_sem}"

        for new_fac in secondaries:
            secondary_fac_name, _ = get_faculty_info(new_fac)
            rearrange_options.append({
                "option_id": f"{fac_id}_{new_fac}",
                "primary_faculty": {
                    "id": fac_id,
                    "name": primary_fac_name,
                    "current_class": occupied_label,
                    "current_subject_code": occupied_subject_code,
                    "current_subject_name": occupied_subject_info["name"],
                    "current_subject_slug": occupied_subject_slug,
                    "new_class": f"{branch}-{class_name}-Sem{sem}",
                    "new_subject_code": target_subject_code,
                    "new_subject_name": target_subject_info["name"],
                    "new_subject_slug": target_subject_slug,
                },
                "secondary_faculty": {
                    "id": new_fac,
                    "name": secondary_fac_name,
                    "takes_over": occupied_label,
                    "takes_over_subject_code": occupied_subject_code,
                    "takes_over_subject_name": occupied_subject_info["name"],
                    "takes_over_subject_slug": occupied_subject_slug,
                },
                "description": f"{primary_fac_name} moves from {occupied_branch}-{occupied_class} ({occupied_subject_slug}) "
                               f"to {branch}-{class_name} ({target_subject_slug}), while {secondary_fac_name} "
                               f"takes over {occupied_branch}-{occupied_class} ({occupied_subject_slug})",
            })

    return rearrange_options


# GET: /api/fetch-all-changes/    
def fetch_all_changes():
    try:
        temp_col = db.temp_faculty_timetable

        
        # Initialize empty schedule
        schedule = {day: {slot: [] for slot in get_time_slot_keys()} for day in DAYS}

        
        # Fetch all temp changes
        changes = temp_col.find({})

        for change in changes:
            faculty_id = change.get("faculty_id")
            assigned_to = change.get("assigned_to")
            day_key = change.get("day")  # mon, tue, etc.
            lec_no = change.get("lec_no")  # 0-based index
            date = change.get("date")

            # Map day_key → Day name
            day_name = next((d for d, k in DAYS_MAP.items() if k == day_key), None)

            if not day_name or lec_no is None or lec_no >= get_slots_per_day():
                continue

            slot_key = get_time_slot_keys()[lec_no]

            # Extract subject code from assignment
            subject_code = extract_subject_code_from_assignment(assigned_to)
            
            # Get subject info (name and slug) from subjects collection
            subject_info = get_subject_info_from_code(subject_code) if subject_code else {"name": "Subject Not Found", "slug": "N/A"}

            schedule[day_name][slot_key].append(
                {
                    "faculty": faculty_id,
                    "assigned_to": assigned_to,
                    "subject_code": subject_code,
                    "subject_name": subject_info["name"],
                    "subject_slug": subject_info["slug"],
                    "date": date,
                    "lec_no": lec_no,
                }
            )

        return (
            jsonify(
                {"total_changes": temp_col.count_documents({}), "changes": schedule}
            ),
            200,
        )

    except Exception as e:
        print("ERROR:", e)
        return jsonify({"error": "Internal server error"}), 500

    
    
# ----- / UPDATE Functions /------

# OPTIONAL: CREATE/UPDATE ALLOWED FACULTY
# @swap_bp.route("/update-allowed-faculty", methods=["GET"])
def update_allowed_faculty():
    """Create or update allowed faculty for a class"""
    try:
        data = request.get_json()
        
        sem = data.get("sem")
        branch = data.get("branch")
        class_name = data.get("class")
        allowed_faculty = data.get("allowed_faculty")
        
        # Validation
        if not sem or not branch or not class_name:
            return jsonify({"error": "Missing sem, branch, or class"}), 400
        
        if not isinstance(allowed_faculty, list):
            return jsonify({"error": "allowed_faculty must be an array"}), 400
        
        # Ensure at least one faculty is provided (could be empty for clearing)
        sem = int(sem)
        safe_branch = branch.lower().replace("(", "").replace(")", "")
        class_id = f"sem{sem}_{safe_branch}_{class_name.lower()}"
        
        # Create/update document
        result = db.classwise_faculty.update_one(
            {"_id": class_id},
            {
                "$set": {
                    "_id": class_id,
                    "class": class_name,
                    "sem": sem,
                    "branch": branch,
                    "allowed_faculty": allowed_faculty
                }
            },
            upsert=True
        )
        
        if result.upserted_id:
            message = "Allowed faculty created successfully"
        else:
            message = "Allowed faculty updated successfully"
        
        return jsonify({
            "success": True,
            "message": message,
            "data": {
                "_id": class_id,
                "class": class_name,
                "sem": sem,
                "branch": branch,
                "allowed_faculty": allowed_faculty
            }
        }), 200
        
    except ValueError as ve:
        return jsonify({"error": "Invalid semester value"}), 400
    except Exception as e:
        print("ERROR in update_allowed_faculty:", e)
        return jsonify({"error": "Internal server error", "details": str(e)}), 500



   

# ----- / DELETE Functions /------

# DELETE: /api/delete-temp-changes/
def delete_temp_change():
    try:
        data = request.get_json()

        # Validate required fields
        required_fields = ["faculty_id", "date", "day", "lec_no"]

        for field in required_fields:
            if field not in data:
                return jsonify({"error": f"Missing required field: {field}"}), 400

        faculty_id = data["faculty_id"]
        date = data["date"]
        day = data["day"]
        lec_no = data["lec_no"]
        assigned_to = data.get("assigned_to")

        # Get the temporary timetable collection
        temp_col = db.temp_faculty_timetable

        # Build query to find the exact record
        query = {"faculty_id": faculty_id, "date": date, "day": day, "lec_no": lec_no}

        # If assigned_to is provided, include it in the query for more specificity
        if assigned_to:
            query["assigned_to"] = assigned_to

        # Find the document to delete
        document = temp_col.find_one(query)

        if not document:
            return jsonify({"error": "Temporary change not found"}), 404

        # Delete the document
        result = temp_col.delete_one(query)

        if result.deleted_count > 0:
            # Also check if we should delete from regular timetable if it exists
            # This is optional - depends on your business logic
            regular_col = db.faculty_timetable

            # Build query for regular timetable
            regular_query = {"faculty_id": faculty_id, "day": day, "lec_no": lec_no}

            # Check if there's a regular timetable entry for this slot
            regular_entry = regular_col.find_one(regular_query)

            if regular_entry:
                # You could choose to restore the regular timetable here
                # For now, just log it
                print(
                    f"Note: Faculty {faculty_id} has a regular timetable entry for {day} slot {lec_no}"
                )

            return (
                jsonify(
                    {
                        "success": True,
                        "message": "Temporary change deleted successfully",
                        "deleted_count": result.deleted_count,
                    }
                ),
                200,
            )
        else:
            return jsonify({"error": "Failed to delete temporary change"}), 500

    except Exception as e:
        print(f"Error deleting temporary change: {str(e)}")
        return jsonify({"error": "Internal server error"}), 500

    
# OPTIONAL: DELETE ALLOWED FACULTY

# @swap_bp.route("/delete-allowed-faculty", methods=["DELETE"])
def delete_allowed_faculty():
    """Delete allowed faculty for a class"""
    try:
        data = request.get_json()
        
        sem = data.get("sem")
        branch = data.get("branch")
        class_name = data.get("class")
        
        # Validation
        if not sem or not branch or not class_name:
            return jsonify({"error": "Missing sem, branch, or class"}), 400
        
        sem = int(sem)
        safe_branch = branch.lower().replace("(", "").replace(")", "")
        class_id = f"sem{sem}_{safe_branch}_{class_name.lower()}"
        
        # Delete document
        result = db.classwise_faculty.delete_one({"_id": class_id})
        
        if result.deleted_count == 0:
            return jsonify({"error": "Class faculty data not found"}), 404
        
        return jsonify({
            "success": True,
            "message": "Allowed faculty deleted successfully"
        }), 200
        
    except ValueError as ve:
        return jsonify({"error": "Invalid semester value"}), 400
    except Exception as e:
        print("ERROR in delete_allowed_faculty:", e)
        return jsonify({"error": "Internal server error", "details": str(e)}), 500