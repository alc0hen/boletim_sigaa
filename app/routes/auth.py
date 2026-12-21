import hmac
import logging
import secrets
import time
import uuid

from quart import Blueprint, redirect, render_template, request, session, url_for, jsonify
from sqlalchemy import select

from app.cache import get_temp_password
from app.extensions import db_session, google_oauth
from app.models import LinkedAccount, User, hash_username
from app.security import sanitize_for_log
from app.sigaa_gateway import (
    SigaaError,
    SigaaGateway,
    SigaaInstitutionError,
    SigaaLoginFailed,
    SigaaQuestionnaire,
    resolve_sigaa_url,
)

from .helpers import (
    QUESTIONNAIRE_MESSAGE,
    _clear_sigaa_session,
    _client_ip,
    _fire_and_forget,
    _get_gateway,
    _login_limiter,
    _rate_limited,
    _save_gateway,
    _set_sigaa_status,
    _sigaa_status,
    _status_limiter,
    _store_temp_password,
)

auth_bp = Blueprint('auth', __name__)
bp = auth_bp
logger = logging.getLogger(__name__)


@bp.route('/login', methods=['GET', 'POST'])
async def login():
    if request.method == 'GET' and 'user_id' in session:
        return redirect(url_for('dashboard.dashboard'))
    if request.method == 'POST':
        form = await request.form
        username = form.get('username', '')
        password = form.get('password', '')
        institution_str = form.get('institution', 'UFAL')
        if not username or not password:
            return await render_template('login.html', error='Informe usuário e senha.')
        retry_after = await _rate_limited(_login_limiter, f'login:{_client_ip()}')
        if retry_after:
            logger.warning(f'Rate limit de login atingido para o IP {sanitize_for_log(_client_ip())}')
            return (
                await render_template(
                    'login.html',
                    error=f'Muitas tentativas de login. Aguarde {int(retry_after) + 1} segundos e tente novamente.',
                ),
                429,
            )
        try:
            url = resolve_sigaa_url(institution_str, form.get('sigaa_url'))
        except SigaaInstitutionError as e:
            logger.warning(f'Login recusado por instituição/URL inválida: {sanitize_for_log(e)}')
            return await render_template('login.html', error='Instituição inválida. Selecione uma das opções da lista.')
        try:
            gateway = await SigaaGateway.login(
                url,
                institution_str,
                username,
                password,
                credentials={'username': username, 'password': password},
            )
            _fire_and_forget(_set_sigaa_status(institution_str, True))
            await _login_limiter.reset(f'login:{_client_ip()}')
            _save_gateway(gateway)
            session['username'] = username
            await _store_temp_password(password)
            try:
                async with db_session() as s:
                    query = select(LinkedAccount).filter_by(
                        username_hash=hash_username(username),
                        institution=institution_str,
                    )
                    result = await s.execute(query)
                    linked_account = result.scalars().first()
                    if linked_account:
                        session['user_id'] = linked_account.user_id
                        session['active_account_id'] = linked_account.id
                        session['sigaa_inst'] = institution_str
                        linked_account.set_password(password)
                    else:
                        anon_google_id = f'anon_{uuid.uuid4().hex}'
                        anon_email = f'anon_{uuid.uuid4().hex}@anon.sigaa.local'
                        anon_user = User(google_id=anon_google_id, email=anon_email, name='Usuário Anônimo')
                        s.add(anon_user)
                        await s.flush()
                        session_user_id = anon_user.id
                        session['user_id'] = session_user_id
                        logger.info(f'Criado novo usuário anônimo (ID {session_user_id}) para {institution_str}')
                        linked_account = LinkedAccount(
                            user_id=session_user_id,
                            institution=institution_str,
                            username=username,
                        )
                        linked_account.set_password(password)
                        s.add(linked_account)
                        await s.flush()
                        session['active_account_id'] = linked_account.id
                        session['sigaa_inst'] = institution_str
                        logger.info(
                            f'Nova LinkedAccount criada para o usuário {username} na instituição {institution_str}.'
                        )
                    await s.commit()
            except Exception as e:
                logger.error(f'Error linking session to account: {sanitize_for_log(e)}')
            return redirect(url_for('dashboard.dashboard'))
        except SigaaQuestionnaire:
            logger.warning('Login bloqueado por questionário obrigatório do SIGAA.')
            return await render_template('login.html', error=QUESTIONNAIRE_MESSAGE)
        except SigaaLoginFailed:
            logger.info('Login recusado pelo SIGAA.')
            _fire_and_forget(_set_sigaa_status(institution_str, True))
            return await render_template('login.html', error='Falha no login. Verifique suas credenciais.')
        except SigaaError as e:
            logger.error(f'Login indisponível: {e}')
            await _set_sigaa_status(institution_str, False)
            return await render_template(
                'login.html',
                error='O SIGAA está indisponível no momento. Tente novamente em alguns minutos.',
            )
        except Exception as e:
            logger.error(f'Login failed: {type(e).__name__}')
            return await render_template('login.html', error='Falha no login. Verifique suas credenciais.')
    return await render_template('login.html')


@bp.route('/api/sigaa/status')
async def api_sigaa_status():
    """Return cached or freshly probed availability status for a SIGAA institution."""
    institution = request.args.get('institution', '')
    retry_after = await _rate_limited(_status_limiter, f'sigaastatus:{_client_ip()}')
    if retry_after:
        return (jsonify({'online': None, 'unknown': True}), 429)
    status = await _sigaa_status(institution)
    if status is None:
        return (jsonify({'error': 'Instituição inválida'}), 400)
    since = status.get('offline_since')
    if since:
        status = {**status, 'offline_for': max(0, int(time.time()) - int(since))}
    return jsonify(status)


@bp.route('/login/google')
async def login_google():
    state = secrets.token_urlsafe(32)
    session['oauth_state'] = state
    redirect_uri = url_for('auth.authorize_google', _external=True)
    authorize_url = google_oauth.get_authorize_url(redirect_uri, state)
    return redirect(authorize_url)


@bp.route('/login/google/callback')
async def authorize_google():
    try:
        code = request.args.get('code')
        state = request.args.get('state')
        expected_state = session.pop('oauth_state', None)
        if not code or not state or not expected_state:
            logger.warning('Callback OAuth rejeitado: code ou state ausente.')
            return redirect(url_for('auth.login'))
        if not hmac.compare_digest(str(state), str(expected_state)):
            logger.warning('Callback OAuth rejeitado: state não confere.')
            return redirect(url_for('auth.login'))
        redirect_uri = url_for('auth.authorize_google', _external=True)
        token_data = await google_oauth.exchange_code(code, redirect_uri)
        user_info = await google_oauth.get_userinfo(token_data['access_token'])
        if not user_info or not user_info.get('sub'):
            return ('Falha na autenticação Google (sem info)', 400)
        if not user_info.get('email') or not user_info.get('email_verified'):
            logger.warning('Callback OAuth rejeitado: e-mail do Google não verificado.')
            return redirect(url_for('auth.login'))
    except Exception as e:
        logger.error(f'Google Auth Error: {sanitize_for_log(e)}')
        return redirect(url_for('auth.login'))

    async with db_session() as s:
        result = await s.execute(select(User).filter_by(google_id=user_info['sub']))
        user = result.scalars().first()
        if not user:
            user = User(
                google_id=user_info['sub'],
                email=user_info['email'],
                name=user_info.get('name'),
                profile_pic=user_info.get('picture'),
            )
            s.add(user)
        else:
            user.name = user_info.get('name')
            user.profile_pic = user_info.get('picture')
        await s.commit()
        await s.refresh(user)
        session['user_id'] = user.id

        pwd_ref = session.get('sigaa_pwd_ref')
        temp_pass = await get_temp_password(pwd_ref) if pwd_ref else None
        temp_user = session.get('username')
        temp_inst = session.get('sigaa_inst')
        if temp_pass and temp_user and temp_inst:
            result2 = await s.execute(
                select(LinkedAccount).filter_by(
                    user_id=user.id,
                    institution=temp_inst,
                    username_hash=hash_username(temp_user),
                )
            )
            existing = result2.scalars().first()
            if not existing:
                try:
                    new_account = LinkedAccount(user_id=user.id, institution=temp_inst, username=temp_user)
                    new_account.set_password(temp_pass)
                    s.add(new_account)
                    await s.commit()
                    await s.refresh(new_account)
                    session['active_account_id'] = new_account.id
                    logger.info(f'Auto-linked SIGAA account ({temp_inst}) to Google user')
                except Exception as e:
                    logger.error(f'Error auto-linking account: {sanitize_for_log(e)}')
                    await s.rollback()
            else:
                session['active_account_id'] = existing.id
            session.pop('sigaa_temp_password', None)
        if user.linked_accounts and 'active_account_id' not in session:
            session['active_account_id'] = user.linked_accounts[0].id
    return redirect(url_for('dashboard.dashboard'))


@bp.route('/logout')
async def logout():
    gateway = await _get_gateway()
    if gateway is not None:
        await gateway.logout()
    await _clear_sigaa_session()
    session.clear()
    return redirect(url_for('auth.login'))
