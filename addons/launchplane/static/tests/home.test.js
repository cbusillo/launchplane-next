import { expect, mockDate, test } from "@odoo/hoot";
import { advanceFrame, advanceTime, click, queryAll, queryAllAttributes, queryOne, waitFor, waitForNone, waitUntil } from "@odoo/hoot-dom";
import { defineMailModels } from "@mail/../tests/mail_test_helpers";
import { registry } from "@web/core/registry";
import { patch } from "@web/core/utils/patch";
import { defineModels, fields, mockService, models, mountWithCleanup, onRpc } from "@web/../tests/web_test_helpers";
import "@launchplane/home/home";
import "@launchplane/recovery/recovery";

class Site extends models.Model {
    _name = "launchplane.product";
    site_hold = fields.Char();
    site_release = fields.Char();
    site_release_request = fields.Integer();
    site_stop = fields.Boolean();
    _records = [{ id: 1, site_hold: "On hold · Pat" }, { id: 2, site_release: "failed", site_release_request: 5 }, { id: 3, site_stop: true }];
    _views = {
        // What Home works out for a row, without the real view's layout.
        "kanban,launchplane.home_rows": /* language=XML */ `<kanban js_class="launchplane_home" can_open="0"><templates><t t-name="card">
            <h2 t-if="site and site.heading" t-out="site.heading"/>
            <details t-if="site" class="lp_home_product" t-att-data-product="site.name" t-att-data-state="site.state.label" t-att-open="site.open">
                <summary>
                    <span t-foreach="site.lanes" t-as="cell" t-key="cell.column" t-att-data-column="cell.column">
                        <span class="lp_home_status" t-att-data-tone="cell.tone" t-out="cell.text or '—'"/> <span class="lp_home_reading"><t t-out="cell.what"/> <t t-out="cell.why"/> <t t-out="cell.age"/></span>
                    </span>
                </summary>
                <widget t-if="site.open" name="launchplane_home_site"/>
            </details>
        </t></templates></kanban>`,
        "form,launchplane.product_quick_look": /* language=XML */ `<form js_class="launchplane_work" edit="0"><field name="site_hold"/><field name="site_release"/><field name="site_release_request"/><field name="site_stop"/>
            <div class="lead"><widget name="launchplane_home_facts"/></div><div class="rest"><widget name="launchplane_home_facts" part="rest"/></div>
            <div class="previews"><widget name="launchplane_home_facts" part="previews"/></div>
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

test("a stuck GitHub change shows with how long it has waited", async () => {
    const at = "2026-12-04T18:00:00Z";
    patch(performance, { now: () => 0 });
    onRpc("launchplane.product", "home_dashboard", () => ({ ...twoServers(at), hosts: [], stuckWake: "2026-12-04T17:15:00Z" }));
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    expect(".lp_home_wake").toHaveText(/45 min ago/);
});

test("each site says in a word what is there, and a site that hasn't moved says so", async () => {
    const at = "2026-12-04T18:00:00Z";
    const preview = (number, label) => ({ lane: `preview-${number}`, name: `PR #${number}`, label, observed: at, url: `https://pr-${number}.example.com` });
    const data = { ...twoServers(at), hosts: [10] };
    const production = { lane: "production", label: "Healthy", observed: at, checked: at };
    const testing = { lane: "testing", label: "Checking" };
    data.rows = [
        { id: 1, name: "Quick", moved: true, previews: [preview(7, "Healthy"), preview(8, "Healthy")], preview: {}, testing, production },
        { id: 2, name: "Slow", moved: false, previews: [], preview: {}, testing: {}, production },
    ];
    let clock = 0;
    patch(performance, { now: () => clock });
    onRpc("launchplane.product", "home_dashboard", () => data);
    // Only the server knows which version runs.
    onRpc("launchplane.product", "home_host", () => reading(1, at, { label: "Healthy", serving: "Dec 4, 9:00 AM" }));
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    await advanceFrame();
    const said = (name) => ["Preview", "Testing", "Live site"].map((column) => queryOne(
        `.lp_home_product[data-product="${name}"] [data-column="${column}"] .lp_home_reading`).textContent.trim());
    expect(said("Quick")).toEqual(["2 previews", "Dec 4, 9:00 AM", "Up"]);
    expect(said("Slow")).toEqual(["Not moved", "Not moved", "Up"]);

    // One in trouble is named, and the count gives way to it.
    data.rows[0].previews[1] = preview(8, "Stuck");
    clock = 31_000;
    await advanceTime(1000);
    await advanceFrame();
    expect('.lp_home_product[data-product="Quick"] [data-column="Preview"]').toHaveText(/Stuck/);
    expect(said("Quick")[0]).toBe("PR #8");
});

test("Home keeps reading fresh checks after removing the Refresh button", async () => {
    const at = Date.parse("2026-12-04T18:00:00Z");
    let elapsed = 0;
    let state = "Healthy";
    patch(performance, { now: () => elapsed });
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

test("a tile counts the sites updated today, and gives way to an update that failed", async () => {
    let today = { sites: 2, failed: 0 };
    let clock = 0;
    patch(performance, { now: () => clock });
    onRpc("launchplane.product", "home_dashboard", () => ({ ...twoServers("2026-12-04T18:00:00Z"), hosts: [], today }));
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    for (const [next, said] of [[{ sites: 1, failed: 1 }, /Updated today\s*2 sites/], [{ sites: 0, failed: 0 }, /Updated today\s*1 failed$/], [null, /Updated today\s*None/]]) {
        expect("[aria-label=Overview]").toHaveText(said);
        today = next;
        clock += 31_000;
        await advanceTime(1000);
        await advanceFrame();
    }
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

test("a preview with data links to its details beside the normal open link", async () => {
    const at = "2026-12-04T18:00:00Z";
    const withData = "/products/quick/previews/7";
    const withoutData = "/products/quick/previews/8";
    patch(performance, { now: () => 0 });
    onRpc("launchplane.product", "home_dashboard", () => twoServers(at));
    onRpc("launchplane.product", "home_host", ({ args: [id] }) => {
        const read = reading(id / 10, at, { label: "Healthy" });
        if (id === 10) {
            read.rows[0].previews = [
                { lane: "preview-7", name: "PR #7", label: "Healthy", observed: at, url: withData, data_age: "Data age unknown" },
                { lane: "preview-8", name: "PR #8", label: "Healthy", observed: at, url: withoutData },
            ];
        }
        return read;
    });
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    await click('.lp_home_product[data-product="Quick"] summary');
    await waitFor(`.previews a[href="${withData}/details"]`);
    expect(`.previews a[href="${withData}"]`).toHaveText("PR #7");
    expect(`.previews a[href="${withData}/details"]`).toHaveText("Details");
    expect(`.previews a[href="${withoutData}/details"]`).toHaveCount(0);
    await click('.lp_home_product[data-product="Quick"] summary');
    await advanceFrame();
});

test("Home draws saved checks at once and one slow server holds up nobody else", async () => {
    const at = "2026-12-04T18:00:00Z";
    let answer;
    patch(performance, { now: () => 0 });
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

test("a silent backup server leaves its sites' checks and every other backup alone", async () => {
    const at = "2026-12-04T18:00:00Z";
    let answer;
    patch(performance, { now: () => 0 });
    onRpc("launchplane.product", "home_dashboard", () => ({ ...twoServers(at), canEndHolds: true }));
    onRpc("launchplane.product", "home_host", ({ args: [id] }) => reading(id / 10, at, { label: "Healthy" }));
    onRpc("launchplane.product", "home_backups", ({ args: [id] }) =>
        id === 20 ? new Promise(() => {}) : new Promise((resolve) => { answer = resolve; })
    );
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    const cell = (name, column) => `.lp_home_product[data-product="${name}"] [data-column="${column}"]`;
    for (const name of ["Quick", "Slow"]) {
        expect(`${cell(name, "Testing")} .lp_home_status`).toHaveText("Up");
        expect(`${cell(name, "Live site")} .lp_home_status`).toHaveText("Up");
    }
    answer({ 1: { "backup_status": "Backup overdue", "backup_reason": "Last backup Dec 1 at 3:00 PM." } });
    await advanceFrame(3);
    expect(`${cell("Quick", "Live site")} .lp_home_status`).toHaveText("Backup problem");
    expect(cell("Quick", "Live site")).toHaveText(/Last backup Dec 1 at 3:00 PM/);
    expect(`${cell("Slow", "Live site")} .lp_home_status`).toHaveText("Up");
});

test("refreshes never ask a server's backups twice at once, and an old backup answer stops counting", async () => {
    const start = Date.parse("2026-12-04T18:00:00Z");
    const now = () => new Date(start + clock).toISOString();
    const asked = [];
    let clock = 0;
    patch(performance, { now: () => clock });
    onRpc("launchplane.product", "home_dashboard", () => ({ ...twoServers(now()), hosts: [10], canEndHolds: true }));
    onRpc("launchplane.product", "home_host", () => reading(1, now(), { label: "Healthy" }));
    onRpc("launchplane.product", "home_backups", () => new Promise((resolve) => { asked.push(resolve); }));
    const refresh = async () => {
        clock += 21_000;
        await advanceTime(1000);
        await advanceFrame(3);
    };
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    await refresh();
    expect(asked).toHaveLength(1);
    asked[0]({ 1: { "backup_status": "", "backup_reason": "Backed up today at 1:00 PM." } });
    await advanceFrame(3);
    const site = '.lp_home_product[data-product="Quick"] [data-column="Live site"] .lp_home_status';
    expect(site).toHaveText("Up");
    await refresh();
    expect(asked).toHaveLength(2);
    expect(site).toHaveText("Up");
    await refresh();
    expect(site).toHaveText("Backup unknown");
});

test("a server that stops answering leaves its last answer on screen until it is too old to trust", async () => {
    const start = Date.parse("2026-12-04T18:00:00Z");
    let clock = 0;
    let dead = false;
    patch(performance, { now: () => clock });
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
        await advanceFrame(3);
    };
    // A busy machine can take a while to draw, so each step waits for what it expects.
    const slow = { timeout: 5000 };
    const failed = ".lp_home_top > [role=status]:contains(last read)";
    const expectLastAnswers = async (age) => {
        await waitFor(`${failed}:contains(${age} min ago)`, slow);
        expect(`${cell("Live site")} .lp_home_status`).toHaveText("Up");
        expect(`${cell("Testing")} .lp_home_status`).toHaveText("Up");
        expect(`${cell("Live site")} .lp_home_status[data-tone="healthy"]`).toHaveCount(0);
    };
    expect(`${cell("Live site")} .lp_home_status[data-tone="healthy"]`).toHaveCount(1);

    answer = "error";
    await wait(15_000);
    expect(`${cell("Live site")} .lp_home_status[data-tone="healthy"]`).toHaveCount(1);
    await wait(6_000);
    await wait(300_000);
    await expectLastAnswers(5);
    expect(`${cell("Live site")} .lp_home_reading`).toHaveText(/6 min ago/);

    answer = "good";
    await wait(31_000);
    await waitForNone(".lp_home_top > [role=status]", slow);
    expect(`${cell("Live site")} .lp_home_status[data-tone="healthy"]`).toHaveCount(1);
    expect(".lp_home_top > [role=status]").toHaveCount(0);

    answer = "silence";
    await wait(31_000);
    await waitUntil(() => late, slow);
    const abandoned = late;
    answer = "error";
    await wait(120_000);
    abandoned();
    await advanceFrame(3);
    await expectLastAnswers(2);

    answer = "good";
    await wait(31_000);
    await waitForNone(".lp_home_top > [role=status]", slow);
    expect(`${cell("Live site")} .lp_home_status[data-tone="healthy"]`).toHaveCount(1);
    expect(".lp_home_top > [role=status]").toHaveCount(0);
});

test("a held site stays Up and is counted once until its hold ends", async () => {
    const at = "2026-12-04T18:00:00Z";
    let clock = 0;
    let holds = { production: "On hold · Pat", testing: "On hold · Sam" };
    patch(performance, { now: () => clock });
    onRpc("launchplane.product", "home_dashboard", () => {
        const data = twoServers(at);
        data.rows[0].holds = holds;
        return data;
    });
    onRpc("launchplane.product", "home_host", ({ args: [id] }) => reading(id / 10, at, { label: "Healthy" }));
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    const row = (name) => `.lp_home_product[data-product="${name}"]`;
    expect(".lp_home_held").toHaveText("1 site on hold");
    for (const column of ["Live site", "Testing"]) {
        expect(`${row("Quick")} [data-column="${column}"] .lp_home_status`).toHaveText("Up");
        expect(`${row("Quick")} [data-column="${column}"]`).toHaveText(/On hold/);
        expect(`${row("Slow")} [data-column="${column}"]`).not.toHaveText(/On hold/);
    }

    holds = {};
    clock = 21_000;
    await advanceTime(1000);
    await advanceFrame(3);
    expect(".lp_home_held").toHaveCount(0);
    expect(row("Quick")).not.toHaveText(/On hold/);
});

test("the week's number shows once Home has one", async () => {
    let week = "";
    await openHome((data) => { data.week = week; });
    await settle();
    expect("[aria-label=Overview]").not.toHaveText(/Last 7 days/);
    week = "99.98%";
    await settle(21);
    expect("[aria-label=Overview]").toHaveText(/Last 7 days\s*99.98%/);
});

test("a copy keeps its sites up as they were, however long it stays open", async () => {
    const at = "2026-12-04T18:00:00Z";
    let clock = 0;
    let answers = true;
    mockDate("2026-12-30 18:00:00");
    const copy = { ...twoServers(at), copied: "Dec 4 at 1:00 PM ET", hosts: [] };
    copy.rows[1].production = { label: "Down", observed: at, checked: "2026-12-02T18:00:00Z" };
    Object.assign(copy.rows[0], { previews: [], preview: { label: "" }, testing: { label: "" }, production: { label: "Healthy", observed: at, checked: at } });
    patch(performance, { now: () => clock });
    onRpc("launchplane.product", "home_dashboard", () => answers ? copy : new Promise(() => {}));
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    const up = '.lp_home_product [data-column="Live site"] .lp_home_status[data-tone="healthy"]';
    const shown = queryAll(up).length;
    expect(shown).toBeGreaterThan(0);
    expect(".lp_home_held").toHaveText(/^Copied from the live site Dec 4 at 1:00 PM ET/);
    for (const { textContent: reading } of queryAll(".lp_home_product .lp_home_reading")) {
        expect(reading).not.toMatch(/ago|just now|—/);
    }
    expect('.lp_home_product[data-product="Quick"] [data-column="Live site"]').toHaveText(/checked Dec 4/);
    expect('.lp_home_product[data-product="Slow"] [data-column="Live site"]').toHaveText(/since Dec 2/);
    expect(".lp_home_tiles").toHaveText(/Live sites/);

    // A slow refresh must not make the copy look old.
    answers = false;
    clock = 61_000;
    await advanceTime(1000);
    await advanceFrame(3);
    expect(up).toHaveCount(shown);
});

test("Home says nothing about holds when there are none", async () => {
    patch(performance, { now: () => 0 });
    onRpc("launchplane.product", "home_dashboard", () => ({ ...twoServers("2026-12-04T18:00:00Z"), hosts: [] }));
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    expect(".lp_home_product").toHaveCount(2);
    expect(".lp_home_held").toHaveCount(0);
    expect(".lp_home_product:first").not.toHaveText(/On hold/);
});

function openHome(change = () => {}) {
    onRpc("launchplane.product", "home_dashboard", () => {
        const data = { ...twoServers(new Date().toISOString()), hosts: [] };
        change(data);
        return data;
    });
    return mountWithCleanup(registry.category("actions").get("launchplane.home"));
}

async function settle(seconds = 3) {
    for (let round = 0; round < seconds; round++) {
        await advanceFrame(3);
        await advanceTime(1000);
    }
    await advanceFrame(3);
}

const siteRow = (name) => `.lp_home_product[data-product="${name}"]`;
const order = () => queryAllAttributes(".lp_home_product", "data-product");

test("a site that waits for you comes before the rest, and an open row keeps its form when its site moves", async () => {
    let down = false;
    await openHome((data) => {
        data.questions = { total: 1, by_product: { 2: { count: 1, first: 7 } } };
        data.rows[0].production.label = down ? "Down" : "Healthy";
    });
    await settle();
    expect(order()).toEqual(["Slow", "Quick"]);
    expect("h2").toHaveCount(2);

    await click(`${siteRow("Quick")} summary`);
    await settle();
    const form = queryOne(`${siteRow("Quick")} .o_form_view`);
    down = true;
    await settle(21);
    expect(order()).toEqual(["Quick", "Slow"]);
    expect(queryOne(`${siteRow("Quick")} .o_form_view`)).toBe(form);
    await click(`${siteRow("Quick")} summary`);
    await settle();
});

test("work that waits for you on one preview counts beside a worse one", async () => {
    await openHome((data) => {
        data.rows[1].previews = [
            { lane: "preview-1", name: "PR #1", label: "Down" },
            { lane: "preview-2", name: "PR #2", label: "Waiting", request: { id: 5, reason: "Details", needs: "Needs you" } },
        ];
    });
    await settle();
    expect(order()).toEqual(["Slow", "Quick"]);
    expect("[aria-label=Overview] button").toHaveText(/1$/);
});

test("Needs you opens only the sites that wait for you, and pressing it again brings back the rest closed", async () => {
    await openHome((data) => { data.questions = { total: 1, by_product: { 2: { count: 1, first: 7 } } }; });
    await settle();
    await click("[aria-label=Overview] button");
    await settle();
    expect(order()).toEqual(["Slow"]);
    expect(`${siteRow("Slow")} .o_form_view`).toHaveCount(1);
    await click("[aria-label=Overview] button");
    await settle();
    expect(order()).toEqual(["Slow", "Quick"]);
    expect(".o_form_view").toHaveCount(0);
});

test("questions about no site count under Needs you, and pressing it leads to them", async () => {
    let bySite = {};
    await openHome((data) => { data.questions = { total: 3, by_product: bySite }; });
    const opens = [];
    mockService("action", { doAction: (action) => opens.push(action) });
    await settle();
    expect("[aria-label=Overview] button").toHaveText(/3$/);
    await click("[aria-label=Overview] button");
    await settle();
    expect(opens).toEqual(["launchplane.action_needs_you"]);
    expect(order()).toHaveLength(2);
    bySite = { 2: { count: 2, first: 7 } };
    await settle(21);
    expect("[aria-label=Overview] button").toHaveText(/3$/);
    await click("[aria-label=Overview] button");
    await settle();
    expect(order()).toEqual(["Slow"]);
    await click("button:contains(Questions)");
    expect(opens).toHaveLength(2);
    await click("[aria-label=Overview] button");
    await settle();
    expect(order()).toHaveLength(2);
});

test("a closed row reads no form, and one that can't be read says so and leaves the rest working", async () => {
    const asked = [];
    onRpc("launchplane.product", "web_read", ({ args: [[id]] }) => {
        asked.push(id);
        if (id === 1) {
            throw new Error("No answer");
        }
    });
    await openHome();
    await settle();
    expect(asked).toEqual([]);
    await click(`${siteRow("Quick")} summary`);
    await click(`${siteRow("Slow")} summary`);
    await settle();
    expect(`${siteRow("Quick")} [role=status]`).toHaveCount(1);
    expect(`${siteRow("Slow")} .o_form_view`).toHaveCount(1);
    await click(`${siteRow("Quick")} summary`);
    await click(`${siteRow("Slow")} summary`);
    await settle();
    expect(".o_form_view").toHaveCount(0);
});

test("a green dot ends a minute after its check while a refresh hangs, also when the computer slept", async () => {
    let clock = 0;
    let hangs = false;
    patch(performance, { now: () => clock });
    onRpc("launchplane.product", "home_dashboard", () => hangs ? new Promise(() => {}) : { ...twoServers("2026-12-04T18:00:00Z"), hosts: [] });
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await settle();
    const green = `${siteRow("Quick")} .lp_home_status[data-tone="healthy"]`;
    expect(green).toHaveCount(1);
    hangs = true;
    clock = 20_000;
    await settle(1);
    expect(green).toHaveCount(1);
    // The browser's own timer stands still during sleep. The wall clock doesn't.
    const now = Date.now;
    patch(Date, { now: () => now() + 60_000 });
    await settle(2);
    expect(green).toHaveCount(0);
});

test("an open row leads with the worst, then says who waits, with their links and no seat listening", async () => {
    const person = { id: 7, who: "Pat Example", place: "PR #12", since: new Date(Date.now() - 8 * 60_000).toISOString(), url: "https://preview-12.bikes.test/" };
    await openHome((data) => {
        Object.assign(data.rows[0].testing, { label: "Stuck", request: { id: 5, reason: "Storage did not answer.", needs: "Needs an agent" } });
        data.rows[0].waits = { people: [person], heard: false };
        data.questions = { total: 1, by_product: { 1: { count: 1, first: 7 } } };
    });
    await settle();
    await click(`${siteRow("Quick")} summary`);
    await settle();
    const open = (part) => `${siteRow("Quick")} .${part} .lp_home_fact`;
    expect(open("lead")).toHaveCount(1);
    expect(`${open("lead")} span`).toHaveText("Testing · Stuck · Storage did not answer. · Needs an agent");
    expect(`${open("lead")} a`).toHaveAttribute("href", "/odoo/launchplane-requests/5");
    expect(`${open("rest")}:first span`).toHaveText("Pat Example wrote to the House Assistant · PR #12 · 8 min ago · No seat is listening");
    expect(`${open("rest")}:first a`).toHaveAttribute("href", person.url);
    expect(`${open("rest")}:last a`).toHaveAttribute("href", "/odoo/launchplane-needs-you/7");
    await click(`${siteRow("Quick")} summary`);
    await settle();
});

test("trouble elsewhere does not lead the box of an update that can still be stopped", async () => {
    await openHome((data) => {
        data.rows.push({ ...data.rows[0], id: 3, name: "Going back", testing: { lane: "testing", label: "Stuck", reason: "Setup incomplete" } });
    });
    await settle();
    await click(`${siteRow("Going back")} summary`);
    await settle();
    expect(`${siteRow("Going back")} .o_form_view .lead .lp_home_fact`).toHaveCount(0);
    expect(`${siteRow("Going back")} .o_form_view .rest .lp_home_fact`).toHaveText(/Setup incomplete/);
    await click(`${siteRow("Going back")} summary`);
    await settle();
});

test("a release the form tells about is not told twice, and what else waits leads instead", async () => {
    await openHome((data) => {
        for (const row of data.rows) {
            Object.assign(row.production, { label: "Release failed", request: { id: 5, reason: "It didn't start.", needs: "Needs an agent" } });
        }
        data.questions = { total: 1, by_product: { 2: { count: 1, first: 7 } } };
    });
    await settle();
    await click(`${siteRow("Quick")} summary`);
    await click(`${siteRow("Slow")} summary`);
    await settle();
    expect(`${siteRow("Quick")} .o_form_view .lead .lp_home_fact`).toHaveText(/Update failed · Still up · It didn't start/);
    expect(`${siteRow("Slow")} .o_form_view .lead .lp_home_fact`).toHaveText(/A question waits for you/);
    expect(`${siteRow("Slow")} .o_form_view`).not.toHaveText(/Update failed/);
    await click(`${siteRow("Quick")} summary`);
    await click(`${siteRow("Slow")} summary`);
    await settle();
});
