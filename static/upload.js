(() => {
  const form = document.querySelector('#order-form');
  if (!form) return;

  const fileInput = form.querySelector('#pdfs');
  const dropZone = form.querySelector('#drop-zone');
  const list = form.querySelector('#document-list');
  const quoteButton = form.querySelector('#quote-button');
  const quotePanel = form.querySelector('#quote');
  const quoteError = form.querySelector('#quote-error');
  const submitButton = form.querySelector('#confirm-order');
  const paymentSelect = form.querySelector('[name="payment_method"]');

  let files = [];
  let quoteValid = false;
  let quoteTimer = null;
  let quoteRequestId = 0;
  let activeQuotePromise = null;
  let isSubmitting = false;

  const formatRupees = (paise) => (Number(paise || 0) / 100).toLocaleString('en-IN', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });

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
  };

  const updateSubmitLabel = () => {
    if (!submitButton || isSubmitting) return;
    const isCash = paymentSelect && paymentSelect.value === 'Cash';
    submitButton.textContent = isCash
      ? 'Confirm Cash at Pickup order'
      : 'Confirm order & continue to payment';
  };

  const invalidateQuote = () => {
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
    note.textContent = 'Updating price breakdown…';
  };

  const syncFiles = () => {
    if (typeof DataTransfer === 'undefined') return;
    const transfer = new DataTransfer();
    files.forEach((item) => transfer.items.add(item.file));
    fileInput.files = transfer.files;
  };

  const buildOrderFormData = () => {
    syncFiles();
    const formData = new FormData(form);
    // Ensure uploaded files and per-file page ranges stay aligned even if browser DataTransfer is constrained.
    formData.delete('pdfs');
    formData.delete('page_ranges');
    files.forEach((item) => {
      formData.append('pdfs', item.file, item.file.name);
      formData.append('page_ranges', item.range || '');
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
    return '';
  };

  const scheduleQuote = (delayMs = 250) => {
    if (quoteTimer) {
      window.clearTimeout(quoteTimer);
      quoteTimer = null;
    }
    invalidateQuote();
    if (!files.length) return;
    quoteTimer = window.setTimeout(() => {
      quoteTimer = null;
      requestQuote();
    }, delayMs);
  };

  const renderQuote = (result) => {
    quotePanel.replaceChildren();
    const heading = document.createElement('h3');
    heading.textContent = 'Price breakdown';

    const documentList = document.createElement('ul');
    documentList.className = 'quote-docs';
    result.documents.forEach((doc) => {
      const line = document.createElement('li');
      line.textContent = `${doc.filename}: ${doc.selected_pages} of ${doc.pages} pages${doc.page_range ? ` (${doc.page_range})` : ''}`;
      documentList.append(line);
    });

    const rows = document.createElement('dl');
    rows.className = 'quote-rows';
    const items = [
      ['Selected pages', `${result.selected_pages} pages × ${result.copies} ${result.copies === 1 ? 'copy' : 'copies'}`],
      ['Print settings', `${result.mode_label || result.mode} · ${result.paper_size} · ${result.sidedness_label || result.sidedness}`],
      ['Printing charges', `₹${formatRupees(result.page_charge_paise)}`],
      ['Binding', `${result.binding_label || result.binding} · ₹${formatRupees(result.binding_charge_paise)}`],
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
    paper.textContent = `Paper estimate: ${result.single_sided_sheets} sheets single-sided or ${result.double_sided_sheets} double-sided · ${result.sheets_saved} sheets saved with double-sided printing.${costNote}`;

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
      const title = document.createElement('div');
      title.className = 'split';
      const name = document.createElement('strong');
      name.textContent = `${item.file.name} · ${(item.file.size / (1024 * 1024)).toFixed(2)} MB`;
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
      });
      title.append(name, remove);

      const rangeLabel = document.createElement('label');
      rangeLabel.textContent = 'Pages to print (blank means all pages)';
      const range = document.createElement('input');
      range.name = 'page_ranges';
      range.type = 'text';
      range.placeholder = 'For example: 1-3, 5';
      range.value = item.range;
      range.setAttribute('aria-label', `Page ranges for ${item.file.name}`);
      range.addEventListener('input', () => {
        item.range = range.value;
        scheduleQuote(300);
      });
      rangeLabel.append(range);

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
      card.append(title, rangeLabel, preview);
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
      if (!alreadyAdded) files.push({ file, range: '' });
    });
    syncFiles();
    renderFiles();
    if (files.length) scheduleQuote(100);
    else resetQuotePlaceholder();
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
    if (event.target.name === 'copies') scheduleQuote(250);
  });
  form.addEventListener('change', (event) => {
    if (event.target.name === 'payment_method') {
      updateSubmitLabel();
      return;
    }
    if (quoteTriggers.has(event.target.name)) {
      scheduleQuote(150);
    }
  });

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
      fileInput.focus();
      return;
    }
    if (!quoteValid) {
      event.preventDefault();
      const ok = activeQuotePromise ? await activeQuotePromise : await requestQuote();
      if (!ok) {
        quoteError.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        return;
      }
      isSubmitting = true;
      syncFiles();
      if (submitButton) {
        submitButton.disabled = true;
        submitButton.textContent = 'Submitting order…';
      }
      form.submit();
      return;
    }
    isSubmitting = true;
    syncFiles();
    if (submitButton) {
      submitButton.disabled = true;
      submitButton.textContent = 'Submitting order…';
    }
  });

  updateSubmitLabel();
})();
