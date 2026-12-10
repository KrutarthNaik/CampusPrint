(() => {
  const button = document.querySelector('#print-receipt-button');
  if (button) button.addEventListener('click', () => window.print());
})();
