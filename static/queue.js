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

  const refresh = async () => {
    try {
      const response = await fetch('/queue/status', { headers: { Accept: 'application/json' } });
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
        const badge = card.querySelector('.tag');
        if (badge && status) badge.textContent = status;
        let line = card.querySelector('[data-queue-estimate]');
        if (!estimate) {
          if (line) line.remove();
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

  window.setInterval(refresh, 30000);
})();
