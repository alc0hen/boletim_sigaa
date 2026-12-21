#!/usr/bin/env python
"""
Raspa as estruturas curriculares de graduacao do SIGAA (UFAL) usando a sua conta
como motor (Ensino > Consultas Gerais > Consultar Estrutura Curricular) e gera um
JSON deduplicado, pensado para o app servir so o recorte do curso de cada aluno.

Rode pelo PyCharm (nada e executado automaticamente). Credenciais, nesta ordem:
  1. SIGAA_TEST_USERNAME e SIGAA_TEST_PASSWORD, vindas do .env da raiz ou do ambiente do processo
  2. prompt no console (usuario com input, senha com getpass)
Elas ficam so na memoria. Nao sao gravadas em arquivo nenhum.

Primeira execucao sugerida, so com o seu curso, para validar o fluxo:
  scrape_matrizes.py --apenas 13216
Depois, a bateria completa:
  scrape_matrizes.py
Se cair no meio (ou voce der Ctrl+C), o progresso fica salvo; continue com:
  scrape_matrizes.py --retomar

Se o parser falhar em alguma pagina, o HTML fica em scraper_debug/ e as paginas de
detalhe ja lidas ficam em scraper_html/. Da para corrigir o parser e regerar o JSON
sem falar com o SIGAA de novo:
  scrape_matrizes.py --reprocessar-html

Por padrao so a estrutura mais atual de cada curso entra no JSON: a de maior
ano_periodo, seja CONSOLIDADA ou CADASTRADA. Empates de ano ficam todos, o app escolhe
pelo sufixo da matriz. --manter-historico guarda todas.

Segunda fase, pre-requisitos, co-requisitos e equivalencias (popup do codigo da
disciplina, GET /sigaa/graduacao/componente/view_painel.jsf?ajaxRequest=true&id=<sigaa_id>):
  scrape_matrizes.py --componentes
Le o matrizes_curriculares.json que ja existe (nao refaz a busca de cursos), enxuga para
a estrutura mais atual e consulta cada componente unico dessas estruturas. Cada popup
fica em scraper_html/componentes/<id>.html, entao se cair ou der Ctrl+C basta rodar de
novo: so busca o que falta. --concorrencia controla quantas consultas em paralelo.

Formato do JSON (versao_schema 2):
  meta        informacoes da geracao, estatisticas e ttl_cache_dias (90)
  cursos      id_sigaa -> {rotulo, codigo, status, matrizes:[{codigo_estrutura, matriz,
              sufixo, ano_periodo, situacao, entrada_em_vigor, estrutura:<hash>}]}
  estruturas  hash -> {carga_horaria, prazo_semestres, periodos, optativos, complementares}
              (uma entrada por conteudo distinto: matrizes de turnos diferentes com a
              grade identica apontam para o mesmo hash)
  componentes sigaa_id (texto) -> {pre, co, eq}; so aparecem as chaves que existem.
              Cada valor e um codigo ("COMP365"), {"e": [...]} ou {"ou": [...]},
              aninhados. Ex.: equivalencias "( A ) OU ( B E C )" vira
              {"ou": ["A", {"e": ["B", "C"]}]}. Se a expressao nao puder ser lida, vem
              {"texto": "..."} com o texto original. Entrada vazia ({}) = consultado e
              sem requisitos; ausente = ainda nao consultado.
  indice_rotulo  rotulo normalizado do curso (como aparece no portal do aluno, sem o
              sufixo " - M") -> id_sigaa
"""
from __future__ import annotations

import argparse
import ast
import asyncio
import getpass
import hashlib
import json
import os
import random
import re
import shutil
import sys
import time
import unicodedata
from datetime import datetime, timezone
from urllib.parse import urljoin

from dotenv import load_dotenv
from selectolax.lexbor import LexborHTMLParser

RAIZ = os.path.dirname(os.path.abspath(__file__))
if RAIZ not in sys.path:
    sys.path.insert(0, RAIZ)
# SIGAA_TEST_USERNAME / SIGAA_TEST_PASSWORD podem vir do .env da raiz
load_dotenv(os.path.join(RAIZ, '.env'))

URL_PADRAO = 'https://sigaa.sig.ufal.br'
SAIDA_PADRAO = os.path.join(RAIZ, 'matrizes_curriculares.json')
DIR_HTML = os.path.join(RAIZ, 'scraper_html')
DIR_DEBUG = os.path.join(RAIZ, 'scraper_debug')
ARQ_ERROS = os.path.join(RAIZ, 'matrizes_erros.json')
DIR_COMPONENTES = os.path.join(DIR_HTML, 'componentes')
ARQ_ERROS_COMPONENTES = os.path.join(RAIZ, 'componentes_erros.json')
URL_COMPONENTE = '/sigaa/graduacao/componente/view_painel.jsf?ajaxRequest=true&id={}'
VERSAO_SCHEMA = 2
TTL_CACHE_DIAS = 90


class ErroDeParse(Exception):
    """A pagina veio, mas nao tem o formato esperado."""


# ---------------------------------------------------------------------------
# Utilitarios de texto
# ---------------------------------------------------------------------------

def limpar(texto) -> str:
    return re.sub(r'\s+', ' ', (texto or '').replace('\xa0', ' ')).strip()


def slug(texto: str) -> str:
    s = unicodedata.normalize('NFKD', limpar(texto)).encode('ascii', 'ignore').decode()
    return re.sub(r'[^a-z0-9]+', '_', s.lower()).strip('_')


def horas(texto: str):
    m = re.search(r'(\d+)\s*h', texto or '')
    return int(m.group(1)) if m else None


def agora_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def fmt_tempo(seg: float) -> str:
    seg = int(max(0, seg))
    h, r = divmod(seg, 3600)
    m, s = divmod(r, 60)
    return f'{h}h{m:02d}m' if h else f'{m}m{s:02d}s'


def decodificar(dados: bytes) -> str:
    try:
        return dados.decode('utf-8')
    except UnicodeDecodeError:
        return dados.decode('latin-1')


# ---------------------------------------------------------------------------
# Formularios JSF
# ---------------------------------------------------------------------------

def _valor_option(opt) -> str:
    v = opt.attributes.get('value')
    return v if v is not None else limpar(opt.text())


def serializar_form(form, overrides=None, submit=None) -> dict:
    """Serializa um <form> como o navegador faria (so marcados, selecionados, etc.)."""
    dados = {}
    for el in form.css('input, select, textarea'):
        nome = el.attributes.get('name')
        if not nome or 'disabled' in el.attributes:
            continue
        if el.tag == 'input':
            tipo = (el.attributes.get('type') or 'text').lower()
            if tipo in ('submit', 'button', 'image', 'reset', 'file'):
                continue
            if tipo in ('checkbox', 'radio'):
                if 'checked' not in el.attributes:
                    continue
                dados[nome] = el.attributes.get('value') or 'on'
            else:
                dados[nome] = el.attributes.get('value') or ''
        elif el.tag == 'select':
            opts = el.css('option')
            marcadas = [o for o in opts if 'selected' in o.attributes]
            escolhida = marcadas[0] if marcadas else (opts[0] if opts and 'multiple' not in el.attributes else None)
            if escolhida is not None:
                dados[nome] = _valor_option(escolhida)
        elif el.tag == 'textarea':
            dados[nome] = el.text() or ''
    for k, v in (overrides or {}).items():
        if v is None:
            dados.pop(k, None)
        else:
            dados[k] = v
    if submit:
        dados[submit[0]] = submit[1]
    return dados


def _ancestral(no, tag: str):
    n = no.parent
    while n is not None and n.tag != tag:
        n = n.parent
    return n


def extrair_acao_menu(body: str):
    """Acha o jscook_action do item 'Consultar Estrutura Curricular' no menu do portal."""
    m = re.search(r"'Consultar Estrutura Curricular'\s*,\s*'([^']+)'", body)
    if not m:
        m = re.search(r"'([^']*curriculo\.popularBuscaGeral[^']*)'", body)
    return m.group(1) if m else None


def listar_cursos(body: str) -> list:
    """Le o <select> de cursos da tela de busca (o que tem mais opcoes)."""
    tree = LexborHTMLParser(body)
    selects = tree.css('select')
    if not selects:
        raise ErroDeParse('Nenhum <select> na tela de busca de estruturas curriculares.')
    sel = max(selects, key=lambda s: len(s.css('option')))
    cursos = []
    for opt in sel.css('option'):
        valor = _valor_option(opt)
        rotulo = limpar(opt.text())
        if not valor or rotulo.startswith('-->'):
            continue
        m = re.search(r'\((\d+)\)\s*$', rotulo)
        cursos.append({'id': valor, 'rotulo': rotulo, 'codigo': m.group(1) if m else None})
    if len(cursos) < 5:
        raise ErroDeParse(f'Select de cursos com apenas {len(cursos)} opcoes; layout inesperado.')
    return cursos


def montar_busca(body: str, url_pagina: str, curso: dict, incluir_inativas: bool):
    """Monta o POST de busca marcando apenas o filtro Curso."""
    tree = LexborHTMLParser(body)
    selects = tree.css('select')
    if not selects:
        raise ErroDeParse('Tela de busca sem <select>.')
    sel = max(selects, key=lambda s: len(s.css('option')))
    form = _ancestral(sel, 'form')
    if form is None:
        raise ErroDeParse('<select> de cursos fora de um <form>.')
    linha = _ancestral(sel, 'tr')
    cb = linha.css_first('input[type="checkbox"]') if linha is not None else None
    if cb is None or not cb.attributes.get('name'):
        raise ErroDeParse('Checkbox do filtro Curso nao encontrado.')
    overrides = {sel.attributes['name']: curso['id'], cb.attributes['name']: cb.attributes.get('value') or 'on'}
    if incluir_inativas:
        for c in form.css('input[type="checkbox"]'):
            tr = _ancestral(c, 'tr')
            if tr is not None and 'somente estruturas' in limpar(tr.text()).lower() and c.attributes.get('name'):
                overrides[c.attributes['name']] = None
    submit = None
    for inp in form.css('input[type="submit"]'):
        if 'buscar' in (inp.attributes.get('value') or '').lower() and inp.attributes.get('name'):
            submit = (inp.attributes['name'], inp.attributes.get('value') or 'Buscar')
            break
    if submit is None:
        raise ErroDeParse('Botao Buscar nao encontrado.')
    acao = urljoin(url_pagina, form.attributes.get('action') or '')
    return acao, serializar_form(form, overrides, submit)


def parse_resultados(body: str) -> list:
    """Linhas da tabela 'Lista de Estruturas Curriculares Encontradas'."""
    tree = LexborHTMLParser(body)
    linhas = []
    for tr in tree.css('table.listagem tr'):
        tds = tr.css('td')
        if len(tds) < 4:
            continue
        ano = limpar(tds[1].text())
        if not re.fullmatch(r'\d{4}\.\d', ano):
            continue
        alvo = None
        links = tr.css('a')
        for a in links:
            img = a.css_first('img')
            marca = ' '.join(filter(None, [a.attributes.get('title'),
                                           img.attributes.get('title') if img else None,
                                           img.attributes.get('alt') if img else None])).lower()
            if 'detalhar' in marca:
                alvo = a
                break
        if alvo is None and links:
            alvo = links[0]
        linhas.append({
            'codigo': limpar(tds[0].text()),
            'ano_periodo': ano,
            'matriz': limpar(tds[2].text()),
            'situacao': limpar(tds[3].text()),
            'onclick': alvo.attributes.get('onclick') if alvo is not None else None,
        })
    return linhas


def montar_detalhe(body: str, url_pagina: str, onclick: str):
    """Reproduz o jsfcljs(...) do icone Detalhar: devolve (url, dados) do POST."""
    if not onclick:
        raise ErroDeParse('Linha sem link de detalhe.')
    m = re.search(r"getElementById\('([^']+)'\)\s*,\s*(\{.*?\}|'[^']*')\s*,", onclick, re.S)
    if not m:
        raise ErroDeParse(f'jsfcljs em formato desconhecido: {onclick[:200]}')
    form_id, args = m.group(1), m.group(2)
    if args.startswith('{'):
        extras = ast.literal_eval(args.replace('true', 'True').replace('false', 'False').replace('null', 'None'))
    else:
        partes = args.strip("'").split(',')
        extras = dict(zip(partes[0::2], partes[1::2]))
    tree = LexborHTMLParser(body)
    form = tree.css_first(f'form[id="{form_id}"]')
    if form is None:
        raise ErroDeParse(f'Form {form_id} nao encontrado na pagina de resultados.')
    acao = urljoin(url_pagina, form.attributes.get('action') or '')
    return acao, serializar_form(form, extras)


# ---------------------------------------------------------------------------
# Parser da pagina "Dados da Estrutura Curricular"
# ---------------------------------------------------------------------------

def _parse_componente(tr):
    cels = tr.css('td.rich-table-cell')
    if len(cels) < 2:
        return None
    rotulo = cels[0].css_first('label')
    codigo = limpar(rotulo.text() if rotulo is not None else cels[0].text())
    onclick = (rotulo.attributes.get('onclick') or '') if rotulo is not None else ''
    mid = re.search(r'PainelComponente\.show\((\d+)', onclick)
    nome_ch = limpar(cels[1].text())
    m = re.match(r'^(.*?)\s+-\s+(\d+)\s*h$', nome_ch)
    comp = {
        'codigo': codigo,
        'nome': m.group(1) if m else nome_ch,
        'ch': int(m.group(2)) if m else None,
        'modalidade': limpar(cels[2].text()) if len(cels) > 2 else None,
    }
    if mid:
        comp['sigaa_id'] = int(mid.group(1))
    return comp if codigo else None


def parse_estrutura(body: str) -> dict:
    tree = LexborHTMLParser(body)
    cap = tree.css_first('table.formulario caption')
    if cap is None or 'Estrutura Curricular' not in cap.text():
        raise ErroDeParse('A pagina nao e "Dados da Estrutura Curricular".')

    cab = {}
    for tr in tree.css('table.formulario tr'):
        ths = tr.css('th')
        td = tr.css_first('td')
        if len(ths) == 1 and td is not None:
            cab.setdefault(slug(ths[0].text()), limpar(td.text()))

    carga, prazo = {}, {}
    lst = tree.css_first('table.formulario table.listagem')
    if lst is not None:
        for tr in lst.css('tr'):
            aninhada = tr.css_first('table')
            if aninhada is not None:
                for th, td in zip(aninhada.css('th'), aninhada.css('td')):
                    m = re.search(r'\d+', td.text() or '')
                    if m:
                        prazo[slug(th.text())] = int(m.group())
                continue
            ths, td = tr.css('th'), tr.css_first('td')
            if len(ths) != 1 or td is None:
                continue
            chave = slug(ths[0].text())
            valor = horas(td.text())
            if valor is not None:
                carga['ch_obrigatoria_total' if chave == 'total' else chave] = valor

    periodos, optativos, complementares = {}, [], []
    for painel in tree.css('td.rich-tabpanel-content'):
        span = painel.css_first('span')
        titulo = limpar(span.text()) if span is not None else ''
        comps = [c for c in (_parse_componente(tr) for tr in painel.css('tr.rich-table-row')) if c]
        comps.sort(key=lambda c: c['codigo'])
        nivel = re.match(r'(\d+)', titulo)
        if 'optativ' in slug(titulo):
            optativos = comps
        elif 'complementar' in slug(titulo):
            complementares = comps
        elif nivel:
            periodos[nivel.group(1)] = comps
        else:
            raise ErroDeParse(f'Aba desconhecida: {titulo!r}')
    if not periodos and not optativos:
        raise ErroDeParse('Nenhum componente encontrado nas abas.')

    return {
        'cabecalho': {
            'codigo': cab.get('codigo'),
            'matriz': cab.get('matriz_curricular'),
            'entrada_em_vigor': cab.get('periodo_letivo_de_entrada_em_vigor'),
        },
        'carga_horaria': carga,
        'prazo_semestres': prazo,
        'periodos': dict(sorted(periodos.items(), key=lambda kv: int(kv[0]))),
        'optativos': optativos,
        'complementares': complementares,
    }


def conteudo_estrutura(est: dict) -> dict:
    """A parte da estrutura que entra no hash (sem codigo, nome da matriz ou ano)."""
    return {k: est[k] for k in ('carga_horaria', 'prazo_semestres', 'periodos', 'optativos', 'complementares')}


def hash_estrutura(conteudo: dict) -> str:
    def sem_id(obj):
        if isinstance(obj, dict):
            return {k: sem_id(v) for k, v in obj.items() if k != 'sigaa_id'}
        if isinstance(obj, list):
            return [sem_id(v) for v in obj]
        return obj
    bruto = json.dumps(sem_id(conteudo), sort_keys=True, ensure_ascii=False)
    return 'e_' + hashlib.sha1(bruto.encode('utf-8')).hexdigest()[:10]


def contar_componentes(est: dict) -> int:
    return sum(len(v) for v in est['periodos'].values()) + len(est['optativos']) + len(est['complementares'])


# ---------------------------------------------------------------------------
# Estrutura mais atual de cada curso
# ---------------------------------------------------------------------------

def selecionar_matrizes(itens: list) -> list:
    """Fica so com a(s) estrutura(s) mais atual(is): maior ano_periodo, em qualquer situacao.

    Empates de ano ficam todos: o app escolhe pelo sufixo da matriz do aluno.
    """
    if not itens:
        return []
    ano = max(i['ano_periodo'] for i in itens)
    return [i for i in itens if i['ano_periodo'] == ano]


def enxugar_db(db: dict, manter_historico: bool = False) -> None:
    """Descarta as matrizes antigas de cada curso (as estruturas orfas somem na saida)."""
    if manter_historico:
        return
    for c in db['cursos'].values():
        c['matrizes'] = selecionar_matrizes(c['matrizes'])


# ---------------------------------------------------------------------------
# Popup do componente curricular: pre-requisitos, co-requisitos e equivalencias
# ---------------------------------------------------------------------------

_TOKEN_REQ = re.compile(r'\(|\)|[^\s()]+')


def parse_expressao(texto: str):
    """'( A ) OU ( B E C )' -> {'ou': ['A', {'e': ['B', 'C']}]}; None se vazio ('-')."""
    texto = limpar(texto)
    if texto in ('', '-'):
        return None
    toks = _TOKEN_REQ.findall(texto)
    pos = 0

    def espiar():
        return toks[pos] if pos < len(toks) else None

    def juntar(op: str, itens: list):
        planos = []
        for it in itens:
            if isinstance(it, dict) and op in it and len(it) == 1:
                planos.extend(it[op])
            else:
                planos.append(it)
        return planos[0] if len(planos) == 1 else {op: planos}

    def ou():
        nonlocal pos
        itens = [e_()]
        while (espiar() or '').upper() == 'OU':
            pos += 1
            itens.append(e_())
        return juntar('ou', itens)

    def e_():
        nonlocal pos
        itens = [atomo()]
        while (espiar() or '') .upper() == 'E':
            pos += 1
            itens.append(atomo())
        return juntar('e', itens)

    def atomo():
        nonlocal pos
        t = espiar()
        if t is None or t == ')' or t.upper() in ('OU', 'E'):
            raise ErroDeParse(f'expressao inesperada em {texto!r}')
        pos += 1
        if t == '(':
            v = ou()
            if espiar() != ')':
                raise ErroDeParse(f'parentese sem fechar em {texto!r}')
            pos += 1
            return v
        return t

    resultado = ou()
    if pos != len(toks):
        raise ErroDeParse(f'sobrou texto em {texto!r}')
    return resultado


def valor_requisito(texto: str):
    """Expressao interpretada; se nao der, guarda o texto original para nao perder a informacao."""
    try:
        return parse_expressao(texto)
    except ErroDeParse:
        return {'texto': limpar(texto)}


def parse_componente_painel(body: str) -> dict:
    tree = LexborHTMLParser(body)
    tabela = tree.css_first('table.visualizacao')
    if tabela is None:
        raise ErroDeParse('Popup sem a tabela "Dados Gerais do Componente Curricular".')
    campos = {}
    for tr in tabela.css('tr'):
        ths, td = tr.css('th'), tr.css_first('td')
        if len(ths) == 1 and td is not None:
            campos.setdefault(slug(ths[0].text()), td)
    codigo = limpar(campos['codigo'].text()) if 'codigo' in campos else ''
    if not codigo:
        raise ErroDeParse('Popup sem o codigo do componente.')
    saida = {'codigo': codigo}
    for chave, destino in (('pre_requisitos', 'pre'), ('co_requisitos', 'co'), ('equivalencias', 'eq')):
        td = campos.get(chave)
        if td is not None:
            valor = valor_requisito(td.text())
            if valor is not None:
                saida[destino] = valor
    return saida


def html_componente_minimo(body: str):
    """So a tabela de dados gerais, sem os baloes de ajuda (o popup inteiro tem ~10 KB)."""
    tree = LexborHTMLParser(body)
    for no in tree.css('div.popUp'):
        no.decompose()
    tabela = tree.css_first('table.visualizacao')
    return tabela.html if tabela is not None else None


def ids_dos_componentes(db: dict) -> dict:
    """sigaa_id -> codigo, so dos componentes das estruturas que continuam no JSON."""
    usados = {m['estrutura'] for c in db['cursos'].values() for m in c['matrizes']}
    ids = {}
    for h in usados:
        e = db['estruturas'].get(h)
        if not e:
            continue
        for comp in [*sum(e['periodos'].values(), []), *e['optativos'], *e['complementares']]:
            if comp.get('sigaa_id'):
                ids.setdefault(comp['sigaa_id'], comp['codigo'])
    return ids


# ---------------------------------------------------------------------------
# Banco de dados em memoria + saida
# ---------------------------------------------------------------------------

def novo_db(url: str) -> dict:
    return {'meta': {'instituicao': 'UFAL', 'fonte': url}, 'cursos': {}, 'estruturas': {}}


def adicionar_estrutura(db: dict, curso: dict, linha: dict, est: dict) -> str:
    h = hash_estrutura(conteudo_estrutura(est))
    db['estruturas'].setdefault(h, conteudo_estrutura(est))
    c = db['cursos'][curso['id']]
    matriz = est['cabecalho'].get('matriz') or linha.get('matriz')
    c['matrizes'] = [m for m in c['matrizes'] if m['codigo_estrutura'] != linha['codigo']]
    c['matrizes'].append({
        'codigo_estrutura': linha['codigo'],
        'matriz': matriz,
        'sufixo': (matriz or '').rsplit(' - ', 1)[-1].strip() or None,
        'ano_periodo': linha['ano_periodo'],
        'situacao': linha['situacao'],
        'entrada_em_vigor': est['cabecalho'].get('entrada_em_vigor'),
        'estrutura': h,
    })
    return h


def montar_saida(db: dict, extra_meta: dict | None = None) -> dict:
    usados = {m['estrutura'] for c in db['cursos'].values() for m in c['matrizes']}
    estruturas = {h: e for h, e in sorted(db['estruturas'].items()) if h in usados}
    n_matrizes = sum(len(c['matrizes']) for c in db['cursos'].values())
    codigos = {comp['codigo'] for e in estruturas.values()
               for comp in [*sum(e['periodos'].values(), []), *e['optativos'], *e['complementares']]}
    meta = dict(db['meta'])
    meta.update({
        'versao_schema': VERSAO_SCHEMA,
        'gerado_em': agora_iso(),
        'ttl_cache_dias': TTL_CACHE_DIAS,
        'estatisticas': {
            'cursos': len(db['cursos']),
            'cursos_com_matriz': sum(1 for c in db['cursos'].values() if c['matrizes']),
            'matrizes': n_matrizes,
            'estruturas_unicas': len(estruturas),
            'componentes_unicos': len(codigos),
        },
        'nota_indice': 'rotulo do curso no portal do aluno sem o sufixo " - <matriz>" (ex.: " - M")',
    })
    if extra_meta:
        meta.update(extra_meta)
    cursos = dict(sorted(db['cursos'].items(), key=lambda kv: kv[1]['rotulo']))
    saida = {
        'meta': meta,
        'cursos': cursos,
        'estruturas': estruturas,
        'indice_rotulo': {slug(c['rotulo']): cid for cid, c in cursos.items()},
    }
    if 'componentes' in db:
        ids = {str(i) for i in ids_dos_componentes(db)}
        comps = {k: v for k, v in sorted(db['componentes'].items(), key=lambda kv: int(kv[0])) if k in ids}
        saida['componentes'] = comps
        meta['estatisticas'].update({
            'componentes_consultados': len(comps),
            'componentes_a_consultar': len(ids),
            'componentes_com_pre_requisito': sum(1 for v in comps.values() if 'pre' in v),
            'componentes_com_co_requisito': sum(1 for v in comps.values() if 'co' in v),
            'componentes_com_equivalencia': sum(1 for v in comps.values() if 'eq' in v),
        })
    return saida


def salvar_json(caminho: str, obj) -> None:
    tmp = caminho + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, caminho)


# ---------------------------------------------------------------------------
# Progresso no console
# ---------------------------------------------------------------------------

class Progresso:
    def __init__(self, total_cursos: int):
        self.t0 = time.monotonic()
        self.total = total_cursos
        self.feitos = 0
        self.curso = ''
        self.matriz_i = 0
        self.matriz_n = 0
        self.estruturas = 0
        self.componentes = 0
        self.erros = 0
        self.reqs = 0
        self.reqs_ao_fechar_cursos = 0
        self.largura = max(70, shutil.get_terminal_size((118, 20)).columns - 1)
        self._ultimo = 0

    def req(self):
        self.reqs += 1

    def curso_concluido(self):
        self.feitos += 1
        self.reqs_ao_fechar_cursos = self.reqs
        self.matriz_i = self.matriz_n = 0
        self.render()

    def eta(self) -> str:
        if self.feitos == 0 or self.reqs == 0:
            return 'calculando'
        restante = (self.total - self.feitos) * (self.reqs_ao_fechar_cursos / self.feitos)
        seg_por_req = (time.monotonic() - self.t0) / self.reqs
        return fmt_tempo(restante * seg_por_req)

    def render(self):
        pct = self.feitos / self.total if self.total else 1
        cheio = int(12 * pct)
        barra = '#' * cheio + '-' * (12 - cheio)
        matrizes = f'{self.matriz_i}/{self.matriz_n}' if self.matriz_n else '-'
        base = (f'[{barra}] {self.feitos}/{self.total} cursos {pct:.0%} | faltam {self.total - self.feitos} '
                f'| matrizes {matrizes} | estr {self.estruturas} comp {self.componentes} | erros {self.erros} '
                f'| {fmt_tempo(time.monotonic() - self.t0)} ETA {self.eta()}')
        restante = self.largura - len(base) - 3
        linha = base + (f' | {self.curso[:restante]}' if restante > 8 else '')
        self._escrever('\r' + linha.ljust(self._ultimo))
        self._ultimo = len(linha)

    def log(self, msg: str):
        self._escrever('\r' + ' ' * self._ultimo + '\r' + msg + '\n')
        self._ultimo = 0
        self.render()

    @staticmethod
    def _escrever(txt: str):
        sys.stdout.write(txt)
        sys.stdout.flush()


# ---------------------------------------------------------------------------
# Raspador (rede)
# ---------------------------------------------------------------------------

class Raspador:
    def __init__(self, args, usuario: str, senha: str, progresso: Progresso):
        self.args = args
        self._usuario = usuario
        self._senha = senha
        self.p = progresso
        self.sigaa = None
        self.conta = None
        self.reconexoes = 0
        self.geracao = 0
        self._trava = asyncio.Lock()

    async def conectar(self):
        from app.sigaa_api.enums import InstitutionType
        from app.sigaa_api.sigaa import Sigaa
        if self.sigaa is not None:
            try:
                await self.sigaa.close()
            except Exception:
                pass
        self.sigaa = Sigaa(self.args.url, InstitutionType.UFAL)
        self.conta = await self.sigaa.login(self._usuario, self._senha)

    async def fechar(self):
        if self.sigaa is not None:
            try:
                await self.sigaa.close()
            except Exception:
                pass

    async def _req(self, metodo: str, url: str, data=None):
        from app.sigaa_api.exceptions import SigaaConnectionError, SigaaSessionExpired
        ultimo = None
        for tentativa in range(4):
            await asyncio.sleep(self.args.delay + random.uniform(0, self.args.delay * 0.5))
            geracao = self.geracao
            try:
                self.p.req()
                if metodo == 'GET':
                    page = await self.sigaa.session.get(url)
                else:
                    page = await self.sigaa.session.post(url, data=data)
                if 'name="loginForm"' in page.body or 'Entrar no Sistema' in page.body:
                    raise SigaaSessionExpired('Sessao caiu (tela de login).')
                return page
            except SigaaSessionExpired as e:
                ultimo = e
                # com varias consultas em paralelo so a primeira a perceber refaz o login
                async with self._trava:
                    if self.geracao == geracao:
                        self.reconexoes += 1
                        self.p.log(f'  ! sessao expirada, refazendo login (reconexao {self.reconexoes})')
                        await self.conectar()
                        self.geracao += 1
            except (SigaaConnectionError, asyncio.TimeoutError) as e:
                ultimo = e
                espera = 2 ** (tentativa + 1)
                self.p.log(f'  ! falha de rede ({type(e).__name__}), nova tentativa em {espera}s')
                await asyncio.sleep(espera)
        raise RuntimeError(f'Requisicao falhou apos varias tentativas: {ultimo}')

    async def abrir_busca(self):
        portal = await self._req('GET', '/sigaa/portais/discente/discente.jsf')
        acao = extrair_acao_menu(portal.body)
        if not acao and getattr(self.conta, 'active_bonds', None):
            vinc = self.conta.active_bonds[0]
            if getattr(vinc, 'switch_url', None):
                portal = await self._req('GET', vinc.switch_url)
                acao = extrair_acao_menu(portal.body)
        if not acao:
            raise ErroDeParse('Item "Consultar Estrutura Curricular" nao encontrado no menu do portal.')
        tree = LexborHTMLParser(portal.body)
        form = tree.css_first('form[id="menu:form_menu_discente"]')
        if form is None:
            raise ErroDeParse('Form do menu do discente nao encontrado.')
        dados = serializar_form(form, {'jscook_action': acao})
        return await self._req('POST', urljoin(str(portal.url), form.attributes.get('action') or ''), dados)

    async def buscar_curso(self, pagina_busca, curso: dict):
        acao, dados = montar_busca(pagina_busca.body, str(pagina_busca.url), curso, self.args.incluir_inativas)
        return await self._req('POST', acao, dados)

    async def detalhar(self, resultados, linha: dict):
        acao, dados = montar_detalhe(resultados.body, str(resultados.url), linha['onclick'])
        return await self._req('POST', acao, dados)

    async def componente(self, sigaa_id):
        """Mesmo GET que o PainelComponente.show(id) do SIGAA faz ao clicar no codigo da disciplina."""
        return await self._req('GET', URL_COMPONENTE.format(sigaa_id))


# ---------------------------------------------------------------------------
# Orquestracao
# ---------------------------------------------------------------------------

def salvar_debug(etapa: str, body: str) -> str:
    os.makedirs(DIR_DEBUG, exist_ok=True)
    nome = f'{datetime.now():%Y%m%d_%H%M%S}_{slug(etapa)[:60]}.html'
    caminho = os.path.join(DIR_DEBUG, nome)
    with open(caminho, 'w', encoding='utf-8') as f:
        f.write(body)
    return caminho


def salvar_html_detalhe(curso: dict, linha: dict, body: str) -> None:
    """Guarda so o <form> da estrutura (sem o cabecalho com nome/matricula do aluno)."""
    tree = LexborHTMLParser(body)
    form = tree.css_first('form[id="formulario"]')
    if form is None:
        return
    os.makedirs(DIR_HTML, exist_ok=True)
    meta = json.dumps({'curso': curso, 'linha': {k: linha[k] for k in ('codigo', 'ano_periodo', 'matriz', 'situacao')}},
                      ensure_ascii=False).replace('--', '- -')
    nome = f'{curso["id"]}__{slug(linha["codigo"])}.html'
    with open(os.path.join(DIR_HTML, nome), 'w', encoding='utf-8') as f:
        f.write(f'<!-- scraper-meta: {meta} -->\n{form.html}')


async def processar_curso(r: Raspador, db: dict, curso: dict, erros: list) -> None:
    """Busca o curso e le cada matriz ativa. Erros de uma matriz nao derrubam as outras."""
    p = r.p
    erros[:] = [e for e in erros if e['curso_id'] != curso['id']]
    entrada = db['cursos'].setdefault(curso['id'], {
        'id_sigaa': curso['id'], 'rotulo': curso['rotulo'], 'codigo': curso['codigo'],
        'status': 'pendente', 'total_listado': 0, 'matrizes': [],
    })
    ja_tem = {m['codigo_estrutura'] for m in entrada['matrizes']}
    novos_erros = []

    def registrar(etapa: str, exc: Exception, body: str | None = None):
        debug = salvar_debug(f'{curso["codigo"]}_{etapa}', body) if body else None
        novos_erros.append({'curso_id': curso['id'], 'rotulo': curso['rotulo'], 'etapa': etapa,
                            'tipo': type(exc).__name__, 'mensagem': str(exc)[:500],
                            'quando': agora_iso(), 'debug': debug})
        p.erros += 1
        p.log(f'  ! ERRO [{curso["rotulo"][:50]}] {etapa}: {type(exc).__name__}: {str(exc)[:160]}')

    busca = resultados = None
    try:
        busca = await r.abrir_busca()
        resultados = await r.buscar_curso(busca, curso)
        linhas = parse_resultados(resultados.body)
    except Exception as e:
        registrar('busca', e, getattr(resultados or busca, 'body', None))
        entrada['status'] = 'erro' if not entrada['matrizes'] else 'parcial'
        erros.extend(novos_erros)
        return

    entrada['total_listado'] = len(linhas)
    if not getattr(r.args, 'manter_historico', False):
        linhas = selecionar_matrizes(linhas)
    p.matriz_n, p.matriz_i = len(linhas), 0
    for linha in linhas:
        p.matriz_i += 1
        p.render()
        if linha['codigo'] in ja_tem:
            continue
        det = None
        try:
            try:
                det = await r.detalhar(resultados, linha)
                est = parse_estrutura(det.body)
            except (ErroDeParse, ValueError):
                # a tela de resultados pode ter perdido o estado JSF: refaz o caminho uma vez
                busca = await r.abrir_busca()
                resultados = await r.buscar_curso(busca, curso)
                nova = {l['codigo']: l for l in parse_resultados(resultados.body)}.get(linha['codigo'])
                if nova is None:
                    raise ErroDeParse(f'Estrutura {linha["codigo"]} sumiu da listagem ao refazer a busca.')
                det = await r.detalhar(resultados, nova)
                est = parse_estrutura(det.body)
            if not r.args.sem_cache_html:
                salvar_html_detalhe(curso, linha, det.body)
            adicionar_estrutura(db, curso, linha, est)
            p.estruturas += 1
            p.componentes += contar_componentes(est)
        except Exception as e:
            registrar(f'detalhe {linha["codigo"]}', e, getattr(det, 'body', None))
        p.render()

    if novos_erros:
        entrada['status'] = 'parcial' if entrada['matrizes'] else 'erro'
    else:
        entrada['status'] = 'ok' if entrada['matrizes'] else 'sem_estruturas'
    erros.extend(novos_erros)


def sem_codigo(dados: dict) -> dict:
    return {k: v for k, v in dados.items() if k != 'codigo'}


def validar_componente(dados: dict, sigaa_id, codigo_esperado: str) -> dict:
    """Confere que o popup do id e mesmo da disciplina esperada (protege contra id trocado)."""
    if dados['codigo'] != codigo_esperado:
        raise ErroDeParse(f'o popup do id {sigaa_id} e de {dados["codigo"]}, esperado {codigo_esperado}')
    return sem_codigo(dados)


def carregar_componentes_do_cache(ids: dict):
    """Le scraper_html/componentes/<id>.html. Devolve ({id_texto: dados}, {id_texto: motivo_da_falha})."""
    ok, falhas = {}, {}
    for sid, codigo in ids.items():
        caminho = os.path.join(DIR_COMPONENTES, f'{sid}.html')
        if not os.path.exists(caminho):
            continue
        try:
            with open(caminho, encoding='utf-8') as f:
                ok[str(sid)] = validar_componente(parse_componente_painel(f.read()), sid, codigo)
        except Exception as e:
            falhas[str(sid)] = f'{type(e).__name__}: {e}'
    return ok, falhas


def reprocessar_html(args) -> int:
    """Reconstroi o JSON a partir de scraper_html/, sem acessar o SIGAA."""
    arquivos = sorted(f for f in os.listdir(DIR_HTML) if f.endswith('.html')) if os.path.isdir(DIR_HTML) else []
    if not arquivos:
        print(f'Nenhum HTML em {DIR_HTML}. Rode a raspagem antes.')
        return 1
    db, erros = novo_db(args.url), []
    for nome in arquivos:
        with open(os.path.join(DIR_HTML, nome), encoding='utf-8') as f:
            texto = f.read()
        m = re.match(r'<!-- scraper-meta: (.*?) -->\n', texto)
        if not m:
            erros.append({'arquivo': nome, 'mensagem': 'sem cabecalho scraper-meta'})
            continue
        meta = json.loads(m.group(1).replace('- -', '--'))
        curso, linha = meta['curso'], meta['linha']
        db['cursos'].setdefault(curso['id'], {'id_sigaa': curso['id'], 'rotulo': curso['rotulo'], 'codigo': curso['codigo'],
                                              'status': 'ok', 'total_listado': 0, 'matrizes': []})
        try:
            adicionar_estrutura(db, curso, linha, parse_estrutura(texto[m.end():]))
            db['cursos'][curso['id']]['total_listado'] += 1
        except Exception as e:
            erros.append({'arquivo': nome, 'tipo': type(e).__name__, 'mensagem': str(e)})
    enxugar_db(db, getattr(args, 'manter_historico', False))
    if os.path.isdir(DIR_COMPONENTES):
        comps, falhas = carregar_componentes_do_cache(ids_dos_componentes(db))
        db['componentes'] = comps
        erros.extend({'arquivo': f'componentes/{sid}.html', 'mensagem': msg} for sid, msg in falhas.items())
    salvar_json(args.saida, montar_saida(db, {'origem': 'reprocessado de scraper_html'}))
    print(json.dumps(montar_saida(db)['meta']['estatisticas'], indent=1))
    for e in erros:
        print(' - ', e)
    print(f'JSON salvo em {args.saida}')
    return 1 if erros else 0


def imprimir_resumo(db: dict, erros: list, args, t0: float, interrompido: bool) -> None:
    saida = montar_saida(db)
    est = saida['meta']['estatisticas']
    status = {}
    for c in db['cursos'].values():
        status[c['status']] = status.get(c['status'], 0) + 1
    lidas = sum(len(c['matrizes']) for c in db['cursos'].values())
    print('\n' + '=' * 78)
    print('RESUMO' + (' (INTERROMPIDO, progresso salvo)' if interrompido else ''))
    print('=' * 78)
    print(f'Tempo total: {fmt_tempo(time.monotonic() - t0)}')
    print(f'Cursos: {status}')
    print(f'Matrizes lidas: {lidas} | estruturas unicas: {est["estruturas_unicas"]} '
          f'(duplicatas aproveitadas: {lidas - est["estruturas_unicas"]}) | componentes unicos: {est["componentes_unicos"]}')
    print(f'JSON: {args.saida}')
    if erros:
        print(f'\nERROS ({len(erros)}), tambem salvos em {ARQ_ERROS}:')
        for e in erros:
            print(f' - [{e["rotulo"][:55]}] {e["etapa"]}: {e["tipo"]}: {e["mensagem"][:140]}')
            if e.get('debug'):
                print(f'     html: {e["debug"]}')
        print('\nPara tentar de novo so o que falhou: rode com --retomar')
    else:
        print('\nSem erros.')


def obter_credenciais(args):
    usuario = args.usuario or os.environ.get('SIGAA_TEST_USERNAME') or input('Usuario SIGAA: ').strip()
    senha = os.environ.get('SIGAA_TEST_PASSWORD') or getpass.getpass('Senha SIGAA (nao e gravada): ')
    return usuario, senha


class ProgressoComponentes(Progresso):
    """Barra da fase de componentes: o total e o de popups a baixar."""

    def eta(self) -> str:
        if self.feitos == 0:
            return 'calculando'
        return fmt_tempo((self.total - self.feitos) * (time.monotonic() - self.t0) / self.feitos)

    def render(self):
        pct = self.feitos / self.total if self.total else 1
        cheio = int(12 * pct)
        barra = '#' * cheio + '-' * (12 - cheio)
        base = (f'[{barra}] {self.feitos}/{self.total} componentes {pct:.0%} | faltam {self.total - self.feitos} '
                f'| erros {self.erros} | {fmt_tempo(time.monotonic() - self.t0)} ETA {self.eta()}')
        restante = self.largura - len(base) - 3
        linha = base + (f' | {self.curso[:restante]}' if restante > 8 else '')
        self._escrever('\r' + linha.ljust(self._ultimo))
        self._ultimo = len(linha)


async def consultar_componentes(raspadores: list, pendentes: dict, resultados: dict, erros: list) -> None:
    """Baixa os popups pendentes (sigaa_id -> codigo).

    O popup guarda o componente "atual" na sessao do SIGAA: duas consultas ao mesmo tempo na
    MESMA sessao se atropelam (uma recebe o popup da outra, ou uma pagina vazia). Por isso cada
    trabalhador usa o seu proprio Raspador (login proprio) e dentro de cada um e sequencial.
    """
    p = raspadores[0].p
    fila: asyncio.Queue = asyncio.Queue()
    for item in pendentes.items():
        fila.put_nowait(item)
    os.makedirs(DIR_COMPONENTES, exist_ok=True)

    async def trabalhador(r):
        while True:
            try:
                sid, codigo = fila.get_nowait()
            except asyncio.QueueEmpty:
                return
            p.curso = f'{codigo} (id {sid})'
            page = None
            ultimo = None
            for tentativa in range(3):
                try:
                    page = await r.componente(sid)
                    dados = validar_componente(parse_componente_painel(page.body), sid, codigo)
                    minimo = html_componente_minimo(page.body)
                    with open(os.path.join(DIR_COMPONENTES, f'{sid}.html'), 'w', encoding='utf-8') as f:
                        f.write(minimo or page.body)
                    resultados[str(sid)] = dados
                    ultimo = None
                    break
                except asyncio.CancelledError:
                    raise
                except ErroDeParse as e:       # popup trocado ou vazio: espera um pouco e tenta de novo
                    ultimo = e
                    await asyncio.sleep(2 * (tentativa + 1))
                except Exception as e:
                    ultimo = e
                    break
            if ultimo is not None:
                debug = salvar_debug(f'componente_{codigo}_{sid}', page.body) if page is not None else None
                erros.append({'curso_id': None, 'rotulo': f'{codigo} (id {sid})', 'etapa': 'componente',
                              'tipo': type(ultimo).__name__, 'mensagem': str(ultimo)[:500], 'quando': agora_iso(),
                              'debug': debug})
                p.erros += 1
                p.log(f'  ! ERRO [{codigo} id {sid}]: {type(ultimo).__name__}: {str(ultimo)[:160]}')
            p.feitos += 1
            p.render()

    await asyncio.gather(*(trabalhador(r) for r in raspadores))


async def principal_componentes(args) -> int:
    """Fase 2: enxuga o JSON existente e junta pre-requisitos/co-requisitos/equivalencias."""
    if not os.path.exists(args.saida):
        print(f'{args.saida} nao existe. Rode a raspagem das estruturas antes (scrape_matrizes.py).')
        return 1
    with open(args.saida, encoding='utf-8') as f:
        antigo = json.load(f)
    db = novo_db(args.url)
    db['cursos'] = antigo.get('cursos', {})
    db['estruturas'] = antigo.get('estruturas', {})
    antes = sum(len(c['matrizes']) for c in db['cursos'].values())
    enxugar_db(db, args.manter_historico)
    depois = sum(len(c['matrizes']) for c in db['cursos'].values())
    ids = ids_dos_componentes(db)
    print(f'Matrizes: {antes} -> {depois} (so a estrutura mais atual de cada curso). '
          f'{len(ids)} componentes unicos para consultar.')

    resultados, falhas_cache = carregar_componentes_do_cache(ids)
    pendentes = {sid: cod for sid, cod in ids.items() if str(sid) not in resultados}
    print(f'{len(resultados)} ja em cache ({DIR_COMPONENTES}), {len(pendentes)} a buscar.')
    if falhas_cache:
        print(f'{len(falhas_cache)} do cache nao passaram na validacao e serao buscados de novo.')

    erros: list = []
    interrompido = False
    t0 = time.monotonic()
    progresso = ProgressoComponentes(len(pendentes))
    raspadores: list = []
    if pendentes:
        credenciais = obter_credenciais(args)
        n = max(1, min(args.concorrencia, len(pendentes)))
        raspadores = [Raspador(args, *credenciais, progresso) for _ in range(n)]
        try:
            for i, r in enumerate(raspadores, 1):
                print(f'Fazendo login ({i}/{n})...')
                await r.conectar()
            print(f'Consultando {len(pendentes)} componentes, {n} sessoes em paralelo (cada uma sequencial), '
                  f'delay {args.delay}s por requisicao.\n')
            progresso.render()
            await consultar_componentes(raspadores, pendentes, resultados, erros)
        except (asyncio.CancelledError, KeyboardInterrupt):
            interrompido = True
        finally:
            for r in raspadores:
                await r.fechar()
        print()

    db['componentes'] = resultados
    faltam = [sid for sid in ids if str(sid) not in resultados]
    saida = montar_saida(db, {'parcial': interrompido or bool(faltam)})
    salvar_json(args.saida, saida)
    if erros:
        salvar_json(ARQ_ERROS_COMPONENTES, erros)
    elif os.path.exists(ARQ_ERROS_COMPONENTES):
        os.remove(ARQ_ERROS_COMPONENTES)

    est = saida['meta']['estatisticas']
    print('\n' + '=' * 78)
    print('RESUMO DOS COMPONENTES' + (' (INTERROMPIDO, o que foi baixado esta salvo)' if interrompido else ''))
    print('=' * 78)
    print(f'Tempo total: {fmt_tempo(time.monotonic() - t0)}')
    print(f'Matrizes: {antes} -> {depois} | estruturas unicas: {est["estruturas_unicas"]}')
    print(f'Componentes consultados: {est["componentes_consultados"]}/{est["componentes_a_consultar"]} '
          f'| com pre-requisito: {est["componentes_com_pre_requisito"]} '
          f'| com co-requisito: {est["componentes_com_co_requisito"]} '
          f'| com equivalencia: {est["componentes_com_equivalencia"]}')
    print(f'JSON: {args.saida} ({os.path.getsize(args.saida) / 1e6:.2f} MB)')
    if erros:
        print(f'\nERROS ({len(erros)}), tambem salvos em {ARQ_ERROS_COMPONENTES}:')
        for e in erros:
            print(f' - [{e["rotulo"]}] {e["tipo"]}: {e["mensagem"][:140]}')
            if e.get('debug'):
                print(f'     html: {e["debug"]}')
    if faltam:
        print(f'\nFaltam {len(faltam)} componentes. Rode de novo com --componentes: so busca o que falta.')
    else:
        print('\nSem erros.' if not erros else '')
    return 1 if erros or faltam else 0


async def principal(args) -> int:
    usuario, senha = obter_credenciais(args)
    t0 = time.monotonic()
    progresso = Progresso(0)
    r = Raspador(args, usuario, senha, progresso)
    erros: list = []
    db = novo_db(args.url)
    interrompido = False

    if args.retomar:
        for cand in (args.saida + '.parcial', args.saida):
            if os.path.exists(cand):
                with open(cand, encoding='utf-8') as f:
                    antigo = json.load(f)
                db['cursos'] = antigo.get('cursos', {})
                db['estruturas'] = antigo.get('estruturas', {})
                print(f'Retomando de {cand}: {len(db["cursos"])} cursos ja conhecidos.')
                break
        enxugar_db(db, args.manter_historico)

    print('Fazendo login...')
    await r.conectar()
    print('Abrindo a consulta de estruturas curriculares...')
    cursos = listar_cursos((await r.abrir_busca()).body)
    print(f'{len(cursos)} cursos encontrados no SIGAA.')
    if args.apenas:
        termos = [t.strip().lower() for t in args.apenas.split(',') if t.strip()]
        cursos = [c for c in cursos if any(t == (c['codigo'] or '') or t in c['rotulo'].lower() for t in termos)]
        print(f'Filtro --apenas: {len(cursos)} cursos.')
    if args.limite:
        cursos = cursos[:args.limite]
    if not cursos:
        print('Nenhum curso para processar.')
        await r.fechar()
        return 1

    fila = [c for c in cursos if db['cursos'].get(c['id'], {}).get('status') not in ('ok', 'sem_estruturas')]
    progresso.total = len(fila)
    print(f'{len(fila)} cursos na fila ({len(cursos) - len(fila)} ja concluidos). Delay: {args.delay}s por requisicao.\n')
    progresso.render()

    async def passada(lista):
        for curso in lista:
            progresso.curso = curso['rotulo']
            progresso.matriz_i = progresso.matriz_n = 0
            progresso.log(f'> [{progresso.feitos + 1}/{progresso.total}] {curso["rotulo"]}')
            try:
                await processar_curso(r, db, curso, erros)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # rede de seguranca: nada derruba a bateria inteira
                erros.append({'curso_id': curso['id'], 'rotulo': curso['rotulo'], 'etapa': 'inesperado',
                              'tipo': type(e).__name__, 'mensagem': str(e)[:500], 'quando': agora_iso(), 'debug': None})
                progresso.erros += 1
                progresso.log(f'  ! ERRO INESPERADO [{curso["rotulo"][:50]}]: {type(e).__name__}: {e}')
            progresso.curso_concluido()
            salvar_json(args.saida + '.parcial', montar_saida(db, {'parcial': True}))

    try:
        await passada(fila)
        falhos = [c for c in fila if db['cursos'].get(c['id'], {}).get('status') in ('erro', 'parcial')]
        if falhos:
            progresso.log(f'\nSegunda passada: {len(falhos)} cursos com erro.')
            progresso.total, progresso.feitos = len(falhos), 0
            progresso.reqs_ao_fechar_cursos = progresso.reqs
            await passada(falhos)
    except (asyncio.CancelledError, KeyboardInterrupt):
        interrompido = True
    finally:
        await r.fechar()

    print()
    salvar_json(args.saida, montar_saida(db, {'parcial': interrompido}))
    if os.path.exists(args.saida + '.parcial'):
        os.remove(args.saida + '.parcial')
    if erros:
        salvar_json(ARQ_ERROS, erros)
    elif os.path.exists(ARQ_ERROS):
        os.remove(ARQ_ERROS)
    imprimir_resumo(db, erros, args, t0, interrompido)
    return 1 if erros or interrompido else 0


def main() -> int:
    for fluxo in (sys.stdout, sys.stderr):
        try:
            fluxo.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass
    ap = argparse.ArgumentParser(description='Raspa estruturas curriculares de graduacao do SIGAA UFAL.')
    ap.add_argument('--url', default=URL_PADRAO)
    ap.add_argument('--saida', default=SAIDA_PADRAO, help='JSON final (padrao: matrizes_curriculares.json na raiz)')
    ap.add_argument('--usuario', help='login SIGAA (padrao: env SIGAA_TEST_USERNAME)')
    ap.add_argument('--apenas', help='codigos de curso ou trechos do nome, separados por virgula (ex.: 13216)')
    ap.add_argument('--limite', type=int, help='processa so os N primeiros cursos (teste)')
    ap.add_argument('--delay', type=float, default=1.0, help='segundos entre requisicoes (padrao 1.0)')
    ap.add_argument('--incluir-inativas', action='store_true', help='desmarca "somente estruturas ativas"')
    ap.add_argument('--retomar', action='store_true', help='continua do ultimo JSON/parcial e refaz so o que falhou')
    ap.add_argument('--componentes', action='store_true',
                    help='fase 2: enxuga o JSON existente e busca pre-requisitos/co-requisitos/equivalencias')
    ap.add_argument('--concorrencia', type=int, default=3, help='sessoes (logins) em paralelo na fase --componentes; cada uma faz uma consulta por vez (padrao 3)')
    ap.add_argument('--manter-historico', action='store_true', help='guarda todas as estruturas, nao so a mais atual')
    ap.add_argument('--sem-cache-html', action='store_true', help='nao guarda o HTML das paginas de detalhe')
    ap.add_argument('--reprocessar-html', action='store_true', help='regera o JSON de scraper_html/ sem rede')
    ap.add_argument('--parse-arquivo', help='testa o parser em um HTML salvo e imprime o resultado (sem rede)')
    args = ap.parse_args()

    if args.parse_arquivo:
        with open(args.parse_arquivo, 'rb') as f:
            est = parse_estrutura(decodificar(f.read()))
        est['hash'] = hash_estrutura(conteudo_estrutura(est))
        est['total_componentes'] = contar_componentes(est)
        print(json.dumps(est, ensure_ascii=False, indent=1))
        return 0
    if args.reprocessar_html:
        return reprocessar_html(args)
    try:
        return asyncio.run(principal_componentes(args) if args.componentes else principal(args))
    except KeyboardInterrupt:
        print('\nInterrompido.')
        return 130


if __name__ == '__main__':
    sys.exit(main())
