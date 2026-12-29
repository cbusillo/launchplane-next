// The bar over a website's Testing site. Its buttons open the release's own form.
const page = document.querySelector(".lp_site_page");
const changes = page.querySelector("details");
const CHECK_AGAIN = 3000;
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
        const said = stage === "ended" ? "No longer waiting" : says;
        page.querySelector("[data-progress]").textContent = at ? `${said} ${timeOf(at)}` : said;
    }
    if (stage === "going") {
        clearTimeout(timer);
        timer = setTimeout(follow, CHECK_AGAIN);
    }
}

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
