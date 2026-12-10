(() => {
  const count = document.querySelector('#notification-unread-count');
  const enable = document.querySelector('#enable-browser-notifications');
  let lastId = null;
  let initialized = false;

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
          const notice = new Notification(item.title, { body: item.message, tag: `campusprint-${item.id}` });
          notice.onclick = () => {
            window.focus();
            window.location.href = `/student#order-${item.order_id}`;
          };
        });
      }
      lastId = result.latest_id;
      initialized = true;
    } catch {
      // Leave the bell and current notification history available during network interruptions.
    }
  };

  if (enable) {
    if (!('Notification' in window)) {
      enable.disabled = true;
      enable.textContent = 'Browser notifications unavailable';
    } else if (Notification.permission === 'granted') {
      enable.textContent = 'Browser notifications enabled';
    }
    enable.addEventListener('click', async () => {
      if (!('Notification' in window)) return;
      const permission = await Notification.requestPermission();
      enable.textContent = permission === 'granted'
        ? 'Browser notifications enabled'
        : 'Browser notifications not enabled';
    });
  }

  if (!document.hidden) update();
  window.setInterval(update, 30000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) update();
  });
})();
