(() => {
  const option = document.getElementById('reylexLogin');
  if (!option) return;
  fetch('/api/reylex/status', { credentials: 'same-origin', cache: 'no-store' })
    .then(r => r.ok ? r.json() : null)
    .then(result => { option.hidden = result?.enabled !== true; })
    .catch(() => {});
})();
