(() => {
  const panel = document.querySelector('#nearby-discovery');
  const form = document.querySelector('#order-form');
  if (!panel || !form) return;

  const findBtn = document.querySelector('#find-nearby-btn');
  const compareBtn = document.querySelector('#refresh-compare-btn');
  const clearLocBtn = document.querySelector('#clear-location-btn');
  const sortSelect = document.querySelector('#compare-sort');
  const locStatusEl = document.querySelector('#nearby-location-status');
  const statusEl = document.querySelector('#nearby-status');
  const resultsEl = document.querySelector('#nearby-results');
  const unavailableWrap = document.querySelector('#nearby-unavailable-wrap');
  const unavailableSummary = document.querySelector('#nearby-unavailable-summary');
  const unavailableEl = document.querySelector('#nearby-unavailable');
  const manualBox = document.querySelector('#manual-location-box');
  const manualLatInput = document.querySelector('#manual-lat');
  const manualLngInput = document.querySelector('#manual-lng');
  const applyManualBtn = document.querySelector('#apply-manual-location');
  const mapWrap = document.querySelector('#nearby-map-wrap');
  const mapSvg = document.querySelector('#nearby-map-svg');

  const shopSelect = form.querySelector('[name="shop_id"]');
  const printerInput = form.querySelector('#selected-printer-id');
  const destinationSummary = document.querySelector('#selected-destination-summary');

  // Strictly ephemeral in-memory student coordinates (never written to storage, cookies, or DB).
  let studentLat = null;
  let studentLng = null;
  let hasComparedOnce = false;
  let compareTimer = null;
  let compareSeq = 0;

  const formatRupees = (paise) => (Number(paise || 0) / 100).toLocaleString('en-IN', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });

  const badgeClass = (label) => {
    if (label === 'Best match') return 'badge badge-best';
    if (label === 'Cheapest') return 'badge badge-cheapest';
    if (label === 'Fastest') return 'badge badge-fastest';
    if (label === 'Nearest') return 'badge badge-nearest';
    return 'badge';
  };

  const renderDestinationSummary = (shopName, printerName) => {
    if (!destinationSummary) return;
    destinationSummary.replaceChildren();
    if (!printerInput || !printerInput.value) {
      destinationSummary.hidden = true;
      return;
    }
    const text = document.createElement('span');
    text.textContent = shopName && printerName
      ? `Selected destination: ${printerName} at ${shopName}. `
      : `Selected printer #${printerInput.value}. `;
    const clearBtn = document.createElement('button');
    clearBtn.type = 'button';
    clearBtn.className = 'secondary';
    clearBtn.textContent = 'Clear specific printer';
    clearBtn.addEventListener('click', () => {
      printerInput.value = '';
      renderDestinationSummary('', '');
      document.querySelectorAll('.select-printer-btn').forEach((btn) => {
        btn.textContent = 'Select Shop & Printer';
      });
      document.querySelectorAll('.compare-card').forEach((card) => {
        card.classList.remove('compare-card-selected');
      });
    });
    destinationSummary.append(text, clearBtn);
    destinationSummary.hidden = false;
  };

  const updateLocationControls = (note) => {
    const hasCoords = studentLat !== null && studentLng !== null;
    if (clearLocBtn) clearLocBtn.hidden = !hasCoords;
    if (locStatusEl && note) locStatusEl.textContent = note;
  };

  const renderMapSvg = (eligible, unavailable) => {
    if (!mapWrap || !mapSvg) return;
    const allItems = [...eligible, ...unavailable];
    const shopPins = [];
    const seenShops = new Set();
    allItems.forEach((item) => {
      if (item.shop_lat !== null && item.shop_lng !== null && !seenShops.has(item.shop_id)) {
        seenShops.add(item.shop_id);
        shopPins.push({
          id: item.shop_id,
          name: item.shop_name,
          lat: Number(item.shop_lat),
          lng: Number(item.shop_lng),
        });
      }
    });
    const points = [...shopPins];
    if (studentLat !== null && studentLng !== null) {
      points.push({ id: 'you', name: 'You (temporary)', lat: studentLat, lng: studentLng, isStudent: true });
    }
    if (!points.length) {
      mapWrap.hidden = true;
      return;
    }
    mapWrap.hidden = false;

    const lats = points.map((p) => p.lat);
    const lngs = points.map((p) => p.lng);
    let minLat = Math.min(...lats);
    let maxLat = Math.max(...lats);
    let minLng = Math.min(...lngs);
    let maxLng = Math.max(...lngs);
    const padLat = Math.max(0.0025, (maxLat - minLat) * 0.25);
    const padLng = Math.max(0.0025, (maxLng - minLng) * 0.25);
    minLat -= padLat;
    maxLat += padLat;
    minLng -= padLng;
    maxLng += padLng;

    mapSvg.dataset.minLat = String(minLat);
    mapSvg.dataset.maxLat = String(maxLat);
    mapSvg.dataset.minLng = String(minLng);
    mapSvg.dataset.maxLng = String(maxLng);
    mapSvg.replaceChildren();

    const ns = 'http://www.w3.org/2000/svg';
    const bg = document.createElementNS(ns, 'rect');
    bg.setAttribute('x', '0');
    bg.setAttribute('y', '0');
    bg.setAttribute('width', '360');
    bg.setAttribute('height', '190');
    bg.setAttribute('fill', '#eef5f1');
    mapSvg.append(bg);

    points.forEach((pt) => {
      const x = 20 + ((pt.lng - minLng) / Math.max(1e-6, maxLng - minLng)) * 320;
      const y = 170 - ((pt.lat - minLat) / Math.max(1e-6, maxLat - minLat)) * 150;
      const circle = document.createElementNS(ns, 'circle');
      circle.setAttribute('cx', x.toFixed(1));
      circle.setAttribute('cy', y.toFixed(1));
      circle.setAttribute('r', pt.isStudent ? '7' : '6');
      circle.setAttribute('fill', pt.isStudent ? '#1d4ed8' : '#087c66');
      circle.setAttribute('stroke', '#ffffff');
      circle.setAttribute('stroke-width', '2');

      const label = document.createElementNS(ns, 'text');
      label.setAttribute('x', (x + 9).toFixed(1));
      label.setAttribute('y', (y + 4).toFixed(1));
      label.setAttribute('font-size', '11');
      label.setAttribute('font-weight', '600');
      label.setAttribute('fill', '#17211b');
      label.textContent = pt.name.slice(0, 22);
      mapSvg.append(circle, label);
    });
  };

  const renderComparison = (data) => {
    const eligible = data.eligible || [];
    const unavailable = data.unavailable || [];
    resultsEl.replaceChildren();

    const sampleHint = data.uses_sample_pages
      ? `Showing preview rates for ${data.selected_pages} sample page (${data.copies} ${data.copies === 1 ? 'copy' : 'copies'}). Upload PDF(s) below for exact document totals.`
      : `Compared for ${data.total_printed_pages} printed pages (${data.selected_pages} selected × ${data.copies} ${data.copies === 1 ? 'copy' : 'copies'}).`;
    const weightNote = data.scoring_mode === 'weighted_location'
      ? 'Sorted using distance + earliest pickup + price (35% price, 35% pickup time, 30% distance).'
      : 'Sorted using price + pickup time (enable location to include walking distance).';
    statusEl.textContent = `${eligible.length} compatible option${eligible.length === 1 ? '' : 's'} ready. ${sampleHint} ${weightNote}`;

    if (!eligible.length) {
      const empty = document.createElement('p');
      empty.className = 'notice';
      empty.textContent = 'No printers match your selected capabilities and open hours right now. Check unavailable printers below or adjust your print settings.';
      resultsEl.append(empty);
    } else {
      const activePid = printerInput ? Number(printerInput.value || 0) : 0;
      const activeSid = shopSelect ? Number(shopSelect.value || 0) : 0;

      eligible.forEach((opt) => {
        const card = document.createElement('article');
        const isSelected = activePid > 0 && activePid === opt.printer_id && activeSid === opt.shop_id;
        card.className = isSelected ? 'compare-card compare-card-selected' : 'compare-card';

        if (opt.highlights && opt.highlights.length) {
          const badges = document.createElement('div');
          badges.className = 'badge-row';
          opt.highlights.forEach((tag) => {
            const span = document.createElement('span');
            span.className = badgeClass(tag);
            span.textContent = tag;
            badges.append(span);
          });
          card.append(badges);
        }

        const header = document.createElement('div');
        header.className = 'split';
        const title = document.createElement('strong');
        title.textContent = `${opt.shop_name} · ${opt.printer_name}`;
        const price = document.createElement('strong');
        price.textContent = `₹${formatRupees(opt.total_paise)}`;
        header.append(title, price);
        card.append(header);

        const shopMeta = document.createElement('p');
        shopMeta.className = 'muted';
        const parts = [opt.shop_location || opt.shop_address || 'Campus shop', `Hours ${opt.shop_hours}`];
        if (opt.distance_label) parts.push(`Distance: ${opt.distance_label}`);
        shopMeta.textContent = parts.join(' · ');
        card.append(shopMeta);

        const capLine = document.createElement('p');
        capLine.className = 'muted';
        capLine.textContent = `${opt.capabilities.join(' · ')} · ${opt.speed_ppm} ppm · ${opt.printer_status}`;
        card.append(capLine);

        const priceLine = document.createElement('p');
        const bindPart = opt.binding_charge_paise > 0
          ? ` + ₹${formatRupees(opt.binding_charge_paise)} binding`
          : '';
        priceLine.textContent = `Rate: ₹${formatRupees(opt.rate_per_page_paise)}/page (₹${formatRupees(opt.page_charge_paise)} printing${bindPart})${data.uses_sample_pages ? ' [preview]' : ''}`;
        card.append(priceLine);

        const queueLine = document.createElement('p');
        queueLine.className = 'muted';
        const downtimeNote = opt.downtime_minutes > 0 ? ` (includes ${opt.downtime_minutes} min downtime)` : '';
        queueLine.textContent = `Queue: ${opt.queue_orders} job(s), ${opt.queue_pages} pages · Wait ${opt.queue_wait_minutes} min${downtimeNote} · Print completion ~${opt.completion_minutes} min`;
        card.append(queueLine);

        const etaLine = document.createElement('p');
        if (opt.walking_minutes !== null) {
          etaLine.textContent = `Est. walking time: ~${opt.walking_minutes} min (estimate) · Earliest pickup: ~${opt.earliest_pickup_minutes} min (concurrent walk & print)`;
        } else {
          etaLine.textContent = `Estimated completion & pickup: ~${opt.earliest_pickup_minutes} min`;
        }
        card.append(etaLine);

        const actions = document.createElement('div');
        actions.className = 'nav';
        const selectBtn = document.createElement('button');
        selectBtn.type = 'button';
        selectBtn.className = 'select-printer-btn';
        selectBtn.dataset.shopId = String(opt.shop_id);
        selectBtn.dataset.printerId = String(opt.printer_id);
        selectBtn.textContent = isSelected ? 'Selected for checkout' : 'Select Shop & Printer';
        selectBtn.addEventListener('click', () => {
          form.dataset.programmaticSelect = '1';
          if (shopSelect) shopSelect.value = String(opt.shop_id);
          delete form.dataset.programmaticSelect;
          if (printerInput) printerInput.value = String(opt.printer_id);
          renderDestinationSummary(opt.shop_name, opt.printer_name);

          document.querySelectorAll('.compare-card').forEach((c) => c.classList.remove('compare-card-selected'));
          document.querySelectorAll('.select-printer-btn').forEach((b) => { b.textContent = 'Select Shop & Printer'; });
          card.classList.add('compare-card-selected');
          selectBtn.textContent = 'Selected for checkout';

          const orderHelper = window.campusPrintOrderForm;
          if (orderHelper && orderHelper.hasFiles()) {
            orderHelper.requestQuote();
          }
          form.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        });
        actions.append(selectBtn);

        if (opt.shop_lat !== null && opt.shop_lng !== null) {
          const mapLink = document.createElement('a');
          mapLink.href = `https://www.openstreetmap.org/?mlat=${opt.shop_lat}&mlon=${opt.shop_lng}#map=17/${opt.shop_lat}/${opt.shop_lng}`;
          mapLink.target = '_blank';
          mapLink.rel = 'noopener';
          mapLink.textContent = 'Map pin';
          actions.append(mapLink);
        }
        card.append(actions);
        resultsEl.append(card);
      });
    }

    unavailableEl.replaceChildren();
    if (unavailable.length) {
      unavailableWrap.hidden = false;
      unavailableSummary.textContent = `Unavailable or incompatible printers (${unavailable.length})`;
      unavailable.forEach((item) => {
        const box = document.createElement('div');
        box.className = 'compare-unavailable-item';
        const head = document.createElement('strong');
        head.textContent = `${item.shop_name} · ${item.printer_name}`;
        const reason = document.createElement('p');
        reason.className = 'muted';
        reason.textContent = `${item.unavailable_reason} · Capabilities: ${item.capabilities.join(', ')}`;
        box.append(head, reason);
        unavailableEl.append(box);
      });
    } else {
      unavailableWrap.hidden = true;
    }

    renderMapSvg(eligible, unavailable);
  };

  const runComparison = async () => {
    const orderHelper = window.campusPrintOrderForm;
    if (orderHelper && orderHelper.hasFiles() && orderHelper.hasPendingModeInput && orderHelper.hasPendingModeInput()) {
      statusEl.textContent = 'Finish entering page selection on uploaded PDFs to compare shops.';
      return;
    }
    const seq = ++compareSeq;
    hasComparedOnce = true;
    statusEl.textContent = 'Comparing active shops, compatible printers, and queue workloads…';
    if (compareBtn) compareBtn.disabled = true;

    try {
      const formData = orderHelper && orderHelper.hasFiles()
        ? orderHelper.buildFormData()
        : new FormData(form);
      if (!orderHelper || !orderHelper.hasFiles()) {
        formData.delete('pdfs');
        formData.set('sample_pages', '1');
      }
      formData.set('sort_by', sortSelect ? sortSelect.value : 'best');
      if (studentLat !== null && studentLng !== null) {
        formData.set('student_lat', studentLat.toFixed(6));
        formData.set('student_lng', studentLng.toFixed(6));
      } else {
        formData.delete('student_lat');
        formData.delete('student_lng');
      }

      const response = await fetch('/orders/compare', {
        method: 'POST',
        body: formData,
        headers: { Accept: 'application/json' },
      });
      if (seq !== compareSeq) return;
      const contentType = (response.headers.get('content-type') || '').toLowerCase();
      if (!contentType.includes('application/json')) {
        throw new Error('Could not compare printers right now. Refresh and sign in again.');
      }
      const data = await response.json();
      if (!response.ok) {
        throw new Error(data.error || 'Could not compare nearby printers.');
      }
      renderComparison(data);
    } catch (err) {
      if (seq === compareSeq) {
        statusEl.textContent = err.message || 'Could not load printer comparison.';
      }
    } finally {
      if (seq === compareSeq && compareBtn) {
        compareBtn.disabled = false;
      }
    }
  };

  const scheduleComparison = (delayMs = 200) => {
    if (!hasComparedOnce) return;
    if (compareTimer) window.clearTimeout(compareTimer);
    compareTimer = window.setTimeout(() => {
      compareTimer = null;
      runComparison();
    }, delayMs);
  };

  if (findBtn) {
    findBtn.addEventListener('click', () => {
      if (!navigator.geolocation) {
        updateLocationControls('Browser geolocation is unavailable here. Use the manual location fallback below or compare shops without location.');
        if (manualBox) manualBox.open = true;
        runComparison();
        return;
      }
      findBtn.disabled = true;
      findBtn.textContent = 'Requesting location…';
      updateLocationControls('Requesting your current location once (never stored)…');
      navigator.geolocation.getCurrentPosition(
        (pos) => {
          studentLat = pos.coords.latitude;
          studentLng = pos.coords.longitude;
          if (manualLatInput) manualLatInput.value = studentLat.toFixed(6);
          if (manualLngInput) manualLngInput.value = studentLng.toFixed(6);
          findBtn.disabled = false;
          findBtn.textContent = 'Find Nearby Printers';
          updateLocationControls(`Temporary coordinates active (${studentLat.toFixed(4)}, ${studentLng.toFixed(4)}). Never stored.`);
          runComparison();
        },
        (err) => {
          findBtn.disabled = false;
          findBtn.textContent = 'Find Nearby Printers';
          const denied = err && err.code === 1;
          updateLocationControls(
            denied
              ? 'Location permission denied. Ordering stays available—enter manual coordinates below or compare without distance.'
              : 'Could not detect your location right now. Use manual location fallback below or compare without distance.',
          );
          if (manualBox) manualBox.open = true;
          runComparison();
        },
        { enableHighAccuracy: true, timeout: 8000, maximumAge: 60000 },
      );
    });
  }

  if (compareBtn) {
    compareBtn.addEventListener('click', () => runComparison());
  }

  if (sortSelect) {
    sortSelect.addEventListener('change', () => runComparison());
  }

  if (applyManualBtn) {
    applyManualBtn.addEventListener('click', () => {
      const lat = Number.parseFloat((manualLatInput ? manualLatInput.value : '').trim());
      const lng = Number.parseFloat((manualLngInput ? manualLngInput.value : '').trim());
      if (!Number.isFinite(lat) || !Number.isFinite(lng) || lat < -90 || lat > 90 || lng < -180 || lng > 180) {
        updateLocationControls('Enter valid latitude (-90 to 90) and longitude (-180 to 180).');
        return;
      }
      studentLat = lat;
      studentLng = lng;
      updateLocationControls(`Manual temporary coordinates applied (${studentLat.toFixed(4)}, ${studentLng.toFixed(4)}). Never stored.`);
      runComparison();
    });
  }

  if (mapSvg) {
    mapSvg.addEventListener('click', (event) => {
      const minLat = Number(mapSvg.dataset.minLat);
      const maxLat = Number(mapSvg.dataset.maxLat);
      const minLng = Number(mapSvg.dataset.minLng);
      const maxLng = Number(mapSvg.dataset.maxLng);
      if (!Number.isFinite(minLat) || !Number.isFinite(maxLat) || !Number.isFinite(minLng) || !Number.isFinite(maxLng)) return;
      const rect = mapSvg.getBoundingClientRect();
      const xRatio = Math.min(1, Math.max(0, ((event.clientX - rect.left) / Math.max(1, rect.width) * 360 - 20) / 320));
      const yRatio = Math.min(1, Math.max(0, (170 - (event.clientY - rect.top) / Math.max(1, rect.height) * 190) / 150));
      studentLng = minLng + xRatio * (maxLng - minLng);
      studentLat = minLat + yRatio * (maxLat - minLat);
      if (manualLatInput) manualLatInput.value = studentLat.toFixed(6);
      if (manualLngInput) manualLngInput.value = studentLng.toFixed(6);
      updateLocationControls(`Map temporary coordinates applied (${studentLat.toFixed(4)}, ${studentLng.toFixed(4)}). Never stored.`);
      runComparison();
    });
  }

  if (clearLocBtn) {
    clearLocBtn.addEventListener('click', () => {
      studentLat = null;
      studentLng = null;
      if (manualLatInput) manualLatInput.value = '';
      if (manualLngInput) manualLngInput.value = '';
      updateLocationControls('Temporary location cleared. Ordering remains available without location.');
      if (hasComparedOnce) runComparison();
    });
  }

  if (window.campusPrintOrderForm && window.campusPrintOrderForm.onChange) {
    window.campusPrintOrderForm.onChange(() => scheduleComparison(200));
  }
})();
