(() => {
  const navToggle = document.getElementById('mobile-nav-toggle');
  const primaryNav = document.getElementById('primary-nav');

  if (navToggle && primaryNav) {
    const closeNav = () => {
      primaryNav.classList.remove('is-open');
      navToggle.setAttribute('aria-expanded', 'false');
    };

    navToggle.addEventListener('click', () => {
      const open = primaryNav.classList.toggle('is-open');
      navToggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    });

    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && primaryNav.classList.contains('is-open')) {
        closeNav();
        navToggle.focus();
      }
    });

    primaryNav.querySelectorAll('a').forEach((link) => {
      link.addEventListener('click', closeNav);
    });
  }

  document.addEventListener('submit', (event) => {
    const form = event.target;
    if (!form || form.tagName !== 'FORM') return;

    if (form.dataset && form.dataset.confirm) {
      if (!window.confirm(form.dataset.confirm)) {
        event.preventDefault();
        return;
      }
    }

    const method = (form.getAttribute('method') || 'get').toLowerCase();
    const action = (form.getAttribute('action') || '').toLowerCase();
    if (
      method !== 'post'
      || form.id === 'order-form'
      || form.hasAttribute('data-no-disable')
      || action.includes('export')
      || action.includes('download')
    ) {
      return;
    }

    if (form.dataset.cpSubmitting === '1') {
      event.preventDefault();
      return;
    }

    const submitter = event.submitter || form.querySelector('button[type="submit"], button:not([type])');
    form.dataset.cpSubmitting = '1';

    // Defer disabling until after the browser packages button[name][value] and form data.
    window.setTimeout(() => {
      if (event.defaultPrevented) {
        delete form.dataset.cpSubmitting;
        return;
      }
      if (submitter && !submitter.disabled) {
        submitter.dataset.originalLabel = submitter.textContent;
        submitter.disabled = true;
        submitter.setAttribute('aria-busy', 'true');
      }
      window.setTimeout(() => {
        delete form.dataset.cpSubmitting;
        if (submitter) {
          submitter.disabled = false;
          submitter.removeAttribute('aria-busy');
        }
      }, 6000);
    }, 0);
  });
})();
