(() => {
  const buttons = document.querySelectorAll('.copy-pin-btn[data-copy-target]');
  if (!buttons.length) return;

  const fallbackCopy = (value) => {
    const tmp = document.createElement('textarea');
    tmp.value = value;
    tmp.setAttribute('readonly', '');
    tmp.style.position = 'absolute';
    tmp.style.left = '-9999px';
    document.body.append(tmp);
    tmp.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch (_) { ok = false; }
    tmp.remove();
    return ok;
  };

  buttons.forEach((btn) => {
    btn.addEventListener('click', async () => {
      const target = document.getElementById(btn.dataset.copyTarget);
      if (!target) return;
      const code = (target.textContent || '').trim();
      if (!code) return;
      let copied = false;
      if (navigator.clipboard && window.isSecureContext) {
        try {
          await navigator.clipboard.writeText(code);
          copied = true;
        } catch (_) {
          copied = fallbackCopy(code);
        }
      } else {
        copied = fallbackCopy(code);
      }
      const statusId = btn.dataset.copyStatus;
      const statusEl = statusId ? document.getElementById(statusId) : null;
      const original = btn.dataset.originalLabel || btn.textContent;
      btn.dataset.originalLabel = original;
      if (copied) {
        btn.textContent = 'Copied!';
        if (statusEl) statusEl.textContent = `Copied pickup code ${code}.`;
      } else if (statusEl) {
        statusEl.textContent = `Select and copy code: ${code}`;
      }
      window.setTimeout(() => {
        btn.textContent = original;
      }, 2000);
    });
  });
})();
