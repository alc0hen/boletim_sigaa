/*
 * Relatorio da grade curricular: cruza a grade do curso (GET /api/curriculum) com o historico
 * e o semestre atual do aluno. A parte de calculo (compute) nao toca no DOM e pode ser testada
 * com node; render() desenha a aba "Grade".
 */
(function (root) {
  'use strict';

  const norm = t => String(t == null ? '' : t).replace(/\s+/g, ' ').trim().toUpperCase();
  const nameKey = t => norm(t).normalize('NFD').replace(/[\u0300-\u036f]/g, '').replace(/[^A-Z0-9]+/g, ' ').trim();
  // codigos reais: COMP361, CPT0035, CL-INGLÊS0001, L0002, LETP249.1
  const CODE_PAT = '[A-ZÀ-Ü][A-ZÀ-Ü0-9-]*\\d[A-Z0-9.]*';
  const CODE_RE = new RegExp('^(' + CODE_PAT + ')(?=\\s|$)');
  const CODE_PREFIX_RE = new RegExp('^' + CODE_PAT + '\\s*-\\s*');
  const esc = t => String(t == null ? '' : t).replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));

  const MINUSCULAS = new Set(['DE', 'DA', 'DO', 'DAS', 'DOS', 'E', 'EM', 'A', 'O', 'PARA', 'COM', 'NA', 'NO', 'NAS', 'NOS', 'POR', 'AO', 'AOS', 'À', 'ÀS']);
  const ROMANOS = /^(I|II|III|IV|V|VI|VII|VIII|IX|X)$/;
  function titulo(texto) {
    return String(texto || '').split(/(\s+)/).map((w, i) => {
      if (!w.trim()) return w;
      const up = w.toUpperCase();
      if (up !== w) return w;                       // ja tem minusculas: respeita
      if (i > 0 && MINUSCULAS.has(up)) return w.toLowerCase();
      if (ROMANOS.test(up) || /\d/.test(up)) return w;
      return w.charAt(0) + w.slice(1).toLowerCase();
    }).join('');
  }

  // ---- leitura do aluno -----------------------------------------------------------------

  function codeOf(c) {
    for (const campo of [c.code, c.name, c.review_name]) {
      const m = CODE_RE.exec(norm(campo));
      if (m) return m[1];
    }
    return null;
  }

  function displayName(c) {
    const n = String(c.name || '').trim();
    const m = CODE_PREFIX_RE.exec(n.toUpperCase());
    return m ? n.slice(m[0].length) : n;
  }

  function approvalKind(...textos) {
    const st = textos.map(norm).filter(Boolean).join(' ');
    if (!st || st.includes('REPROVADO') || st.includes('TRANCADO') || st.includes('CANCELADO')) return null;
    if (st.includes('DISPENSA') || st.includes('APROVEIT')) return 'dispensa';
    if (st.includes('APROVADO') || st.includes('APPROVED')) return 'aprovado';
    return null;
  }

  function isFailed(...textos) {
    const st = textos.map(norm).filter(Boolean).join(' ');
    return Boolean(st && (st.includes('REPROVADO') || st.includes('FAILED')));
  }

  function recordFailure(map, key, sem, nome, codigo) {
    if (!key) return;
    const prev = map.get(key);
    if (prev) {
      prev.count += 1;
      if (!prev.sems.includes(sem)) prev.sems.push(sem);
      prev.sem = sem;
    } else {
      map.set(key, { sem, sems: [sem], count: 1, nome, temCodigo: !!codigo, codigo });
    }
  }

  function collect(history, live) {
    const ctx = {
      done: new Map(), doneNames: new Map(),
      current: new Map(), currentNames: new Map(),
      failed: new Map(), failedNames: new Map(),
    };
    Object.keys(history || {}).filter(s => /^\d{4}\.\d$/.test(s)).sort().forEach(sem => {
      (history[sem] || []).forEach(c => {
        const st1 = c.status;
        const st2 = c.status_dict && c.status_dict.status;
        const kind = approvalKind(st1, st2);
        const code = codeOf(c);
        const nome = displayName(c);
        if (kind) {
          const info = { sem, kind, nome, temCodigo: !!code, codigo: code };
          if (code) ctx.done.set(code, info);
          // o nome tambem vale: aluno de matriz antiga tem codigos antigos (LETL024) para disciplinas que a grade atual chama de outro codigo
          ctx.doneNames.set(nameKey(nome), info);
        } else if (isFailed(st1, st2)) {
          if (code) recordFailure(ctx.failed, code, sem, nome, code);
          recordFailure(ctx.failedNames, nameKey(nome), sem, nome, code);
        }
      });
    });
    (live || []).forEach(c => {
      if (!c || c.isLoading) return;
      const stt = c.status && c.status.status;
      const code = codeOf(c);
      const nome = displayName(c);
      const kind = approvalKind(stt);
      if (kind) {
        const info = { sem: 'atual', kind, nome, temCodigo: !!code, codigo: code };
        if (code) ctx.done.set(code, info);
        ctx.doneNames.set(nameKey(nome), info);
      } else if (isFailed(stt)) {
        if (code) recordFailure(ctx.failed, code, 'atual', nome, code);
        recordFailure(ctx.failedNames, nameKey(nome), 'atual', nome, code);
      } else {
        const info = { sem: 'atual', nome };
        if (code) ctx.current.set(code, info);
        ctx.currentNames.set(nameKey(nome), info);
      }
    });
    return ctx;
  }

  // ---- expressoes de requisito: "COMP1" | {e:[...]} | {ou:[...]} | {texto} ------------------

  function satisfaz(expr, has) {
    if (expr == null) return true;
    if (typeof expr === 'string') return has(expr);
    if (expr.texto !== undefined) return null;             // nao deu para ler: desconhecido
    if (expr.e) {
      const r = expr.e.map(x => satisfaz(x, has));
      if (r.includes(false)) return false;
      return r.includes(null) ? null : true;
    }
    if (expr.ou) {
      const r = expr.ou.map(x => satisfaz(x, has));
      if (r.includes(true)) return true;
      return r.includes(null) ? null : false;
    }
    return null;
  }

  function codigosUsados(expr, has) {
    if (typeof expr === 'string') return has(expr) ? [expr] : [];
    if (!expr || expr.texto !== undefined) return [];
    if (expr.e) return expr.e.flatMap(x => codigosUsados(x, has));
    if (expr.ou) { for (const x of expr.ou) { if (satisfaz(x, has) === true) return codigosUsados(x, has); } }
    return [];
  }

  // ---- calculo --------------------------------------------------------------------------

  function compute(slice, history, live) {
    const ctx = collect(history, live);
    const est = slice.estrutura;
    const reqs = slice.componentes || {};
    const todos = [...Object.values(est.periodos).flat(), ...(est.optativos || []), ...(est.complementares || [])];
    const eqPorCodigo = {};
    todos.forEach(c => { const r = reqs[String(c.sigaa_id)]; if (r && r.eq) eqPorCodigo[c.codigo] = r.eq; });

    const feitoDireto = code => ctx.done.has(code);
    const feito = (code, prof) => {
      if (feitoDireto(code)) return true;
      if (prof > 3 || !eqPorCodigo[code]) return false;
      return satisfaz(eqPorCodigo[code], c => feito(c, (prof || 0) + 1)) === true;
    };
    const cursando = code => ctx.current.has(code);
    const usadas = new Set();

    function classificar(comp) {
      const r = reqs[String(comp.sigaa_id)] || {};
      const chave = nameKey(comp.nome);
      const direto = ctx.done.get(comp.codigo) || ctx.doneNames.get(chave);
      if (direto) {
        usadas.add(comp.codigo); usadas.add('n:' + chave); if (direto.codigo) usadas.add(direto.codigo);
        return { status: 'concluida', sem: direto.sem, dispensa: direto.kind === 'dispensa' };
      }
      if (r.eq && satisfaz(r.eq, c => feito(c, 0)) === true) {
        const via = codigosUsados(r.eq, c => feito(c, 0));
        via.forEach(c => usadas.add(c));
        const info = ctx.done.get(via[0]);
        return { status: 'concluida', via, sem: info ? info.sem : null };
      }
      if (ctx.current.has(comp.codigo) || ctx.currentNames.has(chave)) {
        const failInfo = ctx.failed.get(comp.codigo) || ctx.failedNames.get(chave);
        return failInfo ? { status: 'cursando', reprovadaAntes: failInfo } : { status: 'cursando' };
      }
      if (r.eq) {
        const emCurso = codigosUsados(r.eq, c => cursando(c) || feito(c, 0));
        if (emCurso.length && satisfaz(r.eq, c => cursando(c) || feito(c, 0)) === true) return { status: 'cursando', via: emCurso };
      }
      const failInfo = ctx.failed.get(comp.codigo) || ctx.failedNames.get(chave);
      if (failInfo) {
        const preOk = slice.tem_requisitos ? satisfaz(r.pre, c => feito(c, 0)) : null;
        const coOk = slice.tem_requisitos ? satisfaz(r.co, c => feito(c, 0) || cursando(c)) : null;
        return {
          status: 'reprovada',
          sem: failInfo.sem,
          sems: failInfo.sems,
          count: failInfo.count,
          pre: r.pre || null,
          co: coOk === false ? r.co : null,
          preOk,
          coOk,
        };
      }
      if (!slice.tem_requisitos) return { status: 'pendente' };
      const preOk = satisfaz(r.pre, c => feito(c, 0));
      const coOk = satisfaz(r.co, c => feito(c, 0) || cursando(c));
      if (preOk === false || coOk === false) return { status: 'bloqueada', pre: r.pre || null, co: coOk === false ? r.co : null, preOk, coOk };
      return { status: 'disponivel' };
    }

    const item = comp => Object.assign({ codigo: comp.codigo, nome: comp.nome, ch: comp.ch || 0, req: reqs[String(comp.sigaa_id)] || {} }, classificar(comp));
    const soma = (itens, f) => itens.reduce((s, i) => s + (f(i) ? i.ch : 0), 0);

    const periodos = Object.keys(est.periodos).sort((a, b) => Number(a) - Number(b)).map(nivel => {
      const itens = est.periodos[nivel].map(item);
      return {
        nivel, itens,
        concluidas: itens.filter(i => i.status === 'concluida').length, total: itens.length,
        chConcluida: soma(itens, i => i.status === 'concluida'), chTotal: soma(itens, () => true),
      };
    });
    const optItens = (est.optativos || []).map(item);
    optItens.sort((a, b) => (a.status === 'concluida' ? 0 : 1) - (b.status === 'concluida' ? 0 : 1) || a.nome.localeCompare(b.nome, 'pt'));
    const chk = est.carga_horaria || {};
    const optativas = {
      itens: optItens,
      concluidas: optItens.filter(i => i.status === 'concluida').length,
      chConcluida: soma(optItens, i => i.status === 'concluida'),
      chMinima: chk.carga_horaria_optativa_minima || 0,
    };
    const obrig = periodos.flatMap(p => p.itens);
    const resumo = {
      total: obrig.length,
      concluidas: obrig.filter(i => i.status === 'concluida').length,
      cursando: obrig.filter(i => i.status === 'cursando').length,
      reprovadas: obrig.filter(i => i.status === 'reprovada').length,
      disponiveis: obrig.filter(i => i.status === 'disponivel').length,
      bloqueadas: obrig.filter(i => i.status === 'bloqueada').length,
      pendentes: obrig.filter(i => i.status === 'pendente').length,
      chTotal: soma(obrig, () => true),
      chConcluida: soma(obrig, i => i.status === 'concluida'),
      chCursando: soma(obrig, i => i.status === 'cursando'),
      complementarMinima: chk.carga_horaria_complementar_minima || 0,
    };

    // cursadas e aprovadas que nao aparecem em nenhuma lista desta matriz
    const foraDaGrade = [];
    ctx.done.forEach((info, code) => { if (!usadas.has(code) && !todos.some(c => c.codigo === code)) foraDaGrade.push({ codigo: code, nome: info.nome, sem: info.sem }); });
    ctx.doneNames.forEach((info, key) => { if (!info.temCodigo && !usadas.has('n:' + key) && !todos.some(c => nameKey(c.nome) === key)) foraDaGrade.push({ codigo: null, nome: info.nome, sem: info.sem }); });
    foraDaGrade.sort((a, b) => String(a.sem).localeCompare(String(b.sem)) || String(a.nome).localeCompare(String(b.nome), 'pt'));

    const primeiroSemestre = Object.keys(history || {}).filter(s => /^\d{4}\.\d$/.test(s)).sort()[0] || null;
    return { periodos, optativas, resumo, foraDaGrade, primeiroSemestre, semRequisitos: !slice.tem_requisitos, feito: code => feito(code, 0) };
  }

  // ---- desenho --------------------------------------------------------------------------

  // Curso que quase nao cadastrou pre-requisitos no SIGAA: sem este aviso, tudo parece "Disponivel" por defeito
  function avisoRequisitos(slice) {
    const rc = slice.requisitos_cadastrados;
    if (!slice.tem_requisitos || !rc || !rc.total || rc.com / rc.total >= 0.1) return '';
    const quase = rc.com ? `Só ${rc.com} de ${rc.total} disciplinas desta grade têm pré-requisito cadastrado` : 'Nenhuma disciplina desta grade tem pré-requisito cadastrado';
    return `<div class="gr-aviso"><b>Pré-requisitos não cadastrados no SIGAA.</b> ${quase}, então quase tudo aparece como Disponível, mesmo que o PPC do curso exija uma ordem. Confira a ordem das disciplinas no PPC ou com a coordenação antes de se matricular.</div>`;
  }

  // Quem entrou antes da matriz vigente cursou outra grade (outros codigos); o casamento aqui e por codigo, equivalencia e nome
  function avisoMatriz(slice, res) {
    const ini = res.primeiroSemestre, desde = slice.matriz && slice.matriz.ano_periodo;
    if (!ini || !desde || ini >= desde) return '';
    return `<div class="gr-aviso"><b>Você começou em ${esc(ini)}, antes desta matriz (${esc(desde)}).</b> Suas primeiras disciplinas são de uma grade anterior, que não temos cadastrada. Casamos pelo código, pelas equivalências do SIGAA e pelo nome, mas alguma disciplina concluída pode aparecer como pendente. Confira com a coordenação.</div>`;
  }

  const ROTULO = { concluida: 'Concluída', cursando: 'Cursando', reprovada: 'Reprovada', disponivel: 'Disponível', bloqueada: 'Bloqueada', pendente: 'Pendente' };
  const FILTROS = [['todas', 'Todas'], ['reprovada', 'Reprovadas'], ['pendentes', 'A cursar'], ['cursando', 'Cursando'], ['concluida', 'Concluídas']];
  const estado = { filtro: 'todas', abertos: new Set(['1']), foraAberto: false, optAberto: false };

  function exprHtml(expr, feito) {
    if (typeof expr === 'string') return `<span class="gr-cod ${feito(expr) ? 'ok' : 'falta'}">${esc(expr)}</span>`;
    if (!expr) return '';
    if (expr.texto !== undefined) return esc(expr.texto);
    const op = expr.e ? ' e ' : ' ou ';
    const partes = (expr.e || expr.ou).map(x => {
      const h = exprHtml(x, feito);
      return typeof x === 'string' ? h : `(${h})`;
    });
    return partes.join(op);
  }

  function filtra(i) {
    if (estado.filtro === 'todas') return true;
    if (estado.filtro === 'pendentes') return i.status !== 'concluida' && i.status !== 'cursando';
    return i.status === estado.filtro;
  }

  function linha(i, ctxFeito) {
    const meta = [];
    if (i.status === 'concluida') {
      if (i.via && i.via.length) meta.push(`por equivalência (${esc(i.via.join(', '))})`);
      if (i.dispensa) meta.push('dispensada');
      if (i.sem && i.sem !== 'atual') meta.push(esc(i.sem));
    } else if (i.status === 'cursando') {
      if (i.via && i.via.length) meta.push(`por equivalência (${esc(i.via.join(', '))})`);
      if (i.reprovadaAntes) meta.push(`reprovada em ${esc(i.reprovadaAntes.sems.join(', '))}`);
    } else if (i.status === 'reprovada') {
      const semsTxt = (i.sems && i.sems.length ? i.sems : [i.sem]).filter(Boolean).map(s => s === 'atual' ? 'semestre atual' : s).join(', ');
      if (semsTxt) meta.push(`reprovada em ${esc(semsTxt)}`);
      if (i.count > 1) meta.push(`${i.count}×`);
    } else if (i.status === 'bloqueada') {
      const partes = [];
      if (i.preOk === false) partes.push(`Pré-requisito: ${exprHtml(i.pre, ctxFeito)}`);
      if (i.coOk === false) partes.push(`Co-requisito: ${exprHtml(i.co, ctxFeito)}`);
      meta.push(partes.join(' · '));
    }
    return `<div class="gr-item gr-${i.status}">
      <span class="gr-dot"></span>
      <div class="gr-info"><div class="gr-nome">${esc(titulo(i.nome))}</div>
        <div class="gr-meta"><span class="gr-code">${esc(i.codigo)}</span>${i.ch ? ` · ${i.ch} h` : ''}${meta.length ? ` · ${meta.join(' · ')}` : ''}</div></div>
      <span class="gr-pill">${ROTULO[i.status]}</span></div>`;
  }

  function barra(valor, total, cor) {
    const pct = total ? Math.min(100, Math.round(valor / total * 100)) : 0;
    return `<div class="gr-bar"><div class="gr-bar-fill" style="width:${pct}%;background:${cor}"></div></div>`;
  }

  function render(el, slice, res, onChange) {
    const feito = res.feito || (() => false);
    const r = res.resumo;
    const curso = titulo(String(slice.curso.rotulo).split(' - ')[0]);
    const matriz = slice.matriz;
    const pct = r.chTotal ? Math.round(r.chConcluida / r.chTotal * 100) : 0;
    let html = `
      <div class="gr-head">
        <div class="gr-eyebrow">Grade curricular</div>
        <h2 class="gr-title">${esc(curso)}</h2>
        <div class="gr-sub">Matriz ${esc(matriz.sufixo || '')} · desde ${esc(matriz.ano_periodo)}${matriz.situacao ? ' · ' + esc(titulo(matriz.situacao.toLowerCase())) : ''}</div>
      </div>
      <div class="stat-grid gr-stats">
        <div class="stat-box"><div class="stat-val" style="color:var(--success)">${r.concluidas}<span class="gr-de">/${r.total}</span></div><div class="stat-lbl">Obrigatórias concluídas</div></div>
        <div class="stat-box"><div class="stat-val" style="color:var(--accent)">${r.cursando}</div><div class="stat-lbl">Cursando agora</div></div>
        <div class="stat-box"><div class="stat-val" style="color:#fff">${slice.tem_requisitos ? r.disponiveis : r.total - r.concluidas - r.cursando}</div><div class="stat-lbl">${slice.tem_requisitos ? 'Disponíveis' : 'Faltam'}</div></div>
        <div class="stat-box"><div class="stat-val" style="color:#00ffff">${pct}%</div><div class="stat-lbl">Carga horária obrigatória</div></div>
      </div>
      <div class="gr-prog">
        <div class="gr-prog-row"><span>Obrigatórias</span><b>${r.chConcluida} / ${r.chTotal} h</b></div>${barra(r.chConcluida, r.chTotal, 'var(--success)')}
        <div class="gr-prog-row"><span>Optativas</span><b>${res.optativas.chConcluida} / ${res.optativas.chMinima} h</b></div>${barra(res.optativas.chConcluida, res.optativas.chMinima, 'var(--accent)')}
      </div>
      ${avisoMatriz(slice, res)}${avisoRequisitos(slice)}
      <div class="gr-chips">${FILTROS.map(([k, n]) => `<button type="button" class="gr-chip${estado.filtro === k ? ' active' : ''}" data-gr-filtro="${k}">${n}</button>`).join('')}</div>`;

    res.periodos.forEach(p => {
      const itens = p.itens.filter(filtra);
      if (!itens.length) return;
      const aberto = estado.filtro !== 'todas' || estado.abertos.has(p.nivel);
      html += `<details class="gr-period" data-nivel="${esc(p.nivel)}"${aberto ? ' open' : ''}>
        <summary><span class="gr-period-t">${esc(p.nivel)}º período</span>
          <span class="gr-period-n">${p.concluidas}/${p.total}</span>${barra(p.concluidas, p.total, 'var(--success)')}</summary>
        <div class="gr-list">${itens.map(i => linha(i, feito)).join('')}</div></details>`;
    });

    const opt = res.optativas.itens.filter(filtra);
    if (opt.length) {
      html += `<details class="gr-period" data-especial="opt"${estado.optAberto ? ' open' : ''}>
        <summary><span class="gr-period-t">Optativas</span><span class="gr-period-n">${res.optativas.concluidas} cursadas</span>${barra(res.optativas.chConcluida, res.optativas.chMinima, 'var(--accent)')}</summary>
        <div class="gr-list">${opt.map(i => linha(i, feito)).join('')}</div></details>`;
    }
    if (res.foraDaGrade.length && estado.filtro === 'todas') {
      html += `<details class="gr-period" data-especial="fora"${estado.foraAberto ? ' open' : ''}>
        <summary><span class="gr-period-t">Fora desta grade</span><span class="gr-period-n">${res.foraDaGrade.length}</span></summary>
        <div class="gr-list">${res.foraDaGrade.map(f => `<div class="gr-item gr-concluida"><span class="gr-dot"></span><div class="gr-info"><div class="gr-nome">${esc(titulo(f.nome))}</div><div class="gr-meta">${f.codigo ? `<span class="gr-code">${esc(f.codigo)}</span> · ` : ''}${esc(f.sem === 'atual' ? 'semestre atual' : f.sem)}</div></div><span class="gr-pill">Concluída</span></div>`).join('')}</div></details>`;
    }
    html += `<p class="gr-nota">${r.complementarMinima ? `Atividades complementares (${r.complementarMinima} h) não aparecem no histórico e ficam de fora da conta. ` : ''}${res.semRequisitos ? 'Pré-requisitos e equivalências ainda não estão disponíveis para esta grade.' : ''}</p>`;

    el.innerHTML = html;
    el.querySelectorAll('[data-gr-filtro]').forEach(b => b.addEventListener('click', () => { estado.filtro = b.dataset.grFiltro; onChange(); }));
    el.querySelectorAll('details.gr-period').forEach(d => d.addEventListener('toggle', () => {
      if (d.dataset.especial === 'opt') estado.optAberto = d.open;
      else if (d.dataset.especial === 'fora') estado.foraAberto = d.open;
      else if (d.dataset.nivel && estado.filtro === 'todas') { d.open ? estado.abertos.add(d.dataset.nivel) : estado.abertos.delete(d.dataset.nivel); }
    }));
  }

  const api = { compute, render, collect, satisfaz, codeOf, nameKey, approvalKind, titulo, _estado: estado };
  root.Curriculum = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);
