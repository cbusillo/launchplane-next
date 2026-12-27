document.querySelectorAll("a[data-lp-dialog]").forEach((link) =>
    link.addEventListener("click", (event) => {
        event.preventDefault();
        window.close();
    })
);
// An answer can take a while to check, so a second press sends nothing. The pressed button's value leaves first.
document.querySelector(".lp_window form")?.addEventListener("submit", (event) =>
    setTimeout(() => event.target.querySelectorAll("button").forEach((button) => (button.disabled = true)))
);
if (document.querySelector("[data-answered]")) {
    window.close();
}

// The page may answer a form, so it opens the list again instead of reloading itself.
if (document.querySelector("[data-under-way]")) {
    setInterval(() => {
        if (!document.hidden && !document.querySelector("details[open], [role=alert]")) {
            location.assign("/release-reviews");
        }
    }, 10_000);
}
