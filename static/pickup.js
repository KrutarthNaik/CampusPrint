(() => {
  const button = document.getElementById('start-scan');
  const video = document.getElementById('scan-video');
  if (!button || !video) return;
  const status = document.getElementById('scan-status');
  const input = document.getElementById('pickup-code');
  let stream;
  button.addEventListener('click', async () => {
    if (!('BarcodeDetector' in window) || !navigator.mediaDevices?.getUserMedia) {
      status.textContent = 'QR scanning is unavailable in this browser. Enter the code manually.';
      return;
    }
    try {
      const detector = new BarcodeDetector({ formats: ['qr_code'] });
      stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: 'environment' } });
      video.srcObject = stream;
      video.hidden = false;
      await video.play();
      status.textContent = 'Point the camera at the pickup QR code.';
      const scan = async () => {
        if (!stream || document.hidden) return;
        try {
          const results = await detector.detect(video);
          if (results.length && results[0].rawValue) {
            input.value = results[0].rawValue;
            stream.getTracks().forEach(track => track.stop());
            stream = null;
            document.getElementById('pickup-form').requestSubmit();
            return;
          }
        } catch (_) { status.textContent = 'Could not read QR. You can enter the code manually.'; }
        requestAnimationFrame(scan);
      };
      requestAnimationFrame(scan);
    } catch (_) {
      status.textContent = 'Camera permission was not granted. Enter the code manually.';
    }
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden && stream) {
      stream.getTracks().forEach(track => track.stop());
      stream = null;
    }
  });
})();
