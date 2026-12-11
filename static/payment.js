(() => {
  const box = document.querySelector('#gateway-checkout-box');
  const button = document.querySelector('#gateway-pay-button');
  const statusEl = document.querySelector('#gateway-status-message');
  const verifyForm = document.querySelector('#gateway-verify-form');
  if (!box || !button || !verifyForm) return;

  let opening = false;

  const setStatus = (msg) => {
    if (statusEl) statusEl.textContent = msg;
  };

  const reportStatus = async (state, gatewayOrderId, errorMessage) => {
    try {
      const form = new FormData();
      form.set('csrf', box.dataset.csrf);
      form.set('state', state);
      if (gatewayOrderId) form.set('gateway_order_id', gatewayOrderId);
      if (errorMessage) form.set('error', errorMessage);
      await fetch(box.dataset.statusUrl, { method: 'POST', body: form });
    } catch {
      // Ignore transient network errors when recording client cancellation.
    }
  };

  button.addEventListener('click', async () => {
    if (opening) return;
    if (typeof window.Razorpay !== 'function') {
      setStatus('Razorpay Checkout script failed to load. Check network access or submit a manual UPI reference below.');
      return;
    }
    opening = true;
    button.disabled = true;
    setStatus('Creating Razorpay payment order…');
    try {
      const form = new FormData();
      form.set('csrf', box.dataset.csrf);
      if (box.dataset.retry === '1') form.set('retry', '1');
      const response = await fetch(box.dataset.orderUrl, {
        method: 'POST',
        body: form,
        headers: { Accept: 'application/json' },
      });
      const contentType = (response.headers.get('content-type') || '').toLowerCase();
      if (!contentType.includes('application/json')) {
        throw new Error('Your form session expired or changed. Refresh the page and try again.');
      }
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || 'Could not initialize Razorpay checkout.');

      const modeNote = data.is_test ? ' (Test Mode)' : '';
      const razorpay = new window.Razorpay({
        key: data.key_id,
        amount: data.amount,
        currency: data.currency,
        name: data.name,
        description: data.description,
        order_id: data.gateway_order_id,
        prefill: data.prefill,
        notes: {
          campusprint_order_id: String(data.order_id),
        },
        config: {
          display: {
            preferences: {
              show_default_blocks: true,
            },
          },
        },
        theme: {
          color: '#087c66',
        },
        handler: (result) => {
          setStatus(`Verifying Razorpay payment${modeNote}…`);
          verifyForm.querySelector('[name="razorpay_order_id"]').value = result.razorpay_order_id || '';
          verifyForm.querySelector('[name="razorpay_payment_id"]').value = result.razorpay_payment_id || '';
          verifyForm.querySelector('[name="razorpay_signature"]').value = result.razorpay_signature || '';
          verifyForm.submit();
        },
        modal: {
          ondismiss: async () => {
            await reportStatus('cancelled', data.gateway_order_id, 'Checkout closed before completing payment.');
            opening = false;
            box.dataset.retry = '1';
            button.disabled = false;
            button.textContent = 'Retry Razorpay Checkout';
            setStatus(`Checkout cancelled${modeNote}. You can retry safely whenever ready.`);
          },
        },
      });
      razorpay.on('payment.failed', async (evt) => {
        const desc = evt?.error?.description || evt?.error?.reason || 'Payment failed.';
        await reportStatus('failed', data.gateway_order_id, desc);
        opening = false;
        box.dataset.retry = '1';
        button.disabled = false;
        button.textContent = 'Retry Razorpay Checkout';
        setStatus(`Payment failed${modeNote}: ${desc} You can retry safely.`);
      });
      setStatus(`Opening Razorpay Standard Checkout${modeNote}…`);
      razorpay.open();
    } catch (err) {
      opening = false;
      button.disabled = false;
      setStatus(err.message || 'Could not start Razorpay checkout.');
    }
  });
})();
