import { expect, test } from "@odoo/hoot";
import { advanceFrame, advanceTime, click, queryOne, resize, waitForNone } from "@odoo/hoot-dom";
import { Component, proxy, xml } from "@odoo/owl";
import { defineMailModels } from "@mail/../tests/mail_test_helpers";
import { registry } from "@web/core/registry";
import { patch } from "@web/core/utils/patch";
import { defineModels, fields, models, mountWithCleanup, onRpc } from "@web/../tests/web_test_helpers";
import "@launchplane/home/home";
import "@launchplane/recovery/recovery";

class Site extends models.Model {
    _name = "launchplane.product";
    site_hold = fields.Char();
    _records = [{ id: 1, site_hold: "On hold · Pat" }, { id: 2, site_hold: "" }];
    _views = {
        "form,launchplane.product_quick_look": /* language=XML */ `<form js_class="launchplane_work" edit="0"><field name="site_hold"/>
            <button name="action_resume" type="object" string="Resume" invisible="not site_hold"/></form>`,
    };
}

defineMailModels();
defineModels([Site]);

test("an open Home tab stops trusting the backup report when the host reading expires", async () => {
    const at = new Date("2026-12-04T18:00:00Z");
    const lane = { label: "Healthy" };
    let clock = 0;
    let reads = 0;
    onRpc("launchplane.product", "home_wake", () => "");
    patch(performance, { now: () => clock });
    onRpc("launchplane.product", "home_dashboard", () => {
        reads++;
        return {
            at: new Date(at.getTime() + clock).toISOString(),
            rows: [
                {
                    id: 1,
                    name: "Fixture",
                    previews: [],
                    preview: lane,
                    testing: lane,
                    production: lane,
                    backup: "3 min ago",
                    backup_status: "",
                    backup_valid_until: new Date(at.getTime() + 1500).toISOString(),
                },
            ],
            questions: null,
        };
    });
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    expect('.lp_home_product[data-state="Healthy"]').toHaveCount(1);

    clock = 31_000;
    await advanceTime(1000);
    await advanceFrame();
    expect('.lp_home_product[data-state="Backup unread"]').toHaveCount(1);
    expect(reads).toBe(2);
});

test("an open Home tab follows new, aging and processed source wakes", async () => {
    const at = new Date("2026-12-04T18:00:00Z");
    let clock = 0;
    let wake = "";
    patch(performance, { now: () => clock });
    onRpc("launchplane.product", "home_dashboard", () => ({
        at: new Date(at.getTime() + clock).toISOString(),
        rows: [],
        questions: null,
        oldestWake: wake,
    }));
    onRpc("launchplane.product", "home_wake", () => wake);
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    expect(".lp_home_wake").toHaveCount(0);

    wake = at.toISOString();
    clock = 1000;
    await advanceTime(1000);
    await advanceFrame();
    expect(".lp_home_wake").toHaveText(/just now/);

    clock = 61000;
    await advanceTime(1000);
    await advanceFrame();
    expect(".lp_home_wake").toHaveText(/1 min ago/);

    wake = "";
    await advanceTime(1000);
    await advanceFrame();
    expect(".lp_home_wake").toHaveCount(0);
});

test("Home keeps reading fresh checks after removing the Refresh button", async () => {
    const at = Date.parse("2026-12-04T18:00:00Z");
    let elapsed = 0;
    let state = "Healthy";
    patch(performance, { now: () => elapsed });
    onRpc("launchplane.product", "home_wake", () => "");
    onRpc("launchplane.product", "home_dashboard", () => {
        const observed = new Date(at + elapsed).toISOString();
        return {
            at: observed,
            rows: [{
                id: 1,
                name: "Fixture",
                previews: [],
                preview: { label: "" },
                testing: { label: "" },
                production: { label: state, observed },
            }],
        };
    });
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    expect('.lp_home_product[data-state="Healthy"]').toHaveCount(1);

    state = "Down";
    elapsed = 60_000;
    await advanceTime(elapsed);
    await advanceFrame();
    expect('.lp_home_product[data-state="Down"]').toHaveCount(1);
});

test("Home records another look when a tab is visible again for ten seconds", async () => {
    let hidden = true;
    let clock = 0;
    let looks = 0;
    patch(document, { get hidden() { return hidden; } });
    patch(performance, { now: () => clock });
    onRpc("launchplane.product", "home_dashboard", () => ({
        at: "2026-12-04T18:00:00Z",
        rows: [],
        questions: null,
        look: { at: "2026-12-04T08:15:00Z", releases: 3, failed: 1 },
        lookAt: "2026-12-04T18:00:00Z",
    }));
    onRpc("launchplane.product", "home_wake", () => "");
    onRpc("launchplane.product", "home_seen", ({ args }) => {
        expect(args).toEqual(["2026-12-04T18:00:00Z"]);
        looks++;
        return null;
    });
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();

    async function tick(at) {
        clock = at;
        await advanceTime(1000);
        await advanceFrame();
    }

    function setHidden(value) {
        hidden = value;
        document.dispatchEvent(new Event("visibilitychange"));
    }

    await tick(11_000);
    expect(looks).toBe(0);
    setHidden(false);
    await tick(17_000);
    setHidden(true);
    await tick(28_000);
    setHidden(false);
    await tick(37_000);
    expect(looks).toBe(0);
    await tick(39_000);
    await tick(51_000);
    expect(looks).toBe(1);
    setHidden(true);
    await tick(55_000);
    setHidden(false);
    await tick(64_000);
    expect(looks).toBe(1);
    await tick(66_000);
    expect(looks).toBe(2);
    expect(".lp_home_release_count").toHaveText("3 updates · 1 failed");
});

function twoServers(at) {
    const site = (id, name) => ({
        id, name, previews: [], preview: { label: "" }, testing: { lane: "testing", label: "Checking" },
        production: { lane: "production", label: "Healthy", observed: at },
    });
    return { at, rows: [site(1, "Quick"), site(2, "Slow")], hosts: [10, 20], questions: null };
}

function reading(id, at, testing) {
    return {
        read: true, name: `host-${id}`, warning: "",
        rows: [{ id, previews: [], testing: { lane: "testing", observed: at, ...testing } }],
    };
}

test("Home draws saved checks at once and one slow server holds up nobody else", async () => {
    const at = "2026-12-04T18:00:00Z";
    let answer;
    patch(performance, { now: () => 0 });
    onRpc("launchplane.product", "home_wake", () => "");
    onRpc("launchplane.product", "home_dashboard", () => twoServers(at));
    onRpc("launchplane.product", "home_host", ({ args: [id] }) =>
        id === 10 ? reading(1, at, { label: "Healthy" }) : new Promise((resolve) => { answer = resolve; })
    );
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    const cell = (name, column) => `.lp_home_product[data-product="${name}"] [data-column="${column}"] .lp_home_status`;
    expect(cell("Slow", "Live site")).toHaveText("Up");
    expect(cell("Slow", "Testing")).toHaveText("Checking…");
    expect(cell("Quick", "Testing")).toHaveText("Up");

    answer(reading(2, at, { label: "Down" }));
    await advanceFrame();
    expect(cell("Slow", "Testing")).toHaveText("Down");
});

test("a server that stops answering leaves its last answer on screen until it is too old to trust", async () => {
    const start = Date.parse("2026-12-04T18:00:00Z");
    let clock = 0;
    let dead = false;
    patch(performance, { now: () => clock });
    onRpc("launchplane.product", "home_wake", () => "");
    onRpc("launchplane.product", "home_dashboard", () => twoServers(new Date(start + clock).toISOString()));
    onRpc("launchplane.product", "home_host", ({ args: [id] }) => dead
        ? { read: false, name: `host-${id}`, warning: "", rows: [{ id: id / 10, previews: [], testing: { label: "Unknown" } }] }
        : reading(id / 10, new Date(start + clock).toISOString(), { label: "Healthy", serving: "Spring prices" })
    );
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    const copy = '.lp_home_product[data-product="Quick"] [data-column="Testing"]';
    dead = true;
    clock = 31_000;
    await advanceTime(1000);
    await advanceFrame();
    expect(`${copy} .lp_home_status`).toHaveText("Up");
    clock = 62_000;
    await advanceTime(1000);
    await advanceFrame();
    expect(`${copy} .lp_home_status`).toHaveText("Unknown");
    expect(copy).toHaveText(/Spring prices/);
});

test("newer recorded news wins until its server answers again, and a dead server ends as unknown", async () => {
    const at = "2026-12-04T18:00:00Z";
    let clock = 0;
    let copy = "Checking";
    let held = false;
    const waiting = [];
    patch(performance, { now: () => clock });
    onRpc("launchplane.product", "home_wake", () => "");
    onRpc("launchplane.product", "home_dashboard", () => {
        const data = twoServers(at);
        data.rows[0].testing.label = copy;
        return data;
    });
    onRpc("launchplane.product", "home_host", ({ args: [id] }) =>
        held ? new Promise((resolve) => waiting.push(resolve)) : reading(id / 10, at, { label: "Healthy" })
    );
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    const site = '.lp_home_product[data-product="Quick"] [data-column="Testing"] .lp_home_status';
    const refresh = async () => {
        clock += 31_000;
        await advanceTime(1000);
        await advanceFrame();
    };
    expect(site).toHaveText("Up");

    held = true;
    copy = "Deploying";
    await refresh();
    expect(site).toHaveText("Updating");
    copy = "Checking";
    await refresh();
    expect(site).toHaveText("Checking…");

    held = false;
    onRpc("launchplane.product", "home_host", ({ args: [id] }) => ({
        ...reading(id / 10, at, {}), read: false,
        rows: [{ id: id / 10, previews: [], testing: { lane: "testing", label: "Unknown" } }],
    }));
    waiting.forEach((resolve, index) => resolve(reading(index + 1, at, { label: "Healthy" })));
    await advanceFrame(3);
    expect(site).toHaveText("Unknown");
});

test("a dash, a backup warning and a removed preview do not outlive the answer they came from", async () => {
    const at = Date.parse("2026-12-04T18:00:00Z");
    let clock = 0;
    let live = "Healthy";
    let previews = [{ lane: "preview-7", name: "PR #7", label: "Checking" }];
    let answer = {
        read: true, name: "host-10", warning: "",
        rows: [{
            id: 1, previews: [{ lane: "preview-7", name: "PR #7", label: "Healthy" }], testing: { lane: "testing", label: "" },
            production: {
                lane: "production", label: "Healthy", observed: new Date(at - 20_000).toISOString(),
                backup: "2 days ago", backup_status: "Backup overdue",
            },
        }],
    };
    patch(performance, { now: () => clock });
    onRpc("launchplane.product", "home_wake", () => "");
    onRpc("launchplane.product", "home_dashboard", () => {
        const data = twoServers(new Date(at + clock).toISOString());
        data.rows = [{ ...data.rows[0], previews, production: { ...data.rows[0].production, label: live } }];
        data.hosts = [10];
        return data;
    });
    onRpc("launchplane.product", "home_host", () => answer);
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    const cell = (column) => `.lp_home_product [data-column="${column}"]`;
    const refresh = async () => {
        clock += 31_000;
        await advanceTime(1000);
        await advanceFrame();
    };
    expect(`${cell("Live site")} .lp_home_status`).toHaveText("Backup problem");
    expect(`${cell("Testing")} .lp_home_status`).toHaveText("—");
    expect(cell("Preview")).toHaveText(/PR #7/);

    answer = {
        ...answer, read: false,
        rows: [{
            id: 1, previews: [], testing: { lane: "testing", label: "Unknown" },
            production: { lane: "production", label: "Unknown", backup_status: "Backup unread" },
        }],
    };
    await refresh();
    expect(`${cell("Live site")} .lp_home_status`).toHaveText("Backup problem");
    await refresh();
    expect(`${cell("Live site")} .lp_home_status`).toHaveText("Backup unknown");

    live = "Deploying";
    previews = [];
    await refresh();
    expect(`${cell("Live site")} .lp_home_status`).toHaveText("Updating");
    expect(cell("Preview")).not.toHaveText(/PR #7/);
    live = "Healthy";
    await refresh();
    expect(`${cell("Live site")} .lp_home_status`).toHaveText("Backup unknown");
    expect(`${cell("Testing")} .lp_home_status`).toHaveText("Unknown");
});

test("Home keeps its last answers with their age when Home itself cannot refresh", async () => {
    const start = Date.parse("2026-12-04T18:00:00Z");
    let clock = 0;
    let answer = "good";
    let late;
    patch(performance, { now: () => clock });
    onRpc("launchplane.product", "home_wake", () => "");
    onRpc("launchplane.product", "home_dashboard", () => {
        if (answer === "error") {
            throw new Error("No answer");
        }
        const at = new Date(start + clock).toISOString();
        const checked = new Date(start + clock - 40_000).toISOString();
        const production = { lane: "production", label: "Healthy", observed: checked, checked };
        const rows = [{ id: 1, name: "Quick", previews: [], preview: { label: "" }, testing: { lane: "testing", label: "Checking" }, production }];
        const data = { at, rows, hosts: [10], questions: null };
        return answer === "silence" ? new Promise((resolve) => { late = () => resolve(data); }) : data;
    });
    onRpc("launchplane.product", "home_host", () => reading(1, new Date(start + clock).toISOString(), { label: "Healthy" }));
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    const cell = (column) => `.lp_home_product [data-column="${column}"]`;
    const wait = async (ms) => {
        clock += ms;
        await advanceTime(1000);
        await advanceFrame();
    };
    const expectLastAnswers = () => {
        expect(`${cell("Live site")} .lp_home_status`).toHaveText("Up");
        expect(`${cell("Testing")} .lp_home_status`).toHaveText("Up");
        expect(`${cell("Live site")} .lp_home_status[data-tone="healthy"]`).toHaveCount(0);
        expect(".lp_home_page > [role=status]").toHaveText(/refresh/);
    };
    expect(`${cell("Live site")} .lp_home_status[data-tone="healthy"]`).toHaveCount(1);

    answer = "error";
    await wait(25_000);
    expect(`${cell("Live site")} .lp_home_status[data-tone="healthy"]`).toHaveCount(1);
    await wait(6_000);
    await wait(300_000);
    expectLastAnswers();
    expect(`${cell("Live site")} .lp_home_reading`).toHaveText(/6 min ago/);

    answer = "good";
    await wait(31_000);
    expect(`${cell("Live site")} .lp_home_status[data-tone="healthy"]`).toHaveCount(1);
    expect(".lp_home_page > [role=status]").toHaveCount(0);

    answer = "silence";
    await wait(31_000);
    const abandoned = late;
    answer = "error";
    await wait(120_000);
    abandoned();
    await advanceFrame(3);
    expectLastAnswers();

    answer = "good";
    await wait(31_000);
    expect(`${cell("Live site")} .lp_home_status[data-tone="healthy"]`).toHaveCount(1);
    expect(".lp_home_page > [role=status]").toHaveCount(0);
});

test("a held site stays Up, is counted once, and its hold ends from Home after one confirmation", async () => {
    const at = "2026-12-04T18:00:00Z";
    let clock = 0;
    const holds = { production: "On hold · Pat", testing: "On hold · Sam" };
    patch(performance, { now: () => clock });
    onRpc("launchplane.product", "home_wake", () => "");
    onRpc("launchplane.product", "home_dashboard", () => {
        const data = { ...twoServers(at), canEndHolds: true };
        data.rows[0].holds = { ...holds };
        return data;
    });
    onRpc("launchplane.product", "home_host", ({ args: [id] }) => reading(id / 10, at, { label: "Healthy" }));
    onRpc("launchplane.product", "action_resume", ({ args }) => {
        expect(args).toEqual([[1]]);
        delete holds.production;
        return true;
    });
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    const row = (name) => `.lp_home_product[data-product="${name}"]`;
    const hold = (lane) => `${row("Quick")} .lp_home_hold[data-lane="${lane}"]`;
    expect(".lp_home_held").toHaveText("1 site on hold");
    for (const [column, lane, who] of [["Live site", "production", /Pat/], ["Testing", "testing", /Sam/]]) {
        expect(`${row("Quick")} [data-column="${column}"] .lp_home_status`).toHaveText("Up");
        expect(hold(lane)).toHaveText(who);
    }
    expect(`${row("Slow")} .lp_home_hold`).toHaveCount(0);

    await click(`${hold("production")} button`);
    await advanceFrame();
    expect(hold("production")).toHaveCount(1);
    await click(".modal-footer .btn-primary");
    await advanceFrame(3);
    clock = 1000;
    await advanceTime(1000);
    await advanceFrame(3);
    expect(hold("production")).toHaveCount(0);
    expect(hold("testing")).toHaveCount(1);
});

class Page extends Component {
    static components = { Home: registry.category("actions").get("launchplane.home") };
    static template = xml`<Home t-if="this.state.shown"/>`;
    setup() {
        this.state = proxy({ shown: true });
    }
}

test("a hold question closes with Home instead of staying open and doing nothing", async () => {
    onRpc("launchplane.product", "home_wake", () => "");
    onRpc("launchplane.product", "home_dashboard", () => {
        const data = { ...twoServers("2026-12-04T18:00:00Z"), hosts: [], canEndHolds: true };
        data.rows[0].holds = { production: "On hold · Pat" };
        return data;
    });
    const page = await mountWithCleanup(Page);
    await advanceFrame();
    await click(".lp_home_hold button");
    await advanceFrame(3);
    expect(".modal-content").toHaveCount(1);
    page.state.shown = false;
    await advanceFrame(3);
    expect(".lp_home").toHaveCount(0);
    await waitForNone(".modal-content");
});

test("Home says nothing about holds when there are none", async () => {
    patch(performance, { now: () => 0 });
    onRpc("launchplane.product", "home_wake", () => "");
    onRpc("launchplane.product", "home_dashboard", () => ({ ...twoServers("2026-12-04T18:00:00Z"), hosts: [] }));
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    expect(".lp_home_product").toHaveCount(2);
    expect(":is(.lp_home_held, .lp_home_hold)").toHaveCount(0);
});

test("Home says who is waiting for the House Assistant and that no seat is listening", async () => {
    const at = "2026-12-27T21:00:00Z";
    const lane = { label: "Healthy" };
    const person = { id: 7, who: "Pat Example", place: "PR #12", since: "2026-12-27T20:52:00Z", url: "https://preview-12.bikes.test/" };
    const waits = { people: [person], heard: false };
    onRpc("launchplane.product", "home_wake", () => "");
    onRpc("launchplane.product", "home_dashboard", () => ({
        at,
        rows: [{ id: 1, name: "Bikes", previews: [], preview: lane, testing: lane, production: lane, waits }],
        questions: null,
    }));
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    expect(".lp_home_wait a").toHaveText("Pat Example wrote to the House Assistant");
    expect(".lp_home_wait a").toHaveAttribute("href", person.url);
    expect(".lp_home_wait span").toHaveText("PR #12 · 8 min ago · No seat is listening");
});

function openHome(change = () => {}) {
    patch(performance, { now: () => 0 });
    onRpc("launchplane.product", "home_wake", () => "");
    onRpc("launchplane.product", "home_dashboard", () => {
        const data = { ...twoServers("2026-12-04T18:00:00Z"), hosts: [] };
        change(data);
        return data;
    });
    return mountWithCleanup(Page);
}

async function settle() {
    for (let round = 0; round < 3; round++) {
        await advanceFrame(3);
        await advanceTime(1000);
    }
    await advanceFrame(3);
}

const siteRow = (name) => `.lp_home_product[data-product="${name}"]`;

test("rows open side by side, a button there updates Home at once, and a closed row asks its server nothing", async () => {
    const asked = [];
    let held = true;
    onRpc("launchplane.product", "web_read", ({ args, kwargs }) => {
        if (kwargs.context["site_reading"]) {
            asked.push(args[0][0]);
        }
    });
    onRpc("launchplane.product", "action_resume", () => {
        held = false;
        return false;
    });
    await openHome((data) => { data.rows[0].holds = held ? { production: "On hold · Pat" } : {}; });
    await settle();
    expect(asked).toEqual([]);

    await click(`${siteRow("Quick")} .lp_home_open`);
    await click(`${siteRow("Slow")} .lp_home_cell`);
    await settle();
    expect(asked.toSorted()).toEqual([1, 2]);
    expect(".lp_home_look .o_form_view").toHaveCount(2);
    expect(`${siteRow("Quick")} .lp_home_hold:visible`).toHaveCount(0);

    await click(`${siteRow("Quick")} button[name=action_resume]`);
    await settle();
    expect(".lp_home_held").toHaveCount(0);

    await click(`${siteRow("Quick")} .lp_home_open`);
    await click(`${siteRow("Slow")} .lp_home_open`);
    await settle();
    asked.length = 0;
    await advanceTime(60_000);
    expect(".lp_home_look").toHaveCount(0);
    expect(asked).toEqual([]);
});

test("a row that cannot be read says so and leaves the rest of Home working", async () => {
    onRpc("launchplane.product", "web_read", ({ args }) => {
        if (args[0][0] === 1) {
            throw new Error("No answer");
        }
    });
    await openHome();
    await settle();
    await click(`${siteRow("Quick")} .lp_home_open`);
    await click(`${siteRow("Slow")} .lp_home_open`);
    await settle();
    expect(`${siteRow("Quick")} .lp_home_look [role=status]`).toHaveCount(1);
    expect(`${siteRow("Slow")} .lp_home_look .o_form_view`).toHaveCount(1);
});

test("coming back to Home finds the same rows open", async () => {
    const page = await openHome();
    await settle();
    await click(`${siteRow("Slow")} .lp_home_open`);
    await settle();
    page.state.shown = false;
    await advanceFrame(3);
    page.state.shown = true;
    await settle();
    expect(`${siteRow("Slow")} .lp_home_look`).toHaveCount(1);
    expect(".lp_home_look").toHaveCount(1);
});

test("an open row on a phone keeps its form when it moves to Calm", async () => {
    let label = "Stuck";
    onRpc("launchplane.product", "action_resume", () => false);
    await resize({ width: 390, height: 844 });
    await openHome((data) => { data.rows[0].testing = { label }; });
    await settle();
    const row = `${siteRow("Quick")}:not(.lp_home_calm)`;
    await click(`${row} .lp_home_open`);
    await settle();
    const form = queryOne(`${row} .o_form_view`);
    label = "Healthy";
    await click(`${row} button[name=action_resume]`);
    await settle();
    expect(row).toHaveCount(0);
    expect(queryOne(`${siteRow("Quick")} .o_form_view`)).toBe(form);
});
