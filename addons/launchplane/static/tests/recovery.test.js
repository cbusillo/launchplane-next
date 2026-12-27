import { expect, test } from "@odoo/hoot";
import { advanceTime, animationFrame, click, waitFor } from "@odoo/hoot-dom";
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
    site_running = fields.Integer();
    site_now = fields.Char();
    site_work = fields.Char();
    site_update_request = fields.Integer();
    site_updates = fields.Many2many({ relation: "launchplane.product" });
    site_release = fields.Char();
    site_release_line = fields.Char();
    site_release_kept = fields.Boolean();
    site_release_changes = fields.Text();
    site_release_request = fields.Integer();
    site_release_cancel = fields.Boolean();
    site_release_busy = fields.Boolean();
    _records = [{ id: 1, site_check: "Up · Checked 3:00 PM ET", site_unread: false, site_update: "Checking", site_update_seen: false, site_running: 7, site_now: "Not answering", site_work: "7/done", site_update_request: 0 }];
}

defineMailModels();
defineModels([Site]);

const arch = /* language=XML */ `<form js_class="launchplane_work" edit="0">
    <field name="site_check"/><field name="site_unread"/><field name="site_running"/><field name="site_now"/><field name="site_work"/><field name="site_update_request"/>
    <field name="site_update"/><button name="start" type="object" string="Start" invisible="not site_update_seen"/>
    <field name="site_update_seen" invisible="1"/><field name="site_update_again" invisible="1"/>
</form>`;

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
            <field name="site_release_request"/><field name="site_release_cancel"/><field name="site_release_busy"/></form>`),
    });
    await advanceTime(1_000);
    expect(".o_field_widget[name=site_release_line]").toHaveText(line);
    line = "Live since 3:01 PM ET.";
    MockServer.env["bus.bus"]._sendone("broadcast", "launchplane.progress", [9]);
    await waitFor(`.o_field_widget[name=site_release_line]:contains("${line}")`);
});
