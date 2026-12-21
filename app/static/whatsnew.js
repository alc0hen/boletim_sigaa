// Pop-up de novidades: aparece uma unica vez por usuario e por versao.
// Para anunciar algo novo no futuro, troque VERSION e a lista ITEMS.
// Para rever sem esperar: abra o painel com ?whatsnew=1
(function () {
  const VERSION = '2026-12';
  const ITEMS = [
    ['Grade curricular', 'nova aba com o que você já concluiu, está cursando e ainda falta.'],
    ['REAV', 'quanto tirar para fugir da Final, em cada disciplina.'],
    ['Faltas em dias', 'o limite agora aparece em dias.'],
    ['Fora da conta', 'tire uma disciplina dos cálculos para simular cenários.'],
    ['Conquista lendária', 'Guerrilheiro de Elite, nos Troféus.'],
  ];

  function userKey() {
    const u = (window.APP_CONFIG && window.APP_CONFIG.currentUser) || 'guest';
    return 'whatsnew_' + VERSION + '_' + u;
  }
  const esc = s => String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

  function close(overlay) {
    try { localStorage.setItem(userKey(), '1'); } catch (e) { /* modo privado: so nao lembra */ }
    overlay.classList.remove('open');
    setTimeout(() => overlay.remove(), 260);
    document.removeEventListener('keydown', overlay._onKey);
  }

  function open() {
    if (document.getElementById('wn-overlay')) return;
    const overlay = document.createElement('div');
    overlay.id = 'wn-overlay';
    overlay.className = 'wn-overlay';
    overlay.setAttribute('role', 'dialog');
    overlay.setAttribute('aria-modal', 'true');
    overlay.setAttribute('aria-labelledby', 'wn-title');
    overlay.innerHTML = `
      <div class="wn-card">
        <div class="wn-head"><h2 id="wn-title">Novidades</h2><button type="button" class="wn-x" id="wn-x" aria-label="Fechar">×</button></div>
        <ul class="wn-list">
          ${ITEMS.map(i => `<li><b>${esc(i[0])}</b> ${esc(i[1])}</li>`).join('')}
        </ul>
        <p class="wn-soon"><b>Em breve:</b> módulo de matrícula online.</p>
        <button type="button" class="wn-btn" id="wn-ok">Entendi</button>
      </div>`;
    document.body.appendChild(overlay);
    requestAnimationFrame(() => overlay.classList.add('open'));
    overlay._onKey = e => { if (e.key === 'Escape') close(overlay); };
    document.addEventListener('keydown', overlay._onKey);
    overlay.addEventListener('click', e => { if (e.target === overlay) close(overlay); });
    overlay.querySelector('#wn-ok').addEventListener('click', () => close(overlay));
    overlay.querySelector('#wn-x').addEventListener('click', () => close(overlay));
    overlay.querySelector('#wn-ok').focus();
  }

  window.addEventListener('load', () => {
    const forced = new URLSearchParams(location.search).has('whatsnew');
    const cfg = window.APP_CONFIG || {};
    const demo = location.pathname === '/demo';
    let seen = false;
    try { seen = !!localStorage.getItem(userKey()); } catch (e) { /* ignora */ }
    // quem ainda esta no onboarding inicial nao recebe o aviso por cima
    if (!forced && (seen || (!demo && !cfg.hasCompletedOnboarding))) return;
    setTimeout(open, 1200);
  });
})();
