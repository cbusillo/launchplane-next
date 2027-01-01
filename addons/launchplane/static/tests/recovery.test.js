import { expect, test } from "@odoo/hoot";
import { advanceTime, animationFrame, click, queryAllTexts, waitFor } from "@odoo/hoot-dom";
import { defineMailModels } from "@mail/../tests/mail_test_helpers";
import { AlertDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { defineModels, fields, getService, MockServer, models, mountView, onRpc } from "@web/../tests/web_test_helpers";
import "@launchplane/recovery/recovery";

class Site extends models.Model {
    _name = "launchplane.product";
    site_check = fields.Char();
    site_unread = fields.Char();
    site_update = fields.Text();
    site_update_seen = fields.Text();
    site_update_again = fields.Boolean();
    site_update_left = fields.Boolean();
    site_running = fields.Integer();
    site_now = fields.Char();
    site_work = fields.Char();
    site_testing_hold = fields.Char();
    site_update_request = fields.Integer();
    site_update_check = fields.Boolean();
    site_progress = fields.Char();
    site_updates = fields.Many2many({ relation: "launchplane.product" });
    site_changes = fields.Many2many({ relation: "launchplane.product" });
    site_changes_note = fields.Char();
    site_release = fields.Char();
    site_release_line = fields.Char();
    site_release_kept = fields.Boolean();
    site_release_changes = fields.Text();
    site_release_request = fields.Integer();
    site_release_cancel = fields.Boolean();
    site_release_time = fields.Boolean();
    site_release_state = fields.Char();
    site_live = fields.Char();
    site_state = fields.Char();
    site_release_busy = fields.Boolean();
    site_release_first = fields.Boolean();
    site_step = fields.Char();
    site_step_times = fields.Char();
    site_step_now = fields.Char();
    site_step_request = fields.Integer();
    site_offline_since = fields.Datetime();
    site_uptime = fields.Many2many({ relation: "launchplane.product" });
    _records = [{ id: 1, site_check: "Up · Checked 3:00 PM ET", site_unread: false, site_update: "Checking", site_update_seen: false, site_running: 7, site_now: "Not answering", site_work: "7/done", site_update_request: 0, site_update_check: false }];
}

defineMailModels();
defineModels([Site]);

const arch = /* language=XML */ `<form js_class="launchplane_work" edit="0">
    <field name="site_check"/><field name="site_unread"/><field name="site_running"/><field name="site_now"/><field name="site_work"/><field name="site_testing_hold"/><field name="site_update_request"/>
    <field name="site_update_check" invisible="1"/><button name="again" type="object" string="Check again" invisible="not site_update_check"/>
    <field name="site_update"/><button name="start" type="object" string="Start" invisible="not site_update_seen"/>
    <field name="site_update_seen" invisible="1"/><field name="site_update_again" invisible="1"/><field name="site_update_left" invisible="1"/>
</form>`;

const steps = /* language=XML */ `<field name="site_step"/><field name="site_step_times"/><field name="site_step_now"/><field name="site_step_request"/><field name="site_offline_since" widget="launchplane_time_since"/>`;
const noSteps = { site_step: "backup", site_step_times: "", site_step_now: "Backing up.", site_step_request: 2, site_offline_since: false };

function answerReads(answer) {
    onRpc("launchplane.product", "read", async ({ args }) => args[1].includes("site_check")
        ? [{ id: 1, site_check: answer.check() }]
        : [{ id: 1, ...(await answer.update()) }]);
}

test("an open page keeps its check current behind a dialog and never blames the site for its own silence", async () => {
    let minute = 0;
    let silent = false;
    answerReads({
        check: () => {
            if (silent) {
                throw new Error("No answer");
            }
            return `Up · Checked 3:0${minute} PM ET`;
        },
        update: () => ({ site_update: "Up to date", site_update_seen: false, site_update_request: 0 }),
    });
    await mountView({ type: "form", resModel: "launchplane.product", resId: 1, arch });
    getService("dialog").add(AlertDialog, { title: "Open", body: "Typing here" });
    await waitFor(".o_dialog");
    for (minute = 1; minute <= 3; minute++) {
        await advanceTime(60_000);
        await animationFrame();
        expect(".o_field_widget[name=site_check]").toHaveText(`Up · Checked 3:0${minute} PM ET`);
    }
    expect(".o_dialog").toHaveCount(1);
    expect(".o_field_widget[name=site_now]").toHaveText("");
    silent = true;
    await advanceTime(120_000);
    await animationFrame();
    expect(".o_field_widget[name=site_check]").toHaveText("Up · Checked 3:03 PM ET");
    expect(".o_field_widget[name=site_unread]").not.toHaveText("");
});

test("the update answer arrives after the page and is not asked for on every refresh", async () => {
    const waiting = Promise.withResolvers();
    let asked = 0;
    answerReads({
        check: () => "Up · Checked 3:00 PM ET",
        update: async () => {
            asked++;
            await waiting.promise;
            return { site_update: "An update is ready", site_update_seen: "3", site_update_request: 0 };
        },
    });
    await mountView({ type: "form", resModel: "launchplane.product", resId: 1, arch });
    expect(".o_field_widget[name=site_update]").toHaveText("Checking");
    expect("button[name=start]").toHaveCount(0);
    waiting.resolve();
    await advanceTime(1_000);
    await animationFrame();
    expect(".o_field_widget[name=site_update]").toHaveText("An update is ready");
    expect("button[name=start]").toHaveCount(1);
    await advanceTime(300_000);
    await animationFrame();
    expect("button[name=start]").toHaveCount(1);
    expect(asked).toBe(1);
    MockServer.env["launchplane.product"].write([1], { site_work: "8/working" });
    await advanceTime(31_000);
    await animationFrame();
    expect(asked).toBe(2);
});

test("ending a Testing hold asks about the new version again, even right after the page opened", async () => {
    let asked = 0;
    answerReads({
        check: () => "Up · Checked 3:00 PM ET",
        update: () => {
            asked++;
            return { site_update: `Answer ${asked}`, site_update_seen: false, site_update_request: 0 };
        },
    });
    Site._records = [{ ...Site._records[0], site_testing_hold: "On hold" }];
    await mountView({ type: "form", resModel: "launchplane.product", resId: 1, arch });
    for (const [hold, answer] of [[false, "Answer 2"], ["On hold", "Answer 3"]]) {
        MockServer.env["launchplane.product"].write([1], { site_testing_hold: hold });
        await advanceTime(31_000);
        await animationFrame();
        expect(".o_field_widget[name=site_update]").toHaveText(answer);
    }
});

test("a version that needs another check offers one", async () => {
    answerReads({
        check: () => "Up · Checked 3:00 PM ET",
        update: () => ({ site_update: "Too old", site_update_seen: false, site_update_request: 0, site_update_check: true }),
    });
    await mountView({ type: "form", resModel: "launchplane.product", resId: 1, arch });
    await advanceTime(1_000);
    await animationFrame();
    expect(".o_field_widget[name=site_update]").toHaveText("Too old");
    expect("button[name=again]").toHaveCount(1);
    expect("button[name=start]").toHaveCount(0);
});

test("buttons come back on when the page refreshes while one is working", async () => {
    let reload;
    answerReads({
        check: () => "Up · Checked 3:00 PM ET",
        update: () => ({ site_update: "An update is ready", site_update_seen: "3", site_update_request: 0 }),
    });
    onRpc("launchplane.product", "start", () => {
        reload = Promise.withResolvers();
        return false;
    });
    onRpc("launchplane.product", "web_read", async ({ parent }) => {
        await reload?.promise;
        return parent();
    });
    await mountView({ type: "form", resModel: "launchplane.product", resId: 1, arch });
    await advanceTime(1_000);
    await animationFrame();
    await click("button[name=start]");
    await animationFrame();
    expect("button[name=start]:disabled").toHaveCount(1);
    document.dispatchEvent(new Event("visibilitychange"));
    await advanceTime(1_000);
    await animationFrame();
    reload.resolve();
    await advanceTime(1_000);
    await animationFrame();
    expect("button[name=start]:disabled").toHaveCount(0);
});

test("closing a window keeps the new version on offer without asking for it again", async () => {
    let asked = 0;
    answerReads({
        check: () => "Up · Checked 3:00 PM ET",
        update: () => {
            asked++;
            return { site_update: "An update is ready", site_update_seen: "3", site_update_request: 0 };
        },
    });
    onRpc("launchplane.product", "start", () => false);
    await mountView({ type: "form", resModel: "launchplane.product", resId: 1, arch });
    await advanceTime(1_000);
    await animationFrame();
    await click("button[name=start]");
    await animationFrame();
    await animationFrame();
    expect("button[name=start]").toHaveCount(1);
    expect(asked).toBe(1);
});

test("a release under way shows each step as soon as it is recorded", async () => {
    let line = "Going live now.";
    onRpc("launchplane.product", "read", ({ args }) => {
        if (args[1].includes("site_release_line")) {
            const busy = line === "Going live now.";
            return [{ id: 1, site_release: busy ? "going" : "live", site_release_line: line, site_release_changes: "", site_release_request: 9, site_release_busy: busy }];
        }
        return [args[1].includes("site_check")
            ? { id: 1, site_check: "Up · Checked 3:00 PM ET" }
            : { id: 1, site_update: "Up to date", site_update_seen: false, site_update_request: 0 }];
    });
    Site._records = [{ ...Site._records[0], site_release: "going", site_release_line: line, site_release_request: 9, site_release_busy: true }];
    await mountView({
        type: "form", resModel: "launchplane.product", resId: 1,
        arch: arch.replace("</form>", /* language=XML */ `<field name="site_release"/><field name="site_release_line"/><field name="site_release_kept"/><field name="site_release_changes"/>
            <field name="site_release_request"/><field name="site_release_cancel"/><field name="site_release_time"/><field name="site_release_state"/><field name="site_live"/><field name="site_release_busy"/><field name="site_release_first"/>${steps}</form>`),
    });
    await advanceTime(1_000);
    expect(".o_field_widget[name=site_release_line]").toHaveText(line);
    line = "Live since 3:01 PM ET.";
    MockServer.env["bus.bus"]._sendone("broadcast", "launchplane.progress", [9]);
    await waitFor(`.o_field_widget[name=site_release_line]:contains("${line}")`);
});

test("the box and the list change together, and hold still while a window is open", async () => {
    let step = { site_release: "going", site_release_line: "Going back now.", site_release_state: "Working", site_release_busy: true };
    const box = () => ({ id: 1, site_release_kept: false, site_release_changes: "", site_release_request: 2, site_release_cancel: false, site_release_time: false, ...noSteps, ...step });
    onRpc("launchplane.product", "read", ({ args }) => [args[1].includes("site_release_line")
        ? box()
        : args[1].includes("site_check")
            ? { id: 1, site_check: "Up · Checked 3:00 PM ET" }
            : { id: 1, site_update: "Up to date", site_update_seen: false, site_update_again: false, site_update_left: false, site_update_request: 0 }]);
    const site = Site._records[0];
    Site._records = [
        { ...site, ...box(), site_running: 3, site_live: "Dec 22", site_updates: [2, 3] },
        { id: 2, site_state: "Working" },
        { id: 3, site_state: "Running now" },
    ];
    await mountView({
        type: "form", resModel: "launchplane.product", resId: 1,
        arch: `<form js_class="launchplane_work" edit="0"><field name="site_running"/><field name="site_live"/><field name="site_work"/><field name="site_now"/>
            <field name="site_check"/><field name="site_unread"/><field name="site_update"/><field name="site_update_seen"/><field name="site_update_again"/><field name="site_update_left"/><field name="site_update_request"/>
            <field name="site_release"/><field name="site_release_line"/><field name="site_release_kept"/><field name="site_release_changes"/><field name="site_release_request"/>
            <field name="site_release_cancel"/><field name="site_release_time"/><field name="site_release_state"/><field name="site_release_busy"/><field name="site_release_first"/>${steps}
            <field name="site_updates"><list><field name="site_state"/></list></field></form>`,
    });
    await advanceTime(1_000);
    await animationFrame();
    const states = () => queryAllTexts(".o_data_row .o_data_cell[name=site_state]");
    const line = ".o_field_widget[name=site_release_line]";
    expect(states()).toEqual(["Working", "Running now"]);
    const close = getService("dialog").add(AlertDialog, { title: "Open", body: "Reading this" });
    await waitFor(".o_dialog");
    step = { site_release: "went_back", site_release_line: "Went back 3:01 PM ET.", site_release_state: false, site_release_busy: false };
    MockServer.env["launchplane.product"].write([1], { ...step, site_running: 0, site_live: "" });
    MockServer.env["launchplane.product"].write([2, 3], { site_state: false });
    MockServer.env["bus.bus"]._sendone("broadcast", "launchplane.progress", [2]);
    // Long enough for the message and the refresh it asks for to arrive while the window is open.
    await advanceTime(2_000);
    await advanceTime(2_000);
    await animationFrame();
    expect(line).toHaveText("Going back now.");
    expect(states()).toEqual(["Working", "Running now"]);
    close();
    await animationFrame();
    await advanceTime(1_000);
    await advanceTime(1_000);
    await animationFrame();
    expect(line).toHaveText("Went back 3:01 PM ET.");
    expect(states()).toEqual(["", ""]);
});

test("a new step clears Running now in the same moment, before the servers answer", async () => {
    const answered = Promise.withResolvers();
    let step = { site_release: "going", site_release_line: "Going live now.", site_release_state: "Working", site_release_busy: true };
    onRpc("launchplane.product", "read", ({ args }) => [args[1].includes("site_release_line")
        ? { id: 1, site_release_kept: false, site_release_changes: "", site_release_request: 2, site_release_cancel: false, site_release_time: false, ...noSteps, ...step }
        : args[1].includes("site_check") ? { id: 1, site_check: "Up" } : { id: 1, site_update: "", site_update_seen: false, site_update_again: false, site_update_left: false, site_update_request: 0 }]);
    let slow = false;
    onRpc("launchplane.product", "web_read", () => (slow ? answered.promise : undefined));
    const site = Site._records[0];
    Site._records = [
        { ...site, ...step, site_release_request: 2, site_running: 3, site_live: "Dec 22", site_updates: [2, 3] },
        { id: 2, site_state: "Working" },
        { id: 3, site_state: "Running now" },
    ];
    await mountView({
        type: "form", resModel: "launchplane.product", resId: 1,
        arch: `<form js_class="launchplane_work" edit="0"><field name="site_running"/><field name="site_live"/><field name="site_check"/><field name="site_unread"/><field name="site_progress"/>
            <field name="site_release"/><field name="site_release_line"/><field name="site_release_kept"/><field name="site_release_changes"/><field name="site_release_request"/>
            <field name="site_release_cancel"/><field name="site_release_time"/><field name="site_release_state"/><field name="site_release_busy"/><field name="site_release_first"/>${steps}
            <field name="site_updates"><list><field name="site_state"/></list></field></form>`,
    });
    await advanceTime(1_000);
    slow = true;
    step = { ...step, site_release_line: "Goes live Dec 30 at 2:00 AM ET.", site_release_state: "Waiting", site_release_request: 4 };
    MockServer.env["bus.bus"]._sendone("broadcast", "launchplane.progress", [2]);
    await waitFor(".o_field_widget[name=site_release_line]:contains(2:00 AM)");
    await animationFrame();
    expect(queryAllTexts(".o_data_row .o_data_cell[name=site_state]")).toEqual(["Working", "Running now"]);
    step = { ...step, site_release_line: "Going live now.", site_release_state: "Working", site_release_request: 2 };
    MockServer.env["bus.bus"]._sendone("broadcast", "launchplane.progress", [4]);
    await waitFor(".o_field_widget[name=site_release_line]:contains(Going live)");
    const closed = luxon.DateTime.utc().minus({ seconds: 71 }).toFormat("yyyy-MM-dd HH:mm:ss");
    step = { ...step, site_step: "update", site_offline_since: closed };
    MockServer.env["bus.bus"]._sendone("broadcast", "launchplane.progress", [2]);
    await waitFor(".o_field_widget[name=site_offline_since]:contains(1 min 1)");
    await animationFrame();
    expect(queryAllTexts(".o_data_row .o_data_cell[name=site_state]")).toEqual(["Working", ""]);
    expect(".o_field_widget[name=site_live]").toHaveText("");
    step = { ...step, site_step_now: "Copying the data." };
    MockServer.env["bus.bus"]._sendone("broadcast", "launchplane.step", [2]);
    await waitFor(".o_field_widget[name=site_step_now]:contains(Copying)");
});

test("the time offline counts on between two readings of the page", async () => {
    Site._records = [{ ...Site._records[0], site_offline_since: luxon.DateTime.utc().minus({ seconds: 50 }).toFormat("yyyy-MM-dd HH:mm:ss") }];
    await mountView({ type: "form", resModel: "launchplane.product", resId: 1, arch: `<form><field name="site_offline_since" widget="launchplane_time_since"/></form>` });
    const shown = ".o_field_widget[name=site_offline_since]";
    expect(shown).toHaveText(/^5\d s$/);
    await advanceTime(12_000);
    expect(shown).toHaveText(/^1 min \d s$/);
});

test("open changes arrive after the page, outlast its refreshes and give way to a reason when they can't be read", async () => {
    let asked = 0;
    let note = "";
    answerReads({
        check: () => "Up · Checked 3:00 PM ET",
        update: () => ({ site_update: "Up to date", site_update_seen: false, site_update_request: 0 }),
    });
    onRpc("launchplane.product", "read_changes", () => {
        asked++;
        MockServer.env["launchplane.product"].write([1], { site_changes: [2] });
        return note;
    });
    Site._records = [{ ...Site._records[0], site_changes_note: "Checking…" }, { id: 2, site_state: "Not asked yet." }];
    await mountView({
        type: "form", resModel: "launchplane.product", resId: 1,
        arch: `<form js_class="launchplane_work" edit="0"><field name="site_check"/><field name="site_changes_note"/>
            <field name="site_changes" invisible="site_changes_note"><list><field name="site_state"/></list></field></form>`,
    });
    expect(".o_field_widget[name=site_changes_note]").toHaveText("Checking…");
    expect(".o_field_widget[name=site_changes]").toHaveCount(0);
    await advanceTime(1_000);
    await advanceTime(1_000);
    await animationFrame();
    expect(queryAllTexts(".o_data_row .o_data_cell[name=site_state]")).toEqual(["Not asked yet."]);
    await advanceTime(31_000);
    await animationFrame();
    expect(queryAllTexts(".o_data_row .o_data_cell[name=site_state]")).toEqual(["Not asked yet."]);
    expect(asked).toBe(1);
    MockServer.env["launchplane.product"].write([1], { site_changes: [[6, 0, []]] });
    await advanceTime(31_000);
    await advanceTime(1_000);
    await animationFrame();
    expect(".o_field_widget[name=site_changes_note]").toHaveText("No open changes");
    note = "GitHub did not answer.";
    await advanceTime(121_000);
    await advanceTime(1_000);
    await animationFrame();
    expect(asked).toBe(2);
    expect(".o_field_widget[name=site_changes_note]").toHaveText("GitHub did not answer.");
    expect(".o_field_widget[name=site_changes]").toHaveCount(0);
});

test("a refresh keeps the page of older uptime rows someone is reading", async () => {
    answerReads({
        check: () => "Up · Checked 3:00 PM ET",
        update: () => ({ site_update: "Up to date", site_update_seen: false, site_update_request: 0 }),
    });
    Site._records = [{ ...Site._records[0], site_uptime: [2, 3] }, { id: 2, site_state: "Newest" }, { id: 3, site_state: "Older" }];
    await mountView({
        type: "form", resModel: "launchplane.product", resId: 1,
        arch: arch.replace("</form>", `<field name="site_uptime"><list limit="1"><field name="site_state"/></list></field></form>`),
    });
    await advanceTime(1_000);
    await click(".o_field_widget[name=site_uptime] .o_pager_next");
    await animationFrame();
    expect(queryAllTexts(".o_data_cell")).toEqual(["Older"]);
    MockServer.env["launchplane.product"].write([3], { site_state: "Older, read again" });
    await advanceTime(31_000);
    await animationFrame();
    expect(queryAllTexts(".o_data_cell")).toEqual(["Older, read again"]);
});
