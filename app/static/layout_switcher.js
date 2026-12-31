/* =====================================================================
   BOLETIM APP — Dossier Layout Bootstrap
   Ativa o tema arquitetural Dossiê por padrão e injeta o fundo
   atmosférico (grid + ruído + scanline sutil na cor da instituição).
   Botão de reversão removido a pedido do usuário.
   ===================================================================== */
(function () {
  document.documentElement.setAttribute('data-layout', 'dossier');

  // Modo leve automático para dispositivos com menos de 6 GB de RAM
  // (navigator.deviceMemory está disponível em navegadores Chromium e arredonda para 0.25..8)
  try {
    if (typeof navigator.deviceMemory === 'number' && navigator.deviceMemory < 6) {
      document.documentElement.setAttribute('data-motion', 'lite');
    }
  } catch (e) {}

  function ensureBackdrop() {
    if (document.querySelector('.dossier-backdrop')) return;
    var backdrop = document.createElement('div');
    backdrop.className = 'dossier-backdrop';
    backdrop.setAttribute('aria-hidden', 'true');
    backdrop.innerHTML =
      '<div class="dossier-grid"></div>' +
      '<div class="dossier-noise"></div>' +
      '<div class="dossier-scanline"></div>';
    document.body.insertBefore(backdrop, document.body.firstChild);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', ensureBackdrop);
  } else {
    ensureBackdrop();
  }
})();
