(() => {
  const printShopQrBtn = document.getElementById('print-shop-qr-btn');
  if (printShopQrBtn) {
    printShopQrBtn.addEventListener('click', () => window.print());
  }

  const roots = document.querySelectorAll('[data-qr-scanner]');
  if (!roots.length) return;

  const isLocalHost = ['localhost', '127.0.0.1', '[::1]'].includes(window.location.hostname);

  const initScannerRoot = (root) => {
    const role = root.dataset.qrScanner;
    const scanUrl = root.dataset.scanUrl;
    const csrf = root.dataset.csrf || '';
    const startBtn = root.querySelector('[data-qr-start]');
    const switchBtn = root.querySelector('[data-qr-switch]');
    const closeBtn = root.querySelector('[data-qr-close]');
    const bodyWrap = root.querySelector('[data-qr-body]');
    const readerEl = root.querySelector('[data-qr-reader]');
    const cameraSelect = root.querySelector('[data-qr-camera-select]');
    const cameraSelectWrap = root.querySelector('[data-qr-camera-wrap]');
    const fileInput = root.querySelector('[data-qr-file]');
    const statusEl = root.querySelector('[data-qr-status]');
    const resultEl = root.querySelector('[data-qr-result]');
    const readerId = readerEl ? readerEl.id : '';

    let scanner = null;
    let running = false;
    let busyLock = false;
    let cameras = [];
    let currentCameraIdx = 0;

    const setStatus = (msg, isError = false) => {
      if (!statusEl) return;
      statusEl.textContent = msg || '';
      statusEl.className = isError ? 'notice error-notice' : 'muted';
    };

    const pickPreferredCameraIdx = (list) => {
      if (!list.length) return 0;
      const rearIdx = list.findIndex((cam) => /back|rear|environment|world/i.test(cam.label || ''));
      return rearIdx >= 0 ? rearIdx : 0;
    };

    const stopScanner = async ({ hidePanel = false, statusMessage = '' } = {}) => {
      if (scanner && running) {
        try {
          await scanner.stop();
        } catch (_) {
          // Ignore stop race conditions
        }
      }
      if (scanner) {
        try {
          await scanner.clear();
        } catch (_) {
          // Ignore clear errors if DOM already cleaned up
        }
      }
      scanner = null;
      running = false;
      busyLock = false;
      if (closeBtn) closeBtn.hidden = true;
      if (switchBtn) switchBtn.hidden = true;
      if (startBtn) {
        startBtn.disabled = false;
        startBtn.textContent = role === 'shopkeeper' ? 'Scan Student QR' : 'Scan Shop QR';
      }
      if (hidePanel && bodyWrap) bodyWrap.hidden = true;
      if (statusMessage) setStatus(statusMessage, false);
    };

    const createHiddenField = (name, value) => {
      const input = document.createElement('input');
      input.type = 'hidden';
      input.name = name;
      input.value = String(value);
      return input;
    };

    const renderShopkeeperResult = (data) => {
      if (!resultEl) return;
      resultEl.replaceChildren();
      resultEl.hidden = false;

      const card = document.createElement('section');
      card.className = 'panel';
      const title = document.createElement('h3');
      title.textContent = `Verified QR · Order #${data.order_id}`;

      const studentP = document.createElement('p');
      studentP.textContent = `Student: ${data.student_name} (${data.student_email})`;

      const docP = document.createElement('p');
      docP.textContent = `${data.filename} · ${data.copies} copies · ${data.mode} / ${data.paper_size} / ${data.binding}${data.printer_name ? ` · Printer: ${data.printer_name}` : ''}`;

      const payP = document.createElement('p');
      payP.textContent = `Total: ₹${data.total_label} · Payment: ${data.payment_method} (${data.payment}) · Status: ${data.status} · Amount due: ₹${data.amount_due_label}`;

      card.append(title, studentP, docP, payP);

      if (data.needs_cash_settlement) {
        const warn = document.createElement('p');
        warn.className = 'notice';
        warn.textContent = 'Unpaid Cash order — settle cash received and calculate change before confirming delivery.';

        const cashForm = document.createElement('form');
        cashForm.method = 'post';
        cashForm.action = `/shop/${data.order_id}/settle-cash`;
        cashForm.append(
          createHiddenField('csrf', csrf),
          createHiddenField('return_to', 'pickup_qr'),
          createHiddenField('qr_token', data.token),
        );
        const label = document.createElement('label');
        label.textContent = 'Cash received (₹)';
        const amtInput = document.createElement('input');
        amtInput.type = 'number';
        amtInput.name = 'cash_received';
        amtInput.min = '0';
        amtInput.step = '0.01';
        amtInput.required = true;
        label.append(amtInput);

        const settleBtn = document.createElement('button');
        settleBtn.type = 'submit';
        settleBtn.textContent = 'Confirm cash & calculate change';
        cashForm.append(label, settleBtn);
        card.append(warn, cashForm);
      } else if (data.delivery_ready) {
        if (data.cash_received_label) {
          const settledNote = document.createElement('p');
          settledNote.className = 'notice';
          settledNote.textContent = `Cash received: ₹${data.cash_received_label} · Change returned: ₹${data.cash_change_label || '0.00'}`;
          card.append(settledNote);
        }
        const confirmForm = document.createElement('form');
        confirmForm.method = 'post';
        confirmForm.action = '/shop/pickup/confirm';
        confirmForm.append(
          createHiddenField('csrf', csrf),
          createHiddenField('code', data.token),
        );
        const confirmBtn = document.createElement('button');
        confirmBtn.type = 'submit';
        confirmBtn.textContent = 'Confirm Delivery';
        confirmForm.append(confirmBtn);
        card.append(confirmForm);
      } else {
        const blocked = document.createElement('p');
        blocked.className = 'notice error-notice';
        blocked.textContent = 'Payment must be verified before confirming delivery.';
        card.append(blocked);
      }

      resultEl.append(card);
    };

    const renderStudentResult = (data) => {
      if (!resultEl) return;
      resultEl.replaceChildren();
      resultEl.hidden = false;

      const card = document.createElement('section');
      card.className = 'panel';

      if (data.type === 'shop' && data.shop) {
        const title = document.createElement('h3');
        title.textContent = `Scanned shop · ${data.shop.name}`;
        const meta = document.createElement('p');
        meta.className = 'muted';
        const locParts = [data.shop.location, data.shop.address, `Hours ${data.hours.open_time}–${data.hours.close_time}`, data.availability ? data.availability.state : ''].filter(Boolean);
        meta.textContent = locParts.join(' · ');

        const pricingP = document.createElement('p');
        pricingP.textContent = `Rates: B&W ₹${data.pricing.bw_rupees}/page · Color ₹${data.pricing.color_rupees}/page · A3 ${data.pricing.a3_multiplier}× · Spiral ₹${data.pricing.binding_rupees}`;

        card.append(title, meta, pricingP);

        const orderForm = document.querySelector('#order-form');
        const shopSelect = orderForm ? orderForm.querySelector('[name="shop_id"]') : null;
        const printerInput = orderForm ? orderForm.querySelector('#selected-printer-id') : null;
        const destSummary = document.querySelector('#selected-destination-summary');

        const printersList = document.createElement('div');
        printersList.className = 'compare-grid';
        (data.printers || []).forEach((pr) => {
          const prCard = document.createElement('article');
          prCard.className = 'compare-card';
          const prName = document.createElement('strong');
          prName.textContent = pr.name;
          const prMeta = document.createElement('p');
          prMeta.className = 'muted';
          prMeta.textContent = `${(pr.capabilities || []).join(' · ')} · ${pr.bw_ppm}/${pr.color_ppm} ppm · ${pr.status} (${pr.assigned_count} queued)`;
          const prBtn = document.createElement('button');
          prBtn.type = 'button';
          prBtn.className = 'secondary';
          prBtn.textContent = pr.status === 'available' ? 'Select shop & this printer' : `Printer ${pr.status}`;
          prBtn.disabled = pr.status !== 'available';
          prBtn.addEventListener('click', () => {
            if (shopSelect && orderForm) {
              orderForm.dataset.programmaticSelect = '1';
              shopSelect.value = String(data.shop.id);
              delete orderForm.dataset.programmaticSelect;
              if (printerInput) printerInput.value = String(pr.id);
              if (destSummary) {
                destSummary.textContent = `Selected from Shop QR: ${pr.name} at ${data.shop.name}.`;
                destSummary.hidden = false;
              }
              if (window.campusPrintOrderForm && window.campusPrintOrderForm.hasFiles()) {
                window.campusPrintOrderForm.requestQuote();
              }
              orderForm.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
            } else {
              window.location.assign(data.select_url);
            }
          });
          prCard.append(prName, prMeta, prBtn);
          printersList.append(prCard);
        });

        const navRow = document.createElement('div');
        navRow.className = 'nav';
        const openShopLink = document.createElement('a');
        openShopLink.className = 'button';
        openShopLink.href = data.select_url;
        openShopLink.textContent = `Open ${data.shop.name} rates & desk`;
        navRow.append(openShopLink);
        card.append(printersList, navRow);
      } else if (data.type === 'collected') {
        const title = document.createElement('h3');
        title.textContent = `Order #${data.order_id} collected`;
        const msg = document.createElement('p');
        msg.className = 'notice';
        msg.textContent = data.message || `Order #${data.order_id} delivery confirmed.`;
        const receiptLink = document.createElement('a');
        receiptLink.className = 'button';
        receiptLink.href = data.receipt_url;
        receiptLink.textContent = 'View payment receipt';
        card.append(title, msg, receiptLink);
      }

      resultEl.append(card);
    };

    const submitDecodedText = async (decodedText) => {
      if (busyLock) return;
      busyLock = true;
      setStatus('Verifying QR code with CampusPrint server…');
      await stopScanner({ hidePanel: false });

      try {
        const fd = new FormData();
        fd.append('csrf', csrf);
        fd.append('qr_data', String(decodedText || '').trim());
        const response = await fetch(scanUrl, {
          method: 'POST',
          body: fd,
          headers: { Accept: 'application/json' },
        });
        const contentType = (response.headers.get('content-type') || '').toLowerCase();
        if (!contentType.includes('application/json')) {
          throw new Error('Your session changed. Refresh the page and sign in again.');
        }
        const payload = await response.json();
        if (!response.ok) {
          throw new Error(payload.error || 'Scanned QR code is invalid or expired.');
        }
        if (role === 'shopkeeper') {
          setStatus(`Verified Order #${payload.order_id}. Review payment and confirm delivery below.`);
          renderShopkeeperResult(payload);
        } else {
          setStatus(payload.type === 'collected' ? (payload.message || 'Collection confirmed.') : `Loaded ${payload.shop.name}.`);
          renderStudentResult(payload);
        }
      } catch (err) {
        if (resultEl) {
          resultEl.replaceChildren();
          resultEl.hidden = true;
        }
        setStatus(err.message || 'Could not verify QR code.', true);
      } finally {
        busyLock = false;
      }
    };

    const startCameraWithId = async (cameraIdOrConfig) => {
      if (!readerId || typeof window.Html5Qrcode === 'undefined') {
        setStatus('Live camera library unavailable here. Use Upload QR image or enter the 6-digit pickup code below.', true);
        return;
      }
      await stopScanner({ hidePanel: false });
      scanner = new window.Html5Qrcode(readerId, { verbose: false });
      const scanCfg = { fps: 10, qrbox: { width: 240, height: 240 }, aspectRatio: 1.0 };
      try {
        running = true;
        await scanner.start(
          cameraIdOrConfig,
          scanCfg,
          (decodedText) => submitDecodedText(decodedText),
          () => {},
        );
        if (closeBtn) closeBtn.hidden = false;
        if (switchBtn && cameras.length > 1) switchBtn.hidden = false;
        setStatus('Point the camera steady at the CampusPrint QR code.');
      } catch (err) {
        running = false;
        scanner = null;
        if (closeBtn) closeBtn.hidden = false;
        const errName = (err && err.name) || '';
        const errMsg = String(err && err.message ? err.message : err || '');
        const denied = /NotAllowed|Permission|denied/i.test(`${errName} ${errMsg}`);
        const hint = role === 'shopkeeper'
          ? 'Use Upload QR image or enter the 6-digit pickup code below.'
          : 'Use Upload QR image below to scan from a saved QR photo.';
        setStatus(
          denied
            ? `Camera permission was denied. Enable camera access in browser settings, or ${hint}`
            : `Could not open camera on this device. ${hint}`,
          true,
        );
      }
    };

    const openAndStartScanner = async () => {
      if (bodyWrap) bodyWrap.hidden = false;
      if (closeBtn) closeBtn.hidden = false;

      if (!window.isSecureContext && !isLocalHost) {
        setStatus('Camera QR scanning requires HTTPS (or localhost). Upload a QR image or use the manual 6-digit code fallback.', true);
        return;
      }
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        setStatus('Camera streaming is unsupported in this browser. Upload a QR image or use the manual fallback.', true);
        return;
      }
      if (typeof window.Html5Qrcode === 'undefined') {
        setStatus('QR scanner script is still loading or unavailable. Upload a QR image or enter the manual code.', true);
        return;
      }

      if (startBtn) {
        startBtn.disabled = true;
        startBtn.textContent = 'Opening camera…';
      }
      setStatus('Requesting camera permission (preferring rear camera)…');

      try {
        cameras = await window.Html5Qrcode.getCameras();
      } catch (_) {
        cameras = [];
      }

      if (cameraSelect && cameraSelectWrap) {
        cameraSelect.replaceChildren();
        cameras.forEach((cam, idx) => {
          const opt = document.createElement('option');
          opt.value = cam.id;
          opt.textContent = cam.label || `Camera ${idx + 1}`;
          cameraSelect.append(opt);
        });
        cameraSelectWrap.hidden = cameras.length <= 1;
        if (switchBtn) switchBtn.hidden = cameras.length <= 1;
      }

      if (cameras.length) {
        currentCameraIdx = pickPreferredCameraIdx(cameras);
        if (cameraSelect) cameraSelect.value = cameras[currentCameraIdx].id;
        await startCameraWithId(cameras[currentCameraIdx].id);
      } else {
        await startCameraWithId({ facingMode: 'environment' });
      }
      if (startBtn && !running) {
        startBtn.disabled = false;
        startBtn.textContent = role === 'shopkeeper' ? 'Scan Student QR' : 'Scan Shop QR';
      }
    };

    if (startBtn) {
      startBtn.addEventListener('click', openAndStartScanner);
    }

    if (closeBtn) {
      closeBtn.addEventListener('click', () => stopScanner({ hidePanel: true, statusMessage: 'Camera closed.' }));
    }

    if (switchBtn) {
      switchBtn.addEventListener('click', async () => {
        if (cameras.length < 2) return;
        currentCameraIdx = (currentCameraIdx + 1) % cameras.length;
        if (cameraSelect) cameraSelect.value = cameras[currentCameraIdx].id;
        await startCameraWithId(cameras[currentCameraIdx].id);
      });
    }

    if (cameraSelect) {
      cameraSelect.addEventListener('change', async () => {
        const idx = cameras.findIndex((c) => c.id === cameraSelect.value);
        if (idx >= 0) {
          currentCameraIdx = idx;
          await startCameraWithId(cameras[idx].id);
        }
      });
    }

    if (fileInput) {
      fileInput.addEventListener('change', async () => {
        const file = fileInput.files && fileInput.files[0];
        if (!file) return;
        if (!readerId || typeof window.Html5Qrcode === 'undefined') {
          setStatus('QR image decoding unavailable right now.', true);
          return;
        }
        await stopScanner({ hidePanel: false });
        setStatus('Decoding uploaded QR image…');
        const tempScanner = new window.Html5Qrcode(readerId, { verbose: false });
        try {
          const decodedText = await tempScanner.scanFile(file, false);
          await tempScanner.clear();
          await submitDecodedText(decodedText);
        } catch (_) {
          try { await tempScanner.clear(); } catch (_) {}
          setStatus('Could not detect a valid QR code in that image. Try a clearer crop or manual fallback.', true);
        } finally {
          fileInput.value = '';
        }
      });
    }

    document.addEventListener('visibilitychange', () => {
      if (document.hidden && running) stopScanner({ hidePanel: true });
    });
    window.addEventListener('pagehide', () => {
      if (running) stopScanner({ hidePanel: true });
    });
    window.addEventListener('beforeunload', () => {
      if (running) stopScanner({ hidePanel: true });
    });
  };

  roots.forEach(initScannerRoot);

  const studentQrAnchor = document.querySelector('[data-student-qr-anchor]');
  const studentQrStart = document.querySelector('#scan-shop-qr-btn');
  if (studentQrAnchor && studentQrStart) {
    studentQrAnchor.addEventListener('click', () => {
      studentQrStart.scrollIntoView({ behavior: 'smooth', block: 'center' });
      studentQrStart.click();
    });
  }
})();
