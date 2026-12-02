document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('.slider-container').forEach(container => {
        const slides = Array.from(container.querySelectorAll('.slider-slide'));
        const indicators = Array.from(container.querySelectorAll('.slider-indicator'));
        const rotationButton = container.querySelector('.slider-rotation');
        const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
        let current = 0;
        let interval;
        let paused = false;

        function show(index) {
            current = (index + slides.length) % slides.length;
            slides.forEach((slide, i) => {
                const active = i === current;
                slide.inert = !active;
                slide.setAttribute('aria-hidden', String(!active));
                slide.classList.toggle('opacity-100', active);
                slide.classList.toggle('opacity-0', !active);
                indicators[i].setAttribute('aria-current', String(active));
            });
        }

        function updateTimer() {
            clearInterval(interval);
            rotationButton.hidden = slides.length < 2 || reducedMotion.matches;
            if (slides.length > 1 && !reducedMotion.matches && !paused &&
                !container.matches(':hover, :focus-within') && !document.hidden) {
                interval = setInterval(() => show(current + 1), 5000);
            }
        }

        rotationButton.addEventListener('click', () => {
            paused = !paused;
            rotationButton.dataset.paused = String(paused);
            rotationButton.setAttribute('aria-label', paused ? rotationButton.dataset.resumeLabel : rotationButton.dataset.pauseLabel);
            updateTimer();
        });

        indicators.forEach((indicator, i) => {
            indicator.addEventListener('click', () => show(i));
        });
        container.querySelector('.slider-btn-previous').addEventListener('click', () => show(current - 1));
        container.querySelector('.slider-btn-next').addEventListener('click', () => show(current + 1));
        container.addEventListener('mouseenter', updateTimer);
        container.addEventListener('mouseleave', updateTimer);
        container.addEventListener('focusin', updateTimer);
        container.addEventListener('focusout', () => queueMicrotask(updateTimer));
        document.addEventListener('visibilitychange', updateTimer);
        reducedMotion.addEventListener('change', updateTimer);
        show(0);
        updateTimer();
    });
});
