import logging

from quart import Blueprint, g, jsonify, request, session
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.extensions import db_session
from app.models import (
    Avaliacao,
    Disciplina,
    MediaExigencia,
    Professor,
    User,
    VotoControle,
    compute_vote_hash,
)

from .helpers import (
    _MAX_REVIEWS_PER_REQUEST,
    _MIN_VOTES_TO_SHOW_COUNT,
    _parse_nota,
    _parse_review_name,
    _resolve_linked_account,
)

avaliacoes_bp = Blueprint('avaliacoes', __name__)
bp = avaliacoes_bp
logger = logging.getLogger(__name__)


@bp.route('/api/avaliacoes/pendentes', methods=['GET'])
async def avaliacoes_pendentes():
    linked_account, user_id = await _resolve_linked_account()
    if user_id is None:
        return (jsonify({'error': 'Unauthorized'}), 401)
    user = await g.db_session.get(User, user_id)
    if not user:
        return (jsonify({'error': 'User not found'}), 404)
    skipped = user.skipped_review_semesters or ''
    skipped_list = [s.strip() for s in skipped.split(',') if s.strip()]
    cached_profile = linked_account.get_history() if linked_account else None
    if not cached_profile:
        return (jsonify({'pendentes': [], 'current_semester': None, 'skipped_semesters': skipped_list}), 200)
    history_raw = cached_profile.get('history_raw', {})
    pares = set()
    for classes in history_raw.values():
        for cls in classes:
            status = cls.get('status', '')
            if status not in ['Matriculado', 'Cursando', 'Indefinido']:
                c_name = (cls.get('name') or '').strip()
                p_name = (cls.get('professor') or '').strip().upper()
                if c_name and p_name and p_name != 'DESCONHECIDO':
                    pares.add((c_name, p_name))
    current_semester = sorted(history_raw.keys())[-1] if history_raw else None
    if not pares:
        return jsonify({'pendentes': [], 'current_semester': current_semester, 'skipped_semesters': skipped_list})
    institution = linked_account.institution
    course_names = {c for c, _ in pares}
    prof_names = {p for _, p in pares}
    result_d = await g.db_session.execute(
        select(Disciplina).filter(Disciplina.institution == institution, Disciplina.name.in_(course_names))
    )
    disciplina_by_name = {d.name: d.id for d in result_d.scalars().all()}
    result_p = await g.db_session.execute(
        select(Professor).filter(Professor.institution == institution, Professor.name.in_(prof_names))
    )
    professor_by_name = {p.name: p.id for p in result_p.scalars().all()}
    hash_by_pair = {
        (c_name, p_name): compute_vote_hash(
            linked_account.id,
            disciplina_by_name[c_name],
            professor_by_name[p_name],
        )
        for c_name, p_name in pares
        if c_name in disciplina_by_name and p_name in professor_by_name
    }
    votados = set()
    if hash_by_pair:
        result_v = await g.db_session.execute(
            select(VotoControle.hash_voto).filter(VotoControle.hash_voto.in_(hash_by_pair.values()))
        )
        hashes_existentes = set(result_v.scalars().all())
        votados = {pair for pair, h in hash_by_pair.items() if h in hashes_existentes}
    pendentes = [{'disciplina': c, 'professor': p} for c, p in pares if (c, p) not in votados]
    return jsonify({'pendentes': pendentes, 'current_semester': current_semester, 'skipped_semesters': skipped_list})


@bp.route('/api/avaliacoes/skip', methods=['POST'])
async def skip_avaliacoes():
    user_id = session.get('user_id')
    if not user_id:
        return (jsonify({'error': 'Unauthorized'}), 401)
    data = await request.get_json() or {}
    semester = data.get('semester')
    if not semester:
        return (jsonify({'error': 'Semester is required'}), 400)
    async with db_session() as s:
        user = await s.get(User, user_id)
        if not user:
            return (jsonify({'error': 'User not found'}), 404)
        skipped = user.skipped_review_semesters or ''
        skipped_list = [sem.strip() for sem in skipped.split(',') if sem.strip()]
        if semester not in skipped_list:
            skipped_list.append(semester)
            user.skipped_review_semesters = ','.join(skipped_list)
            await s.commit()
    return jsonify({'status': 'success', 'skipped_semesters': skipped_list})


@bp.route('/api/avaliacoes/submeter', methods=['POST'])
async def avaliacoes_submeter():
    linked_account, user_id = await _resolve_linked_account()
    if user_id is None and linked_account is None:
        return (jsonify({'error': 'Unauthorized'}), 401)
    if not linked_account:
        return (jsonify({'error': 'No linked account'}), 400)
    data = await request.get_json()
    if not data:
        return (jsonify({'error': 'Invalid payload'}), 400)
    itens = data.get('itens', [])
    if not isinstance(itens, list):
        return (jsonify({'error': 'Invalid payload'}), 400)
    if len(itens) > _MAX_REVIEWS_PER_REQUEST:
        return (jsonify({'error': 'Too many reviews in a single request'}), 400)

    institution = linked_account.institution
    aluno_ref = linked_account.user_id or linked_account.id
    parsed = []
    for item in itens:
        if not isinstance(item, dict):
            continue
        disciplina_nome = _parse_review_name(item.get('disciplina'))
        professor_nome = _parse_review_name(item.get('professor'))
        if not disciplina_nome or not professor_nome:
            continue
        professor_nome = professor_nome.upper()
        recusado = bool(item.get('recusado', False))
        ok, nota = _parse_nota(item.get('nota') or item.get('nota_exigencia'))
        if not ok:
            return (jsonify({'error': 'Nota inválida: use um valor inteiro entre 1 e 5.'}), 400)
        if not recusado and nota is None:
            continue
        parsed.append((disciplina_nome, professor_nome, recusado, nota))
    if not parsed:
        return jsonify({'status': 'success'})

    try:
        disciplina_names = {d for d, p, r, n in parsed}
        professor_names = {p for d, p, r, n in parsed}
        result_d = await g.db_session.execute(
            select(Disciplina).filter(Disciplina.institution == institution, Disciplina.name.in_(disciplina_names))
        )
        disciplina_by_name = {d.name: d for d in result_d.scalars().all()}
        result_p = await g.db_session.execute(
            select(Professor).filter(Professor.institution == institution, Professor.name.in_(professor_names))
        )
        professor_by_name = {p.name: p for p in result_p.scalars().all()}
        for name in disciplina_names - disciplina_by_name.keys():
            d = Disciplina(institution=institution, name=name)
            g.db_session.add(d)
            disciplina_by_name[name] = d
        for name in professor_names - professor_by_name.keys():
            p = Professor(institution=institution, name=name)
            g.db_session.add(p)
            professor_by_name[name] = p
        if disciplina_by_name or professor_by_name:
            await g.db_session.flush()

        hashes = []
        for disciplina_nome, professor_nome, recusado, nota in parsed:
            d_id = disciplina_by_name[disciplina_nome].id
            p_id = professor_by_name[professor_nome].id
            hashes.append((compute_vote_hash(aluno_ref, d_id, p_id), d_id, p_id, recusado, nota))
        result_v = await g.db_session.execute(
            select(VotoControle).filter(VotoControle.hash_voto.in_({h for h, *_ in hashes}))
        )
        ja_votados = {v.hash_voto: v for v in result_v.scalars().all()}
        novos = set()
        affected_pairs = set()
        for hash_voto, d_id, p_id, recusado, nota in hashes:
            existing = ja_votados.get(hash_voto)
            if existing and existing.voto_computado:
                continue
            if hash_voto in novos:
                continue
            novos.add(hash_voto)
            if existing and not existing.voto_computado and not recusado:
                existing.voto_computado = True
                g.db_session.add(Avaliacao(disciplina_id=d_id, professor_id=p_id, nota_exigencia=nota))
                affected_pairs.add((d_id, p_id))
            elif not existing:
                if recusado:
                    g.db_session.add(VotoControle(hash_voto=hash_voto, voto_computado=False))
                else:
                    g.db_session.add(Avaliacao(disciplina_id=d_id, professor_id=p_id, nota_exigencia=nota))
                    g.db_session.add(VotoControle(hash_voto=hash_voto, voto_computado=True))
                    affected_pairs.add((d_id, p_id))
        await g.db_session.commit()
        logger.info(f'Submeter commit OK. Affected pairs: {affected_pairs}')
        if affected_pairs:
            for d_id, p_id in affected_pairs:
                aggs = await g.db_session.execute(
                    select(
                        func.avg(Avaliacao.nota_exigencia).label('media'),
                        func.count(Avaliacao.id).label('total'),
                    ).filter_by(disciplina_id=d_id, professor_id=p_id)
                )
                r = aggs.first()
                if r and r.total > 0:
                    media_val = float(r.media)
                    total_val = r.total
                    existing = await g.db_session.execute(
                        select(MediaExigencia).filter_by(disciplina_id=d_id, professor_id=p_id)
                    )
                    m_row = existing.scalars().first()
                    if m_row:
                        m_row.media_exigencia = media_val
                        m_row.total_votos = total_val
                    else:
                        g.db_session.add(
                            MediaExigencia(
                                disciplina_id=d_id,
                                professor_id=p_id,
                                media_exigencia=media_val,
                                total_votos=total_val,
                            )
                        )
            await g.db_session.commit()
        return jsonify({'status': 'success'})
    except IntegrityError:
        await g.db_session.rollback()
        return jsonify({'status': 'success'})
    except Exception as e:
        await g.db_session.rollback()
        logger.error(f'Failed to submit reviews: {e}')
        return (jsonify({'error': 'Database error'}), 500)


@bp.route('/api/avaliacoes/media', methods=['GET'])
async def avaliacoes_media():
    linked_account, user_id = await _resolve_linked_account()
    if user_id is None and linked_account is None:
        return (jsonify({'error': 'Unauthorized'}), 401)
    if not linked_account:
        return (jsonify({'error': 'No linked account'}), 400)
    disciplina_nome = _parse_review_name(request.args.get('disciplina'))
    professor_nome = _parse_review_name(request.args.get('professor'))
    if not disciplina_nome or not professor_nome:
        return jsonify({'average': None, 'count': None})
    professor_nome = professor_nome.upper()
    institution = linked_account.institution
    user_voted = False
    result = await g.db_session.execute(
        select(MediaExigencia.media_exigencia, MediaExigencia.total_votos, Disciplina.id, Professor.id)
        .join(Disciplina, MediaExigencia.disciplina_id == Disciplina.id)
        .join(Professor, MediaExigencia.professor_id == Professor.id)
        .filter(
            Disciplina.institution == institution,
            Disciplina.name == disciplina_nome,
            Professor.name == professor_nome,
        )
    )
    row = result.first()
    if row:
        avg, count, d_id, p_id = row
        v_hash = compute_vote_hash(linked_account.id, d_id, p_id)
        vc = await g.db_session.execute(select(VotoControle.voto_computado).filter_by(hash_voto=v_hash))
        if vc.scalars().first() is True:
            user_voted = True
    else:
        avg, count = (None, 0)
        d_id = (
            await g.db_session.execute(select(Disciplina.id).filter_by(institution=institution, name=disciplina_nome))
        ).scalars().first()
        p_id = (
            await g.db_session.execute(select(Professor.id).filter_by(institution=institution, name=professor_nome))
        ).scalars().first()
        if d_id and p_id:
            v_hash = compute_vote_hash(linked_account.id, d_id, p_id)
            vc = await g.db_session.execute(select(VotoControle.voto_computado).filter_by(hash_voto=v_hash))
            if vc.scalars().first() is True:
                user_voted = True
    return jsonify(
        {
            'average': round(float(avg), 1) if avg is not None and count >= 1 else None,
            'count': count if count >= _MIN_VOTES_TO_SHOW_COUNT else None,
            'user_voted': user_voted,
        }
    )


@bp.route('/api/avaliacoes/medias_lote', methods=['POST'])
async def avaliacoes_medias_lote():
    linked_account, user_id = await _resolve_linked_account()
    if user_id is None and linked_account is None:
        return (jsonify({'error': 'Unauthorized'}), 401)
    if not linked_account:
        return (jsonify({'error': 'No linked account'}), 400)
    data = await request.get_json() or {}
    pares = data.get('pares', [])
    if not pares:
        return jsonify({})
    institution = linked_account.institution
    c_names = {p.get('disciplina') for p in pares if p.get('disciplina')}
    p_names_upper = {p.get('professor').upper() for p in pares if p.get('professor')}
    if not c_names or not p_names_upper:
        return jsonify({})
    result = await g.db_session.execute(
        select(Disciplina.name, Professor.name, MediaExigencia.media_exigencia)
        .select_from(MediaExigencia)
        .join(Disciplina, MediaExigencia.disciplina_id == Disciplina.id)
        .join(Professor, MediaExigencia.professor_id == Professor.id)
        .filter(
            Disciplina.institution == institution,
            Disciplina.name.in_(c_names),
            Professor.name.in_(p_names_upper),
        )
    )
    rows = result.all()
    upper_to_orig_p = {p.get('professor').upper(): p.get('professor') for p in pares if p.get('professor')}
    medias = {f"{p.get('disciplina')}|{p.get('professor')}": None for p in pares if p.get('disciplina') and p.get('professor')}
    for d_name, p_name_upper, avg in rows:
        orig_p_name = upper_to_orig_p.get(p_name_upper)
        if orig_p_name and avg is not None:
            medias[f'{d_name}|{orig_p_name}'] = round(float(avg), 1)

    result_pairs = await g.db_session.execute(
        select(Disciplina.id, Disciplina.name, Professor.id, Professor.name)
        .join(Professor, Professor.name.in_(p_names_upper))
        .filter(
            Disciplina.institution == institution,
            Disciplina.name.in_(c_names),
            Professor.institution == institution,
        )
    )
    hash_to_orig_key = {}
    for d_id, d_name, p_id, p_name_upper in result_pairs.all():
        orig_p_name = upper_to_orig_p.get(p_name_upper)
        if orig_p_name:
            h = compute_vote_hash(linked_account.id, d_id, p_id)
            hash_to_orig_key[h] = f'{d_name}|{orig_p_name}'
    user_voted_dict = {
        f"{p.get('disciplina')}|{p.get('professor')}": False
        for p in pares
        if p.get('disciplina') and p.get('professor')
    }
    if hash_to_orig_key:
        result_votes = await g.db_session.execute(
            select(VotoControle.hash_voto).filter(
                VotoControle.hash_voto.in_(hash_to_orig_key.keys()),
                VotoControle.voto_computado == True,
            )
        )
        for h in result_votes.scalars().all():
            if h in hash_to_orig_key:
                user_voted_dict[hash_to_orig_key[h]] = True
    return jsonify({'averages': medias, 'user_voted': user_voted_dict})
