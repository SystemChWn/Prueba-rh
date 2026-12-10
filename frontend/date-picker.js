document.addEventListener('click', (event) => {
    const input = event.target instanceof Element
        ? event.target.closest('input[type="date"]')
        : null;
    if (!input || input.disabled || input.readOnly || typeof input.showPicker !== 'function') return;

    try {
        input.showPicker();
    } catch (error) {
        if (error.name !== 'InvalidStateError' && error.name !== 'NotAllowedError') throw error;
    }
});
