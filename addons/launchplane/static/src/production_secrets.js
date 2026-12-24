document.addEventListener("click", (event) => {
    const trigger = event.target.closest("button[data-lp-secret-dialog]");
    if (trigger) {
        document.getElementById(trigger.dataset.lpSecretDialog)?.showModal();
    }
});

document.addEventListener("click", (event) => {
    const button = event.target.closest(".lp-secret-replace");
    if (!button) {
        return;
    }
    const editor = document.getElementById(button.getAttribute("aria-controls"));
    const opening = editor.hidden;
    editor.hidden = !opening;
    button.setAttribute("aria-expanded", String(opening));
    button.setAttribute("aria-label", opening ? button.dataset.openLabel : button.dataset.closedLabel);
    if (opening) {
        const date = button.closest(".lp-secret-columns").querySelector(".lp-secret-date");
        if (date) {
            date.open = false;
        }
        editor.querySelector("input[type=password]").focus();
    } else {
        for (const input of editor.querySelectorAll("input")) {
            input.value = "";
        }
        button.focus();
    }
});
