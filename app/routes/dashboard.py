from datetime import datetime
import asyncio
import logging
import os

from quart import Blueprint, g, jsonify, redirect, render_template, request, session, url_for
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.extensions import db_session
from app.domain.special_achievements import SPECIAL_ACHIEVEMENTS, evaluate as evaluate_special
from app.services.curriculum import CurriculumUnavailable, get_store
from app.models import ClaimedAchievement, Config, LinkedAccount, User, hash_username
from app.sigaa_gateway import SigaaGateway, SigaaInstitutionError, institution_url, resolve_sigaa_url

from .helpers import _clear_sigaa_session, _inject_exigencia_medias, _resolve_linked_account, _save_gateway

dashboard_bp = Blueprint('dashboard', __name__)
bp = dashboard_bp
logger = logging.getLogger(__name__)


@bp.route('/')
async def index():
    return redirect(url_for('auth.login'))


@bp.route('/profile')
async def profile():
    if 'user_id' not in session:
        return redirect(url_for('auth.login'))
    async with db_session() as s:
        user = await s.get(User, session['user_id'])
        if not user:
            session.clear()
            return redirect(url_for('auth.login'))
        return await render_template(
            'profile.html',
            user=user,
            linked_accounts=user.linked_accounts,
            active_account_id=session.get('active_account_id'),
        )


@bp.route('/link_account', methods=['POST'])
async def link_account():
    if 'user_id' not in session:
        return redirect(url_for('auth.login'))
    async with db_session() as s:
        user = await s.get(User, session['user_id'])
        if user and user.email.endswith('@anon.sigaa.local'):
            return await render_template(
                'profile.html',
                error='Usuários anônimos não podem vincular múltiplas contas. Faça login com o Google para habilitar essa função.',
                user=user,
                linked_accounts=user.linked_accounts,
                active_account_id=session.get('active_account_id'),
            )
    form = await request.form
    institution_str = form.get('institution')
    username = form.get('username')
    password = form.get('password')
    if not all([institution_str, username, password]):
        async with db_session() as s:
            user = await s.get(User, session['user_id'])
            return await render_template(
                'profile.html',
                error='Preencha todos os campos.',
                user=user,
                linked_accounts=user.linked_accounts,
                active_account_id=session.get('active_account_id'),
            )
    try:
        url = resolve_sigaa_url(institution_str)
    except SigaaInstitutionError as e:
        logger.warning(f'Vínculo recusado por instituição inválida: {e}')
        async with db_session() as s:
            user = await s.get(User, session['user_id'])
            return await render_template(
                'profile.html',
                error='Instituição inválida.',
                user=user,
                linked_accounts=user.linked_accounts,
                active_account_id=session.get('active_account_id'),
            )
    try:
        gateway = await SigaaGateway.login(
            url,
            institution_str,
            username,
            password,
            credentials={'username': username, 'password': password},
        )
        async with db_session() as s:
            existing = (
                await s.execute(
                    select(LinkedAccount).filter_by(
                        user_id=session['user_id'],
                        institution=institution_str,
                        username_hash=hash_username(username),
                    )
                )
            ).scalars().first()
            if existing:
                existing.set_password(password)
                await s.commit()
                session['active_account_id'] = existing.id
            else:
                new_account = LinkedAccount(
                    user_id=session['user_id'],
                    institution=institution_str,
                    username=username,
                )
                new_account.set_password(password)
                s.add(new_account)
                await s.commit()
                await s.refresh(new_account)
                session['active_account_id'] = new_account.id
        _save_gateway(gateway)
        session['username'] = username
        return redirect(url_for('dashboard.dashboard'))
    except Exception as e:
        logger.error(f'Link Account Failed: {e}')
        async with db_session() as s:
            user = await s.get(User, session['user_id'])
            return await render_template(
                'profile.html',
                error='Falha ao vincular: Credenciais inválidas.',
                user=user,
                linked_accounts=user.linked_accounts,
                active_account_id=session.get('active_account_id'),
            )


@bp.route('/unlink_account/<int:id>', methods=['POST'])
async def unlink_account(id):
    if 'user_id' not in session:
        return redirect(url_for('auth.login'))
    async with db_session() as s:
        account = await s.get(LinkedAccount, id)
        if account and account.user_id == session['user_id']:
            await s.delete(account)
            await s.commit()
            if session.get('active_account_id') == id:
                session.pop('active_account_id', None)
                await _clear_sigaa_session()
                user = await s.get(User, session['user_id'])
                if user and user.linked_accounts:
                    session['active_account_id'] = user.linked_accounts[0].id
    return redirect(url_for('dashboard.profile'))


@bp.route('/activate_account/<int:id>', methods=['POST'])
async def activate_account(id):
    if 'user_id' not in session:
        return redirect(url_for('auth.login'))
    async with db_session() as s:
        account = await s.get(LinkedAccount, id)
        if account and account.user_id == session['user_id']:
            session['active_account_id'] = account.id
            await _clear_sigaa_session()
    return redirect(url_for('dashboard.dashboard'))


@bp.route('/dashboard')
async def dashboard():
    if request.args.get('reauth') == '1':
        await _clear_sigaa_session()
        return redirect(url_for('dashboard.dashboard'))
    user = None
    linked_accounts = []
    if 'user_id' in session:
        async with db_session() as s:
            user = await s.get(User, session['user_id'])
            if user:
                linked_accounts = user.linked_accounts
        if user and not user.has_completed_onboarding and linked_accounts:
            return redirect(url_for('dashboard.onboarding'))
    if 'user_id' in session and not session.get('sigaa_state'):
        active_id = session.get('active_account_id')
        if not active_id:
            if linked_accounts:
                active_id = linked_accounts[0].id
                session['active_account_id'] = active_id
            else:
                return redirect(url_for('dashboard.profile'))
        account = next((a for a in linked_accounts if a.id == active_id), None)
        if not account:
            session.pop('active_account_id', None)
            return redirect(url_for('dashboard.profile'))
        password = account.get_password()
        if not password:
            return redirect(url_for('dashboard.profile'))
        try:
            url = institution_url(account.institution)
            gateway = await SigaaGateway.login(
                url,
                account.institution,
                account.username,
                password,
                credentials={'username': account.username, 'password': password},
            )
            _save_gateway(gateway)
            session['username'] = account.username
            return redirect(url_for('dashboard.dashboard'))
        except Exception as e:
            logger.error(f'Auto-login failed for {account.username}: {e}')
            return redirect(url_for('dashboard.profile'))
    if not session.get('sigaa_state'):
        if 'user_id' in session:
            return redirect(url_for('dashboard.profile'))
        return redirect(url_for('auth.login'))

    initial_profile = None
    active_id = session.get('active_account_id')
    if active_id and linked_accounts:
        account = next((a for a in linked_accounts if a.id == active_id), None)
        if account:
            initial_profile = account.get_history()
            if initial_profile:
                try:
                    initial_profile = await _inject_exigencia_medias(
                        session.get('sigaa_inst', 'UFAL'),
                        initial_profile,
                    )
                except Exception as e:
                    logger.warning(f'Falha ao montar o perfil inicial do dashboard: {e}')

    conf_inicio = (await g.db_session.execute(select(Config).filter_by(key='matricula_inicio'))).scalars().first()
    conf_fim = (await g.db_session.execute(select(Config).filter_by(key='matricula_fim'))).scalars().first()
    is_matricula_period = False
    if os.environ.get('matricula') == '1' or os.environ.get('MATRICULA') == '1':
        is_matricula_period = True
    elif conf_inicio and conf_fim and conf_inicio.value and conf_fim.value:
        try:
            start_date = datetime.strptime(conf_inicio.value, '%Y-%m-%d').date()
            end_date = datetime.strptime(conf_fim.value, '%Y-%m-%d').date()
            today = datetime.now().date()
            if start_date <= today <= end_date:
                is_matricula_period = True
        except ValueError:
            pass

    if initial_profile is None:
        initial_profile = {}
    if user:
        initial_profile['claimed_achievements'] = [ca.achievement_id for ca in user.claimed_achievements]

    return await render_template(
        'dashboard.html',
        user=user,
        linked_accounts=linked_accounts,
        active_account_id=session.get('active_account_id'),
        has_completed_onboarding=user.has_completed_onboarding if user else False,
        initial_profile=initial_profile,
        is_matricula_period=is_matricula_period,
    )


# Curso usado no /demo (dado publico da grade; o aluno de demonstracao nao tem vinculo real)
DEMO_CURRICULUM_PROGRAM = (
    'CIÊNCIA DA COMPUTAÇÃO - CAMPUS MACEIÓ - PRESENCIAL - Maceió - BACHARELADO - Regular - Semestral (13216)'
)


async def _curriculum_response(programa: str, matricula):
    try:
        recorte = await asyncio.to_thread(get_store().recorte, programa, matricula)
    except CurriculumUnavailable as e:
        logger.warning(f'Grade curricular indisponivel: {e}')
        return jsonify({'error': 'A grade curricular ainda não está disponível.', 'code': 'unavailable'}), 503
    if recorte is None:
        return jsonify({'error': 'Não encontramos a grade do seu curso.', 'code': 'course_not_found'}), 404
    resp = jsonify(recorte)
    resp.headers['Cache-Control'] = 'private, max-age=3600'
    return resp


@bp.route('/api/curriculum')
async def curriculum():
    """Grade curricular so do curso do aluno (o texto do vinculo vem do painel: 'CURSO - ... (13216)')."""
    if 'user_id' not in session and not session.get('sigaa_state'):
        return jsonify({'error': 'Não autenticado'}), 401
    programa = (request.args.get('program') or '').strip()
    if not programa or len(programa) > 300:
        return jsonify({'error': 'program inválido'}), 400
    return await _curriculum_response(programa, None)


@bp.route('/api/curriculum/demo')
async def curriculum_demo():
    return await _curriculum_response(DEMO_CURRICULUM_PROGRAM, None)


@bp.route('/api/achievements/claim', methods=['POST'])
async def claim_achievement():
    """Persist an achievement claim for the authenticated user."""
    if 'user_id' not in session:
        return jsonify({'error': 'Não autenticado'}), 401

    data = await request.get_json()
    if not data or 'achievement_id' not in data:
        return jsonify({'error': 'achievement_id não fornecido'}), 400

    achievement_id = str(data['achievement_id']).strip()
    if not achievement_id or len(achievement_id) > 50:
        return jsonify({'error': 'achievement_id inválido'}), 400

    stmt = select(ClaimedAchievement).where(
        ClaimedAchievement.user_id == session['user_id'],
        ClaimedAchievement.achievement_id == achievement_id,
    )
    existing = (await g.db_session.execute(stmt)).scalar_one_or_none()
    if existing:
        return jsonify({'success': True, 'message': 'Já reivindicado', 'claimed_at': existing.claimed_at.isoformat()})

    special = SPECIAL_ACHIEVEMENTS.get(achievement_id)
    if special:
        linked_account, _ = await _resolve_linked_account()
        history = (linked_account.get_history() or {}).get('history_raw') if linked_account else None
        state = evaluate_special(special, history)
        label = f'{special.course_code} - {special.course_name}'
        if not state['eligible']:
            return (
                jsonify(
                    {
                        'error': f'Não encontramos sua aprovação em {label} no histórico. '
                        'Atualize o histórico e tente de novo.'
                    }
                ),
                403,
            )
        if state['expired']:
            return (
                jsonify(
                    {
                        'error': f'O prazo para reivindicar terminou em {state["deadline"]:%d/%m/%Y} '
                        f'({special.claim_window_months} meses após a conclusão de {label}).'
                    }
                ),
                403,
            )

    new_claim = ClaimedAchievement(user_id=session['user_id'], achievement_id=achievement_id)
    g.db_session.add(new_claim)
    try:
        await g.db_session.commit()
    except IntegrityError:
        await g.db_session.rollback()
        existing = (await g.db_session.execute(stmt)).scalar_one_or_none()
        return jsonify(
            {
                'success': True,
                'message': 'Já reivindicado',
                'claimed_at': existing.claimed_at.isoformat() if existing else None,
            }
        )

    return jsonify({'success': True, 'claimed_at': new_claim.claimed_at.isoformat() if new_claim.claimed_at else None})


@bp.route('/onboarding')
async def onboarding():
    """Render first-time onboarding flow for authenticated users."""
    if 'user_id' not in session:
        return redirect(url_for('auth.login'))
    async with db_session() as s:
        user = await s.get(User, session['user_id'])
        if not user:
            return redirect(url_for('auth.login'))
        if user.has_completed_onboarding and request.args.get('mode') != 'review':
            return redirect(url_for('dashboard.dashboard'))
    return await render_template('onboarding.html', user=user)


@bp.route('/test_onboarding')
async def test_onboarding():
    return await render_template(
        'dashboard.html',
        user=None,
        linked_accounts=[],
        active_account_id=None,
        has_completed_onboarding=False,
    )


@bp.route('/api/user/complete_onboarding', methods=['POST'])
async def complete_onboarding():
    """Mark onboarding as completed for the authenticated user."""
    user_id = session.get('user_id')
    if not user_id:
        return (jsonify({'error': 'Unauthorized'}), 401)
    user = await g.db_session.get(User, user_id)
    if not user:
        return (jsonify({'error': 'User not found'}), 404)
    user.has_completed_onboarding = True
    await g.db_session.commit()
    return jsonify({'success': True})


@bp.route('/apoio')
async def support():
    return await render_template('support.html')


@bp.route('/privacy')
async def privacy():
    return await render_template('privacy.html')


@bp.route('/demo')
async def demo():
    return await render_template('dashboard.html')


@bp.route('/delete_account', methods=['POST'])
async def delete_account():
    user_id = session.get('user_id')
    if not user_id:
        return redirect(url_for('auth.login'))
    async with db_session() as s:
        user = await s.get(User, user_id)
        if not user:
            session.clear()
            return redirect(url_for('auth.login'))
        await s.delete(user)
        await s.commit()
    session.clear()
    return redirect(url_for('auth.login'))
