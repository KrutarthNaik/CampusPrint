(() => {
  const containers = document.querySelectorAll('[data-location-picker]');
  if (!containers.length) return;

  const SVG_NS = 'http://www.w3.org/2000/svg';

  const clamp = (val, min, max) => Math.max(min, Math.min(max, val));

  containers.forEach((box) => {
    const latInput = box.querySelector('[name="latitude"]');
    const lngInput = box.querySelector('[name="longitude"]');
    const readout = box.querySelector('[data-location-readout]');
    const canvas = box.querySelector('[data-location-canvas]');
    const osmLink = box.querySelector('[data-osm-link]');
    const clearBtn = box.querySelector('[data-clear-coords]');
    const geoBtn = box.querySelector('[data-geolocate]');
    const zoomBtn = box.querySelector('[data-toggle-zoom]');
    if (!latInput || !lngInput || !canvas) return;

    let campusMode = true; // Campus/City micro-grid centered near active coordinates (or default campus origin)
    const defaultLat = Number(box.dataset.defaultLat || 19.0760);
    const defaultLng = Number(box.dataset.defaultLng || 72.8777);

    const getCoords = () => {
      const lat = Number.parseFloat(latInput.value);
      const lng = Number.parseFloat(lngInput.value);
      if (Number.isFinite(lat) && Number.isFinite(lng) && lat >= -90 && lat <= 90 && lng >= -180 && lng <= 180) {
        return { lat, lng, valid: true };
      }
      return { lat: null, lng: null, valid: false };
    };

    const bounds = () => {
      const { lat, lng, valid } = getCoords();
      if (!campusMode) {
        return { minLat: -75, maxLat: 75, minLng: -180, maxLng: 180 };
      }
      const centerLat = valid ? lat : defaultLat;
      const centerLng = valid ? lng : defaultLng;
      const span = 0.02;
      return {
        minLat: clamp(centerLat - span, -85, 85),
        maxLat: clamp(centerLat + span, -85, 85),
        minLng: clamp(centerLng - span, -180, 180),
        maxLng: clamp(centerLng + span, -180, 180),
      };
    };

    const project = (lat, lng, b) => {
      const x = ((lng - b.minLng) / Math.max(0.0001, b.maxLng - b.minLng)) * 320;
      const y = (1 - (lat - b.minLat) / Math.max(0.0001, b.maxLat - b.minLat)) * 180;
      return { x: clamp(x, 6, 314), y: clamp(y, 6, 174) };
    };

    const draw = () => {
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

      for (let gx = 40; gx < 320; gx += 40) {
        const line = document.createElementNS(SVG_NS, 'line');
        line.setAttribute('x1', String(gx));
        line.setAttribute('y1', '0');
        line.setAttribute('x2', String(gx));
        line.setAttribute('y2', '180');
        line.setAttribute('stroke', '#cfe2d8');
        line.setAttribute('stroke-width', '1');
        svg.append(line);
      }
      for (let gy = 36; gy < 180; gy += 36) {
        const line = document.createElementNS(SVG_NS, 'line');
        line.setAttribute('x1', '0');
        line.setAttribute('y1', String(gy));
        line.setAttribute('x2', '320');
        line.setAttribute('y2', String(gy));
        line.setAttribute('stroke', '#cfe2d8');
        line.setAttribute('stroke-width', '1');
        svg.append(line);
      }

      const b = bounds();
      const coords = getCoords();
      if (coords.valid) {
        const pt = project(coords.lat, coords.lng, b);
        const halo = document.createElementNS(SVG_NS, 'circle');
        halo.setAttribute('cx', pt.x.toFixed(1));
        halo.setAttribute('cy', pt.y.toFixed(1));
        halo.setAttribute('r', '14');
        halo.setAttribute('fill', '#087c6630');

        const pin = document.createElementNS(SVG_NS, 'circle');
        pin.setAttribute('cx', pt.x.toFixed(1));
        pin.setAttribute('cy', pt.y.toFixed(1));
        pin.setAttribute('r', '6');
        pin.setAttribute('fill', '#087c66');
        pin.setAttribute('stroke', '#ffffff');
        pin.setAttribute('stroke-width', '2');
        svg.append(halo, pin);
      }

      const caption = document.createElementNS(SVG_NS, 'text');
      caption.setAttribute('x', '10');
      caption.setAttribute('y', '168');
      caption.setAttribute('fill', '#34584e');
      caption.setAttribute('font-size', '10');
      caption.textContent = campusMode
        ? `Campus grid (${b.minLat.toFixed(3)}..${b.maxLat.toFixed(3)}°, ${b.minLng.toFixed(3)}..${b.maxLng.toFixed(3)}°) — click to pin`
        : 'Global view (-75..75°, -180..180°) — click to pin';
      svg.append(caption);

      svg.addEventListener('click', (evt) => {
        const rect = svg.getBoundingClientRect();
        const rx = clamp((evt.clientX - rect.left) / Math.max(1, rect.width), 0, 1);
        const ry = clamp((evt.clientY - rect.top) / Math.max(1, rect.height), 0, 1);
        const curBounds = bounds();
        const newLng = curBounds.minLng + rx * (curBounds.maxLng - curBounds.minLng);
        const newLat = curBounds.minLat + (1 - ry) * (curBounds.maxLat - curBounds.minLat);
        latInput.value = newLat.toFixed(6);
        lngInput.value = newLng.toFixed(6);
        syncUI();
      });

      canvas.replaceChildren(svg);
    };

    const syncUI = () => {
      const { lat, lng, valid } = getCoords();
      if (readout) {
        readout.textContent = valid
          ? `Pinned location: ${lat.toFixed(6)}, ${lng.toFixed(6)}`
          : 'No coordinates pinned yet — click the map or enter latitude & longitude.';
      }
      if (osmLink) {
        if (valid) {
          osmLink.href = `https://www.openstreetmap.org/?mlat=${lat.toFixed(6)}&mlon=${lng.toFixed(6)}#map=17/${lat.toFixed(6)}/${lng.toFixed(6)}`;
          osmLink.hidden = false;
        } else {
          osmLink.hidden = true;
        }
      }
      draw();
    };

    latInput.addEventListener('input', syncUI);
    lngInput.addEventListener('input', syncUI);

    if (clearBtn) {
      clearBtn.addEventListener('click', () => {
        latInput.value = '';
        lngInput.value = '';
        syncUI();
      });
    }

    if (zoomBtn) {
      zoomBtn.addEventListener('click', () => {
        campusMode = !campusMode;
        zoomBtn.textContent = campusMode ? 'Switch to Global view' : 'Switch to Campus grid';
        syncUI();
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
            latInput.value = pos.coords.latitude.toFixed(6);
            lngInput.value = pos.coords.longitude.toFixed(6);
            geoBtn.disabled = false;
            syncUI();
          },
          () => {
            geoBtn.disabled = false;
            if (readout) readout.textContent = 'Could not read current location — click the map or enter coordinates manually.';
          },
          { enableHighAccuracy: true, timeout: 8000 }
        );
      });
    }

    syncUI();
  });
})();
