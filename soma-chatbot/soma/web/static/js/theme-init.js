// Runs before the page is drawn, so a dark theme never flashes light.
(function () {
  var choice = 'system';
  try { choice = localStorage.getItem('soma-theme') || 'system'; } catch (e) { /* storage blocked */ }
  var dark = choice === 'dark' || (choice === 'system' && window.matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
}());
