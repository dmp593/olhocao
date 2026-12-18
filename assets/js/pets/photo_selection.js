(() => {
  const input = document.querySelector('#id_photo');
  const status = document.querySelector('#pet-photo-selection');
  if (!input || !status) return;

  input.addEventListener('change', () => {
    const file = input.files && input.files[0];
    status.querySelector('[data-selected-image-name]').textContent = file ? file.name : '';
    status.hidden = !file;
  });
})();
