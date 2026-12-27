// Without this file the links still show each window, as the page's target.
function openTarget() {
    const dialog = document.querySelector("dialog:target");
    if (dialog) {
        location.replace(`#${dialog.closest("section").id}`);
        if (!dialog.open) {
            dialog.showModal();
        }
    }
}

document.addEventListener("click", (event) => {
    const link = event.target.closest("a[data-lp-dialog]");
    if (!link) {
        return;
    }
    event.preventDefault();
    if (link.dataset.lpDialog === "close") {
        (link.closest("dialog") ?? window).close();
    } else {
        document.querySelector(link.hash).showModal();
    }
});
// An answer can take a while to check, so a second press sends nothing. The pressed button's value leaves first.
document.querySelector(".lp_window form")?.addEventListener("submit", (event) =>
    setTimeout(() => event.target.querySelectorAll("button").forEach((button) => (button.disabled = true)))
);
if (document.querySelector("[data-answered]")) {
    window.close();
}
window.addEventListener("hashchange", openTarget);
openTarget();

// The page may answer a form, so it opens the list again instead of reloading itself.
if (document.querySelector("[data-under-way]")) {
    setInterval(() => {
        if (!document.hidden && !document.querySelector("dialog[open], details[open], [role=alert]")) {
            location.assign("/release-reviews");
        }
    }, 10_000);
}
