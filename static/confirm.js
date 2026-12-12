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

  // Light / Dark Theme Persistence
  const themeBtn = document.getElementById('theme-toggle-btn');
  const applyTheme = (theme) => {
    const resolved = theme === 'dark' ? 'dark' : 'light';
    if (resolved === 'dark') {
      document.documentElement.dataset.theme = 'dark';
    } else {
      delete document.documentElement.dataset.theme;
    }
    if (themeBtn) {
      themeBtn.setAttribute('aria-pressed', resolved === 'dark' ? 'true' : 'false');
      const lbl = themeBtn.querySelector('.theme-toggle-label');
      if (lbl) lbl.textContent = resolved === 'dark' ? 'Light' : 'Dark';
    }
  };

  try {
    const savedTheme = window.localStorage.getItem('cp-theme');
    if (savedTheme === 'dark' || savedTheme === 'light') {
      applyTheme(savedTheme);
    }
  } catch {
    // Ignore storage unavailability
  }

  if (themeBtn) {
    themeBtn.addEventListener('click', () => {
      const isDark = document.documentElement.dataset.theme === 'dark';
      const next = isDark ? 'light' : 'dark';
      applyTheme(next);
      try {
        window.localStorage.setItem('cp-theme', next);
      } catch {
        // Ignore storage unavailability
      }
    });
  }

  // Accessible Password Visibility Toggles
  document.querySelectorAll('input[type="password"]').forEach((input) => {
    if (input.closest('.pwd-field-wrap')) return;
    const parent = input.parentElement;
    if (!parent) return;

    const wrap = document.createElement('div');
    wrap.className = 'pwd-field-wrap';
    parent.insertBefore(wrap, input);
    wrap.appendChild(input);

    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'secondary btn-sm pwd-toggle-btn';
    toggle.setAttribute('aria-pressed', 'false');
    toggle.setAttribute('aria-label', 'Show password');
    toggle.textContent = 'Show';
    toggle.addEventListener('click', () => {
      const showing = input.type === 'text';
      input.type = showing ? 'password' : 'text';
      toggle.setAttribute('aria-pressed', showing ? 'false' : 'true');
      toggle.setAttribute('aria-label', showing ? 'Show password' : 'Hide password');
      toggle.textContent = showing ? 'Show' : 'Hide';
    });
    wrap.appendChild(toggle);
  });

  // Accessible Modal Confirmation Dialog + Duplicate Submit Guard
  const dialog = document.getElementById('cp-confirm-dialog');
  const dialogMsg = document.getElementById('cp-confirm-message');
  const dialogCancel = document.getElementById('cp-confirm-cancel');
  const dialogAccept = document.getElementById('cp-confirm-accept');
  let pendingConfirmForm = null;
  let pendingConfirmSubmitter = null;

  const openConfirmModal = (message, form, submitter) => {
    if (!dialog || typeof dialog.showModal !== 'function') {
      if (window.confirm(message)) {
        form.dataset.cpConfirmed = '1';
        if (typeof form.requestSubmit === 'function') {
          form.requestSubmit(submitter || undefined);
        } else {
          form.submit();
        }
      }
      return;
    }
    pendingConfirmForm = form;
    pendingConfirmSubmitter = submitter || null;
    if (dialogMsg) dialogMsg.textContent = message;
    dialog.showModal();
    if (dialogCancel) dialogCancel.focus();
  };

  if (dialogCancel && dialog) {
    dialogCancel.addEventListener('click', () => {
      pendingConfirmForm = null;
      pendingConfirmSubmitter = null;
      dialog.close();
    });
  }

  if (dialogAccept && dialog) {
    dialogAccept.addEventListener('click', () => {
      const targetForm = pendingConfirmForm;
      const targetSubmitter = pendingConfirmSubmitter;
      pendingConfirmForm = null;
      pendingConfirmSubmitter = null;
      dialog.close();
      if (targetForm) {
        targetForm.dataset.cpConfirmed = '1';
        if (typeof targetForm.requestSubmit === 'function') {
          targetForm.requestSubmit(targetSubmitter || undefined);
        } else {
          targetForm.submit();
        }
      }
    });
  }

  document.addEventListener('submit', (event) => {
    const form = event.target;
    if (!form || form.tagName !== 'FORM') return;

    const submitter = event.submitter || form.querySelector('button[type="submit"], button:not([type])');
    const confirmText = (submitter && submitter.dataset && submitter.dataset.confirm)
      || (form.dataset && form.dataset.confirm);

    if (confirmText) {
      if (form.dataset.cpConfirmed === '1') {
        delete form.dataset.cpConfirmed;
      } else {
        event.preventDefault();
        openConfirmModal(confirmText, form, submitter);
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

  // Non-destructive client-side table pagination (keeps all rows in DOM for accessibility/tests)
  document.querySelectorAll('table[data-paginate-table]').forEach((table) => {
    const pageSize = Math.max(5, Number.parseInt(table.dataset.paginateTable || '12', 10));
    const tbody = table.querySelector('tbody');
    if (!tbody) return;
    const rows = Array.from(tbody.querySelectorAll('tr'));
    if (rows.length <= pageSize) return;

    let currentPage = 1;
    let showAll = false;
    const totalPages = Math.ceil(rows.length / pageSize);

    const pager = document.createElement('div');
    pager.className = 'table-pager';
    const info = document.createElement('span');
    const controls = document.createElement('div');
    controls.className = 'nav';
    const prevBtn = document.createElement('button');
    prevBtn.type = 'button';
    prevBtn.className = 'secondary btn-sm';
    prevBtn.textContent = 'Previous';
    const nextBtn = document.createElement('button');
    nextBtn.type = 'button';
    nextBtn.className = 'secondary btn-sm';
    nextBtn.textContent = 'Next';
    const allBtn = document.createElement('button');
    allBtn.type = 'button';
    allBtn.className = 'secondary btn-sm';
    allBtn.textContent = `Show all (${rows.length})`;

    const renderPage = () => {
      const start = (currentPage - 1) * pageSize;
      const end = start + pageSize;
      rows.forEach((row, idx) => {
        row.classList.toggle('is-page-hidden', !showAll && (idx < start || idx >= end));
      });
      if (showAll) {
        info.textContent = `Showing all ${rows.length} rows`;
        prevBtn.disabled = true;
        nextBtn.disabled = true;
        allBtn.textContent = 'Paginate';
      } else {
        info.textContent = `Showing ${start + 1}–${Math.min(end, rows.length)} of ${rows.length} · Page ${currentPage}/${totalPages}`;
        prevBtn.disabled = currentPage <= 1;
        nextBtn.disabled = currentPage >= totalPages;
        allBtn.textContent = `Show all (${rows.length})`;
      }
    };

    prevBtn.addEventListener('click', () => {
      if (currentPage > 1) {
        currentPage -= 1;
        renderPage();
      }
    });
    nextBtn.addEventListener('click', () => {
      if (currentPage < totalPages) {
        currentPage += 1;
        renderPage();
      }
    });
    allBtn.addEventListener('click', () => {
      showAll = !showAll;
      renderPage();
    });

    controls.append(prevBtn, nextBtn, allBtn);
    pager.append(info, controls);
    const wrap = table.closest('.tablewrap') || table;
    wrap.insertAdjacentElement('afterend', pager);
    renderPage();
  });
})();
