from flask import Blueprint
from app.controllers.timetable_controller import (
    save_timetable,
    fetch_timetable,
    get_all_timetables,
    delete_timetable,
    fetch_allowed_faculty,
    fetch_full_timetable,
    fullsave_timetable,
    fetch_allowed_subjects,
    export_timetable_data
)
from app.controllers.create_timetable import auto_generate_timetable,  auto_generate_branch_timetable
from app.middlewares.auth_middleware import token_required
from app.middlewares.admin_middleware import is_admin_required

timetable_bp = Blueprint("timetable", __name__)

@timetable_bp.route("/auto-generate", methods=["POST"], strict_slashes=False)
def create():
    return auto_generate_timetable()

@timetable_bp.route("/auto-generate-branch", methods=["POST"], strict_slashes=False)
def auto_create():
    return auto_generate_branch_timetable()

@timetable_bp.route("/fetchfulltimetable", methods=["GET"])
def fetchfull():
    return fetch_full_timetable()

@timetable_bp.route("/", methods=["POST"], strict_slashes=False)
@token_required
@is_admin_required
def save():
    return save_timetable()

@timetable_bp.route("/fullsave", methods=["POST"], strict_slashes=False)
@token_required
@is_admin_required
def savefull():
    return fullsave_timetable()

@timetable_bp.route("/export-data", methods=["GET"])
@token_required
def exportdata():
    return export_timetable_data()

@timetable_bp.route("/fetchtimetable", methods=["GET"])
@token_required
def fetch():
    return fetch_timetable()

@timetable_bp.route("/", methods=["GET"], strict_slashes=False)
@token_required
def read():
    return get_all_timetables()

@timetable_bp.route("/classwise-faculty", methods=["GET"])
@token_required
def fetchfaculty():
    return fetch_allowed_faculty()

@timetable_bp.route("/classwise-subjects", methods=["GET"])
@token_required
def fetchsubject():
    return fetch_allowed_subjects()

@timetable_bp.route("/", methods=["DELETE"], strict_slashes=False)
@token_required
@is_admin_required
def delete():
    return delete_timetable()