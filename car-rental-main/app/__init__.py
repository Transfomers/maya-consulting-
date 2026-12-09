from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager
from flask_migrate import Migrate
from flask_compress import Compress
import os
import logging
from flask_mail import Mail

# Initialize loggers
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

try:
    from dotenv import load_dotenv
    load_dotenv()
    logger.info("Environment variables loaded.")
except ImportError:
    pass

try:
    import firebase_admin
    from firebase_admin import credentials
    import json
    if not firebase_admin._apps:
        try:
            if "FIREBASE_CREDENTIALS" in os.environ:
                firebase_json = json.loads(os.environ["FIREBASE_CREDENTIALS"])
                cred = credentials.Certificate(firebase_json)
                firebase_admin.initialize_app(cred)
                logger.info("Firebase Admin initialized via FIREBASE_CREDENTIALS.")
            else:
                cred = credentials.ApplicationDefault()
                firebase_admin.initialize_app(cred)
                logger.info("Firebase Admin initialized via Application Default Credentials.")
        except Exception as e:
            logger.warning(f"Credential initialization failed: {e}")
            # Fallback to no-credential initialization with project ID for token verification
            firebase_admin.initialize_app(options={'projectId': '3mservices-prod'})
            logger.info("Firebase Admin initialized without credentials (projectId only).")
except Exception as e:
    logger.warning(f"Could not initialize Firebase Admin: {e}")

from config import Config

from authlib.integrations.flask_client import OAuth

db = SQLAlchemy()
login_manager = LoginManager()
migrate = Migrate()
mail = Mail()
compress = Compress()
oauth = OAuth()

def create_app():
    app = Flask(__name__)

    # Load configuration from Config class
    app.config.from_object(Config)
    if os.environ.get('DATABASE_URL'):
        app.config['SQLALCHEMY_DATABASE_URI'] = os.environ['DATABASE_URL']

    # Persist errors (full tracebacks) to logs/error.log so production 500s can be diagnosed.
    # Users still only see the friendly error page.
    try:
        from logging.handlers import RotatingFileHandler
        log_dir = os.environ.get('LOG_DIR') or os.path.join(os.path.dirname(app.root_path), 'logs')
        os.makedirs(log_dir, exist_ok=True)
        file_handler = RotatingFileHandler(os.path.join(log_dir, 'error.log'), maxBytes=2_000_000, backupCount=5, encoding='utf-8')
        file_handler.setLevel(logging.WARNING)
        file_handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s [%(name)s] %(message)s'))
        app.logger.addHandler(file_handler)
    except OSError as e:
        logger.warning(f"File logging disabled: {e}")

    # Initialize extensions
    db.init_app(app)
    login_manager.init_app(app)
    migrate.init_app(app, db)
    mail.init_app(app)
    compress.init_app(app)
    oauth.init_app(app)

    # Register Auth0
    if os.environ.get('AUTH0_DOMAIN'):
        oauth.register(
            'auth0',
            client_id=os.environ.get('AUTH0_CLIENT_ID'),
            client_secret=os.environ.get('AUTH0_CLIENT_SECRET'),
            client_kwargs={
                'scope': 'openid profile email',
            },
            server_metadata_url=f"https://{os.environ.get('AUTH0_DOMAIN')}/.well-known/openid-configuration"
        )

    # Set login view + dedicated Admin vs Client unauthorized routing
    login_manager.login_view = 'auth.login'
    login_manager.login_message = 'Veuillez vous connecter pour accéder à cette page.'
    login_manager.login_message_category = 'info'

    @login_manager.unauthorized_handler
    def _unauthorized():
        from flask import redirect, url_for, request as _req, jsonify as _jsonify
        if _req.path.startswith('/api/'):
            return _jsonify({'error': 'Authentification requise.'}), 401
        nxt = _req.full_path.rstrip('?') if _req.query_string else _req.path
        if _req.path.startswith(('/admin', '/superadmin')):
            return redirect(url_for('auth.admin_login', next=nxt))
        return redirect(url_for('auth.login', next=nxt))

    # Setup simple i18n
    import json
    from flask import session, request
    
    def load_translations():
        translations_path = os.path.join(app.root_path, 'translations', 'en.json')
        if os.path.exists(translations_path):
            try:
                with open(translations_path, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except Exception as e:
                logger.error(f"Failed to load translations: {e}")
        return {}
        
    en_translations = load_translations()
    
    def translate(text):
        lang = session.get('lang', 'fr')
        # L'administration est entièrement en français (cohérence de toutes les pages) ;
        # la préférence de langue ne s'applique qu'aux pages clients.
        if lang == 'fr' or request.path.startswith(('/admin', '/superadmin')):
            return text
        return en_translations.get(text, text)
        
    app.jinja_env.globals.update(_t=translate)
    from app.utils.security import get_csrf_token
    app.jinja_env.globals.update(csrf_token=get_csrf_token)
    from app.services.admin_shell import get_shell_stats
    app.jinja_env.globals.update(admin_shell_stats=get_shell_stats)

    # Add date utilities for templates (trip cards need these)
    from datetime import timedelta as _timedelta
    
    @app.context_processor
    def inject_date_utils():
        from datetime import datetime as _dt, timedelta as _td
        now_wat = (_dt.utcnow() + _td(hours=1)).date()  # Cameroon WAT = UTC+1
        return {
            'now_wat': now_wat,
            'timedelta': _td,
            'alerts': {'dashboard': 0},
            'public_site_url': app.config.get('PUBLIC_SITE_URL', '').rstrip('/'),
            'node_api_url': app.config.get('NODE_API_URL'),
            'app_base_url': app.config.get('APP_BASE_URL'),
            'contact_messages': []
        }

    # Register blueprints
    from app.routes.main import bp as main_bp
    from app.routes.auth import auth as auth_bp
    from app.routes.client import client as client_bp
    from app.routes.admin import admin as admin_bp
    from app.routes.trips import trips_bp
    from app.routes.missions import missions_bp, ensure_mission_schema
    from app.routes.properties import properties_bp, ensure_property_schema
    
    app.register_blueprint(main_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(client_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(trips_bp)
    app.register_blueprint(missions_bp)
    app.register_blueprint(properties_bp)
    from app.routes.contracts import contracts_bp, ensure_contract_schema
    app.register_blueprint(contracts_bp)
    from app.routes.invoices import invoices_bp, ensure_invoice_schema
    app.register_blueprint(invoices_bp)
    from app.routes.internal import internal_bp
    app.register_blueprint(internal_bp)
    from app.routes.ratings import ratings_bp, ensure_rating_schema
    app.register_blueprint(ratings_bp)
    from app.routes.rentals import rental_api_bp, rentals_bp
    app.register_blueprint(rentals_bp)
    app.register_blueprint(rental_api_bp)
    from app.routes.superadmin import superadmin_bp
    app.register_blueprint(superadmin_bp)
    from app.services.activity import init_activity
    init_activity(app)
    from app.services.security_hooks import init_security
    init_security(app)

    @app.before_request
    def _enforce_password_change():
        from flask import request as _req, redirect as _redir, url_for as _url
        from flask_login import current_user as _cu
        if _cu.is_authenticated and getattr(_cu, 'must_change_password', False):
            ep = _req.endpoint or ''
            if ep not in ('auth.change_first_password', 'auth.logout', 'static') and not _req.path.startswith('/static/'):
                return _redir(_url('auth.change_first_password'))
    from app.services.test_data import test_data_cli
    app.cli.add_command(test_data_cli)

    # ── Error handlers ────────────────────────────────────────
    from flask import render_template

    ERROR_META = {
        400: {
            'icon': '⚠️',
            'title': 'Requête incorrecte',
            'description': "Votre navigateur a envoyé une requête que le serveur ne comprend pas. Vérifiez les données saisies et réessayez.",
        },
        401: {
            'icon': '🔐',
            'title': 'Accès non autorisé',
            'description': "Vous devez être connecté pour accéder à cette page. Veuillez vous identifier avec votre compte 3M SERVICES.",
        },
        403: {
            'icon': '🚫',
            'title': 'Accès interdit',
            'description': "Vous n'avez pas la permission d'accéder à cette ressource. Si vous pensez que c'est une erreur, contactez le support.",
        },
        404: {
            'icon': '🗺️',
            'title': 'Page introuvable',
            'description': "Cette page a pris un autre chemin… ou n'existe plus. Vérifiez l'adresse ou retournez à l'accueil pour continuer votre voyage.",
        },
        429: {
            'icon': '⏳',
            'title': 'Trop de requêtes',
            'description': "Vous avez effectué trop de requêtes en peu de temps. Veuillez patienter quelques instants avant de réessayer.",
        },
        413: {
            'icon': '📦',
            'title': 'Fichier trop volumineux',
            'description': "Le fichier envoyé dépasse la taille maximale autorisée (50 Mo par document).",
        },
        500: {
            'icon': '🔧',
            'title': 'Erreur interne du serveur',
            'description': "Notre équipe technique a été alertée automatiquement. Nous travaillons à résoudre le problème dans les plus brefs délais.",
        },
        503: {
            'icon': '🛠️',
            'title': 'Service temporairement indisponible',
            'description': "3M SERVICES est en maintenance planifiée pour vous offrir une meilleure expérience. La page se rechargera automatiquement.",
        },
    }

    def _render_error(code):
        meta = ERROR_META.get(code, {
            'icon': '❌',
            'title': 'Erreur inattendue',
            'description': f"Une erreur est survenue (code {code}). Retournez à l'accueil et réessayez.",
        })
        return render_template(
            'errors/error.html',
            code=code,
            icon=meta['icon'],
            title=meta['title'],
            description=meta['description'],
        ), code

    @app.errorhandler(400)
    def bad_request(e):       return _render_error(400)

    @app.errorhandler(401)
    def unauthorized(e):      return _render_error(401)

    @app.errorhandler(403)
    def forbidden(e):         return _render_error(403)

    @app.errorhandler(404)
    def not_found(e):         return _render_error(404)

    @app.errorhandler(429)
    def too_many_requests(e): return _render_error(429)

    @app.errorhandler(413)
    def payload_too_large(e): return _render_error(413)

    @app.errorhandler(500)
    def internal_error(e):
        # Roll back any failed DB transaction so the DB isn't left in a broken state
        try:
            db.session.rollback()
        except Exception:
            pass
            
        import traceback
        tb = traceback.format_exc()
        app.logger.error(f"Internal Server Error: {str(e)}\n{tb}")
        
        return _render_error(500)

    @app.errorhandler(503)
    def service_unavailable(e): return _render_error(503)
    # ─────────────────────────────────────────────────────────


    # Startup connection verification & mission schema bootstrap
    with app.app_context():
        try:
            # Check database connectivity
            db.session.execute(db.text('SELECT 1'))
            logger.info("Database connection verified successfully.")
            from app.services.test_data import ensure_test_flag_columns
            ensure_test_flag_columns()   # avant toute requête sur ces tables
            ensure_mission_schema()
            from app.routes.admin import _ensure_bus_photo_columns
            _ensure_bus_photo_columns()
            ensure_property_schema()
            ensure_contract_schema()
            ensure_invoice_schema()
            ensure_rating_schema()
            from app.services.identity_schema import ensure_identity_schema
            ensure_identity_schema(db.engine)
            from app.services.rental_schema import ensure_rental_schema
            ensure_rental_schema(db.engine)
            from app.services.email_service import ensure_email_schema
            ensure_email_schema(db.engine)
            from app.services.permissions import seed_roles
            seed_roles(db.engine)
            try:   # identifiants permanents des clients existants + fils de discussion déjà présents
                from app.models import User as _U
                from app.services.identity import assign_identity
                for _c in _U.query.filter(_U.role == 'client', _U.client_code == None).order_by(_U.id).all():  # noqa: E711
                    assign_identity(_c)
                    db.session.flush()
                db.session.commit()
                from app.services.conversations import sync_from_threads
                sync_from_threads()
            except Exception as _e:
                db.session.rollback()
                logger.error(f"Identity bootstrap failed: {_e}")
        except Exception as e:
            logger.error(f"Database connection check failed: {e}")

    try:
        from app.services.reminder_scheduler import start_background_scheduler
        start_background_scheduler(app)
    except Exception as e:
        logger.warning(f"Background reminder scheduler not started: {e}")

    logger.info("Application factory initialized successfully.")
    return app

from app import models