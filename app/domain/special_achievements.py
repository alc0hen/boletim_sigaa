"""Conquistas atreladas a uma disciplina especifica, com prazo para reivindicar.

A decisao e do servidor (o front so reproduz a mesma regra para exibir o botao), porque
o prazo nao pode depender do navegador do aluno.

Data de conclusao: o historico do SIGAA so informa o semestre (ex.: "2025.1"), nao o dia.
Usamos o fim aproximado do semestre letivo:
  X.1 -> 31 de julho de X
  X.2 -> 31 de janeiro de X+1
A regra espelhada no front esta em dashboard.js (SPECIAL_SEMESTER_END). Mude os dois juntos.
"""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, Optional


@dataclass(frozen=True)
class SpecialAchievement:
    id: str
    course_code: str
    course_name: str
    claim_window_months: int = 3


GUERRILHEIRO_DE_ELITE = SpecialAchievement(
    id='guerrilheiro_de_elite',
    course_code='ENFM067',
    course_name='ANATOMIA 1',
    claim_window_months=3,
)

SPECIAL_ACHIEVEMENTS: Dict[str, SpecialAchievement] = {
    GUERRILHEIRO_DE_ELITE.id: GUERRILHEIRO_DE_ELITE,
}

_SEMESTER_RE = re.compile(r'^(\d{4})\.(\d)$')


def semester_end(semester: str) -> Optional[date]:
    m = _SEMESTER_RE.match((semester or '').strip())
    if not m:
        return None
    year, term = int(m.group(1)), m.group(2)
    if term == '1':
        return date(year, 7, 31)
    if term == '2':
        return date(year + 1, 1, 31)
    return date(year, 12, 31)


def add_months(d: date, months: int) -> date:
    idx = d.year * 12 + (d.month - 1) + months
    year, month = divmod(idx, 12)
    month += 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def _norm(text: Optional[str]) -> str:
    return re.sub(r'\s+', ' ', (text or '').strip().upper())


def _matches_course(spec: SpecialAchievement, cls: Dict[str, Any]) -> bool:
    """O codigo pode vir em `name` (titulo da linha), `code` ou `review_name` ("COMP359 - NOME").

    Sem codigo em nenhum campo, so vale o nome exato, nunca "contem"."""
    campos = [_norm(cls.get(k)) for k in ('name', 'code', 'review_name')]
    campos = [c for c in campos if c]
    if any(spec.course_code in c for c in campos):
        return True
    has_any_code = any(re.match(r'^[A-Z]{2,6}\d{2,5}\b', c) for c in campos)
    return not has_any_code and any(c == spec.course_name for c in campos)


def _is_approved(cls: Dict[str, Any]) -> bool:
    status = _norm(cls.get('status'))
    if 'REPROVADO' in status:
        return False
    if 'APROVADO' in status:
        return True
    sd = cls.get('status_dict') or {}
    return _norm(sd.get('status')) in ('APROVADO', 'APPROVED')


def evaluate(spec: SpecialAchievement, history_raw: Optional[Dict[str, list]], today: Optional[date] = None) -> Dict[str, Any]:
    """Estado da conquista para um aluno, a partir do history_raw do perfil."""
    today = today or date.today()
    approved_semesters = []
    for semester, classes in (history_raw or {}).items():
        if not _SEMESTER_RE.match(str(semester)):
            continue
        for cls in classes or []:
            if _matches_course(spec, cls) and _is_approved(cls):
                approved_semesters.append(str(semester))
    if not approved_semesters:
        return {'eligible': False, 'expired': False, 'can_claim': False,
                'semester': None, 'completed_on': None, 'deadline': None}
    semester = max(approved_semesters)
    completed_on = semester_end(semester)
    deadline = add_months(completed_on, spec.claim_window_months)
    expired = today > deadline
    return {'eligible': True, 'expired': expired, 'can_claim': not expired,
            'semester': semester, 'completed_on': completed_on, 'deadline': deadline}
