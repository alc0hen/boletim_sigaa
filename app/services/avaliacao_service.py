from sqlalchemy import select, func, or_
from app.models import MediaExigencia, Disciplina, Professor
from quart import g

def _extract_name(full_name: str) -> str:
    if ' - ' in full_name:
        return full_name.split(' - ', 1)[1].strip()
    return full_name.strip()

async def get_medias_for_levels(levels: list, institution: str) -> list:
    if not levels or not institution:
        return levels

    all_disc_names = set()
    for lvl in levels:
        for disc in lvl.get('disciplines', []):
            if disc.get('name'):
                all_disc_names.add(disc['name'])

    if not all_disc_names:
        return levels

    # Optimize query by fetching all disciplines for the institution and filtering in-memory
    # since string manipulation and OR clauses in SQL can be extremely slow
    stmt = select(
        Disciplina.id,
        Disciplina.name
    ).filter(Disciplina.institution == institution)
    
    res = await g.db_session.execute(stmt)
    disciplinas = res.all()

    # Create mapping of extracted name -> list of discipline IDs
    # This allows us to quickly find all IDs for a given short name
    name_to_ids = {}
    for d in disciplinas:
        short = _extract_name(d.name)
        if short in all_disc_names:
            name_to_ids.setdefault(short, []).append(d.id)
            
    # Also handle exact matches if they don't have codes
    for d in disciplinas:
        if d.name in all_disc_names:
            name_to_ids.setdefault(d.name, []).append(d.id)

    # Flatten the matching IDs to use in an IN clause
    matching_ids = []
    for ids in name_to_ids.values():
        matching_ids.extend(ids)

    disc_avgs = {}
    prof_avgs = {}

    if matching_ids:
        # Global averages for the matched disciplines
        stmt_avg = select(
            MediaExigencia.disciplina_id,
            func.avg(MediaExigencia.media_exigencia).label('media_global')
        ).filter(
            MediaExigencia.disciplina_id.in_(matching_ids)
        ).group_by(MediaExigencia.disciplina_id)
        
        res_avg = await g.db_session.execute(stmt_avg)
        
        # Map back from disciplina_id to short name to aggregate
        id_to_short = {}
        for short, ids in name_to_ids.items():
            for i in ids:
                id_to_short[i] = short
                
        disc_avgs_raw = {}
        for row in res_avg.all():
            if row.media_global is not None:
                short = id_to_short.get(row.disciplina_id)
                if short:
                    disc_avgs_raw.setdefault(short, []).append(float(row.media_global))
                    
        disc_avgs = {k: round(sum(v)/len(v), 1) for k, v in disc_avgs_raw.items()}

        # Professor specific averages for the matched disciplines
        stmt_prof = select(
            MediaExigencia.disciplina_id,
            Professor.name.label('prof_name'),
            func.avg(MediaExigencia.media_exigencia).label('media_prof')
        ).join(
            Professor, MediaExigencia.professor_id == Professor.id
        ).filter(
            MediaExigencia.disciplina_id.in_(matching_ids)
        ).group_by(MediaExigencia.disciplina_id, Professor.name)
        
        res_prof = await g.db_session.execute(stmt_prof)
        
        for row in res_prof.all():
            if row.media_prof is not None:
                short = id_to_short.get(row.disciplina_id)
                if short:
                    pname = row.prof_name.upper()
                    if short not in prof_avgs:
                        prof_avgs[short] = {}
                    prof_avgs[short].setdefault(pname, []).append(float(row.media_prof))
                    
        # Average the averages if multiple IDs match the same short name and professor
        for short, profs in prof_avgs.items():
            for pname, avgs in profs.items():
                prof_avgs[short][pname] = round(sum(avgs)/len(avgs), 1)

    # Inject back into levels
    for lvl in levels:
        for disc in lvl.get('disciplines', []):
            name = disc.get('name')
            if not name:
                continue
                
            disc['media_global'] = disc_avgs.get(name)
            
            for cls in disc.get('classes', []):
                teacher = cls.get('teacher')
                if teacher and teacher != 'A definir':
                    t_upper = teacher.upper()
                    if name in prof_avgs and t_upper in prof_avgs[name]:
                        cls['media_professor'] = prof_avgs[name][t_upper]
                    else:
                        cls['media_professor'] = None
                        
    return levels
