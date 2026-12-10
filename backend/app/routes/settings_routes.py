from flask import Blueprint
from app.controllers.settings_controller import get_settings, update_settings
from app.middlewares.auth_middleware import token_required
from app.middlewares.admin_middleware import is_admin_required

settings_bp = Blueprint("settings", __name__)

@settings_bp.route("/timetable", methods=["GET"], strict_slashes=False)
@token_required
def read():
    return get_settings()

@settings_bp.route("/timetable", methods=["PUT"], strict_slashes=False)
@token_required
@is_admin_required
def update():
    return update_settings()
