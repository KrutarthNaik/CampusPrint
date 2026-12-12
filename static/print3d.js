(() => {
  const reducedMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const BASE_POSE = 'rotateX(15deg) rotateY(-20deg) rotateZ(2deg)';

  const initStage = (stage) => {
    const scene = stage.querySelector('.print3d-scene');
    const rig = stage.querySelector('.print3d-rig');
    const specEl = stage.querySelector('[data-print3d-spec]');
    const flipBtn = stage.querySelector('[data-print3d-flip]');
    const paperTag = stage.querySelector('[data-print3d-paper-label]');
    const backTag = stage.querySelector('[data-print3d-back-label]');
    const footTag = stage.querySelector('[data-print3d-foot]');
    const form = stage.closest('form');

    const syncCopy = () => {
      const mode = stage.dataset.mode === 'color' ? 'Color' : 'B&W';
      const paper = stage.dataset.paper === 'A3' ? 'A3' : 'A4';
      const sides = stage.dataset.sides === 'double' ? 'Double-sided' : 'Single-sided';
      const binding = stage.dataset.binding === 'spiral' ? 'Spiral coil' : 'Loose sheets';
      const copies = Math.max(1, parseInt(stage.dataset.copies || '1', 10) || 1);
      const sheets = parseInt(stage.dataset.sheets || '0', 10) || 0;

      if (paperTag) {
        paperTag.textContent = paper === 'A3' ? 'A3 · 297×420' : 'A4 · 210×297';
      }
      if (backTag) {
        backTag.textContent = sides === 'Double-sided' ? 'BACK · PRINTED' : 'BACK · BLANK';
      }
      if (footTag) {
        footTag.textContent = binding === 'Spiral coil' ? 'COIL BOUND' : `${copies} ${copies === 1 ? 'COPY' : 'COPIES'}`;
      }
      if (specEl) {
        const sheetNote = sheets > 0 ? ` · ~${sheets} ${sheets === 1 ? 'sheet' : 'sheets'}` : '';
        specEl.textContent = `${paper} · ${mode} · ${sides} · ${binding} · ${copies} ${copies === 1 ? 'copy' : 'copies'}${sheetNote}`;
      }
    };

    if (flipBtn) {
      flipBtn.addEventListener('click', () => {
        const next = stage.dataset.flipped !== 'true';
        stage.dataset.flipped = next ? 'true' : 'false';
        flipBtn.classList.toggle('is-on', next);
        flipBtn.setAttribute('aria-pressed', next ? 'true' : 'false');
        flipBtn.textContent = next ? 'Front side' : 'Flip sheet';
      });
    }

    // Interactive demo toggles on landing page
    stage.querySelectorAll('[data-print3d-toggle]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const key = btn.dataset.print3dToggle;
        if (key === 'mode') {
          const on = stage.dataset.mode !== 'color';
          stage.dataset.mode = on ? 'color' : 'bw';
          btn.classList.toggle('is-on', on);
          btn.setAttribute('aria-pressed', on ? 'true' : 'false');
        } else if (key === 'paper') {
          const on = stage.dataset.paper !== 'A3';
          stage.dataset.paper = on ? 'A3' : 'A4';
          btn.classList.toggle('is-on', on);
          btn.setAttribute('aria-pressed', on ? 'true' : 'false');
        } else if (key === 'sides') {
          const on = stage.dataset.sides !== 'double';
          stage.dataset.sides = on ? 'double' : 'single';
          btn.classList.toggle('is-on', on);
          btn.setAttribute('aria-pressed', on ? 'true' : 'false');
        } else if (key === 'binding') {
          const on = stage.dataset.binding !== 'spiral';
          stage.dataset.binding = on ? 'spiral' : 'none';
          btn.classList.toggle('is-on', on);
          btn.setAttribute('aria-pressed', on ? 'true' : 'false');
        }
        syncCopy();
      });
    });

    // Live form synchronization on Student Print Desk
    if (form) {
      const readFormState = () => {
        const modeEl = form.querySelector('[name="mode"]');
        const paperEl = form.querySelector('[name="paper_size"]');
        const sideEl = form.querySelector('[name="sidedness"]');
        const bindEl = form.querySelector('[name="binding"]');
        const copiesEl = form.querySelector('[name="copies"]');

        stage.dataset.mode = modeEl && modeEl.value === 'color' ? 'color' : 'bw';
        stage.dataset.paper = paperEl && paperEl.value === 'A3' ? 'A3' : 'A4';
        stage.dataset.sides = sideEl && sideEl.value === 'double' ? 'double' : 'single';
        stage.dataset.binding = bindEl && bindEl.value === 'spiral' ? 'spiral' : 'none';

        const copies = Math.max(1, parseInt(copiesEl ? copiesEl.value : '1', 10) || 1);
        stage.dataset.copies = String(copies);
        stage.dataset.stack = copies >= 5 ? 'thick' : (copies >= 2 ? 'medium' : '1');
        syncCopy();
      };

      form.addEventListener('change', readFormState);
      form.addEventListener('input', readFormState);
      readFormState();
    } else {
      syncCopy();
    }

    // Subtle cursor-driven 3D parallax (respects reduced motion)
    if (!reducedMotion && scene && rig) {
      scene.addEventListener('pointermove', (event) => {
        const rect = scene.getBoundingClientRect();
        if (!rect.width || !rect.height) return;
        const nx = (event.clientX - rect.left) / rect.width - 0.5;
        const ny = (event.clientY - rect.top) / rect.height - 0.5;
        const rx = 15 - ny * 12;
        const ry = -20 + nx * 16;
        rig.style.transform = `rotateX(${rx.toFixed(1)}deg) rotateY(${ry.toFixed(1)}deg) rotateZ(2deg)`;
      });
      scene.addEventListener('pointerleave', () => {
        rig.style.transform = BASE_POSE;
      });
    }
  };

  document.querySelectorAll('[data-print3d-stage]').forEach(initStage);
})();
