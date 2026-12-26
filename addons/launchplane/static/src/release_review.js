// Without this file the links still show each window, as the page's target.
document.addEventListener("click", (event) => {
    const link = event.target.closest("a[data-lp-dialog]");
    const dialog = link && (link.closest("dialog") || document.querySelector(link.hash));
    if (!dialog || (link.dataset.lpDialog === "close" && !dialog.open)) {
        return;
    }
    event.preventDefault();
    if (dialog.open) {
        dialog.close();
    } else {
        dialog.showModal();
    }
});

// The page may answer a form, so it opens the list again instead of reloading itself.
if (document.querySelector("[data-under-way]")) {
    setInterval(() => {
        if (!document.hidden && !document.querySelector("dialog[open], details[open]")) {
            location.assign("/release-reviews");
        }
    }, 10_000);
}
