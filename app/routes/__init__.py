from .auth import auth_bp
from .dashboard import dashboard_bp
from .stream import stream_bp
from .matricula import matricula_bp
from .avaliacoes import avaliacoes_bp
from .admin import admin_bp

# Backward compatibility for tests and callers importing helpers from app.routes
from .helpers import (
    _active_student_bonds,
    _clear_sigaa_session,
    _client_ip,
    _enumerate_courses,
    _fire_and_forget,
    _get_gateway,
    _get_single_media,
    _inject_exigencia_medias,
    _inst_type,
    _is_ip,
    _load_credentials,
    _parse_nota,
    _parse_review_name,
    _probe_sigaa,
    _pwd_ref,
    _rate_limited,
    _record_sigaa_status,
    _save_gateway,
    _set_sigaa_status,
    _sigaa_status,
    _store_temp_password,
    _trusted_proxy_count,
)
