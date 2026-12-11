(() => {
  const form = document.querySelector('#order-form');
  if (!form) return;

  const fileInput = form.querySelector('#pdfs');
  const dropZone = form.querySelector('#drop-zone');
  const list = form.querySelector('#document-list');
  const quoteButton = form.querySelector('#quote-button');
  const quotePanel = form.querySelector('#quote');
  const quoteError = form.querySelector('#quote-error');
  let files = [];
  let quoteValid = false;

  const showError = (message) => {
    quoteError.textContent = message;
    quoteError.hidden = !message;
  };

  const invalidateQuote = () => {
    quoteValid = false;
    if (!quotePanel.hidden) {
      quotePanel.dataset.stale = 'true';
      let note = quotePanel.querySelector('#quote-stale');
      if (!note) {
        note = document.createElement('p');
        note.id = 'quote-stale';
        note.className = 'muted';
        quotePanel.append(note);
      }
      note.textContent = 'Update the quote after changing these settings.';
    }
  };

  const syncFiles = () => {
    const transfer = new DataTransfer();
    files.forEach((item) => transfer.items.add(item.file));
    fileInput.files = transfer.files;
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
        invalidateQuote();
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
        invalidateQuote();
      });
      rangeLabel.append(range);

      const preview = document.createElement('details');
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
    const additions = [...incoming].filter((file) => file.name.toLowerCase().endsWith('.pdf'));
    if (additions.length !== incoming.length) showError('Choose PDF files only.');
    additions.forEach((file) => {
      const alreadyAdded = files.some((item) => item.file.name === file.name && item.file.size === file.size && item.file.lastModified === file.lastModified);
      if (!alreadyAdded) files.push({ file, range: '' });
    });
    syncFiles();
    renderFiles();
    invalidateQuote();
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

  form.addEventListener('input', (event) => {
    if (event.target.name !== 'page_ranges') invalidateQuote();
  });
  form.addEventListener('change', invalidateQuote);

  quoteButton.addEventListener('click', async () => {
    showError('');
    const maxDocs = Math.max(1, Number(form.dataset.maxDocs || 10));
    const maxMb = Math.max(1, Number(form.dataset.maxMb || 20));
    const maxBytes = maxMb * 1024 * 1024;
    const totalBytes = files.reduce((sum, item) => sum + item.file.size, 0);
    if (!files.length) return showError('Choose at least one PDF document.');
    if (files.length > maxDocs) return showError(`Choose no more than ${maxDocs} PDF documents per order.`);
    if (files.some((item) => item.file.size > maxBytes) || totalBytes > maxBytes) {
      return showError(`PDF documents must fit within the ${maxMb} MB upload limit.`);
    }
    quoteButton.disabled = true;
    quoteButton.textContent = 'Checking documents…';
    try {
      const response = await fetch('/orders/quote', {
        method: 'POST',
        body: new FormData(form),
        headers: { Accept: 'application/json' },
      });
      if (response.status === 413) throw new Error(`The combined PDF upload is too large. Keep the total below ${maxMb} MB.`);
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || 'Could not calculate the order price.');
      const formatRupees = (paise) => (paise / 100).toLocaleString('en-IN', {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      });
      quotePanel.replaceChildren();
      const heading = document.createElement('h3');
      heading.textContent = 'Price breakdown';
      const documentList = document.createElement('ul');
      result.documents.forEach((doc) => {
        const line = document.createElement('li');
        line.textContent = `${doc.filename}: ${doc.selected_pages} of ${doc.pages} pages${doc.page_range ? ` (${doc.page_range})` : ''}`;
        documentList.append(line);
      });
      const breakdown = document.createElement('p');
      breakdown.textContent = `${result.selected_pages} selected pages × ${result.copies} copies (${result.mode}, ${result.paper_size}) = ₹${formatRupees(result.page_charge_paise)}; spiral binding = ₹${formatRupees(result.binding_charge_paise)}. ${result.sidedness === 'double' ? 'Double-sided printing.' : 'Single-sided printing.'}`;
      const total = document.createElement('strong');
      total.className = 'quote-total';
      total.textContent = `Total: ₹${formatRupees(result.total_paise)}`;
      const paper = document.createElement('p');
      const costNote = result.cost_savings_paise > 0
        ? ` Saves ₹${formatRupees(result.cost_savings_paise)} at current shop rates.`
        : '';
      paper.textContent = `Paper estimate: ${result.single_sided_sheets} sheets single-sided or ${result.double_sided_sheets} double-sided · ${result.sheets_saved} sheets saved with double-sided printing.${costNote} Savings are calculated separately within each document and for every copy.`;
      quotePanel.append(heading, documentList, breakdown, paper, total);
      if (result.recommend_double_sided) {
        const apply = document.createElement('button');
        apply.type = 'button';
        apply.className = 'secondary';
        apply.textContent = result.cost_savings_paise > 0
          ? `Apply double-sided recommendation (save ₹${formatRupees(result.cost_savings_paise)})`
          : 'Apply double-sided recommendation';
        apply.addEventListener('click', () => {
          form.querySelector('[name="sidedness"]').value = 'double';
          quoteButton.click();
        });
        quotePanel.append(apply);
      }
      delete quotePanel.dataset.stale;
      quotePanel.hidden = false;
      quoteValid = true;
    } catch (error) {
      showError(error.message || 'Could not calculate the order price.');
      quoteValid = false;
    } finally {
      quoteButton.disabled = false;
      quoteButton.textContent = 'Update price breakdown';
    }
  });

  form.addEventListener('submit', (event) => {
    if (!quoteValid) {
      event.preventDefault();
      showError('Review the current price breakdown before confirming your order.');
      quoteButton.focus();
      return;
    }
    const submitButton = form.querySelector('#confirm-order');
    if (submitButton) {
      submitButton.disabled = true;
      submitButton.textContent = 'Submitting order…';
    }
  });
})();
