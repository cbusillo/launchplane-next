// The card in the site's own tab goes back to the site. A window that an older bar opened closes itself.
const card = document.querySelector(".lp_card");
document.querySelectorAll("a[data-lp-dialog]").forEach((link) =>
    link.addEventListener("click", (event) => {
        event.preventDefault();
        if (card) {
            location.replace(link.href);
        } else {
            window.close();
        }
    })
);
// An answer can take a while to check, so a second press sends nothing. The pressed button's value leaves first.
document.querySelector(".lp_window form")?.addEventListener("submit", (event) =>
    setTimeout(() => event.target.querySelectorAll("button").forEach((button) => (button.disabled = true)))
);
if (card) {
    // After a refused answer the address is still the form's, and loading that again would send it again.
    history.replaceState(null, "", card.dataset.again);
    // The browser may bring back the card as it was before the answer.
    window.addEventListener("pageshow", (event) => event.persisted && location.reload());
}
if (document.querySelector("[data-answered]")) {
    window.close();
}

// The page may answer a form, so it opens the list again instead of reloading itself.
function openListAgain() {
    if (!document.hidden && !document.querySelector("details[open], [role=alert]")) {
        location.assign("/release-reviews");
    }
}
if (document.querySelector("[data-under-way]")) {
    setInterval(openListAgain, 10_000);
}
document.querySelectorAll("section a[target=_blank]").forEach((link) =>
    link.addEventListener("click", () => window.addEventListener("focus", openListAgain))
);
