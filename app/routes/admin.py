import logging

from quart import Blueprint, g, jsonify, redirect, render_template, request, session, url_for
from sqlalchemy import distinct, func, select

from app.models import (
    Avaliacao,
    Config,
    Disciplina,
    LinkedAccount,
    Professor,
    User,
)
from app.security import sanitize_for_log

from .helpers import _get_gateway

admin_bp = Blueprint('admin', __name__)
bp = admin_bp
logger = logging.getLogger(__name__)


@bp.route('/admin', methods=['GET', 'POST'])
async def admin():
    if 'user_id' not in session:
        return redirect(url_for('auth.login'))
    user = await g.db_session.get(User, session['user_id'])
    if not user or not user.is_admin:
        return redirect(url_for('dashboard.dashboard'))
    if request.method == 'POST':
        form = await request.form
        inicio = form.get('matricula_inicio')
        fim = form.get('matricula_fim')
        if inicio is not None and fim is not None:
            conf_inicio = (await g.db_session.execute(select(Config).filter_by(key='matricula_inicio'))).scalars().first()
            if not conf_inicio:
                conf_inicio = Config(key='matricula_inicio')
                g.db_session.add(conf_inicio)
            conf_inicio.value = inicio
            conf_fim = (await g.db_session.execute(select(Config).filter_by(key='matricula_fim'))).scalars().first()
            if not conf_fim:
                conf_fim = Config(key='matricula_fim')
                g.db_session.add(conf_fim)
            conf_fim.value = fim
            await g.db_session.commit()

    conf_inicio = (await g.db_session.execute(select(Config).filter_by(key='matricula_inicio'))).scalars().first()
    conf_fim = (await g.db_session.execute(select(Config).filter_by(key='matricula_fim'))).scalars().first()
    configs = {
        'matricula_inicio': conf_inicio.value if conf_inicio else '',
        'matricula_fim': conf_fim.value if conf_fim else '',
    }
    total_users = await g.db_session.scalar(select(func.count()).select_from(User))
    total_linked_accounts = await g.db_session.scalar(select(func.count()).select_from(LinkedAccount))
    users_with_accounts = await g.db_session.scalar(select(func.count(distinct(LinkedAccount.user_id))))
    active_percentage = round(users_with_accounts / total_users * 100 if total_users > 0 else 0, 1)
    avg_accounts = round(total_linked_accounts / users_with_accounts if users_with_accounts > 0 else 0, 1)
    inst_counts = (
        await g.db_session.execute(
            select(LinkedAccount.institution, func.count(LinkedAccount.id)).group_by(LinkedAccount.institution)
        )
    ).all()
    stats = {
        'total_users': total_users,
        'total_linked_accounts': total_linked_accounts,
        'users_with_accounts': users_with_accounts,
        'active_percentage': active_percentage,
        'avg_accounts': avg_accounts,
        'institutions': dict(inst_counts),
    }
    all_users = (await g.db_session.execute(select(User).order_by(User.id.desc()))).scalars().all()
    user_list = []
    for u in all_users:
        accounts = []
        for acc in u.linked_accounts:
            uname = acc.username or ''
            masked_username = uname[:3] + '***' + uname[-2:] if len(uname) > 5 else '***'
            accounts.append(
                {
                    'institution': acc.institution,
                    'username_masked': masked_username,
                    'history_updated': acc.history_updated_at.strftime('%d/%m/%Y %H:%M')
                    if acc.history_updated_at
                    else 'Nunca',
                }
            )
        user_list.append({'id': u.id, 'name': u.name if u.name else 'Usuário Anônimo', 'accounts': accounts})
    return await render_template('admin.html', user=user, stats=stats, user_list=user_list, configs=configs)


@bp.route('/admin/avaliacoes')
async def admin_avaliacoes():
    if 'user_id' not in session:
        return redirect(url_for('auth.login'))
    user = await g.db_session.get(User, session['user_id'])
    if not user or not user.is_admin:
        return redirect(url_for('dashboard.dashboard'))
    stmt = (
        select(Avaliacao, Disciplina, Professor)
        .join(Disciplina, Avaliacao.disciplina_id == Disciplina.id)
        .join(Professor, Avaliacao.professor_id == Professor.id)
        .order_by(Avaliacao.created_at.desc())
    )
    rows = (await g.db_session.execute(stmt)).all()
    disciplina_medias = {}
    for aval, disc, prof in rows:
        key = (disc.id, prof.id)
        if key not in disciplina_medias:
            disciplina_medias[key] = {'notas': [], 'disc_name': disc.name, 'prof_name': prof.name}
        disciplina_medias[key]['notas'].append(aval.nota_exigencia)
    medias_list = []
    lookup_medias = {}
    for (d_id, p_id), data in disciplina_medias.items():
        notas = data['notas']
        media = round(sum(notas) / len(notas), 1)
        lookup_medias[d_id, p_id] = media
        medias_list.append(
            {
                'disciplina': data['disc_name'],
                'professor': data['prof_name'],
                'media': media,
                'quantidade': len(notas),
            }
        )
    medias_list.sort(key=lambda x: (x['disciplina'], x['professor']))
    avaliacoes = [
        {
            'id': aval.id,
            'disciplina': disc.name,
            'professor': prof.name,
            'nota': aval.nota_exigencia,
            'media_disciplina': lookup_medias[disc.id, prof.id],
            'data': aval.created_at.strftime('%d/%m/%Y %H:%M') if aval.created_at else '',
        }
        for aval, disc, prof in rows
    ]
    return await render_template('admin_avaliacoes.html', user=user, avaliacoes=avaliacoes, medias_list=medias_list)


@bp.route('/dev/force_history_all_bonds')
async def dev_force_history_all_bonds():
    """Force-refresh cached history across all student bonds for the active admin account."""
    user_id = session.get('user_id')
    if not user_id:
        return (jsonify({'error': 'Unauthorized'}), 401)
    requester = await g.db_session.get(User, user_id)
    if not requester or not requester.is_admin:
        return (jsonify({'error': 'Forbidden'}), 403)
    gateway = await _get_gateway()
    if not gateway:
        return jsonify({'error': 'Sessão do SIGAA não encontrada'})
    active_account_id = session.get('active_account_id')
    if not active_account_id:
        return jsonify({'error': 'Nenhuma conta vinculada ativa'})
    linked_account = await g.db_session.get(LinkedAccount, active_account_id)
    if not linked_account:
        return jsonify({'error': 'Conta não encontrada'})
    try:
        async with gateway.scope():
            if hasattr(gateway._backend, '_sigaa') and gateway._backend._sigaa:
                sigaa_client = gateway._backend._sigaa
                account_obj = gateway._backend._account
                bond_page = await sigaa_client.session.get('/sigaa/escolhaVinculo.do?dispatch=listar')
                account_obj.active_bonds = []
                account_obj.inactive_bonds = []
                account_obj._parse_bond_page(bond_page)

            all_bonds = await gateway.get_bonds()
            student_bonds = [b for b in all_bonds if b.get('type') == 'student']
            history_merged = {}
            for bond in student_bonds:
                try:
                    bond_hist = await gateway.get_history(bond['bond_id'])
                    if bond_hist:
                        for sem, subjects in bond_hist.items():
                            history_merged.setdefault(sem, []).extend(subjects)
                except Exception as e:
                    logger.error(f'Erro ao buscar historico do bond: {e}')
            cached_profile = linked_account.get_history() or {}
            cached_profile['history_raw'] = history_merged
            linked_account.set_history(cached_profile)
            await g.db_session.commit()

            return jsonify(
                {
                    'success': True,
                    'msg': f'Histórico de {len(student_bonds)} vínculos foi forçado no cache!',
                    'total_semesters': len(history_merged),
                }
            )
    except Exception as e:
        logger.error(f'Erro em force_history_all_bonds: {sanitize_for_log(e)}')
        return (jsonify({'error': 'Erro ao forçar o histórico.'}), 500)
