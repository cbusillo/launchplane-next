// The bar over a website's Testing site. Its windows are the ones a back office opens, shown inside this page.
const page = document.querySelector(".lp_site_page");
const changes = page.querySelector("details");
const dialog = page.querySelector("dialog");
const CHECK_AGAIN = 3000;
let answered = "";
let timer;

function timeOf(at) {
    const when = new Date(at);
    const today = when.toDateString() === new Date().toDateString();
    return when.toLocaleString([], { dateStyle: today ? undefined : "medium", timeStyle: "short" });
}

async function follow() {
    clearTimeout(timer);
    const headers = { Authorization: `Bearer ${page.dataset.pass}` };
    const release = await fetch("/client-bar", { headers, credentials: "omit", cache: "no-store" })
        .then((answer) => answer.json())
        .catch(() => null);
    const { stage, says, at } = release || page.dataset;
    page.dataset.stage = stage;
    if (release && stage !== "ready") {
        page.querySelectorAll("[data-ready]").forEach((element) => element.remove());
        const said = ["ended", "rejected"].includes(stage) ? answered || "No longer waiting" : says;
        page.querySelector("[data-progress]").textContent = at ? `${said} ${timeOf(at)}` : said;
    }
    if (stage === "going") {
        clearTimeout(timer);
        timer = setTimeout(follow, CHECK_AGAIN);
    }
}

async function show(address, options) {
    const reply = await fetch(address, options);
    const shown = new DOMParser().parseFromString(await reply.text(), "text/html").querySelector(".lp_window");
    if (!shown || reply.redirected) {
        location.reload();
    } else if ("answered" in shown.dataset) {
        answered = options.body.get("decision") === "reject" ? "Rejected" : "";
        dialog.close();
        page.querySelectorAll("[data-ready]").forEach((element) => element.remove());
        page.dataset.stage = answered ? "ended" : "going";
        await follow();
    } else {
        dialog.replaceChildren(shown);
    }
}

page.addEventListener("click", async (event) => {
    const link = event.target.closest("a");
    if (link?.dataset.lpDialog === "close") {
        event.preventDefault();
        dialog.close();
    } else if (link && (link.dataset.answer || dialog.contains(link)) && link.pathname.startsWith("/release-reviews/")) {
        event.preventDefault();
        await show(link.href).then(() => dialog.open || dialog.showModal(), () => location.assign(link.href));
    }
});
dialog.addEventListener("submit", async (event) => {
    event.preventDefault();
    const body = new URLSearchParams(new FormData(event.target, event.submitter));
    event.submitter.disabled = true;
    // With no reply nobody knows whether the answer counted, and a fresh page does.
    await show(event.target.action, { method: "POST", body }).catch(() => location.reload());
});

const seen = `launchplane.release.${page.dataset.review}`;
if (changes) {
    const listed = getComputedStyle(changes).display !== "none";
    if (listed && !localStorage.getItem(seen)) {
        localStorage.setItem(seen, "seen");
        changes.open = true;
    }
    changes.addEventListener("click", (event) => event.target.closest("a") && (changes.open = false));
    // While the list is open the site below ignores the pointer, so the first tap anywhere closes the list.
    document.addEventListener("pointerdown", (event) => changes.contains(event.target) || (changes.open = false));
}
window.addEventListener("focus", follow);
follow();
