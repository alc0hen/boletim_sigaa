import logging
import os
import unicodedata

from quart import Blueprint, g, jsonify, request, session
from sqlalchemy import func, or_, select

from app.models import Disciplina, MediaExigencia, Professor
from app.security import is_dev_emulation, sanitize_for_log
from app.sigaa_api.enrollment_parser import parse_confirmation_result, parse_enrollment_page
from app.sigaa_gateway import SigaaQuestionnaire, SigaaSessionExpired

from .helpers import QUESTIONNAIRE_MESSAGE, _active_student_bonds, _clear_sigaa_session, _get_gateway, _save_gateway

matricula_bp = Blueprint('matricula', __name__)
bp = matricula_bp
logger = logging.getLogger(__name__)


def _extract_discipline_name(full_name: str) -> str:
    if ' - ' in full_name:
        return full_name.split(' - ', 1)[1].strip()
    return full_name.strip()


def _normalize_teacher_tokens(name: str) -> set[str]:
    normalized = unicodedata.normalize('NFD', name).encode('ascii', 'ignore').decode('utf-8')
    return {w for w in normalized.upper().split() if len(w) > 2}


async def _inject_medias_into_levels(levels, institution):
    """Enrich enrollment levels and classes with stored exigência averages."""
    if not levels or not institution:
        return levels

    all_disc_names = {
        disc['name']
        for lvl in levels
        for disc in lvl.get('disciplines', [])
        if disc.get('name')
    }
    if not all_disc_names:
        return levels

    like_conditions = [Disciplina.name.like(f'% - {name}') for name in all_disc_names]
    like_conditions.extend(Disciplina.name == name for name in all_disc_names)

    stmt = (
        select(
            Disciplina.name,
            func.avg(MediaExigencia.media_exigencia).label('media_global'),
        )
        .join(MediaExigencia, Disciplina.id == MediaExigencia.disciplina_id)
        .filter(Disciplina.institution == institution, or_(*like_conditions))
        .group_by(Disciplina.name)
    )
    res = await g.db_session.execute(stmt)

    disc_avgs_raw = {}
    for row in res.all():
        if row.media_global is not None:
            short = _extract_discipline_name(row.name)
            disc_avgs_raw.setdefault(short, []).append(float(row.media_global))
    disc_avgs = {k: round(sum(v) / len(v), 1) for k, v in disc_avgs_raw.items()}

    stmt_prof = (
        select(
            Disciplina.name,
            Professor.name.label('prof_name'),
            func.avg(MediaExigencia.media_exigencia).label('media_prof'),
        )
        .join(MediaExigencia, Disciplina.id == MediaExigencia.disciplina_id)
        .join(Professor, Professor.id == MediaExigencia.professor_id)
        .filter(Disciplina.institution == institution, or_(*like_conditions))
        .group_by(Disciplina.name, Professor.name)
    )
    res_prof = await g.db_session.execute(stmt_prof)

    prof_avgs_raw = {}
    for row in res_prof.all():
        if row.media_prof is not None:
            short_d = _extract_discipline_name(row.name).strip().upper()
            p_clean = row.prof_name.strip().upper()
            prof_avgs_raw.setdefault((short_d, p_clean), []).append(float(row.media_prof))
    prof_avgs = {k: round(sum(v) / len(v), 1) for k, v in prof_avgs_raw.items()}

    for lvl in levels:
        for disc in lvl.get('disciplines', []):
            d_name = disc.get('name')
            d_clean = d_name.strip().upper() if d_name else ''
            if d_name in disc_avgs:
                disc['media'] = disc_avgs[d_name]
            for cls in disc.get('classes', []):
                p_name = cls.get('teacher')
                if not (d_clean and p_name and p_name != 'A definir'):
                    continue
                p_clean = p_name.strip().upper()
                key = (d_clean, p_clean)
                if key in prof_avgs:
                    cls['media'] = prof_avgs[key]
                    continue
                p_set = _normalize_teacher_tokens(p_clean)
                for (db_d, db_p), avg in prof_avgs.items():
                    if db_d != d_clean:
                        continue
                    db_set = _normalize_teacher_tokens(db_p)
                    if p_set.issubset(db_set) or db_set.issubset(p_set) or len(p_set.intersection(db_set)) >= 2:
                        cls['media'] = avg
                        break

    return levels


@bp.route('/api/matricula/status')
async def api_matricula_status():
    """Return available enrollment disciplines and classes for the active student bond."""
    if not session.get('sigaa_state'):
        return (jsonify({'error': 'Unauthorized', 'session_expired': True}), 401)

    institution = session.get('sigaa_inst') or 'UFAL'
    if is_dev_emulation():
        try:
            app_dir = os.path.dirname(os.path.dirname(__file__))
            ufal_dir = os.path.join(app_dir, 'sigaa_api', 'paginas_sigaa', 'UFAL')
            with open(os.path.join(ufal_dir, 'matricula', 'selecao_turmas.html'), 'r', encoding='utf-8') as f:
                selecao_body = f.read()
            levels = parse_enrollment_page(selecao_body)
            session['mock_view_state'] = 'mock_view_state_123'
            levels = await _inject_medias_into_levels(levels, institution)
            return jsonify({'is_dev': True, 'levels': levels, 'view_state': 'mock_view_state_123', 'status': 'success'})
        except Exception as e:
            logger.error(f'Error loading mock matricula: {sanitize_for_log(e)}')
            return (jsonify({'error': 'Erro na emulação.'}), 500)

    gateway = await _get_gateway()
    if gateway is None:
        return (jsonify({'error': 'Unauthorized', 'session_expired': True}), 401)

    try:
        async with gateway.scope():
            bonds = _active_student_bonds(await gateway.get_bonds())
            if not bonds:
                return (jsonify({'error': 'No active bonds'}), 404)
            bond_id = bonds[0]['bond_id']
            result = await gateway.get_enrollment(bond_id)
        session['sigaa_enrollment_bond'] = bond_id
        _save_gateway(gateway)
        levels = await _inject_medias_into_levels(result.get('levels', []), institution)
        return jsonify({'is_dev': False, 'levels': levels, 'view_state': result.get('view_state'), 'status': 'success'})
    except SigaaSessionExpired:
        await _clear_sigaa_session()
        return (jsonify({'error': 'Session expired', 'session_expired': True}), 401)
    except SigaaQuestionnaire:
        return (jsonify({'error': QUESTIONNAIRE_MESSAGE, 'is_questionnaire': True}), 403)
    except Exception as e:
        logger.error(f'Error loading live matricula: {sanitize_for_log(e)}')
        return (jsonify({'error': 'Erro ao acessar o SIGAA. Tente novamente.'}), 500)


@bp.route('/api/matricula/submit', methods=['POST'])
async def api_matricula_submit():
    """Submit selected enrollment class IDs and return confirmation step payload."""
    if not session.get('sigaa_state'):
        return (jsonify({'error': 'Unauthorized', 'session_expired': True}), 401)

    data = await request.get_json() or {}
    selected_class_ids = data.get('selected_class_ids', [])
    if not selected_class_ids:
        return (jsonify({'error': 'Nenhuma turma selecionada'}), 400)

    if is_dev_emulation():
        try:
            project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
            confirm_path = os.path.join(project_root, 'tests', 'confirm_page_debug.html')
            with open(confirm_path, 'r', encoding='utf-8') as f:
                confirm_body = f.read()
            session['mock_confirm_page_body'] = confirm_body
            session['mock_confirm_view_state'] = 'mock_confirm_view_state_456'
            return jsonify({'is_dev': True, 'html': confirm_body, 'view_state': 'mock_confirm_view_state_456', 'status': 'success'})
        except Exception as e:
            logger.error(f'Error submitting mock matricula: {sanitize_for_log(e)}')
            return (jsonify({'error': 'Erro na emulação.'}), 500)

    gateway = await _get_gateway()
    bond_id = session.get('sigaa_enrollment_bond')
    if gateway is None:
        return (jsonify({'error': 'Unauthorized', 'session_expired': True}), 401)
    if not bond_id:
        return (jsonify({'error': 'Consulte as turmas disponíveis antes de submeter.'}), 409)

    try:
        res = await gateway.submit_enrollment(bond_id, selected_class_ids)
        _save_gateway(gateway)
        return jsonify({'is_dev': False, 'html': res.get('html'), 'view_state': res.get('view_state'), 'status': 'success'})
    except SigaaSessionExpired:
        await _clear_sigaa_session()
        return (jsonify({'error': 'Session expired', 'session_expired': True}), 401)
    except Exception as e:
        logger.error(f'Error submitting live matricula: {sanitize_for_log(e)}')
        return (jsonify({'error': 'Erro ao submeter a matrícula ao SIGAA.'}), 500)


@bp.route('/api/matricula/confirm', methods=['POST'])
async def api_matricula_confirm():
    """Confirm enrollment submission using the user's SIGAA password."""
    if not session.get('sigaa_state'):
        return (jsonify({'error': 'Unauthorized', 'session_expired': True}), 401)

    is_dev = is_dev_emulation()
    data = await request.get_json() or {}
    password = data.get('password')
    if not password and not is_dev:
        return (jsonify({'error': 'Senha é obrigatória para confirmação'}), 400)

    if is_dev:
        if password == 'erro':
            return (jsonify({'status': 'error', 'message': 'Senha incorreta ou erro de pré-requisitos no SIGAA.'}), 400)
        return jsonify({'status': 'success', 'message': 'Matrícula realizada com sucesso! (Emulado)'})

    gateway = await _get_gateway()
    bond_id = session.get('sigaa_enrollment_bond')
    if gateway is None:
        return (jsonify({'error': 'Unauthorized', 'session_expired': True}), 401)
    if not bond_id:
        return (jsonify({'error': 'Sessão inválida ou expirada'}), 400)

    try:
        res = await gateway.confirm_enrollment(bond_id, password)
        _save_gateway(gateway)
        html = res.get('html') or ''
        ok, msg = parse_confirmation_result(html)
        if not ok:
            return (jsonify({'status': 'error', 'message': msg}), 400)
        return jsonify({'status': 'success', 'message': 'Matrícula gravada com sucesso no SIGAA!'})
    except SigaaSessionExpired:
        await _clear_sigaa_session()
        return (jsonify({'error': 'Session expired', 'session_expired': True}), 401)
    except Exception as e:
        logger.error(f'Error finalizing live matricula: {sanitize_for_log(e)}')
        return (jsonify({'error': 'Erro ao confirmar a matrícula no SIGAA.'}), 500)
