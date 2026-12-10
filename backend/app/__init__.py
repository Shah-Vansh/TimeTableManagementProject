from flask import Flask
from .config import Config
from .database.mongo import init_mongo
from .database.init_db import init_db
from flask_cors import CORS

def create_app():
    app = Flask(__name__)
    CORS(app)

    app.config.from_object(Config)

    # Initialize MongoDB
    init_mongo(app)

    from app.database.mongo import db
    init_db(db=db)

    # import blueprints
    from app.routes.main_routes import main_bp
    from app.routes.user_routes import user_bp
    from app.routes.timetable_routes import timetable_bp
    from app.routes.faculty_routes import faculty_bp
    from app.routes.swap_routes import swap_bp
    from app.routes.telegram_routes import telegram_bp
    from app.routes.subject_routes import subject_bp
    from app.routes.room_routes import room_bp
    from app.routes.settings_routes import settings_bp

    # register blueprints
    app.register_blueprint(main_bp)
    app.register_blueprint(timetable_bp, url_prefix="/api/timetable")
    app.register_blueprint(faculty_bp, url_prefix="/api/faculties")
    app.register_blueprint(subject_bp, url_prefix="/api/subjects")
    app.register_blueprint(user_bp, url_prefix="/api/user")
    app.register_blueprint(swap_bp, url_prefix="/api")
    app.register_blueprint(telegram_bp)
    app.register_blueprint(room_bp)
    app.register_blueprint(settings_bp, url_prefix="/api/settings")

    return app