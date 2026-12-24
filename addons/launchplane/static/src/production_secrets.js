document.addEventListener("click", (event) => {
    const trigger = event.target.closest("button[data-lp-secret-dialog]");
    if (trigger) {
        document.getElementById(trigger.dataset.lpSecretDialog)?.showModal();
    }
});

document.addEventListener("toggle", (event) => {
    const disclosure = event.target;
    if (!disclosure.matches(".lp-secret-replace")) {
        return;
    }
    const field = disclosure.querySelector("input");
    if (disclosure.open) {
        field.focus();
    } else {
        field.value = "";
    }
}, true);
