(() => {
  const availability = document.querySelector('#shop-availability');
  const formatTime = (epoch) => new Date(epoch * 1000).toLocaleString();

  const formatTimes = (root = document) => {
    root.querySelectorAll('[data-eta]').forEach((element) => {
      const epoch = Number(element.dataset.eta);
      if (Number.isFinite(epoch) && epoch > 0) element.textContent = formatTime(epoch);
    });
  };

  formatTimes();

  const shopSelect = document.querySelector('#order-form [name="shop_id"]');
  const refresh = async () => {
    if (document.hidden) return;
    try {
      const url = shopSelect && shopSelect.value
        ? `/queue/status?shop_id=${encodeURIComponent(shopSelect.value)}`
        : '/queue/status';
      const response = await fetch(url, { headers: { Accept: 'application/json' } });
      if (!response.ok) return;
      const snapshot = await response.json();
      const state = snapshot.availability;
      if (availability) {
        availability.textContent = state.until
          ? `Shop availability: ${state.state} · until ${formatTime(state.until)}`
          : `Shop availability: ${state.state}`;
      }

      document.querySelectorAll('[data-order-id]').forEach((card) => {
        const id = card.dataset.orderId;
        const estimate = snapshot.orders[id];
        const status = snapshot.statuses[id];
        const payment = snapshot.payments[id];
        const badge = card.querySelector('.tag');
        if (badge && status) badge.textContent = status;
        const paymentLabel = card.querySelector('[data-payment-status]');
        if (paymentLabel && payment) paymentLabel.textContent = `${payment.method} · ${payment.status}`;
        const progress = card.querySelector('[data-order-progress]');
        const progressLabel = card.querySelector('[data-progress-label]');
        if (progress && status) progress.value = ['Queued', 'Printing', 'Ready', 'Collected'].indexOf(status) + 1;
        if (progressLabel && status) progressLabel.textContent = status;
        const timeline = card.querySelector('[data-order-timeline]');
        if (timeline && status) {
          const idx = (status === 'Awaiting payment' || status === 'Awaiting acceptance')
            ? 0
            : (status === 'Queued' || status === 'Cancellation requested'
              ? 1
              : (status === 'Printing' ? 2 : (status === 'Ready' ? 3 : (status === 'Collected' ? 4 : -1))));
          timeline.querySelectorAll('[data-timeline-step]').forEach((stepEl, i) => {
            stepEl.classList.remove('is-done', 'is-current', 'is-terminal');
            if (idx === -1) {
              if (i === 0) stepEl.classList.add('is-terminal');
            } else if (i < idx) {
              stepEl.classList.add('is-done');
            } else if (i === idx) {
              stepEl.classList.add('is-current');
            }
          });
        }
        let line = card.querySelector('[data-queue-estimate]');
        if (!estimate) {
          if (line && status === 'Awaiting acceptance') line.textContent = 'Waiting for shopkeeper acceptance';
          else if (line) line.remove();
          return;
        }
        if (!line) {
          line = document.createElement('p');
          line.className = 'muted';
          line.dataset.queueEstimate = '';
          if (card.tagName === 'TR') card.lastElementChild.append(line);
          else card.insertBefore(line, card.children[1] || null);
        }
        if (estimate.ready) {
          line.textContent = 'Ready for pickup';
          return;
        }
        line.replaceChildren(document.createTextNode(
          `Queue position ${estimate.position} · Estimated wait before printing ${estimate.wait_minutes} min · Estimated pickup `,
        ));
        const time = document.createElement('time');
        time.dataset.eta = estimate.pickup_epoch;
        time.textContent = formatTime(estimate.pickup_epoch);
        line.append(time);
      });
    } catch {
      // Keep the last displayed estimate if a refresh is temporarily unavailable.
    }
  };

  if (!document.hidden) refresh();
  if (shopSelect) shopSelect.addEventListener('change', refresh);
  window.setInterval(refresh, 30000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) refresh();
  });
})();
