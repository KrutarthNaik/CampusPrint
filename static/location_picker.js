(() => {
  const containers = document.querySelectorAll('[data-location-picker]');
  if (!containers.length) return;

  const SVG_NS = 'http://www.w3.org/2000/svg';
  const clamp = (val, min, max) => Math.max(min, Math.min(max, val));

  containers.forEach((box) => {
    const latInput = box.querySelector('[name="latitude"]');
    const lngInput = box.querySelector('[name="longitude"]');
    const addressInput = box.querySelector('[name="address"]');
    const queryInput = box.querySelector('[data-address-query]');
    const searchBtn = box.querySelector('[data-address-search]');
    const resultsBox = box.querySelector('[data-search-results]');
    const reverseBox = box.querySelector('[data-reverse-suggestion]');
    const confirmCheck = box.querySelector('[data-confirm-location]');
    const readout = box.querySelector('[data-location-readout]');
    const canvas = box.querySelector('[data-location-canvas]');
    const osmLink = box.querySelector('[data-osm-link]');
    const clearBtn = box.querySelector('[data-clear-coords]');
    const geoBtn = box.querySelector('[data-geolocate]');
    const zoomBtn = box.querySelector('[data-toggle-zoom]');
    if (!latInput || !lngInput || !canvas) return;

    const defaultLat = Number(box.dataset.defaultLat || 19.0760);
    const defaultLng = Number(box.dataset.defaultLng || 72.8777);
    const tileUrl = box.dataset.tileUrl || 'https://tile.openstreetmap.org/{z}/{x}/{y}.png';
    const mapAttribution = box.dataset.mapAttribution || '&copy; OpenStreetMap contributors';
    const useLeaflet = typeof window.L !== 'undefined';

    let campusMode = true;
    let leafletMap = null;
    let leafletMarker = null;
    let manualAddressEdited = Boolean(addressInput && addressInput.value.trim());
    let searchController = null;
    let reverseController = null;
    let searchSeq = 0;
    let reverseSeq = 0;

    const getCoords = () => {
      const lat = Number.parseFloat(latInput.value);
      const lng = Number.parseFloat(lngInput.value);
      if (Number.isFinite(lat) && Number.isFinite(lng) && lat >= -90 && lat <= 90 && lng >= -180 && lng <= 180) {
        return { lat, lng, valid: true };
      }
      return { lat: null, lng: null, valid: false };
    };

    const requireReconfirm = () => {
      if (confirmCheck) confirmCheck.checked = false;
    };

    const showReverseSuggestion = (label) => {
      if (!reverseBox) return;
      reverseBox.replaceChildren();
      if (!label) {
        reverseBox.hidden = true;
        return;
      }
      if (addressInput && (!addressInput.value.trim() || !manualAddressEdited)) {
        addressInput.value = label;
        reverseBox.hidden = true;
        return;
      }
      const span = document.createElement('span');
      span.textContent = `Map reverse-geocoded address: "${label}". `;
      const applyBtn = document.createElement('button');
      applyBtn.type = 'button';
      applyBtn.className = 'secondary';
      applyBtn.textContent = 'Use map address';
      applyBtn.addEventListener('click', () => {
        if (addressInput) {
          addressInput.value = label;
          manualAddressEdited = false;
        }
        reverseBox.hidden = true;
      });
      const dismissBtn = document.createElement('button');
      dismissBtn.type = 'button';
      dismissBtn.className = 'secondary';
      dismissBtn.textContent = 'Keep my address';
      dismissBtn.addEventListener('click', () => { reverseBox.hidden = true; });
      reverseBox.append(span, applyBtn, dismissBtn);
      reverseBox.hidden = false;
    };

    const requestReverseGeocode = async (lat, lng) => {
      if (reverseController) reverseController.abort();
      reverseController = new AbortController();
      const seq = ++reverseSeq;
      try {
        const res = await fetch(`/api/locations/reverse?lat=${encodeURIComponent(lat.toFixed(6))}&lng=${encodeURIComponent(lng.toFixed(6))}`, {
          headers: { Accept: 'application/json' },
          signal: reverseController.signal,
        });
        if (seq !== reverseSeq) return;
        const data = await res.json();
        if (res.ok && data.address) {
          showReverseSuggestion(data.address);
        }
      } catch (err) {
        if (err && err.name === 'AbortError') return;
      }
    };

    const makeShopIcon = () => window.L.divIcon({
      className: '',
      html: '<div class="cp-pin cp-pin-shop"></div>',
      iconSize: [18, 18],
      iconAnchor: [9, 18],
      popupAnchor: [0, -18],
    });

    const initLeaflet = () => {
      canvas.replaceChildren();
      const host = document.createElement('div');
      host.className = 'leaflet-map-canvas';
      canvas.append(host);
      const initial = getCoords();
      const centerLat = initial.valid ? initial.lat : defaultLat;
      const centerLng = initial.valid ? initial.lng : defaultLng;

      leafletMap = window.L.map(host).setView([centerLat, centerLng], initial.valid ? 16 : 15);
      window.L.tileLayer(tileUrl, { maxZoom: 19, attribution: mapAttribution }).addTo(leafletMap);

      if (initial.valid) {
        leafletMarker = window.L.marker([initial.lat, initial.lng], { draggable: true, icon: makeShopIcon() }).addTo(leafletMap);
        bindMarkerDrag(leafletMarker);
      }

      leafletMap.on('click', (evt) => {
        setCoordinates(evt.latlng.lat, evt.latlng.lng, { shouldReverse: true, centerMap: false, zoomMap: false });
      });
    };

    const bindMarkerDrag = (marker) => {
      marker.on('dragend', () => {
        const pos = marker.getLatLng();
        setCoordinates(pos.lat, pos.lng, { shouldReverse: true, centerMap: false, zoomMap: false });
      });
    };

    const drawSvgFallback = () => {
      if (zoomBtn) zoomBtn.hidden = false;
      const { lat, lng, valid } = getCoords();
      const b = !campusMode
        ? { minLat: -75, maxLat: 75, minLng: -180, maxLng: 180 }
        : {
          minLat: clamp((valid ? lat : defaultLat) - 0.02, -85, 85),
          maxLat: clamp((valid ? lat : defaultLat) + 0.02, -85, 85),
          minLng: clamp((valid ? lng : defaultLng) - 0.02, -180, 180),
          maxLng: clamp((valid ? lng : defaultLng) + 0.02, -180, 180),
        };

      const svg = document.createElementNS(SVG_NS, 'svg');
      svg.setAttribute('viewBox', '0 0 320 180');
      svg.setAttribute('role', 'img');
      svg.setAttribute('aria-label', 'Interactive shop coordinate map selector');
      svg.classList.add('location-svg');

      const bg = document.createElementNS(SVG_NS, 'rect');
      bg.setAttribute('x', '0');
      bg.setAttribute('y', '0');
      bg.setAttribute('width', '320');
      bg.setAttribute('height', '180');
      bg.setAttribute('fill', '#eef6f1');
      svg.append(bg);

      if (valid) {
        const x = clamp(((lng - b.minLng) / Math.max(0.0001, b.maxLng - b.minLng)) * 320, 6, 314);
        const y = clamp((1 - (lat - b.minLat) / Math.max(0.0001, b.maxLat - b.minLat)) * 180, 6, 174);
        const pin = document.createElementNS(SVG_NS, 'circle');
        pin.setAttribute('cx', x.toFixed(1));
        pin.setAttribute('cy', y.toFixed(1));
        pin.setAttribute('r', '7');
        pin.setAttribute('fill', '#087c66');
        pin.setAttribute('stroke', '#ffffff');
        pin.setAttribute('stroke-width', '2');
        svg.append(pin);
      }

      svg.addEventListener('click', (evt) => {
        const rect = svg.getBoundingClientRect();
        const rx = clamp((evt.clientX - rect.left) / Math.max(1, rect.width), 0, 1);
        const ry = clamp((evt.clientY - rect.top) / Math.max(1, rect.height), 0, 1);
        const newLng = b.minLng + rx * (b.maxLng - b.minLng);
        const newLat = b.minLat + (1 - ry) * (b.maxLat - b.minLat);
        setCoordinates(newLat, newLng, { shouldReverse: true, centerMap: true, zoomMap: false });
      });

      canvas.replaceChildren(svg);
    };

    const syncUI = ({ centerMap = false, zoomMap = false } = {}) => {
      const { lat, lng, valid } = getCoords();
      if (readout) {
        readout.textContent = valid
          ? `Pinned location: ${lat.toFixed(6)}, ${lng.toFixed(6)}`
          : 'No coordinates pinned yet — search an address, click the map, or enter coordinates.';
      }
      if (osmLink) {
        if (valid) {
          osmLink.href = `https://www.openstreetmap.org/?mlat=${lat.toFixed(6)}&mlon=${lng.toFixed(6)}#map=17/${lat.toFixed(6)}/${lng.toFixed(6)}`;
          osmLink.hidden = false;
        } else {
          osmLink.hidden = true;
        }
      }
      if (useLeaflet && leafletMap) {
        if (valid) {
          if (!leafletMarker) {
            leafletMarker = window.L.marker([lat, lng], { draggable: true, icon: makeShopIcon() }).addTo(leafletMap);
            bindMarkerDrag(leafletMarker);
          } else {
            leafletMarker.setLatLng([lat, lng]);
          }
          if (centerMap) {
            leafletMap.setView([lat, lng], zoomMap ? 17 : Math.max(leafletMap.getZoom(), 15));
          }
        } else if (leafletMarker) {
          leafletMap.removeLayer(leafletMarker);
          leafletMarker = null;
        }
      } else {
        drawSvgFallback();
      }
    };

    const setCoordinates = (lat, lng, { shouldReverse = false, centerMap = true, zoomMap = true } = {}) => {
      latInput.value = Number(lat).toFixed(6);
      lngInput.value = Number(lng).toFixed(6);
      requireReconfirm();
      syncUI({ centerMap, zoomMap });
      if (shouldReverse) {
        requestReverseGeocode(Number(lat), Number(lng));
      }
    };

    const renderSearchResults = (places, message) => {
      if (!resultsBox) return;
      resultsBox.replaceChildren();
      if ((!places || !places.length) && !message) {
        resultsBox.hidden = true;
        return;
      }
      if (message) {
        const note = document.createElement('p');
        note.className = 'muted';
        note.textContent = message;
        resultsBox.append(note);
      }
      (places || []).forEach((place) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'search-result-btn';
        const strong = document.createElement('strong');
        strong.textContent = place.label;
        const meta = document.createElement('span');
        meta.className = 'muted';
        meta.textContent = `${Number(place.lat).toFixed(5)}, ${Number(place.lng).toFixed(5)} · ${place.attribution || 'OpenStreetMap'}`;
        btn.append(strong, meta);
        btn.addEventListener('click', () => {
          manualAddressEdited = false;
          if (addressInput) addressInput.value = place.address || place.label;
          if (reverseBox) reverseBox.hidden = true;
          resultsBox.hidden = true;
          setCoordinates(place.lat, place.lng, { shouldReverse: false, centerMap: true, zoomMap: true });
        });
        resultsBox.append(btn);
      });
      resultsBox.hidden = false;
    };

    const runAddressSearch = async () => {
      if (!queryInput) return;
      const q = queryInput.value.trim();
      if (q.length < 2) {
        renderSearchResults([], 'Enter at least 2 characters to search an address or landmark.');
        return;
      }
      if (searchController) searchController.abort();
      searchController = new AbortController();
      const seq = ++searchSeq;
      if (searchBtn) {
        searchBtn.disabled = true;
        searchBtn.textContent = 'Searching…';
      }
      try {
        const res = await fetch(`/api/locations/search?q=${encodeURIComponent(q)}&mode=explicit`, {
          headers: { Accept: 'application/json' },
          signal: searchController.signal,
        });
        if (seq !== searchSeq) return;
        const data = await res.json();
        if (!res.ok) {
          renderSearchResults([], data.error || 'Address search unavailable — click the map or type coordinates manually.');
          return;
        }
        const places = data.places || [];
        if (!places.length) {
          renderSearchResults([], data.notice || 'No matching external address found. Try another query or click the map to pin manually.');
          return;
        }
        renderSearchResults(places, `Select a result below to pin it on the map (${data.attribution || 'OpenStreetMap'}):`);
      } catch (err) {
        if (err && err.name === 'AbortError') return;
        renderSearchResults([], 'Address lookup service unavailable — manual map pinning still works.');
      } finally {
        if (seq === searchSeq && searchBtn) {
          searchBtn.disabled = false;
          searchBtn.textContent = 'Search address';
        }
      }
    };

    if (addressInput) {
      addressInput.addEventListener('input', () => {
        manualAddressEdited = Boolean(addressInput.value.trim());
        requireReconfirm();
      });
    }

    if (searchBtn) {
      searchBtn.addEventListener('click', runAddressSearch);
    }
    if (queryInput) {
      queryInput.addEventListener('keydown', (evt) => {
        if (evt.key === 'Enter') {
          evt.preventDefault();
          runAddressSearch();
        }
      });
    }

    const syncTypedCoords = () => {
      requireReconfirm();
      syncUI({ centerMap: true, zoomMap: false });
    };
    latInput.addEventListener('input', syncTypedCoords);
    lngInput.addEventListener('input', syncTypedCoords);

    if (clearBtn) {
      clearBtn.addEventListener('click', () => {
        latInput.value = '';
        lngInput.value = '';
        requireReconfirm();
        if (reverseBox) reverseBox.hidden = true;
        syncUI({ centerMap: false, zoomMap: false });
      });
    }

    if (zoomBtn) {
      zoomBtn.addEventListener('click', () => {
        campusMode = !campusMode;
        zoomBtn.textContent = campusMode ? 'Switch to Global view' : 'Switch to Campus grid';
        syncUI({ centerMap: false, zoomMap: false });
      });
    }

    if (geoBtn) {
      geoBtn.addEventListener('click', () => {
        if (!navigator.geolocation) {
          if (readout) readout.textContent = 'Browser geolocation unavailable — click the map or enter coordinates manually.';
          return;
        }
        geoBtn.disabled = true;
        navigator.geolocation.getCurrentPosition(
          (pos) => {
            geoBtn.disabled = false;
            setCoordinates(pos.coords.latitude, pos.coords.longitude, { shouldReverse: true, centerMap: true, zoomMap: true });
          },
          () => {
            geoBtn.disabled = false;
            if (readout) readout.textContent = 'Location permission denied — search an address, click the map, or enter coordinates manually.';
          },
          { enableHighAccuracy: true, timeout: 8000 },
        );
      });
    }

    if (useLeaflet) {
      initLeaflet();
    }
    syncUI({ centerMap: true, zoomMap: false });
  });
})();
