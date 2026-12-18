document.addEventListener('DOMContentLoaded', () => {
    const dialog = document.querySelector('[data-hotel-dialog]');
    if (!dialog || typeof dialog.showModal !== 'function') return;

    const image = dialog.querySelector('[data-hotel-full-photo]');
    const caption = dialog.querySelector('[data-hotel-caption]');
    const close = dialog.querySelector('[data-hotel-close]');
    let trigger;

    document.querySelectorAll('[data-hotel-photo]').forEach((link) => {
        link.addEventListener('click', (event) => {
            event.preventDefault();
            trigger = link;
            image.src = link.href;
            image.alt = link.dataset.caption;
            caption.textContent = link.dataset.caption;
            dialog.showModal();
            close.focus();
        });
    });
    close.addEventListener('click', () => dialog.close());
    dialog.addEventListener('close', () => trigger?.focus());
});
