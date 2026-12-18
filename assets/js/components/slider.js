document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('.slider-container').forEach(container => {
        const controls = container.querySelector('.slider-controls');
        if (!controls) return;

        const slides = Array.from(container.querySelectorAll('.slider-slide'));
        const indicators = Array.from(controls.querySelectorAll('.slider-indicator'));
        const rotationButton = controls.querySelector('.slider-rotation');
        const announcement = controls.querySelector('.slider-announcement');
        const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
        let current = 0;
        let interval;
        let rotationPreference = null;
        let pointerOverContent = false;
        let resumedWhileFocused = false;

        function show(index) {
            current = (index + slides.length) % slides.length;
            slides.forEach((slide, i) => {
                const active = i === current;
                slide.inert = !active;
                slide.setAttribute('aria-hidden', String(!active));
                slide.querySelectorAll('.slider-editorial-action').forEach(link => {
                    if (active) link.removeAttribute('tabindex');
                    else link.setAttribute('tabindex', '-1');
                });
                indicators[i].setAttribute('aria-current', String(active));
            });
        }

        function rotationEnabled() {
            return rotationPreference ?? !reducedMotion.matches;
        }

        function updateTimer() {
            clearInterval(interval);
            const focused = document.activeElement;
            // Explicitly resuming works while this button keeps focus. Other focused content stays still.
            const focusPauses = container.contains(focused) && !(resumedWhileFocused && focused === rotationButton);
            if (rotationEnabled() && !focusPauses && !pointerOverContent && !document.hidden) {
                interval = setInterval(() => show(current + 1), 5000);
            }
        }

        function updateRotation() {
            const enabled = rotationEnabled();
            rotationButton.dataset.paused = String(!enabled);
            rotationButton.setAttribute('aria-label', enabled ? rotationButton.dataset.pauseLabel : rotationButton.dataset.resumeLabel);
            updateTimer();
        }

        function select(index) {
            show(index);
            announcement.textContent = slides[current].querySelector('.slider-heading')?.textContent ?? '';
            updateTimer();
        }

        rotationButton.addEventListener('click', () => {
            rotationPreference = !rotationEnabled();
            resumedWhileFocused = rotationPreference;
            updateRotation();
        });
        rotationButton.addEventListener('blur', () => { resumedWhileFocused = false; });

        indicators.forEach((indicator, i) => indicator.addEventListener('click', () => select(i)));
        controls.querySelector('.slider-btn-previous').addEventListener('click', () => select(current - 1));
        controls.querySelector('.slider-btn-next').addEventListener('click', () => select(current + 1));
        controls.addEventListener('keydown', event => {
            if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
            if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
            event.preventDefault();
            select(current + (event.key === 'ArrowLeft' ? -1 : 1));
            if (event.target.matches('.slider-indicator')) indicators[current].focus();
        });

        function updatePointer(event) {
            if (event.pointerType === 'touch') return;
            pointerOverContent = event.type === 'pointerenter';
            updateTimer();
        }

        slides.forEach(slide => {
            const content = slide.querySelector('.slider-editorial');
            content.addEventListener('pointerenter', updatePointer);
            content.addEventListener('pointerleave', updatePointer);
        });
        pointerOverContent = Boolean(container.querySelector('.slider-editorial:hover'));
        container.addEventListener('focusin', updateTimer);
        container.addEventListener('focusout', () => queueMicrotask(updateTimer));
        document.addEventListener('visibilitychange', updateTimer);
        reducedMotion.addEventListener('change', () => {
            if (reducedMotion.matches && rotationPreference) rotationPreference = null;
            updateRotation();
        });
        controls.hidden = false;
        updateRotation();
    });
});
