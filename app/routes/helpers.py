import asyncio
import ipaddress
import logging
import os
import secrets
import time
from typing import Optional

import aiohttp
from quart import g, request, session
from sqlalchemy import select

from app import cache
from app.cache import delete as cache_delete
from app.cache import get as cache_get
from app.cache import set as cache_set
from app.extensions import db_session
from app.models import Disciplina, LinkedAccount, MediaExigencia, Professor, get_cipher_suite
from app.security import RateLimiter, is_production
from app.sigaa_api.enums import InstitutionType
from app.sigaa_gateway import SigaaGateway, SigaaInstitutionError, institution_url

logger = logging.getLogger(__name__)

SUPPORTERS_URL = 'https://raw.githubusercontent.com/AlbertCohenhgs/public_lists/refs/heads/main/apoiadores.json'
_supporters_cache = {'data': None, 'at': 0.0}
_SUPPORTERS_TTL = 600
_PROFESSOR_TTL = 7 * 24 * 3600
_SYNC_META_TTL = 30 * 24 * 3600
_background_tasks = set()

QUESTIONNAIRE_MESSAGE = (
    'Questionário de Avaliação PENDENTE bloqueia o acesso aos dados. '
    'Acesse o SIGAA para respondê-lo e tente novamente.'
)

_login_limiter = RateLimiter(max_attempts=8, window_seconds=300)
_data_limiter = RateLimiter(max_attempts=12, window_seconds=60)
_status_limiter = RateLimiter(max_attempts=20, window_seconds=60)

_SIGAA_STATUS_NS = 'sigaa_status'
_SIGAA_STATUS_TTL_ONLINE = 60
_SIGAA_STATUS_TTL_OFFLINE = 120
_SIGAA_STATUS_TIMEOUT = 8
_SIGAA_STATUS_CONNECT_TIMEOUT = 3
_SIGAA_OUTAGE_NS = 'sigaa_outage'
_SIGAA_OUTAGE_TTL = 86400

_NOTA_MIN = 1
_NOTA_MAX = 5
_MAX_REVIEW_NAME = 255
_MAX_REVIEWS_PER_REQUEST = 200
_MIN_VOTES_TO_SHOW_COUNT = 20


def _fire_and_forget(coro):
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


async def _record_sigaa_status(institution: str, online: bool) -> dict:
    now = int(time.time())
    since = None
    if online:
        await cache_delete(_SIGAA_OUTAGE_NS, institution)
    else:
        previous = await cache_get(_SIGAA_OUTAGE_NS, institution)
        try:
            since = int(previous)
        except (TypeError, ValueError):
            since = now
        await cache_set(_SIGAA_OUTAGE_NS, institution, since, ttl=_SIGAA_OUTAGE_TTL)
    status = {'institution': institution, 'online': online, 'checked_at': now}
    if since is not None:
        status['offline_since'] = since
    await cache_set(
        _SIGAA_STATUS_NS,
        institution,
        status,
        ttl=_SIGAA_STATUS_TTL_ONLINE if online else _SIGAA_STATUS_TTL_OFFLINE,
    )
    return status


async def _probe_sigaa(url: str) -> bool:
    try:
        timeout = aiohttp.ClientTimeout(
            total=_SIGAA_STATUS_TIMEOUT,
            connect=_SIGAA_STATUS_CONNECT_TIMEOUT,
            sock_connect=_SIGAA_STATUS_CONNECT_TIMEOUT,
        )
        async with aiohttp.ClientSession(timeout=timeout) as http:
            async with http.get(f'{url}/sigaa/verTelaLogin.do') as resp:
                return resp.status < 500
    except Exception as e:
        logger.info(f'SIGAA fora do ar em {url}: {type(e).__name__}')
        return False


async def _sigaa_status(institution: str):
    institution = (institution or '').upper()
    try:
        url = institution_url(institution)
    except SigaaInstitutionError:
        return None
    cached = await cache_get(_SIGAA_STATUS_NS, institution)
    if cached is not None:
        return cached
    online = await _probe_sigaa(url)
    return await _record_sigaa_status(institution, online)


async def _set_sigaa_status(institution: str, online: bool):
    institution = (institution or '').upper()
    try:
        institution_url(institution)
    except SigaaInstitutionError:
        return
    await _record_sigaa_status(institution, online)


def _trusted_proxy_count() -> int:
    """Número de proxies reversos confiáveis à frente do app.

    Em produção há um proxy (Render) por padrão; em dev/local não confiamos em
    nenhum. Pode ser sobrescrito via TRUSTED_PROXY_COUNT.
    """
    raw = os.environ.get('TRUSTED_PROXY_COUNT')
    if raw is None:
        return 1 if is_production() else 0
    try:
        return max(0, int(raw))
    except ValueError:
        logger.warning('TRUSTED_PROXY_COUNT inválido (%r); usando padrão.', raw)
        return 1 if is_production() else 0


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def _client_ip() -> str:
    """IP real do cliente para rate-limiting.

    X-Forwarded-For é preenchido pelo cliente; só é confiável a partir do valor
    que o proxy confiável mais próximo escreveu. Com N proxies confiáveis, o IP
    do cliente está na posição -N da lista — qualquer valor forjado pelo atacante
    fica à esquerda disso e é ignorado. Sem proxy confiável, usamos o peer TCP.
    """
    remote = request.remote_addr or 'desconhecido'
    num_proxies = _trusted_proxy_count()
    if num_proxies <= 0:
        return remote
    forwarded = request.headers.get('X-Forwarded-For', '')
    parts = [p.strip() for p in forwarded.split(',') if p.strip()]
    if len(parts) >= num_proxies:
        candidate = parts[-num_proxies]
        if _is_ip(candidate):
            return candidate
    return remote


async def _rate_limited(limiter: RateLimiter, key: str):
    return await limiter.check(key)


def _parse_nota(value):
    if value is None:
        return (True, None)
    try:
        nota = int(value)
    except (TypeError, ValueError):
        return (False, None)
    if not _NOTA_MIN <= nota <= _NOTA_MAX:
        return (False, None)
    return (True, nota)


def _parse_review_name(value):
    if not isinstance(value, str):
        return None
    name = value.strip()
    if not name or len(name) > _MAX_REVIEW_NAME:
        return None
    return name


def _inst_type(inst_str=None):
    try:
        return InstitutionType[(inst_str or session.get('sigaa_inst') or 'UFAL').upper()]
    except KeyError:
        return InstitutionType.IFAL


def _pwd_ref() -> Optional[str]:
    return session.get('sigaa_pwd_ref')


async def _store_temp_password(password: str) -> str:
    ref = secrets.token_hex(24)
    session['sigaa_pwd_ref'] = ref
    session.pop('sigaa_temp_password', None)
    await cache.set_temp_password(ref, password)
    return ref


async def _load_credentials(db=None):
    active_account_id = session.get('active_account_id')
    if active_account_id:
        db = db or getattr(g, 'db_session', None)
        if db is not None:
            try:
                account = await db.get(LinkedAccount, active_account_id)
                if account:
                    password = account.get_password()
                    if password:
                        return {'username': account.username, 'password': password}
            except Exception as e:
                logger.warning(f'Falha ao ler credenciais da conta vinculada: {e}')
    username = session.get('username')
    if not username:
        return None
    ref = _pwd_ref()
    if ref:
        password = await cache.get_temp_password(ref)
        if password:
            return {'username': username, 'password': password}
    encrypted = session.get('sigaa_temp_password')
    if encrypted:
        try:
            cipher = get_cipher_suite()
            return {'username': username, 'password': cipher.decrypt(encrypted.encode('utf-8')).decode('utf-8')}
        except Exception as e:
            logger.warning(f'Falha ao decifrar a senha temporária da sessão: {e}')
    return None


async def _get_gateway(db=None):
    state = session.get('sigaa_state')
    if not state:
        return None
    return SigaaGateway.from_state(state, await _load_credentials(db))


def _save_gateway(gateway):
    session['sigaa_state'] = gateway.state()
    session['sigaa_url'] = gateway.url
    session['sigaa_inst'] = gateway.institution
    login_info = getattr(gateway, 'login_info', None)
    if login_info and login_info.get('name'):
        session['sigaa_name'] = login_info['name']


async def _clear_sigaa_session():
    ref = session.pop('sigaa_pwd_ref', None)
    if ref:
        try:
            await cache.clear_temp_password(ref)
        except Exception as e:
            logger.warning(f'Erro ao limpar senha temporária do cache: {e}')
    session.pop('sigaa_state', None)
    session.pop('sigaa_temp_password', None)
    session.pop('sigaa_url', None)
    session.pop('sigaa_inst', None)
    session.pop('sigaa_name', None)


async def _get_single_media(institution, d_name, p_name):
    if not d_name or not p_name:
        return None
    d_name_parsed = _parse_review_name(d_name)
    p_name_parsed = _parse_review_name(p_name)
    if not d_name_parsed or not p_name_parsed:
        return None
    p_name_parsed = p_name_parsed.upper()
    async with db_session() as s:
        result = await s.execute(
            select(MediaExigencia.media_exigencia)
            .join(Disciplina, MediaExigencia.disciplina_id == Disciplina.id)
            .join(Professor, MediaExigencia.professor_id == Professor.id)
            .filter(
                Disciplina.institution == institution,
                Disciplina.name == d_name_parsed,
                Professor.name == p_name_parsed,
            )
        )
        val = result.scalar()
        return round(float(val), 1) if val is not None else None


async def _inject_exigencia_medias(institution, profile_dict):
    history_raw = profile_dict.get('history_raw', {})
    if not history_raw:
        return profile_dict
    c_names = set()
    p_names = set()
    for classes in history_raw.values():
        for cls in classes:
            c = (cls.get('name') or '').strip()
            p = (cls.get('professor') or '').strip().upper()
            if c and p and p != 'DESCONHECIDO':
                c_names.add(c)
                p_names.add(p)
    if not c_names or not p_names:
        return profile_dict
    async with db_session() as s:
        result = await s.execute(
            select(Disciplina.name, Professor.name, MediaExigencia.media_exigencia)
            .select_from(MediaExigencia)
            .join(Disciplina, MediaExigencia.disciplina_id == Disciplina.id)
            .join(Professor, MediaExigencia.professor_id == Professor.id)
            .filter(
                Disciplina.institution == institution,
                Disciplina.name.in_(c_names),
                Professor.name.in_(p_names),
            )
        )
        medias = {f'{d}|{p}': round(float(a), 1) for d, p, a in result.all() if a is not None}
    for classes in history_raw.values():
        for cls in classes:
            c = (cls.get('name') or '').strip()
            p = (cls.get('professor') or '').strip().upper()
            if c and p:
                cls['exigencia_media'] = medias.get(f'{c}|{p}')
    return profile_dict


def _active_student_bonds(bonds):
    return [b for b in bonds if b.get('status') == 'active' and b.get('type') == 'student']


async def _enumerate_courses(gateway, bonds=None):
    if bonds is None:
        bonds = _active_student_bonds(await gateway.get_bonds())
    listing = []
    for bond in bonds:
        for course in await gateway.get_courses(bond['bond_id']):
            listing.append(
                {
                    'id': len(listing) + 1,
                    'bond_id': bond['bond_id'],
                    'course_id': course['id'],
                    'title': course.get('title'),
                    'program': bond.get('program'),
                    'turma_id': course.get('turma_id'),
                    'schedule_code': course.get('schedule_code'),
                }
            )
    return (bonds, listing)


async def _resolve_linked_account():
    """Return (linked_account, user_id) for the active session, or (None, None)."""
    active_account_id = session.get('active_account_id')
    user_id = session.get('user_id')
    linked_account = None
    if active_account_id:
        linked_account = await g.db_session.get(LinkedAccount, active_account_id)
        if linked_account:
            user_id = linked_account.user_id
    elif user_id:
        result = await g.db_session.execute(select(LinkedAccount).filter_by(user_id=user_id))
        linked_account = result.scalars().first()
    return linked_account, user_id
