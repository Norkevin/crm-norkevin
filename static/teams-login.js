(() => {
  const form = document.querySelector('[data-portal-login]');
  if (!form) return;
  const params = new URLSearchParams(location.hash.slice(1));
  const access = params.get('invite') || params.get('access');
  if (access) {
    form.elements.code.value = access;
    form.hidden = false;
    history.replaceState(null, '', location.pathname + location.search);
  }
  if (access || form.dataset.autoLogin === 'true') form.requestSubmit();
})();
