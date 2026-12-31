/* DayTracker Application JavaScript */

document.addEventListener('DOMContentLoaded', function() {
    // Initialize Bootstrap tooltips globally
    var tooltipTriggerList = [].slice.call(
        document.querySelectorAll('[data-bs-toggle="tooltip"]')
    );
    tooltipTriggerList.map(function(el) {
        return new bootstrap.Tooltip(el);
    });

    // Auto-dismiss alerts after 5 seconds
    var alerts = document.querySelectorAll('.alert-dismissible');
    alerts.forEach(function(alert) {
        setTimeout(function() {
            var bsAlert = bootstrap.Alert.getOrCreateInstance(alert);
            if (bsAlert) bsAlert.close();
        }, 5000);
    });

    // Confirm delete actions
    var deleteForms = document.querySelectorAll('form[data-confirm]');
    deleteForms.forEach(function(form) {
        form.addEventListener('submit', function(e) {
            if (!confirm(form.dataset.confirm || 'Are you sure?')) {
                e.preventDefault();
            }
        });
    });
});

// Date inputs represent whole calendar labels, not instants across DST.
document.addEventListener('DOMContentLoaded', () => {
    const preview = document.getElementById('night-preview');
    if (!preview) return;
    const form = preview.form;
    const fields = form.elements;
    function update() {
        const start = fields.arrival_date.valueAsNumber;
        const end = fields.return_date.valueAsNumber;
        const nights = (end - start) / 86400000;
        if (Number.isNaN(start)) preview.textContent = 'Enter an arrival date to preview your stay.';
        else if (Number.isNaN(end)) preview.textContent = 'Open stay · only completed nights count.';
        else if (nights < 0) preview.textContent = 'Return cannot be earlier than arrival.';
        else if (!fields.destination_country.value.trim()) preview.textContent = `${nights} night${nights === 1 ? '' : 's'} · choose a destination`;
        else preview.textContent = `${nights} ${fields.is_uk.checked ? 'UK' : 'non-UK'} night${nights === 1 ? '' : 's'} in this stay · departure night excluded`;
    }
    form.querySelectorAll('[data-destination]').forEach(button => {
        button.addEventListener('click', () => {
            fields.destination_country.value = button.dataset.destination;
            fields.is_uk.checked = button.dataset.destination === 'United Kingdom';
            if (!button.dataset.destination) fields.destination_country.focus();
            update();
        });
    });
    form.addEventListener('input', update);
    update();
});
