import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import time
import traceback

import aiohttp
from quart import Blueprint, Response, g, jsonify, request, session

from app.cache import get as cache_get
from app.cache import set as cache_set
from app.demo_data import get_demo_data
from app.domain.factory import CalculatorFactory
from app.models import LinkedAccount
from app.sigaa_api.enums import InstitutionType
from app.sigaa_gateway import SigaaGateway, SigaaQuestionnaire, SigaaSessionExpired, resolve_sigaa_url

from .helpers import (
    QUESTIONNAIRE_MESSAGE,
    SUPPORTERS_URL,
    _PROFESSOR_TTL,
    _SUPPORTERS_TTL,
    _SYNC_META_TTL,
    _active_student_bonds,
    _clear_sigaa_session,
    _client_ip,
    _data_limiter,
    _enumerate_courses,
    _fire_and_forget,
    _get_gateway,
    _get_single_media,
    _inject_exigencia_medias,
    _inst_type,
    _load_credentials,
    _rate_limited,
    _save_gateway,
    _supporters_cache,
)

stream_bp = Blueprint('stream', __name__)
bp = stream_bp
logger = logging.getLogger(__name__)


def _scrub_active_semester_from_cache(cached_data):
    return cached_data


@bp.route('/api/academic_profile')
async def academic_profile():
    """Return cached or freshly scraped academic profile and grade history."""
    if not session.get('sigaa_state'):
        return (jsonify({'error': 'Unauthorized', 'session_expired': True}), 401)
    retry_after = await _rate_limited(_data_limiter, f'profile:{_client_ip()}')
    if retry_after:
        return (
            jsonify({'error': 'Muitas requisições. Aguarde alguns segundos.', 'retry_after': int(retry_after) + 1}),
            429,
        )

    force_update = request.args.get('force') == 'true'
    active_account_id = session.get('active_account_id')
    linked_account = None
    if active_account_id:
        linked_account = await g.db_session.get(LinkedAccount, active_account_id)

    cache_key = f"{session.get('user_id')}_{session.get('username')}_{session.get('sigaa_inst')}_profile"
    if not force_update:
        cached = await cache_get('profile', cache_key)
        if cached:
            logger.info('Redis cache hit for academic profile')
            return jsonify(_scrub_active_semester_from_cache(cached))

    cached_history_raw = None
    if linked_account:
        try:
            cached_data = linked_account.get_history()
            if cached_data:
                cached_history_raw = cached_data.get('history_raw')
                if not force_update and linked_account.history_updated_at:
                    now_dt = datetime.now(timezone.utc)
                    updated_at = linked_account.history_updated_at
                    if updated_at.tzinfo is None:
                        updated_at = updated_at.replace(tzinfo=timezone.utc)
                    if now_dt - updated_at < timedelta(days=3):
                        return jsonify(_scrub_active_semester_from_cache(cached_data))
        except Exception as e:
            logger.error(f'Cache decryption failed: {e}')

    inst_type = _inst_type()
    gateway = await _get_gateway()
    if gateway is None:
        return (jsonify({'error': 'Unauthorized', 'session_expired': True}), 401)

    try:
        start_time = time.time()
        async with gateway.scope():
            all_bonds = await gateway.get_bonds()
            active_bonds = _active_student_bonds(all_bonds)
            student_bonds = [b for b in all_bonds if b.get('type') == 'student']
            bonds_to_use = active_bonds if active_bonds else student_bonds
            if not bonds_to_use:
                return (jsonify({'error': 'No student bonds found'}), 404)
            try:
                inst_data = await gateway.get_institutional_data(bonds_to_use[0]['bond_id'])
            except Exception as e:
                logger.error(f'Failed to fetch institutional data: {e}')
                inst_data = {'error': str(e), 'traceback': traceback.format_exc()}
            history = await gateway.get_history(bonds_to_use[0]['bond_id'], cached_history=cached_history_raw)
        _save_gateway(gateway)
        duration = time.time() - start_time
        logger.info(f'Historical data fetch took {duration:.2f}s')

        total_grades = []
        best_grade = 0
        best_subject = '-'
        semesters_data = []
        calculator = CalculatorFactory.get_calculator(inst_type)
        for sem, subjects in history.items():
            sem_grades = []
            for subj in subjects:
                try:
                    if subj.get('final_grade') is None:
                        res = calculator.calculate(subj.get('grades', []))
                        subj['final_grade'] = res.average
                        subj['status_dict'] = res.to_dict()
                    else:
                        subj.pop('status_dict', None)
                    logger.info(
                        f"Final grade for '{subj.get('name')}': {subj.get('final_grade')} ({subj.get('status', '')})"
                    )
                except Exception as e:
                    logger.error(f"Failed to calculate history grades for {subj.get('name')}: {e}")
                grade = subj.get('final_grade')
                if grade is not None:
                    sem_grades.append(grade)
                    total_grades.append(grade)
                    if grade > best_grade:
                        best_grade = grade
                        best_subject = subj.get('name')
            sem_avg = sum(sem_grades) / len(sem_grades) if sem_grades else 0
            if sem_grades:
                semesters_data.append({'semester': sem, 'average': round(sem_avg, 2), 'count': len(sem_grades)})

        general_avg = sum(total_grades) / len(total_grades) if total_grades else 0
        if inst_data.get('general_average'):
            general_avg = inst_data.get('general_average')

        final_data = {
            'general_average': round(general_avg, 4),
            'best_subject': best_subject,
            'best_grade': best_grade,
            'semesters': semesters_data,
            'history_raw': history,
        }
        if 'integration_percentage' in inst_data:
            final_data['integration_percentage'] = inst_data['integration_percentage']
        if 'error' in inst_data:
            final_data['inst_error'] = inst_data['error']
            final_data['inst_url'] = inst_data.get('url', '')

        if linked_account:
            try:
                linked_account.set_history(final_data)
                await g.db_session.commit()
            except Exception as e:
                logger.error(f'Cache encryption failed: {e}')
        try:
            await cache_set('profile', cache_key, final_data)
            logger.info('Redis cache set for academic profile')
        except Exception as e:
            logger.error(f'Redis cache set failed: {e}')
        return jsonify(final_data)
    except SigaaQuestionnaire as e:
        logger.warning(f'Profile error - questionnaire: {e}')
        return (jsonify({'error': QUESTIONNAIRE_MESSAGE, 'is_questionnaire': True}), 403)
    except SigaaSessionExpired:
        await _clear_sigaa_session()
        return (jsonify({'error': 'Session expired', 'session_expired': True}), 401)
    except Exception as e:
        logger.error(f'Profile error: {e}')
        return (jsonify({'error': 'Failed to fetch profile'}), 500)


@bp.route('/api/stream_demo')
async def stream_demo():
    async def generate():
        await asyncio.sleep(0.5)
        calculator = CalculatorFactory.get_calculator(InstitutionType.IFAL)
        for msg in get_demo_data():
            if msg['type'] == 'course_data':
                raw = msg['data']
                res = calculator.calculate(raw)
                msg['data'] = {'grades': raw, 'status': res.to_dict()}
            await asyncio.sleep(0.1)
            yield (json.dumps(msg) + '\n')
        yield (json.dumps({'type': 'sync_end'}) + '\n')

    return Response(generate(), mimetype='application/x-ndjson')


@bp.route('/api/update_course/<int:course_id>', methods=['POST'])
async def update_course(course_id):
    gateway = await _get_gateway()
    if gateway is None:
        return Response(
            json.dumps({'error': 'Unauthorized', 'session_expired': True}),
            status=401,
            mimetype='application/json',
        )
    inst_type = _inst_type()
    try:
        async with gateway.scope():
            _, listing = await _enumerate_courses(gateway)
            target = next((item for item in listing if item['id'] == course_id), None)
            if not target:
                return Response(json.dumps({'error': 'Course not found'}), status=404, mimetype='application/json')
            details = await gateway.get_course_details(target['bond_id'], target['course_id'], skip_professor=True)
        _save_gateway(gateway)
        raw_grades = details.get('grades') or []
        freq_data = details.get('frequency')
        calculator = CalculatorFactory.get_calculator(inst_type)
        course_result = calculator.calculate(raw_grades)
        response_data = {'id': course_id, 'data': {'grades': raw_grades, 'status': course_result.to_dict()}}
        if freq_data:
            response_data['frequency'] = freq_data
        return Response(json.dumps(response_data), mimetype='application/json')
    except SigaaQuestionnaire as e:
        logger.warning(f'Single update error - questionnaire: {e}')
        return Response(
            json.dumps({'error': QUESTIONNAIRE_MESSAGE, 'is_questionnaire': True}),
            status=403,
            mimetype='application/json',
        )
    except SigaaSessionExpired:
        await _clear_sigaa_session()
        return Response(
            json.dumps({'error': 'Session expired', 'session_expired': True}),
            status=401,
            mimetype='application/json',
        )
    except Exception as e:
        logger.error(f'Single update error: {e}')
        return Response(json.dumps({'error': 'Internal Server Error'}), status=500, mimetype='application/json')


@bp.route('/api/stream_grades')
async def stream_grades():
    if not session.get('sigaa_state'):
        return Response(
            json.dumps({'error': 'Unauthorized', 'session_expired': True}) + '\n',
            status=401,
            mimetype='application/x-ndjson',
        )
    has_profile = request.args.get('has_profile') == '1'
    skip_ids = [int(x) for x in request.args.get('skip', '').split(',') if x.strip().isdigit()]
    inst_type = _inst_type()
    student_name = session.get('sigaa_name')
    active_account_id = session.get('active_account_id')

    async def _fetch_linked_account():
        if active_account_id:
            return await g.db_session.get(LinkedAccount, active_account_id)
        return None

    count_key = f"{session.get('user_id')}_{session.get('username')}_{session.get('sigaa_inst')}_course_count"
    retry_after, linked_account, expected_count = await asyncio.gather(
        _rate_limited(_data_limiter, f'stream:{_client_ip()}'),
        _fetch_linked_account(),
        cache_get('sync_meta', count_key),
    )
    if retry_after:
        return Response(
            json.dumps({'error': 'Muitas requisições. Aguarde alguns segundos.', 'retry_after': int(retry_after) + 1})
            + '\n',
            status=429,
            mimetype='application/x-ndjson',
        )
    if active_account_id and linked_account is None:
        logger.warning('active_account_id existe na sessão mas não no banco.')

    cached_profile = None
    if linked_account and not has_profile:
        try:
            cached_profile = linked_account.get_history()
        except Exception as e:
            logger.warning(f'Failed to load cached history: {e}')

    credentials = await _load_credentials()
    gateway = SigaaGateway.from_state(session.get('sigaa_state'), credentials)
    if gateway is None:
        return Response(
            json.dumps({'error': 'Unauthorized', 'session_expired': True}) + '\n',
            status=401,
            mimetype='application/x-ndjson',
        )

    async def get_supporters_task():
        now = time.time()
        if _supporters_cache['data'] is not None and now - _supporters_cache['at'] < _SUPPORTERS_TTL:
            return _supporters_cache['data']
        try:
            async with aiohttp.ClientSession() as http_client_session:
                async with http_client_session.get(SUPPORTERS_URL, timeout=3) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        _supporters_cache['data'] = data
                        _supporters_cache['at'] = now
                        return data
        except Exception:
            pass
        return _supporters_cache['data'] or []

    sigaa_inst_val = session.get('sigaa_inst', 'UFAL')
    worker_username = credentials['username'] if credentials else session.get('username')
    worker_password = credentials['password'] if credentials else None
    try:
        worker_url = resolve_sigaa_url(sigaa_inst_val)
    except Exception:
        worker_url = gateway.url

    async def _login_worker_gateway():
        try:
            return await SigaaGateway.login(
                worker_url,
                sigaa_inst_val,
                worker_username,
                worker_password,
                credentials={'username': worker_username, 'password': worker_password},
                keep_session=True,
            )
        except Exception as e:
            logger.error(f'SIGAA: pré-login de worker falhou no stream_grades: {e}')
            return None

    async def async_generate():
        stream_t0 = time.time()
        first_data_logged = []
        supporters_task = asyncio.create_task(get_supporters_task())
        prewarmed = []
        if worker_password:
            try:
                expected = int(expected_count or 0) - len(skip_ids)
            except (TypeError, ValueError):
                expected = 0
            n_pre = min(3, expected) - 1 if expected > 1 else 0
            prewarmed.extend(asyncio.create_task(_login_worker_gateway()) for _ in range(n_pre))
            if n_pre:
                logger.info(f'SIGAA stream: pré-aquecendo {n_pre} workers em paralelo com a enumeração.')
        if cached_profile:
            injected_profile = await _inject_exigencia_medias(sigaa_inst_val, cached_profile)
            yield (json.dumps({'type': 'profile_data', 'data': injected_profile}) + '\n')
            logger.info('SIGAA: Emitted cached history_json for instant UI rendering.')
        try:
            async with gateway.scope():
                all_bonds = await gateway.get_bonds()
                active_bonds = _active_student_bonds(all_bonds)
                student_bonds = [b for b in all_bonds if b.get('type') == 'student']
                bonds_to_use = active_bonds if active_bonds else student_bonds
                supporters = await supporters_task
                registration = bonds_to_use[0].get('registration') if bonds_to_use else None
                is_supporter = bool(registration and str(registration) in {str(s) for s in supporters})
                logger.info(f'SIGAA stream: user_info emitido em {time.time() - stream_t0:.2f}s')
                yield (
                    json.dumps(
                        {
                            'type': 'user_info',
                            'name': student_name,
                            'is_supporter': is_supporter,
                            'program': bonds_to_use[0].get('program') if bonds_to_use else None,
                        }
                    )
                    + '\n'
                )
                if bonds_to_use:
                    calculator = CalculatorFactory.get_calculator(inst_type)
                    _, listing = await _enumerate_courses(gateway, bonds_to_use)
                    _fire_and_forget(cache_set('sync_meta', count_key, len(listing), ttl=_SYNC_META_TTL))
                    yield (json.dumps({'type': 'sync_start', 'total_courses': len(listing)}) + '\n')
                    for item in listing:
                        yield (
                            json.dumps(
                                {
                                    'type': 'course_start',
                                    'id': item['id'],
                                    'name': item['title'],
                                    'obs': item['program'],
                                }
                            )
                            + '\n'
                        )
                    raw_password = worker_password
                    for bond in bonds_to_use:
                        bond_id = bond['bond_id']
                        bond_courses = [item for item in listing if item['bond_id'] == bond_id]
                        pending = []
                        for item in bond_courses:
                            if item['id'] in skip_ids:
                                yield (json.dumps({'type': 'course_skipped', 'id': item['id']}) + '\n')
                            else:
                                pending.append((bond_id, item))
                        if not pending:
                            continue
                        work_queue = asyncio.Queue()
                        for entry in pending:
                            work_queue.put_nowait(entry)
                        out_queue = asyncio.Queue()

                        async def process_item(gw, b_id, item, out_queue=out_queue):
                            c_id = item['id']
                            await out_queue.put({'type': 'course_loading', 'id': c_id, 'step': 'notas'})
                            try:
                                turma_id = item.get('turma_id')
                                cached_prof = None
                                if turma_id:
                                    cached_prof = await cache_get('prof', f'{sigaa_inst_val}:{turma_id}')
                                details = await gw.get_course_details(
                                    b_id,
                                    item['course_id'],
                                    skip_professor=bool(cached_prof),
                                )
                                raw_grades = details.get('grades') or []
                                freq_data = details.get('frequency')
                                course_result = calculator.calculate(raw_grades)
                                prof = cached_prof or details.get('professor')
                                if turma_id and not cached_prof and prof and prof != 'Desconhecido':
                                    _fire_and_forget(
                                        cache_set('prof', f'{sigaa_inst_val}:{turma_id}', prof, ttl=_PROFESSOR_TTL)
                                    )
                                review_name = details.get('review_name') or item['title']
                                exigencia = await _get_single_media(sigaa_inst_val, review_name, prof)
                                result_data = {
                                    'grades': raw_grades,
                                    'status': course_result.to_dict(),
                                    'professor': prof,
                                    'exigencia_media': exigencia,
                                    'review_name': review_name,
                                    'code': details.get('code'),
                                    'turma_id': turma_id,
                                    'schedule_code': item.get('schedule_code'),
                                }
                                await out_queue.put({'type': 'course_data', 'id': c_id, 'data': result_data})
                                if not first_data_logged:
                                    first_data_logged.append(True)
                                    logger.info(
                                        f'SIGAA stream: primeiro course_data emitido em {time.time() - stream_t0:.2f}s'
                                    )
                                await out_queue.put({'type': 'course_loading', 'id': c_id, 'step': 'frequencia'})
                                if freq_data:
                                    await out_queue.put({'type': 'course_frequency', 'id': c_id, 'data': freq_data})
                            except Exception as e:
                                logger.error(
                                    f"SIGAA: Falha ao coletar dados detalhados para a disciplina '{item['title']}' (ID: {c_id}): {e}",
                                    exc_info=True,
                                )
                                empty_result = calculator.calculate([])
                                fallback_data = {'grades': [], 'status': empty_result.to_dict()}
                                await out_queue.put({'type': 'course_data', 'id': c_id, 'data': fallback_data})
                            await out_queue.put({'type': 'course_loading', 'id': c_id, 'step': 'done'})

                        async def consume(gw, work_queue=work_queue):
                            while True:
                                try:
                                    b_id, item = work_queue.get_nowait()
                                except asyncio.QueueEmpty:
                                    break
                                await process_item(gw, b_id, item)

                        async def extra_worker():
                            w_gateway = None
                            try:
                                if prewarmed:
                                    w_gateway = await prewarmed.pop(0)
                                if w_gateway is None:
                                    w_gateway = await SigaaGateway.login(
                                        worker_url,
                                        sigaa_inst_val,
                                        worker_username,
                                        raw_password,
                                        credentials={'username': worker_username, 'password': raw_password},
                                        keep_session=True,
                                    )
                                async with w_gateway.scope():
                                    await consume(w_gateway)
                            except Exception as e:
                                logger.error(
                                    f'SIGAA: Worker adicional falhou no stream_grades (as disciplinas restantes seguem na fila): {e}',
                                    exc_info=True,
                                )
                            finally:
                                if w_gateway is not None:
                                    try:
                                        await w_gateway.logout()
                                    except Exception:
                                        pass
                                    await w_gateway.close()

                        n_extra = min(10, len(pending)) - 1 if raw_password and len(pending) > 1 else 0
                        tasks = [asyncio.create_task(consume(gateway))]
                        tasks.extend(asyncio.create_task(extra_worker()) for _ in range(n_extra))

                        async def waiter(tasks=tasks, out_queue=out_queue):
                            await asyncio.gather(*tasks, return_exceptions=True)
                            await out_queue.put(None)

                        _fire_and_forget(waiter())
                        while True:
                            evt = await out_queue.get()
                            if evt is None:
                                break
                            yield (json.dumps(evt) + '\n')
                yield (json.dumps({'type': 'sync_end'}) + '\n')
        except SigaaQuestionnaire as e:
            logger.warning(f'Stream blocked by questionnaire: {e}')
            yield (json.dumps({'error': QUESTIONNAIRE_MESSAGE, 'is_questionnaire': True}) + '\n')
        except SigaaSessionExpired:
            logger.info('Stream interrompido: sessão do SIGAA expirada.')
            yield (json.dumps({'error': 'Session expired', 'session_expired': True}) + '\n')
        except Exception as e:
            err_msg = str(e)
            logger.error(f'Stream error: {err_msg}')
            if 'Session expired' in err_msg:
                yield (json.dumps({'error': 'Session expired', 'session_expired': True}) + '\n')
            else:
                yield (json.dumps({'error': 'Erro no carregamento dos dados.'}) + '\n')
        finally:
            for leftover in prewarmed:
                try:
                    w_gw = await leftover
                    if w_gw is not None:
                        await w_gw.close()
                except Exception:
                    logger.debug('Falha ao descartar worker pré-aquecido não utilizado.', exc_info=True)

    return Response(async_generate(), mimetype='application/x-ndjson')
