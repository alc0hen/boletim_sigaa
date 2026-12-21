// Dados do servidor (JSON em #app-data) e inicio antecipado do stream de notas, antes do dashboard.js carregar.
(function () {
  var el = document.getElementById('app-data');
  var data = {};
  try { data = JSON.parse(el ? el.textContent : '{}') || {}; } catch (e) { data = {}; }
  window.__initialProfile = data.initial_profile || null;
  window.APP_CONFIG = data.app_config || {};
  if (location.pathname === '/dashboard') {
    var url = '/api/stream_grades' + (window.__initialProfile ? '?has_profile=1' : '');
    window.__earlyStream = fetch(url).catch(function () { return null; });
  }
})();
