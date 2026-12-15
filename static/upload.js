(() => {
  const form = document.querySelector('#order-form');
  if (!form) return;

  const shopSelect = form.querySelector('[name="shop_id"]');
  const printerInput = form.querySelector('#selected-printer-id');
  const destinationSummary = form.querySelector('#selected-destination-summary');

  const fileInput = form.querySelector('#pdfs');
  const dropZone = form.querySelector('#drop-zone');
  const list = form.querySelector('#document-list');
  const quoteButton = form.querySelector('#quote-button');
  const quotePanel = form.querySelector('#quote');
  const quoteError = form.querySelector('#quote-error');
  const submitButton = form.querySelector('#confirm-order');
  const paymentSelect = form.querySelector('[name="payment_method"]');
  const csrfInput = form.querySelector('input[name="csrf"]');
  const directUploadEnabled = form.dataset.directUpload === '1';

  let files = [];
  let quoteValid = false;
  let quoteTimer = null;
  let quoteRequestId = 0;
  let activeQuotePromise = null;
  let isSubmitting = false;
  const externalListeners = [];

  const formatRupees = (paise) => (Number(paise || 0) / 100).toLocaleString('en-IN', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });

  const formatFileSize = (bytes) => {
    const size = Number(bytes || 0);
    if (size < 1024 * 1024) return `${Math.max(1, Math.round(size / 1024))} KB`;
    return `${(size / (1024 * 1024)).toFixed(2)} MB`;
  };

  const syncFlowStepper = () => {
    const steps = document.querySelectorAll('[data-flow-step]');
    if (!steps.length) return;
    const hasFiles = files.length > 0;
    const hasPrinter = Boolean(printerInput && printerInput.value);
    const activeNum = !hasFiles ? 1 : (!quoteValid ? (hasPrinter ? 4 : 2) : 5);
    steps.forEach((el) => {
      const n = Number(el.dataset.flowStep || 0);
      const isDone = (n === 1 && hasFiles)
        || (n === 2 && hasFiles)
        || (n === 3 && hasFiles && hasPrinter)
        || (n === 4 && quoteValid);
      el.classList.toggle('is-done', isDone && n < activeNum);
      el.classList.toggle('is-active', n === activeNum);
    });
  };

  const showError = (message) => {
    quoteError.textContent = message || '';
    quoteError.hidden = !message;
  };

  const resetQuotePlaceholder = () => {
    quotePanel.replaceChildren();
    const heading = document.createElement('h3');
    heading.textContent = 'Price breakdown';
    const hint = document.createElement('p');
    hint.className = 'muted';
    hint.textContent = 'Upload one or more PDF files above to view page count, printing & binding charges, paper savings, and the itemized total.';
    quotePanel.append(heading, hint);
    delete quotePanel.dataset.stale;
    quotePanel.hidden = false;
    quoteValid = true;
    syncFlowStepper();
  };

  const updateSubmitLabel = () => {
    if (!submitButton || isSubmitting) return;
    const isCash = paymentSelect && paymentSelect.value === 'Cash';
    submitButton.textContent = isCash
      ? 'Confirm Cash at Pickup order'
      : 'Confirm order & continue to payment';
  };

  const clientSelectionHint = (item) => {
    const totalSuffix = item.knownPages ? ` (PDF has ${item.knownPages} ${item.knownPages === 1 ? 'page' : 'pages'})` : '';
    if (item.pageMode === 'all') {
      return item.knownPages
        ? `Selected: All ${item.knownPages} ${item.knownPages === 1 ? 'page' : 'pages'}.`
        : `Selected: All pages${totalSuffix}.`;
    }
    if (item.pageMode === 'first_n') {
      const n = Number.parseInt((item.firstN || '').trim(), 10);
      if (Number.isInteger(n) && n >= 1) {
        return n === 1
          ? `Selected: First 1 page (page 1)${totalSuffix}.`
          : `Selected: First ${n} pages (1–${n})${totalSuffix}.`;
      }
      return `Enter how many initial pages from page 1 to print${totalSuffix}.`;
    }
    const raw = (item.range || '').trim();
    return raw
      ? `Selected custom pages: ${raw}${totalSuffix}.`
      : `Enter custom page numbers or ranges (e.g. 1-3, 1,3,5, or 3)${totalSuffix}.`;
  };

  const hasPendingModeInput = () => files.some((item) => (
    (item.pageMode === 'first_n' && !(item.firstN || '').trim())
    || (item.pageMode === 'custom' && !(item.range || '').trim())
  ));

  const invalidateQuote = (customStatus) => {
    quoteValid = false;
    if (!files.length) {
      resetQuotePlaceholder();
      return;
    }
    quotePanel.dataset.stale = 'true';
    let note = quotePanel.querySelector('#quote-stale');
    if (!note) {
      note = document.createElement('p');
      note.id = 'quote-stale';
      note.className = 'muted';
      quotePanel.append(note);
    }
    note.textContent = customStatus || 'Updating price breakdown…';
  };

  const syncFiles = () => {
    if (typeof DataTransfer === 'undefined') return;
    const transfer = new DataTransfer();
    files.forEach((item) => transfer.items.add(item.file));
    fileInput.files = transfer.files;
  };

  const syncStagedInputs = (useStaged) => {
    form.querySelectorAll('input[data-staged-hidden="1"]').forEach((el) => el.remove());
    if (!useStaged) return;
    files.forEach((item) => {
      if (!item.stagedId) return;
      const hidden = document.createElement('input');
      hidden.type = 'hidden';
      hidden.name = 'staged_upload_ids';
      hidden.value = item.stagedId;
      hidden.dataset.stagedHidden = '1';
      form.append(hidden);
    });
    if (typeof DataTransfer !== 'undefined') {
      fileInput.files = new DataTransfer().files;
    } else {
      fileInput.value = '';
    }
  };

  const ensureStagedUploads = async () => {
    if (!directUploadEnabled || !files.length) return false;
    const csrfToken = csrfInput ? csrfInput.value : '';
    for (const item of files) {
      if (item.stagedId) continue;
      if (item.stagingPromise) {
        await item.stagingPromise;
        continue;
      }
      item.stagingPromise = (async () => {
        const presignBody = new FormData();
        presignBody.append('csrf', csrfToken);
        presignBody.append('filename', item.file.name);
        presignBody.append('size_bytes', String(item.file.size));
        const presignResp = await fetch('/api/uploads/presign', {
          method: 'POST',
          body: presignBody,
          headers: { Accept: 'application/json' },
        });
        const presignData = await presignResp.json().catch(() => ({}));
        if (!presignResp.ok) {
          throw new Error(presignData.error || `Could not start upload for ${item.file.name}.`);
        }
        if (presignData.mode !== 'direct' || !presignData.signed_url) {
          return false;
        }
        const putResp = await fetch(presignData.signed_url, {
          method: presignData.method || 'PUT',
          headers: { 'Content-Type': presignData.content_type || 'application/pdf' },
          body: item.file,
        });
        if (!putResp.ok) {
          throw new Error(`Direct upload failed for ${item.file.name} (HTTP ${putResp.status}).`);
        }
        const valBody = new FormData();
        valBody.append('csrf', csrfToken);
        valBody.append('upload_id', presignData.upload_id);
        const valResp = await fetch('/api/uploads/validate', {
          method: 'POST',
          body: valBody,
          headers: { Accept: 'application/json' },
        });
        const valData = await valResp.json().catch(() => ({}));
        if (!valResp.ok) {
          throw new Error(valData.error || `Server validation failed for ${item.file.name}.`);
        }
        item.stagedId = valData.upload_id;
        item.knownPages = valData.pages;
        return true;
      })();
      try {
        const usedDirect = await item.stagingPromise;
        if (!usedDirect) return false;
      } finally {
        item.stagingPromise = null;
      }
    }
    return files.every((item) => Boolean(item.stagedId));
  };

  const buildOrderFormData = () => {
    const allStaged = directUploadEnabled && files.length && files.every((item) => Boolean(item.stagedId));
    if (!allStaged) syncFiles();
    const formData = new FormData(form);
    formData.delete('pdfs');
    formData.delete('staged_upload_ids');
    formData.delete('page_modes');
    formData.delete('first_n_pages');
    formData.delete('page_ranges');
    files.forEach((item) => {
      if (allStaged) {
        formData.append('staged_upload_ids', item.stagedId);
      } else {
        formData.append('pdfs', item.file, item.file.name);
      }
      formData.append('page_modes', item.pageMode || 'all');
      formData.append('first_n_pages', item.pageMode === 'first_n' ? (item.firstN || '').trim() : '');
      formData.append('page_ranges', item.pageMode === 'custom' ? (item.range || '').trim() : '');
    });
    return formData;
  };

  const validateClientFiles = () => {
    const maxDocs = Math.max(1, Number(form.dataset.maxDocs || 10));
    const maxMb = Math.max(1, Number(form.dataset.maxMb || 20));
    const maxBytes = maxMb * 1024 * 1024;
    const totalBytes = files.reduce((sum, item) => sum + item.file.size, 0);
    if (!files.length) return 'Choose at least one PDF document before confirming your order.';
    if (files.length > maxDocs) return `Choose no more than ${maxDocs} PDF documents per order.`;
    if (files.some((item) => item.file.size > maxBytes) || totalBytes > maxBytes) {
      return `PDF documents must fit within the ${maxMb} MB upload limit.`;
    }
    for (const item of files) {
      if (item.pageMode === 'first_n') {
        const raw = (item.firstN || '').trim();
        if (!/^\d+$/.test(raw) || Number.parseInt(raw, 10) < 1) {
          return `Enter how many initial pages to print for ${item.file.name} (1 or more).`;
        }
        if (item.knownPages && Number.parseInt(raw, 10) > item.knownPages) {
          return `First N pages for ${item.file.name} cannot exceed ${item.knownPages} pages.`;
        }
      } else if (item.pageMode === 'custom' && !(item.range || '').trim()) {
        return `Enter a custom page range for ${item.file.name} (e.g. 1-3, 1,3,5, or 3).`;
      }
    }
    return '';
  };

  const scheduleQuote = (delayMs = 250) => {
    if (quoteTimer) {
      window.clearTimeout(quoteTimer);
      quoteTimer = null;
    }
    if (!files.length) {
      quoteValid = false;
      resetQuotePlaceholder();
      return;
    }
    if (hasPendingModeInput()) {
      invalidateQuote('Finish entering page selection above to calculate your price.');
      return;
    }
    invalidateQuote();
    quoteTimer = window.setTimeout(() => {
      quoteTimer = null;
      requestQuote();
    }, delayMs);
    externalListeners.forEach((cb) => cb());
  };

  const renderQuote = (result) => {
    result.documents.forEach((doc, idx) => {
      if (files[idx]) {
        files[idx].knownPages = doc.pages;
        const firstInput = list.querySelector(`.document-card[data-doc-index="${idx}"] input[name="first_n_pages"]`);
        if (firstInput) firstInput.max = String(doc.pages);
        const metaBadge = list.querySelector(`.document-card[data-doc-index="${idx}"] .doc-pages-badge`);
        if (metaBadge) metaBadge.textContent = `${doc.pages} ${doc.pages === 1 ? 'page' : 'pages'}`;
        const summaryEl = list.querySelector(`.document-card[data-doc-index="${idx}"] .doc-selection-summary`);
        if (summaryEl) {
          summaryEl.textContent = doc.selection_summary || `${doc.selected_pages} of ${doc.pages} pages selected`;
        }
      }
    });

    quotePanel.replaceChildren();
    const heading = document.createElement('h3');
    heading.textContent = 'Price breakdown';

    const documentList = document.createElement('ul');
    documentList.className = 'quote-docs';
    result.documents.forEach((doc) => {
      const line = document.createElement('li');
      const docDesc = doc.selection_summary || `${doc.selected_pages} of ${doc.pages} pages`;
      line.textContent = result.documents.length > 1
        ? `${doc.filename}: ${docDesc} → ${doc.printed_pages} printed ${doc.printed_pages === 1 ? 'page' : 'pages'} (₹${formatRupees(doc.page_charge_paise)})`
        : `${doc.filename}: ${docDesc}`;
      documentList.append(line);
    });

    const rows = document.createElement('dl');
    rows.className = 'quote-rows';
    const ratePerPage = result.rate_per_page_paise || 0;
    const totalPrinted = result.total_printed_pages || (result.selected_pages * result.copies);
    const totalPdfPages = result.total_pdf_pages || result.selected_pages;
    const items = [
      ['Selected pages', `${result.selected_pages} of ${totalPdfPages} ${totalPdfPages === 1 ? 'page' : 'pages'}`],
      ['Copies', `${result.copies} ${result.copies === 1 ? 'copy' : 'copies'}`],
      ['Total printed pages', `${totalPrinted} ${totalPrinted === 1 ? 'page' : 'pages'} (${result.selected_pages} × ${result.copies})`],
      ['Rate per page', `₹${formatRupees(ratePerPage)}/page · ${result.mode_label || result.mode} · ${result.paper_size} · ${result.sidedness_label || result.sidedness}`],
      ['Printing charges', `₹${formatRupees(result.page_charge_paise)}`],
      ['Binding charges', `${result.binding_label || result.binding} · ₹${formatRupees(result.binding_charge_paise)}`],
    ];
    items.forEach(([labelText, valueText]) => {
      const dt = document.createElement('dt');
      dt.textContent = labelText;
      const dd = document.createElement('dd');
      dd.textContent = valueText;
      rows.append(dt, dd);
    });

    const total = document.createElement('strong');
    total.className = 'quote-total';
    total.textContent = `Total amount: ₹${formatRupees(result.total_paise)}`;

    const paper = document.createElement('p');
    paper.className = 'muted';
    const costNote = result.cost_savings_paise > 0
      ? ` Saves ₹${formatRupees(result.cost_savings_paise)} at current shop rates.`
      : '';
    paper.textContent = `Physical sheets: ${result.single_sided_sheets} single-sided or ${result.double_sided_sheets} double-sided · ${result.sheets_saved} sheets saved with double-sided printing (per-page pricing bills all printed pages).${costNote}`;

    quotePanel.append(heading, documentList, rows, total, paper);
    if (result.recommend_double_sided) {
      const apply = document.createElement('button');
      apply.type = 'button';
      apply.className = 'secondary';
      apply.textContent = result.cost_savings_paise > 0
        ? `Apply double-sided recommendation (save ₹${formatRupees(result.cost_savings_paise)})`
        : 'Apply double-sided recommendation';
      apply.addEventListener('click', () => {
        const sidedInput = form.querySelector('[name="sidedness"]');
        if (sidedInput) sidedInput.value = 'double';
        requestQuote();
      });
      quotePanel.append(apply);
    }
    delete quotePanel.dataset.stale;
    quotePanel.hidden = false;
    quoteValid = true;
    syncFlowStepper();
  };

  const requestQuote = async () => {
    if (quoteTimer) {
      window.clearTimeout(quoteTimer);
      quoteTimer = null;
    }
    showError('');
    const clientErr = validateClientFiles();
    if (clientErr) {
      showError(clientErr);
      quoteValid = false;
      return false;
    }
    const maxMb = Math.max(1, Number(form.dataset.maxMb || 20));
    const reqId = ++quoteRequestId;
    quoteButton.disabled = true;
    quoteButton.textContent = 'Calculating price…';

    const run = (async () => {
      try {
        if (directUploadEnabled) {
          await ensureStagedUploads();
        }
        const response = await fetch('/orders/quote', {
          method: 'POST',
          body: buildOrderFormData(),
          headers: { Accept: 'application/json' },
        });
        if (reqId !== quoteRequestId) return false;
        if (response.status === 413) {
          throw new Error(`The combined PDF upload is too large. Keep the total below ${maxMb} MB.`);
        }
        const contentType = (response.headers.get('content-type') || '').toLowerCase();
        if (!contentType.includes('application/json')) {
          throw new Error('Your session or security token changed. Refresh the page and try again.');
        }
        const result = await response.json();
        if (!response.ok) {
          throw new Error(result.error || 'Could not calculate the order price.');
        }
        renderQuote(result);
        quoteValid = true;
        return true;
      } catch (error) {
        if (reqId === quoteRequestId) {
          showError(error.message || 'Could not calculate the order price.');
          delete quotePanel.dataset.stale;
          quoteValid = false;
        }
        return false;
      } finally {
        if (reqId === quoteRequestId) {
          quoteButton.disabled = false;
          quoteButton.textContent = 'Update price breakdown';
        }
      }
    })();

    activeQuotePromise = run;
    const ok = await run;
    if (activeQuotePromise === run) activeQuotePromise = null;
    return ok;
  };

  const renderFiles = () => {
    files.forEach((item) => {
      if (item.previewUrl) URL.revokeObjectURL(item.previewUrl);
    });
    list.replaceChildren();
    files.forEach((item, index) => {
      const card = document.createElement('article');
      card.className = 'document-card';
      card.dataset.docIndex = String(index);

      const title = document.createElement('div');
      title.className = 'doc-header-row';
      const metaGroup = document.createElement('div');
      metaGroup.className = 'doc-file-meta';
      const name = document.createElement('strong');
      name.textContent = item.file.name;
      const sizeBadge = document.createElement('span');
      sizeBadge.className = 'tag';
      sizeBadge.textContent = formatFileSize(item.file.size);
      const pagesBadge = document.createElement('span');
      pagesBadge.className = 'tag tag-brand doc-pages-badge';
      pagesBadge.textContent = item.knownPages ? `${item.knownPages} ${item.knownPages === 1 ? 'page' : 'pages'}` : 'Counting pages…';
      metaGroup.append(name, sizeBadge, pagesBadge);
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'secondary remove-document';
      remove.textContent = 'Remove';
      remove.setAttribute('aria-label', `Remove ${item.file.name}`);
      remove.addEventListener('click', () => {
        if (item.previewUrl) URL.revokeObjectURL(item.previewUrl);
        files.splice(index, 1);
        syncFiles();
        renderFiles();
        showError('');
        scheduleQuote(100);
        syncFlowStepper();
      });
      title.append(metaGroup, remove);

      const summaryNote = document.createElement('p');
      summaryNote.className = 'doc-selection-summary';
      summaryNote.textContent = clientSelectionHint(item);

      const modeLabel = document.createElement('label');
      modeLabel.textContent = 'Pages to print';
      const modeSelect = document.createElement('select');
      modeSelect.name = 'page_modes';
      modeSelect.setAttribute('aria-label', `Page selection mode for ${item.file.name}`);
      [
        ['all', 'All pages'],
        ['first_n', 'First N pages (pages 1 to N)'],
        ['custom', 'Custom page range'],
      ].forEach(([val, text]) => {
        const opt = document.createElement('option');
        opt.value = val;
        opt.textContent = text;
        if ((item.pageMode || 'all') === val) opt.selected = true;
        modeSelect.append(opt);
      });
      modeLabel.append(modeSelect);

      const firstNGroup = document.createElement('div');
      firstNGroup.className = 'page-mode-group';
      firstNGroup.hidden = item.pageMode !== 'first_n';
      const firstNLabel = document.createElement('label');
      firstNLabel.textContent = 'Number of initial pages (starting from page 1)';
      const firstNInput = document.createElement('input');
      firstNInput.name = 'first_n_pages';
      firstNInput.type = 'number';
      firstNInput.min = '1';
      firstNInput.step = '1';
      if (item.knownPages) firstNInput.max = String(item.knownPages);
      firstNInput.placeholder = 'e.g. 3 (prints pages 1, 2, 3)';
      firstNInput.value = item.firstN || '';
      firstNInput.required = item.pageMode === 'first_n';
      firstNInput.setAttribute('aria-label', `First N pages count for ${item.file.name}`);
      const firstNHint = document.createElement('span');
      firstNHint.className = 'field-hint';
      firstNHint.textContent = 'Example: entering 3 selects the first 3 pages (pages 1–3).';
      firstNLabel.append(firstNInput, firstNHint);
      firstNGroup.append(firstNLabel);

      const customGroup = document.createElement('div');
      customGroup.className = 'page-mode-group';
      customGroup.hidden = item.pageMode !== 'custom';
      const rangeLabel = document.createElement('label');
      rangeLabel.textContent = 'Custom page range';
      const rangeInput = document.createElement('input');
      rangeInput.name = 'page_ranges';
      rangeInput.type = 'text';
      rangeInput.placeholder = 'e.g. 1-3 or 1,3,5 or 3';
      rangeInput.value = item.range || '';
      rangeInput.required = item.pageMode === 'custom';
      rangeInput.setAttribute('aria-label', `Custom page range for ${item.file.name}`);
      const rangeHint = document.createElement('span');
      rangeHint.className = 'field-hint';
      rangeHint.textContent = 'Examples: 1-3 (3 pages) · 1,3,5 (3 pages) · 3 (only page 3). Duplicates are counted once.';
      rangeLabel.append(rangeInput, rangeHint);
      customGroup.append(rangeLabel);

      modeSelect.addEventListener('change', () => {
        item.pageMode = modeSelect.value;
        firstNGroup.hidden = item.pageMode !== 'first_n';
        customGroup.hidden = item.pageMode !== 'custom';
        firstNInput.required = item.pageMode === 'first_n';
        rangeInput.required = item.pageMode === 'custom';
        summaryNote.textContent = clientSelectionHint(item);
        showError('');
        scheduleQuote(100);
        if (item.pageMode === 'first_n') firstNInput.focus();
        else if (item.pageMode === 'custom') rangeInput.focus();
      });

      firstNInput.addEventListener('input', () => {
        item.firstN = firstNInput.value;
        summaryNote.textContent = clientSelectionHint(item);
        scheduleQuote(250);
      });

      rangeInput.addEventListener('input', () => {
        item.range = rangeInput.value;
        summaryNote.textContent = clientSelectionHint(item);
        scheduleQuote(300);
      });

      const preview = document.createElement('details');
      if (files.length === 1) preview.open = true;
      const summary = document.createElement('summary');
      summary.textContent = 'Preview PDF';
      const frame = document.createElement('iframe');
      frame.className = 'pdf-preview';
      frame.title = `PDF preview: ${item.file.name}`;
      frame.loading = 'lazy';
      item.previewUrl = URL.createObjectURL(item.file);
      frame.src = item.previewUrl;
      preview.append(summary, frame);

      card.append(title, summaryNote, modeLabel, firstNGroup, customGroup, preview);
      list.append(card);
    });
  };

  const addFiles = (incoming) => {
    const incomingList = [...incoming];
    const additions = incomingList.filter((file) => file.name.toLowerCase().endsWith('.pdf'));
    if (additions.length !== incomingList.length) showError('Choose PDF files only.');
    additions.forEach((file) => {
      const alreadyAdded = files.some((item) => (
        item.file.name === file.name
        && item.file.size === file.size
        && item.file.lastModified === file.lastModified
      ));
      if (!alreadyAdded) {
        files.push({ file, pageMode: 'all', firstN: '', range: '', knownPages: null, stagedId: null, stagingPromise: null, previewUrl: null });
      }
    });
    syncFiles();
    renderFiles();
    if (files.length) scheduleQuote(100);
    else {
      resetQuotePlaceholder();
      externalListeners.forEach((cb) => cb());
    }
  };

  fileInput.addEventListener('change', () => {
    addFiles(fileInput.files);
  });
  for (const eventName of ['dragenter', 'dragover']) {
    dropZone.addEventListener(eventName, (event) => {
      event.preventDefault();
      dropZone.classList.add('drag-over');
    });
  }
  for (const eventName of ['dragleave', 'drop']) {
    dropZone.addEventListener(eventName, (event) => {
      event.preventDefault();
      dropZone.classList.remove('drag-over');
    });
  }
  dropZone.addEventListener('drop', (event) => addFiles(event.dataTransfer.files));

  const quoteTriggers = new Set(['copies', 'mode', 'paper_size', 'sidedness', 'binding', 'shop_id']);
  form.addEventListener('input', (event) => {
    if (event.target.name === 'copies') {
      scheduleQuote(250);
      if (!files.length) externalListeners.forEach((cb) => cb());
    }
  });
  form.addEventListener('change', (event) => {
    if (event.target.name === 'payment_method') {
      updateSubmitLabel();
      return;
    }
    if (event.target.name === 'shop_id' && !form.dataset.programmaticSelect && printerInput) {
      printerInput.value = '';
      if (destinationSummary) {
        destinationSummary.replaceChildren();
        destinationSummary.hidden = true;
      }
    }
    if (quoteTriggers.has(event.target.name)) {
      scheduleQuote(150);
      if (!files.length) externalListeners.forEach((cb) => cb());
    }
  });

  window.campusPrintOrderForm = {
    buildFormData: buildOrderFormData,
    ensureStagedUploads,
    hasFiles: () => files.length > 0,
    hasPendingModeInput,
    requestQuote,
    onChange: (cb) => { if (typeof cb === 'function') externalListeners.push(cb); },
  };

  quoteButton.addEventListener('click', () => {
    requestQuote();
  });

  form.addEventListener('submit', async (event) => {
    if (isSubmitting) {
      event.preventDefault();
      return;
    }
    const clientErr = validateClientFiles();
    if (clientErr) {
      event.preventDefault();
      showError(clientErr);
      if (!files.length) fileInput.focus();
      return;
    }
    const needsStaging = directUploadEnabled && files.some((item) => !item.stagedId);
    if (!quoteValid || needsStaging) {
      event.preventDefault();
      try {
        if (directUploadEnabled) {
          await ensureStagedUploads();
        }
      } catch (err) {
        showError(err.message || 'Could not upload PDF to private storage.');
        quoteError.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        return;
      }
      if (!quoteValid) {
        const ok = activeQuotePromise ? await activeQuotePromise : await requestQuote();
        if (!ok) {
          quoteError.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
          return;
        }
      }
      isSubmitting = true;
      const useStaged = directUploadEnabled && files.every((item) => Boolean(item.stagedId));
      if (useStaged) syncStagedInputs(true);
      else {
        syncStagedInputs(false);
        syncFiles();
      }
      if (submitButton) {
        submitButton.disabled = true;
        submitButton.textContent = 'Submitting order…';
      }
      form.submit();
      return;
    }
    isSubmitting = true;
    const useStaged = directUploadEnabled && files.every((item) => Boolean(item.stagedId));
    if (useStaged) syncStagedInputs(true);
    else {
      syncStagedInputs(false);
      syncFiles();
    }
    if (submitButton) {
      submitButton.disabled = true;
      submitButton.textContent = 'Submitting order…';
    }
  });

  updateSubmitLabel();
  syncFlowStepper();
})();
