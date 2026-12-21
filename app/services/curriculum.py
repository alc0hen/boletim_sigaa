"""Grade curricular dos cursos de graduacao, lida de matrizes_curriculares.json.

O arquivo e gerado pelo scrape_matrizes.py e lido uma unica vez por processo. Cada aluno
recebe so o recorte do proprio curso (estrutura + requisitos dos componentes dela), e esse
recorte fica em cache por 12 horas. Se o arquivo for trocado (mtime novo), tudo e relido.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import unicodedata
from datetime import datetime

logger = logging.getLogger(__name__)

RAIZ = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ARQUIVO_PADRAO = os.environ.get('CURRICULUM_JSON') or os.path.join(RAIZ, 'matrizes_curriculares.json')
TTL_PADRAO = 12 * 3600


class CurriculumUnavailable(Exception):
    """O JSON de matrizes nao existe ou esta ilegivel."""


def _slug(texto: str) -> str:
    s = unicodedata.normalize('NFKD', re.sub(r'\s+', ' ', texto or '')).encode('ascii', 'ignore').decode()
    return re.sub(r'[^a-z0-9]+', '_', s.lower()).strip('_')


def _ano(ano_periodo: str) -> int:
    m = re.match(r'(\d{4})', ano_periodo or '')
    return int(m.group(1)) if m else 0


def ano_de_ingresso(matricula) -> int | None:
    """Os 4 primeiros digitos da matricula da UFAL (ex.: 2026048666) sao o ano de ingresso."""
    m = re.match(r'(\d{4})\d+$', str(matricula or '').strip())
    if not m:
        return None
    ano = int(m.group(1))
    return ano if 1950 <= ano <= datetime.now().year + 1 else None


def _componentes_da_estrutura(est: dict) -> list:
    return [*sum(est['periodos'].values(), []), *est['optativos'], *est.get('complementares', [])]


class CurriculumStore:
    def __init__(self, caminho: str = ARQUIVO_PADRAO, ttl: int = TTL_PADRAO, relogio=time.time):
        self.caminho = caminho
        self.ttl = ttl
        self._agora = relogio
        self._trava = threading.Lock()
        self._mtime = None
        self._carregado_em = 0.0
        self._dados: dict | None = None
        self._por_slug: dict = {}
        self._por_codigo: dict = {}
        self._recortes: dict = {}

    # -- carga -------------------------------------------------------------

    def _garantir_carregado(self) -> dict:
        with self._trava:
            try:
                mtime = os.stat(self.caminho).st_mtime
            except OSError as e:
                raise CurriculumUnavailable(f'{self.caminho} nao encontrado') from e
            vencido = self._agora() - self._carregado_em > self.ttl
            if self._dados is None or mtime != self._mtime or vencido:
                try:
                    with open(self.caminho, encoding='utf-8') as f:
                        dados = json.load(f)
                except (OSError, ValueError) as e:
                    raise CurriculumUnavailable(f'{self.caminho} ilegivel: {e}') from e
                self._indexar(dados)
                self._dados, self._mtime, self._carregado_em = dados, mtime, self._agora()
                self._recortes = {}
                logger.info('Matrizes curriculares carregadas: %d cursos', len(dados.get('cursos', {})))
            return self._dados

    def _indexar(self, dados: dict) -> None:
        self._por_slug, self._por_codigo = {}, {}
        for cid, c in dados.get('cursos', {}).items():
            self._por_slug.setdefault(_slug(c['rotulo']), []).append(cid)
            if c.get('codigo'):
                self._por_codigo.setdefault(str(c['codigo']), []).append(cid)

    # -- busca do curso ------------------------------------------------------

    def achar_curso(self, programa: str) -> str | None:
        """Casa o texto do vinculo do aluno ('CURSO - CAMPUS ... (13216)') com um curso do JSON."""
        self._garantir_carregado()
        programa = re.sub(r'\s+', ' ', programa or '').strip()
        if not programa:
            return None
        programa = re.sub(r'^Curso:\s*', '', programa)
        programa = re.sub(r' - [MTN]$', '', programa)
        slug = _slug(programa)
        cands = [c for c in self._por_slug.get(slug, []) if self._tem_matriz(c)]
        if len(cands) == 1:
            return cands[0]
        m = re.search(r'\((\d+)\)\s*$', programa)
        if m:
            por_codigo = [c for c in self._por_codigo.get(m.group(1), []) if self._tem_matriz(c)]
            if len(por_codigo) == 1:
                return por_codigo[0]
            if por_codigo:
                return self._melhor_por_palavras(programa, por_codigo)
        # sem codigo no texto: o rotulo do portal sem o sufixo da matriz costuma ser prefixo do nosso
        if slug:
            pref = [cid for s, ids in self._por_slug.items() if s.startswith(slug) for cid in ids if self._tem_matriz(cid)]
            if len(pref) == 1:
                return pref[0]
        return None

    def _tem_matriz(self, cid: str) -> bool:
        return bool(self._dados['cursos'][cid].get('matrizes'))

    def _melhor_por_palavras(self, programa: str, ids: list) -> str | None:
        alvo = set(_slug(programa).split('_'))
        pontos = sorted(((len(alvo & set(_slug(self._dados['cursos'][c]['rotulo']).split('_'))), c) for c in ids),
                        reverse=True)
        if len(pontos) > 1 and pontos[0][0] == pontos[1][0]:
            return None          # ambiguo: melhor nao mostrar a grade errada
        return pontos[0][1]

    # -- recorte -------------------------------------------------------------

    def _escolher_matriz(self, curso: dict, ingresso: int | None) -> dict | None:
        ms = curso.get('matrizes') or []
        if not ms:
            return None
        if ingresso:
            vigentes = [m for m in ms if _ano(m['ano_periodo']) <= ingresso]
            if vigentes:
                ms = vigentes
        ano = max(m['ano_periodo'] for m in ms)
        topo = [m for m in ms if m['ano_periodo'] == ano]
        topo.sort(key=lambda m: (m.get('situacao') != 'CONSOLIDADA', m['codigo_estrutura']))
        return topo[0]

    def recorte(self, programa: str, matricula=None) -> dict | None:
        """Grade do curso do aluno, ou None se o curso nao esta no JSON."""
        self._garantir_carregado()
        cid = self.achar_curso(programa)
        if cid is None:
            return None
        ingresso = ano_de_ingresso(matricula)
        curso = self._dados['cursos'][cid]
        matriz = self._escolher_matriz(curso, ingresso)
        if matriz is None:
            return None
        chave = (cid, matriz['codigo_estrutura'])
        guardado = self._recortes.get(chave)
        if guardado and guardado[0] > self._agora():
            return guardado[1]
        estrutura = self._dados['estruturas'][matriz['estrutura']]
        todos = self._dados.get('componentes') or {}
        ids = {str(c['sigaa_id']) for c in _componentes_da_estrutura(estrutura) if c.get('sigaa_id')}
        componentes = {i: todos[i] for i in sorted(ids, key=int) if i in todos}
        resultado = {
            'curso': {'id': cid, 'rotulo': curso['rotulo'], 'codigo': curso.get('codigo')},
            'matriz': {k: matriz.get(k) for k in ('codigo_estrutura', 'matriz', 'sufixo', 'ano_periodo',
                                                  'situacao', 'entrada_em_vigor')},
            'estrutura': estrutura,
            'componentes': componentes,
            'tem_requisitos': bool(todos),
            # quantos componentes DESTA grade tem pre/co-requisito cadastrado no SIGAA (cursos que nao cadastram nada ficam em 0)
            'requisitos_cadastrados': {
                'com': sum(1 for v in componentes.values() if v.get('pre') or v.get('co')),
                'total': len(ids),
            },
            'gerado_em': (self._dados.get('meta') or {}).get('gerado_em'),
        }
        self._recortes[chave] = (self._agora() + self.ttl, resultado)
        return resultado


_store: CurriculumStore | None = None


def get_store() -> CurriculumStore:
    global _store
    if _store is None:
        _store = CurriculumStore()
    return _store
