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
  const leafletHost = document.querySelector('#nearby-leaflet-map');
  const leafletWrap = document.querySelector('#nearby-leaflet-wrap');

  const searchInput = document.querySelector('#student-location-search');
  const searchBtn = document.querySelector('#student-address-search-btn');
  const searchResultsBox = document.querySelector('#student-search-results');

  const filterMode = document.querySelector('#filter-mode');
  const filterPaperSize = document.querySelector('#filter-paper-size');
  const filterPayment = document.querySelector('#filter-payment');
  const filterMaxRate = document.querySelector('#filter-max-rate');
  const filterMaxDistance = document.querySelector('#filter-max-distance');
  const filterDuplex = document.querySelector('#filter-duplex');
  const filterBinding = document.querySelector('#filter-binding');
  const filterOpenOnly = document.querySelector('#filter-open-only');
  const resetFiltersBtn = document.querySelector('#reset-shop-filters-btn');

  const shopSelect = form.querySelector('[name="shop_id"]');
  const printerInput = form.querySelector('#selected-printer-id');
  const destinationSummary = document.querySelector('#selected-destination-summary');

  const tileUrl = panel.dataset.tileUrl || 'https://tile.openstreetmap.org/{z}/{x}/{y}.png';
  const mapAttribution = panel.dataset.mapAttribution || '&copy; OpenStreetMap contributors';
  const useLeaflet = typeof window.L !== 'undefined' && Boolean(leafletHost);

  // Strictly ephemeral in-memory student coordinates (never persisted to storage, cookies, or DB).
  let studentLat = null;
  let studentLng = null;
  let hasComparedOnce = false;
  let compareTimer = null;
  let compareSeq = 0;
  let compareController = null;
  let autoTimer = null;
  let shopAutoSeq = 0;
  let shopAutoController = null;
  let addrSearchSeq = 0;
  let addrSearchController = null;

  let leafletMap = null;
  let studentMarker = null;
  let shopMarkersLayer = null;
  let lastEligible = [];
  let lastUnavailable = [];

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

  const makePinIcon = (cls) => window.L.divIcon({
    className: '',
    html: `<div class="cp-pin ${cls}"></div>`,
    iconSize: [18, 18],
    iconAnchor: [9, 18],
    popupAnchor: [0, -18],
  });

  const escapeHtml = (str) => String(str || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');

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
      syncMapMarkers(lastEligible, lastUnavailable);
    });
    destinationSummary.append(text, clearBtn);
    destinationSummary.hidden = false;
  };

  const selectShopAndPrinter = (shopId, printerId, shopName, printerName) => {
    form.dataset.programmaticSelect = '1';
    if (shopSelect) shopSelect.value = String(shopId);
    if (filterMode && filterMode.value) {
      const modeInput = form.querySelector('[name="mode"]');
      if (modeInput) modeInput.value = filterMode.value;
    }
    if (filterPaperSize && filterPaperSize.value) {
      const sizeInput = form.querySelector('[name="paper_size"]');
      if (sizeInput) sizeInput.value = filterPaperSize.value;
    }
    if (filterDuplex && filterDuplex.checked) {
      const sideInput = form.querySelector('[name="sidedness"]');
      if (sideInput) sideInput.value = 'double';
    }
    if (filterBinding && filterBinding.checked) {
      const bindInput = form.querySelector('[name="binding"]');
      if (bindInput) bindInput.value = 'spiral';
    }
    if (filterPayment && filterPayment.value) {
      const payInput = form.querySelector('[name="payment_method"]');
      if (payInput) payInput.value = filterPayment.value;
    }
    delete form.dataset.programmaticSelect;
    if (printerInput) printerInput.value = printerId ? String(printerId) : '';
    renderDestinationSummary(shopName, printerName);
    document.querySelectorAll('.compare-card').forEach((c) => c.classList.remove('compare-card-selected'));
    document.querySelectorAll('.select-printer-btn').forEach((b) => {
      const matched = Number(b.dataset.shopId) === Number(shopId) && Number(b.dataset.printerId) === Number(printerId);
      b.textContent = matched ? 'Selected for checkout' : 'Select Shop & Printer';
      if (matched && b.closest('.compare-card')) b.closest('.compare-card').classList.add('compare-card-selected');
    });
    syncMapMarkers(lastEligible, lastUnavailable);
    const orderHelper = window.campusPrintOrderForm;
    if (orderHelper && orderHelper.hasFiles()) {
      orderHelper.requestQuote();
    }
    form.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  };

  const setStudentCoordinates = (lat, lng, note, { centerMap = true, zoomLevel = 16 } = {}) => {
    studentLat = Number(lat);
    studentLng = Number(lng);
    if (manualLatInput) manualLatInput.value = studentLat.toFixed(6);
    if (manualLngInput) manualLngInput.value = studentLng.toFixed(6);
    if (clearLocBtn) clearLocBtn.hidden = false;
    if (locStatusEl && note) locStatusEl.textContent = note;
    if (useLeaflet && leafletMap) {
      if (!studentMarker) {
        studentMarker = window.L.marker([studentLat, studentLng], { draggable: true, icon: makePinIcon('cp-pin-student') }).addTo(leafletMap);
        studentMarker.bindPopup('<strong>Your reference point</strong><br>Drag marker to adjust distances.');
        studentMarker.on('dragend', () => {
          const pos = studentMarker.getLatLng();
          setStudentCoordinates(
            pos.lat,
            pos.lng,
            `Reference marker moved (${pos.lat.toFixed(4)}, ${pos.lng.toFixed(4)}). Never stored.`,
            { centerMap: false },
          );
        });
      } else {
        studentMarker.setLatLng([studentLat, studentLng]);
      }
      if (centerMap) {
        leafletMap.setView([studentLat, studentLng], zoomLevel);
      }
    }
    runComparison();
  };

  const clearStudentCoordinates = () => {
    studentLat = null;
    studentLng = null;
    if (manualLatInput) manualLatInput.value = '';
    if (manualLngInput) manualLngInput.value = '';
    if (clearLocBtn) clearLocBtn.hidden = true;
    if (locStatusEl) locStatusEl.textContent = 'Temporary location cleared. Ordering remains available without location.';
    if (useLeaflet && leafletMap && studentMarker) {
      leafletMap.removeLayer(studentMarker);
      studentMarker = null;
    }
    runComparison();
  };

  const initLeafletMap = () => {
    if (!useLeaflet) {
      if (leafletWrap) leafletWrap.hidden = true;
      return;
    }
    leafletMap = window.L.map(leafletHost).setView([19.0760, 72.8777], 14);
    window.L.tileLayer(tileUrl, { maxZoom: 19, attribution: mapAttribution }).addTo(leafletMap);
    shopMarkersLayer = window.L.layerGroup().addTo(leafletMap);

    leafletMap.on('click', (evt) => {
      setStudentCoordinates(
        evt.latlng.lat,
        evt.latlng.lng,
        `Map reference point selected (${evt.latlng.lat.toFixed(4)}, ${evt.latlng.lng.toFixed(4)}). Never stored.`,
        { centerMap: false },
      );
    });
  };

  const renderMapSvgFallback = (eligible, unavailable) => {
    if (!mapWrap || !mapSvg) return;
    if (useLeaflet) {
      mapWrap.hidden = true;
      return;
    }
    const allItems = [...eligible, ...unavailable];
    const shopPins = [];
    const seenShops = new Set();
    allItems.forEach((item) => {
      if (item.shop_lat !== null && item.shop_lng !== null && !seenShops.has(item.shop_id)) {
        seenShops.add(item.shop_id);
        shopPins.push({ id: item.shop_id, name: item.shop_name, lat: Number(item.shop_lat), lng: Number(item.shop_lng) });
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
    minLat -= padLat; maxLat += padLat; minLng -= padLng; maxLng += padLng;
    mapSvg.dataset.minLat = String(minLat);
    mapSvg.dataset.maxLat = String(maxLat);
    mapSvg.dataset.minLng = String(minLng);
    mapSvg.dataset.maxLng = String(maxLng);
    mapSvg.replaceChildren();

    const ns = 'http://www.w3.org/2000/svg';
    const bg = document.createElementNS(ns, 'rect');
    bg.setAttribute('x', '0'); bg.setAttribute('y', '0'); bg.setAttribute('width', '360'); bg.setAttribute('height', '190'); bg.setAttribute('fill', '#eef5f1');
    mapSvg.append(bg);

    points.forEach((pt) => {
      const x = 20 + ((pt.lng - minLng) / Math.max(1e-6, maxLng - minLng)) * 320;
      const y = 170 - ((pt.lat - minLat) / Math.max(1e-6, maxLat - minLat)) * 150;
      const circle = document.createElementNS(ns, 'circle');
      circle.setAttribute('cx', x.toFixed(1)); circle.setAttribute('cy', y.toFixed(1));
      circle.setAttribute('r', pt.isStudent ? '7' : '6');
      circle.setAttribute('fill', pt.isStudent ? '#2563eb' : '#087c66');
      circle.setAttribute('stroke', '#ffffff'); circle.setAttribute('stroke-width', '2');
      const label = document.createElementNS(ns, 'text');
      label.setAttribute('x', (x + 9).toFixed(1)); label.setAttribute('y', (y + 4).toFixed(1));
      label.setAttribute('font-size', '11'); label.setAttribute('font-weight', '600'); label.setAttribute('fill', '#17211b');
      label.textContent = pt.name.slice(0, 22);
      mapSvg.append(circle, label);
    });
  };

  const syncMapMarkers = (eligible, unavailable) => {
    renderMapSvgFallback(eligible, unavailable);
    if (!useLeaflet || !leafletMap || !shopMarkersLayer) return;

    shopMarkersLayer.clearLayers();
    const qFilter = (searchInput ? searchInput.value : '').trim().toLowerCase();
    const activeSid = shopSelect ? Number(shopSelect.value || 0) : 0;

    // Group best option per shop for map popup
    const byShop = new Map();
    eligible.forEach((opt) => {
      if (!byShop.has(opt.shop_id)) {
        byShop.set(opt.shop_id, { best: opt, count: 1 });
      } else {
        byShop.get(opt.shop_id).count += 1;
      }
    });
    unavailable.forEach((opt) => {
      if (!byShop.has(opt.shop_id)) {
        byShop.set(opt.shop_id, { best: opt, count: 0 });
      }
    });

    const boundsPts = [];
    if (studentLat !== null && studentLng !== null) {
      boundsPts.push([studentLat, studentLng]);
    }

    byShop.forEach(({ best, count }) => {
      if (best.shop_lat === null || best.shop_lng === null) return;
      if (qFilter) {
        const hay = `${best.shop_name} ${best.shop_location} ${best.shop_address} ${best.printer_name}`.toLowerCase();
        // If query matches any registered shops directly, keep map pins focused on matches when helpful; otherwise show all
        const anyMatch = Array.from(byShop.values()).some((x) => `${x.best.shop_name} ${x.best.shop_location} ${x.best.shop_address}`.toLowerCase().includes(qFilter));
        if (anyMatch && !hay.includes(qFilter)) return;
      }
      const isChosenShop = activeSid > 0 && activeSid === best.shop_id;
      const marker = window.L.marker([best.shop_lat, best.shop_lng], {
        icon: makePinIcon(isChosenShop ? 'cp-pin-selected' : 'cp-pin-shop'),
      });
      const availLabel = best.shop_open ? (count > 0 ? `${count} compatible printer(s)` : (best.unavailable_reason || 'Unavailable')) : `Closed (${best.shop_hours_note})`;
      const distLabel = best.distance_label ? ` · ${best.distance_label}` : '';
      const etaLabel = best.earliest_pickup_minutes !== undefined ? `~${best.earliest_pickup_minutes} min` : '—';

      const popupEl = document.createElement('div');
      const strong = document.createElement('strong');
      strong.textContent = best.shop_name;
      const line1 = document.createElement('div');
      line1.textContent = `${availLabel}${distLabel}`;
      const line2 = document.createElement('div');
      line2.textContent = `Price: ₹${formatRupees(best.total_paise)} · ETA: ${etaLabel}`;
      popupEl.append(strong, line1, line2);
      if (count > 0) {
        const pickBtn = document.createElement('button');
        pickBtn.type = 'button';
        pickBtn.className = 'secondary';
        pickBtn.textContent = 'Select this shop & printer';
        pickBtn.addEventListener('click', () => {
          selectShopAndPrinter(best.shop_id, best.printer_id, best.shop_name, best.printer_name);
        });
        popupEl.append(pickBtn);
      }
      marker.bindPopup(popupEl);
      marker.addTo(shopMarkersLayer);
      boundsPts.push([best.shop_lat, best.shop_lng]);
    });

    if (!hasComparedOnce && boundsPts.length) {
      leafletMap.fitBounds(boundsPts, { padding: [28, 28], maxZoom: 16 });
    }
  };

  const renderComparison = (data) => {
    const eligible = data.eligible || [];
    const unavailable = data.unavailable || [];
    lastEligible = eligible;
    lastUnavailable = unavailable;
    resultsEl.replaceChildren();

    const sampleHint = data.uses_sample_pages
      ? `Showing preview rates for ${data.selected_pages} sample page (${data.copies} ${data.copies === 1 ? 'copy' : 'copies'}). Upload PDF(s) below for exact document totals.`
      : `Compared for ${data.total_printed_pages} printed pages (${data.selected_pages} selected × ${data.copies} ${data.copies === 1 ? 'copy' : 'copies'}).`;
    const weightNote = data.scoring_mode === 'weighted_location'
      ? 'Sorted using distance + earliest pickup + price (35% price, 35% pickup time, 30% distance).'
      : 'Sorted using price + pickup time (set a reference point to include walking distance).';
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

        if (opt.shop_specialty) {
          const specLine = document.createElement('p');
          specLine.className = 'shop-specialty-line';
          specLine.textContent = opt.shop_specialty;
          card.append(specLine);
        }

        const capLine = document.createElement('p');
        capLine.className = 'muted';
        const payList = (opt.payment_methods && opt.payment_methods.length) ? opt.payment_methods.join('/') : 'UPI/Cash';
        const bindLabel = opt.supports_binding === false ? 'No binding' : 'Spiral binding';
        capLine.textContent = `${opt.capabilities.join(' · ')} · ${bindLabel} · ${payList} · ${opt.speed_ppm} ppm · ${opt.printer_status}`;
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
        etaLine.textContent = opt.walking_minutes !== null
          ? `Est. walking time: ~${opt.walking_minutes} min (estimate) · Earliest pickup: ~${opt.earliest_pickup_minutes} min (concurrent walk & print)`
          : `Estimated completion & pickup: ~${opt.earliest_pickup_minutes} min`;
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
          selectShopAndPrinter(opt.shop_id, opt.printer_id, opt.shop_name, opt.printer_name);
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

    syncMapMarkers(eligible, unavailable);
  };

  const runComparison = async () => {
    const orderHelper = window.campusPrintOrderForm;
    if (orderHelper && orderHelper.hasFiles() && orderHelper.hasPendingModeInput && orderHelper.hasPendingModeInput()) {
      statusEl.textContent = 'Finish entering page selection on uploaded PDFs to compare shops.';
      return;
    }
    if (compareController) compareController.abort();
    compareController = new AbortController();
    const seq = ++compareSeq;
    const isInitialLoad = !hasComparedOnce;
    hasComparedOnce = true;
    statusEl.textContent = 'Comparing active shops, compatible printers, and queue workloads…';
    if (!resultsEl.children.length) {
      resultsEl.replaceChildren();
      for (let i = 0; i < 2; i += 1) {
        const sk = document.createElement('div');
        sk.className = 'skeleton-card';
        sk.setAttribute('aria-hidden', 'true');
        const l1 = document.createElement('div');
        l1.className = 'skeleton-line';
        l1.style.width = '68%';
        const l2 = document.createElement('div');
        l2.className = 'skeleton-line';
        l2.style.width = '45%';
        const l3 = document.createElement('div');
        l3.className = 'skeleton-line';
        l3.style.width = '88%';
        sk.append(l1, l2, l3);
        resultsEl.append(sk);
      }
    }
    if (compareBtn) compareBtn.disabled = true;

    try {
      if (orderHelper && orderHelper.hasFiles() && orderHelper.ensureStagedUploads) {
        await orderHelper.ensureStagedUploads();
      }
      const formData = orderHelper && orderHelper.hasFiles()
        ? orderHelper.buildFormData()
        : new FormData(form);
      if (!orderHelper || !orderHelper.hasFiles()) {
        formData.delete('pdfs');
        formData.set('sample_pages', '1');
      }
      formData.set('sort_by', sortSelect ? sortSelect.value : 'best');
      if (filterMode && filterMode.value) formData.set('filter_mode', filterMode.value);
      else formData.delete('filter_mode');
      if (filterPaperSize && filterPaperSize.value) formData.set('filter_paper_size', filterPaperSize.value);
      else formData.delete('filter_paper_size');
      if (filterPayment && filterPayment.value) formData.set('filter_payment', filterPayment.value);
      else formData.delete('filter_payment');
      if (filterMaxRate && filterMaxRate.value) formData.set('filter_max_rate', filterMaxRate.value);
      else formData.delete('filter_max_rate');
      if (filterMaxDistance && filterMaxDistance.value) formData.set('filter_max_distance_m', filterMaxDistance.value);
      else formData.delete('filter_max_distance_m');
      if (filterDuplex && filterDuplex.checked) formData.set('filter_duplex', '1');
      else formData.delete('filter_duplex');
      if (filterBinding && filterBinding.checked) formData.set('filter_binding', '1');
      else formData.delete('filter_binding');
      if (filterOpenOnly && filterOpenOnly.checked) formData.set('filter_open_only', '1');
      else formData.delete('filter_open_only');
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
        signal: compareController.signal,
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
      if (isInitialLoad) hasComparedOnce = false;
      renderComparison(data);
      hasComparedOnce = true;
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      if (seq === compareSeq) {
        statusEl.textContent = err.message || 'Could not load printer comparison.';
      }
    } finally {
      if (seq === compareSeq && compareBtn) {
        compareBtn.disabled = false;
      }
    }
  };

  const renderUnifiedSearchResults = ({ shops = [], places = [], notice = '' }) => {
    if (!searchResultsBox) return;
    searchResultsBox.replaceChildren();
    if (!shops.length && !places.length && !notice) {
      searchResultsBox.hidden = true;
      return;
    }

    if (shops.length) {
      const groupTitle = document.createElement('p');
      groupTitle.className = 'eyebrow';
      groupTitle.textContent = 'REGISTERED CAMPUSPRINT SHOPS';
      searchResultsBox.append(groupTitle);
      shops.forEach((s) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'search-result-btn';
        const strong = document.createElement('strong');
        strong.textContent = s.name;
        const meta = document.createElement('span');
        meta.className = 'muted';
        meta.textContent = `${s.location || s.address || 'Campus shop'} · ${s.availability_state} · ₹${s.bw_rupees}/pg B&W · ${s.available_printers}/${s.active_printers} printers ready`;
        btn.append(strong, meta);
        btn.addEventListener('click', () => {
          searchResultsBox.hidden = true;
          if (useLeaflet && leafletMap && s.latitude !== null && s.longitude !== null) {
            leafletMap.setView([s.latitude, s.longitude], 17);
          }
          selectShopAndPrinter(s.id, '', s.name, '');
        });
        searchResultsBox.append(btn);
      });
    }

    if (places.length) {
      const groupTitle = document.createElement('p');
      groupTitle.className = 'eyebrow';
      groupTitle.textContent = 'SEARCHED ADDRESSES & LANDMARKS';
      searchResultsBox.append(groupTitle);
      places.forEach((p) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'search-result-btn';
        const strong = document.createElement('strong');
        strong.textContent = p.label;
        const meta = document.createElement('span');
        meta.className = 'muted';
        meta.textContent = `${Number(p.lat).toFixed(5)}, ${Number(p.lng).toFixed(5)} · ${p.attribution || 'OpenStreetMap'}`;
        btn.append(strong, meta);
        btn.addEventListener('click', () => {
          searchResultsBox.hidden = true;
          setStudentCoordinates(
            p.lat,
            p.lng,
            `Reference location set to ${p.label}. Never stored.`,
            { centerMap: true, zoomLevel: 16 },
          );
        });
        searchResultsBox.append(btn);
      });
    }

    if (notice) {
      const p = document.createElement('p');
      p.className = 'muted';
      p.textContent = notice;
      searchResultsBox.append(p);
    }

    searchResultsBox.hidden = false;
  };

  const runShopAutocomplete = async (query) => {
    if (shopAutoController) shopAutoController.abort();
    const q = (query || '').trim();
    if (!q) {
      if (searchResultsBox) searchResultsBox.hidden = true;
      syncMapMarkers(lastEligible, lastUnavailable);
      return;
    }
    shopAutoController = new AbortController();
    const seq = ++shopAutoSeq;
    const extAuto = panel.dataset.externalAutocomplete === '1' && q.length >= 2;
    const url = extAuto
      ? `/api/locations/search?q=${encodeURIComponent(q)}&mode=autocomplete`
      : `/api/locations/shops?q=${encodeURIComponent(q)}`;
    try {
      const res = await fetch(url, { headers: { Accept: 'application/json' }, signal: shopAutoController.signal });
      if (seq !== shopAutoSeq) return;
      if (!res.ok) return;
      const data = await res.json();
      renderUnifiedSearchResults({
        shops: data.shops || [],
        places: data.places || [],
        notice: data.notice || (!extAuto && q.length >= 2 ? 'Press Search address to search external addresses, colleges, landmarks, or PIN codes.' : ''),
      });
      syncMapMarkers(lastEligible, lastUnavailable);
    } catch (err) {
      if (err && err.name === 'AbortError') return;
    }
  };

  const runExplicitAddressSearch = async () => {
    if (!searchInput) return;
    const q = searchInput.value.trim();
    if (q.length < 2) {
      renderUnifiedSearchResults({ shops: [], places: [], notice: 'Enter at least 2 characters to search.' });
      return;
    }
    if (addrSearchController) addrSearchController.abort();
    addrSearchController = new AbortController();
    const seq = ++addrSearchSeq;
    if (searchBtn) {
      searchBtn.disabled = true;
      searchBtn.textContent = 'Searching…';
    }
    try {
      const res = await fetch(`/api/locations/search?q=${encodeURIComponent(q)}&mode=explicit`, {
        headers: { Accept: 'application/json' },
        signal: addrSearchController.signal,
      });
      if (seq !== addrSearchSeq) return;
      const data = await res.json();
      if (!res.ok) {
        renderUnifiedSearchResults({
          shops: data.shops || [],
          places: [],
          notice: data.error || 'Address lookup unavailable — click the map or enter coordinates manually.',
        });
        return;
      }
      renderUnifiedSearchResults({
        shops: data.shops || [],
        places: data.places || [],
        notice: (!data.places || !data.places.length) ? (data.notice || 'No matching external addresses found.') : '',
      });
      if (data.places && data.places.length === 1) {
        const only = data.places[0];
        setStudentCoordinates(only.lat, only.lng, `Reference location centered on ${only.label}. Never stored.`, { centerMap: true, zoomLevel: 16 });
      }
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      renderUnifiedSearchResults({ shops: [], places: [], notice: 'Address search failed or was cancelled. Manual map plotting remains available.' });
    } finally {
      if (seq === addrSearchSeq && searchBtn) {
        searchBtn.disabled = false;
        searchBtn.textContent = 'Search address';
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

  if (searchInput) {
    searchInput.addEventListener('input', () => {
      if (autoTimer) window.clearTimeout(autoTimer);
      autoTimer = window.setTimeout(() => {
        runShopAutocomplete(searchInput.value);
      }, 180);
    });
    searchInput.addEventListener('keydown', (evt) => {
      if (evt.key === 'Enter') {
        evt.preventDefault();
        runExplicitAddressSearch();
      }
    });
  }

  if (searchBtn) {
    searchBtn.addEventListener('click', runExplicitAddressSearch);
  }

  if (findBtn) {
    findBtn.addEventListener('click', () => {
      if (!navigator.geolocation) {
        if (locStatusEl) locStatusEl.textContent = 'Browser geolocation unavailable. Search an address, click the map, or use manual coordinates.';
        if (manualBox) manualBox.open = true;
        runComparison();
        return;
      }
      findBtn.disabled = true;
      findBtn.textContent = 'Requesting location…';
      if (locStatusEl) locStatusEl.textContent = 'Requesting your current location once (never stored)…';
      navigator.geolocation.getCurrentPosition(
        (pos) => {
          findBtn.disabled = false;
          findBtn.textContent = 'Use My Current Location';
          setStudentCoordinates(
            pos.coords.latitude,
            pos.coords.longitude,
            `Temporary coordinates active (${pos.coords.latitude.toFixed(4)}, ${pos.coords.longitude.toFixed(4)}). Never stored.`,
            { centerMap: true, zoomLevel: 16 },
          );
        },
        (err) => {
          findBtn.disabled = false;
          findBtn.textContent = 'Use My Current Location';
          const denied = err && err.code === 1;
          if (locStatusEl) {
            locStatusEl.textContent = denied
              ? 'Location permission denied. Ordering stays active — search an address, drag/click on the map, or enter coordinates.'
              : 'Could not detect location. Search an address or plot on the map instead.';
          }
          if (manualBox) manualBox.open = true;
          runComparison();
        },
        { enableHighAccuracy: true, timeout: 8000, maximumAge: 60000 },
      );
    });
  }

  if (compareBtn) compareBtn.addEventListener('click', () => runComparison());
  if (sortSelect) sortSelect.addEventListener('change', () => runComparison());
  if (clearLocBtn) clearLocBtn.addEventListener('click', clearStudentCoordinates);

  [filterMode, filterPaperSize, filterPayment, filterMaxRate, filterMaxDistance, filterDuplex, filterBinding, filterOpenOnly].forEach((el) => {
    if (el) el.addEventListener('change', () => runComparison());
  });
  if (resetFiltersBtn) {
    resetFiltersBtn.addEventListener('click', () => {
      if (filterMode) filterMode.value = '';
      if (filterPaperSize) filterPaperSize.value = '';
      if (filterPayment) filterPayment.value = '';
      if (filterMaxRate) filterMaxRate.value = '';
      if (filterMaxDistance) filterMaxDistance.value = '';
      if (filterDuplex) filterDuplex.checked = false;
      if (filterBinding) filterBinding.checked = false;
      if (filterOpenOnly) filterOpenOnly.checked = false;
      runComparison();
    });
  }

  if (applyManualBtn) {
    applyManualBtn.addEventListener('click', () => {
      const lat = Number.parseFloat((manualLatInput ? manualLatInput.value : '').trim());
      const lng = Number.parseFloat((manualLngInput ? manualLngInput.value : '').trim());
      if (!Number.isFinite(lat) || !Number.isFinite(lng) || lat < -90 || lat > 90 || lng < -180 || lng > 180) {
        if (locStatusEl) locStatusEl.textContent = 'Enter valid latitude (-90 to 90) and longitude (-180 to 180).';
        return;
      }
      setStudentCoordinates(lat, lng, `Manual temporary coordinates applied (${lat.toFixed(4)}, ${lng.toFixed(4)}). Never stored.`, { centerMap: true, zoomLevel: 16 });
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
      const newLng = minLng + xRatio * (maxLng - minLng);
      const newLat = minLat + yRatio * (maxLat - minLat);
      setStudentCoordinates(newLat, newLng, `Map temporary coordinates applied (${newLat.toFixed(4)}, ${newLng.toFixed(4)}). Never stored.`, { centerMap: false });
    });
  }

  if (window.campusPrintOrderForm && window.campusPrintOrderForm.onChange) {
    window.campusPrintOrderForm.onChange(() => scheduleComparison(200));
  }

  initLeafletMap();
  runComparison();
})();
