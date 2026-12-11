(() => {
  const count = document.querySelector('#notification-unread-count');
  const controls = document.querySelector('#push-controls');
  const enable = document.querySelector('#enable-browser-notifications');
  const disable = document.querySelector('#disable-push-notifications');
  const pushNote = document.querySelector('#push-status-note');
  const csrf = controls ? (controls.dataset.csrf || '') : '';
  let lastId = null;
  let initialized = false;

  const urlBase64ToUint8Array = (base64String) => {
    const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
    const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
    const raw = window.atob(base64);
    const out = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i += 1) {
      out[i] = raw.charCodeAt(i);
    }
    return out;
  };

  const setPushStatus = (text) => {
    if (pushNote) pushNote.textContent = text || '';
  };

  const safeOrderPath = (rawPath, fallbackOrderId) => {
    const path = typeof rawPath === 'string' ? rawPath.trim() : '';
    if (path.startsWith('/') && !path.startsWith('//')) return path;
    return `/student#order-${fallbackOrderId}`;
  };

  const syncDevicePushUI = async () => {
    if (!enable) return;
    if (!('Notification' in window)) {
      enable.disabled = true;
      enable.textContent = 'Device notifications unavailable';
      if (disable) disable.hidden = true;
      setPushStatus('This browser does not support OS notifications; in-app alerts remain active.');
      return;
    }

    const ua = navigator.userAgent || '';
    const isIos = /iPad|iPhone|iPod/.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
    const isStandalone = (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches) || window.navigator.standalone === true;

    if (Notification.permission === 'denied') {
      enable.textContent = 'Notifications blocked in browser settings';
      if (disable) disable.hidden = true;
      setPushStatus('Notifications were denied in browser settings. In-app notification bell and history remain active.');
      return;
    }

    let pushSubscribed = false;
    let pushConfigured = false;
    if ('serviceWorker' in navigator && 'PushManager' in window) {
      try {
        const cfgRes = await fetch('/notifications/push-config', { headers: { Accept: 'application/json' } });
        if (cfgRes.ok) {
          const cfg = await cfgRes.json();
          pushConfigured = Boolean(cfg.enabled && cfg.public_key);
        }
        const reg = await navigator.serviceWorker.getRegistration('/');
        const sub = reg ? await reg.pushManager.getSubscription() : null;
        pushSubscribed = Boolean(sub);
      } catch (_) {
        // Ignore offline/network check errors cleanly
      }
    }

    if (pushSubscribed) {
      enable.textContent = 'Device Web Push enabled';
      if (disable) disable.hidden = false;
      setPushStatus('Lock-screen alerts omit pickup codes, document filenames, and payment details for privacy.');
    } else if (Notification.permission === 'granted') {
      enable.textContent = pushConfigured ? 'Enable Web Push on this device' : 'Browser notifications enabled';
      if (disable) disable.hidden = !pushConfigured;
      setPushStatus(
        pushConfigured
          ? 'Browser alerts active; tap above to subscribe this device for background Web Push.'
          : 'Foreground browser alerts are enabled (background VAPID Web Push keys are not configured on server).',
      );
    } else if (isIos && !isStandalone) {
      enable.textContent = 'Enable notifications (install to Home Screen on iOS)';
      setPushStatus('On iOS 16.4+, tap Share -> Add to Home Screen first, then enable notifications inside the installed app.');
    } else {
      enable.textContent = 'Enable device notifications';
      if (disable) disable.hidden = true;
      setPushStatus('Notifications stay off until you explicitly click Enable. In-app notifications always work automatically.');
    }
  };

  if (enable) {
    enable.addEventListener('click', async () => {
      if (!('Notification' in window)) return;
      enable.disabled = true;
      try {
        const permission = await Notification.requestPermission();
        if (permission !== 'granted') {
          await syncDevicePushUI();
          return;
        }
        if ('serviceWorker' in navigator && 'PushManager' in window) {
          const cfgRes = await fetch('/notifications/push-config', { headers: { Accept: 'application/json' } });
          if (cfgRes.ok) {
            const cfg = await cfgRes.json();
            if (cfg.enabled && cfg.public_key) {
              const reg = await navigator.serviceWorker.ready;
              const sub = await reg.pushManager.subscribe({
                userVisibleOnly: true,
                applicationServerKey: urlBase64ToUint8Array(cfg.public_key),
              });
              const jsonSub = sub.toJSON();
              const fd = new FormData();
              fd.append('csrf', csrf);
              fd.append('endpoint', jsonSub.endpoint || sub.endpoint || '');
              fd.append('p256dh', (jsonSub.keys && jsonSub.keys.p256dh) || '');
              fd.append('auth', (jsonSub.keys && jsonSub.keys.auth) || '');
              await fetch('/notifications/push/subscribe', {
                method: 'POST',
                body: fd,
                headers: { Accept: 'application/json' },
              });
            }
          }
        }
      } catch (_) {
        setPushStatus('Could not finish Web Push subscription; in-app notifications remain active.');
      } finally {
        enable.disabled = false;
        await syncDevicePushUI();
      }
    });
  }

  if (disable) {
    disable.addEventListener('click', async () => {
      disable.disabled = true;
      try {
        let endpoint = '';
        if ('serviceWorker' in navigator && 'PushManager' in window) {
          const reg = await navigator.serviceWorker.getRegistration('/');
          const sub = reg ? await reg.pushManager.getSubscription() : null;
          if (sub) {
            endpoint = sub.endpoint || '';
            await sub.unsubscribe();
          }
        }
        const fd = new FormData();
        fd.append('csrf', csrf);
        if (endpoint) fd.append('endpoint', endpoint);
        await fetch('/notifications/push/unsubscribe', {
          method: 'POST',
          body: fd,
          headers: { Accept: 'application/json' },
        });
      } finally {
        disable.disabled = false;
        await syncDevicePushUI();
      }
    });
  }

  const update = async () => {
    if (document.hidden) return;
    try {
      const path = lastId === null ? '/notifications/status' : `/notifications/status?after_id=${lastId}`;
      const response = await fetch(path, { headers: { Accept: 'application/json' } });
      if (!response.ok) return;
      const result = await response.json();
      if (count) count.textContent = result.unread_count > 99 ? '99+' : String(result.unread_count);
      if (initialized && 'Notification' in window && Notification.permission === 'granted') {
        result.notifications.forEach((item) => {
          // Display sanitized lock-screen text (never pickup codes, filenames, or payment credentials).
          const body = item.lock_screen_body || `Order #${item.order_id} has a new status update.`;
          const notice = new Notification(item.title, { body, tag: `campusprint-${item.id}`, icon: '/static/icons/icon-192.png' });
          notice.onclick = () => {
            window.focus();
            window.location.href = safeOrderPath(item.target_url, item.order_id);
          };
        });
      }
      lastId = result.latest_id;
      initialized = true;
    } catch {
      // Leave the bell and current notification history available during network interruptions.
    }
  };

  if (enable) syncDevicePushUI();
  if (!document.hidden) update();
  window.setInterval(update, 30000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) update();
  });
})();
