(() => {
  const installBtn = document.getElementById('pwa-install-btn');
  const helpBtn = document.getElementById('pwa-install-help-btn');
  const guidePanel = document.getElementById('pwa-install-guide');
  const guideSteps = document.getElementById('pwa-install-steps');
  const guideClose = document.getElementById('pwa-guide-close');
  const connBanner = document.getElementById('pwa-connection-banner');
  const updateBanner = document.getElementById('pwa-update-banner');
  const updateApplyBtn = document.getElementById('pwa-update-apply');
  const updateDismissBtn = document.getElementById('pwa-update-dismiss');
  const offlineRetryBtn = document.getElementById('offline-retry-btn');

  let deferredPrompt = null;
  let waitingWorker = null;
  let refreshing = false;
  let wasOffline = !navigator.onLine;
  let onlineTimer = null;

  const isStandaloneMode = () => (
    (window.matchMedia && (
      window.matchMedia('(display-mode: standalone)').matches
      || window.matchMedia('(display-mode: fullscreen)').matches
      || window.matchMedia('(display-mode: minimal-ui)').matches
    ))
    || window.navigator.standalone === true
  );

  const browserInstallCopy = () => {
    const ua = navigator.userAgent || '';
    const isIos = /iPad|iPhone|iPod/.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
    const isMacSafari = /Macintosh/.test(ua) && /Safari/.test(ua) && !/Chrome|Chromium|Edg|Firefox|OPR/.test(ua);
    const isFirefox = /Firefox/.test(ua);
    const isEdge = /Edg\//.test(ua);
    const httpsNote = (location.protocol !== 'https:' && !['localhost', '127.0.0.1'].includes(location.hostname))
      ? ' Mobile browsers require HTTPS to install web apps.'
      : '';

    if (isIos) {
      return `On iOS Safari, tap the Share button at the bottom or top bar, then select "Add to Home Screen" and tap "Add".${httpsNote}`;
    }
    if (isMacSafari) {
      return `On macOS Safari, click File -> "Add to Dock" (or use the Share menu) to install CampusPrint.${httpsNote}`;
    }
    if (isFirefox) {
      return `On Firefox Android, open the browser menu (three dots) and choose "Install" or "Add app to Home screen". Desktop Firefox requires a Chromium-based browser or Safari for app installation.${httpsNote}`;
    }
    if (isEdge) {
      return `In Microsoft Edge, click the App Available icon in the address bar (or Menu -> Apps -> "Install CampusPrint").${httpsNote}`;
    }
    return `In Chrome or Chromium-based browsers, open the browser menu or address bar install icon and choose "Install CampusPrint" (or "Add to Home screen").${httpsNote}`;
  };

  const heroInstallTriggers = Array.from(document.querySelectorAll('[data-pwa-install-trigger]'));

  const syncInstallVisibility = () => {
    if (isStandaloneMode()) {
      if (installBtn) installBtn.hidden = true;
      if (helpBtn) helpBtn.hidden = true;
      if (guidePanel) guidePanel.hidden = true;
      heroInstallTriggers.forEach((btn) => { btn.hidden = true; });
      return;
    }
    heroInstallTriggers.forEach((btn) => { btn.hidden = false; });
    if (deferredPrompt) {
      if (installBtn) installBtn.hidden = false;
      if (helpBtn) helpBtn.hidden = true;
      if (guidePanel) guidePanel.hidden = true;
    } else {
      if (installBtn) installBtn.hidden = true;
      if (helpBtn) helpBtn.hidden = false;
      if (guideSteps) guideSteps.textContent = browserInstallCopy();
    }
  };

  window.addEventListener('beforeinstallprompt', (event) => {
    event.preventDefault();
    deferredPrompt = event;
    syncInstallVisibility();
  });

  window.addEventListener('appinstalled', () => {
    deferredPrompt = null;
    if (installBtn) installBtn.hidden = true;
    if (helpBtn) helpBtn.hidden = true;
    if (guidePanel) guidePanel.hidden = true;
    heroInstallTriggers.forEach((btn) => { btn.hidden = true; });
  });

  if (window.matchMedia) {
    const mm = window.matchMedia('(display-mode: standalone)');
    if (mm.addEventListener) mm.addEventListener('change', syncInstallVisibility);
  }

  if (installBtn) {
    installBtn.addEventListener('click', async () => {
      if (!deferredPrompt) {
        if (guideSteps) guideSteps.textContent = browserInstallCopy();
        if (guidePanel) guidePanel.hidden = false;
        return;
      }
      installBtn.disabled = true;
      try {
        await deferredPrompt.prompt();
        const choice = await deferredPrompt.userChoice;
        if (choice && choice.outcome === 'accepted') {
          deferredPrompt = null;
        }
      } finally {
        installBtn.disabled = false;
        syncInstallVisibility();
      }
    });
  }

  if (helpBtn && guidePanel) {
    helpBtn.addEventListener('click', () => {
      if (guideSteps) guideSteps.textContent = browserInstallCopy();
      const willOpen = guidePanel.hidden;
      guidePanel.hidden = !willOpen;
      helpBtn.setAttribute('aria-expanded', willOpen ? 'true' : 'false');
    });
  }

  if (guideClose && guidePanel) {
    guideClose.addEventListener('click', () => {
      guidePanel.hidden = true;
      if (helpBtn) helpBtn.setAttribute('aria-expanded', 'false');
    });
  }

  heroInstallTriggers.forEach((btn) => {
    btn.addEventListener('click', () => {
      if (deferredPrompt && installBtn) {
        installBtn.click();
      } else if (guidePanel) {
        if (guideSteps) guideSteps.textContent = browserInstallCopy();
        guidePanel.hidden = false;
        guidePanel.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      }
    });
  });

  const updateConnectionBanner = () => {
    if (!connBanner) return;
    if (onlineTimer) {
      window.clearTimeout(onlineTimer);
      onlineTimer = null;
    }
    if (!navigator.onLine) {
      wasOffline = true;
      connBanner.className = 'pwa-banner pwa-conn-offline no-print';
      connBanner.textContent = 'Offline — Reconnect to upload documents, submit orders, process payments, or confirm pickups.';
      connBanner.hidden = false;
      if (offlineRetryBtn) offlineRetryBtn.hidden = true;
    } else if (wasOffline) {
      wasOffline = false;
      connBanner.className = 'pwa-banner pwa-conn-online no-print';
      connBanner.textContent = 'Back online — Server connection restored.';
      connBanner.hidden = false;
      if (offlineRetryBtn) offlineRetryBtn.hidden = false;
      if (window.location.pathname === '/offline') return;
      onlineTimer = window.setTimeout(() => {
        connBanner.hidden = true;
      }, 3500);
    } else {
      connBanner.hidden = true;
    }
  };

  window.addEventListener('online', updateConnectionBanner);
  window.addEventListener('offline', updateConnectionBanner);
  updateConnectionBanner();

  // Enforce active server connection on forms (orders, payments, pickup confirmation, auth).
  document.addEventListener('submit', (event) => {
    if (!navigator.onLine) {
      event.preventDefault();
      updateConnectionBanner();
      if (connBanner) {
        connBanner.textContent = 'Connection required — Orders, payments, and pickup confirmations cannot be submitted offline.';
        connBanner.hidden = false;
        connBanner.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      }
    }
  }, true);

  const revealUpdateBanner = (worker) => {
    if (!worker || !updateBanner) return;
    waitingWorker = worker;
    updateBanner.hidden = false;
  };

  if (updateApplyBtn) {
    updateApplyBtn.addEventListener('click', () => {
      if (waitingWorker) {
        updateApplyBtn.disabled = true;
        updateApplyBtn.textContent = 'Updating…';
        waitingWorker.postMessage({ type: 'SKIP_WAITING' });
      }
    });
  }

  if (updateDismissBtn && updateBanner) {
    updateDismissBtn.addEventListener('click', () => {
      updateBanner.hidden = true;
    });
  }

  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.addEventListener('controllerchange', () => {
      if (refreshing) return;
      refreshing = true;
      window.location.reload();
    });

    window.addEventListener('load', () => {
      navigator.serviceWorker.register('/sw.js', { scope: '/' }).then((reg) => {
        if (reg.waiting) revealUpdateBanner(reg.waiting);
        reg.addEventListener('updatefound', () => {
          const installing = reg.installing;
          if (!installing) return;
          installing.addEventListener('statechange', () => {
            if (installing.state === 'installed' && navigator.serviceWorker.controller) {
              revealUpdateBanner(installing);
            }
          });
        });
      }).catch(() => {
        // Keep standard website functionality intact even if SW registration is unavailable
      });
    });
  }

  syncInstallVisibility();
})();
