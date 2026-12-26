import { beforeEach, expect, test } from "@odoo/hoot";
import { advanceTime, animationFrame, click, waitFor } from "@odoo/hoot-dom";
import { defineMailModels } from "@mail/../tests/mail_test_helpers";
import { AlertDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { registry } from "@web/core/registry";
import { patch } from "@web/core/utils/patch";
import { defineModels, fields, getService, MockServer, models, mountView, onRpc } from "@web/../tests/web_test_helpers";
import "@launchplane/recovery/recovery";

class Site extends models.Model {
    _name = "launchplane.product";
    site_check = fields.Char();
    site_unread = fields.Char();
    site_update = fields.Text();
    site_update_seen = fields.Text();
    site_running = fields.Integer();
    site_now = fields.Char();
    site_work = fields.Char();
    site_update_request = fields.Integer();
    _records = [{ id: 1, site_check: "Up · Checked 3:00 PM ET", site_unread: false, site_update: "Checking", site_update_seen: false, site_running: 7, site_now: "Not answering", site_work: "7/done", site_update_request: 0 }];
}

defineMailModels();
defineModels([Site]);
beforeEach(() => registry.category("views").get("launchplane_work").Controller.updates.clear());

const arch = /* language=XML */ `<form js_class="launchplane_work" edit="0">
    <field name="site_check"/><field name="site_unread"/><field name="site_running"/><field name="site_now"/><field name="site_work"/><field name="site_update_request"/>
    <field name="site_update"/><button name="start" type="object" string="Start" invisible="not site_update_seen"/>
    <field name="site_update_seen" invisible="1"/>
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

test("the answer about a new version survives a form reload and opening the site again", async () => {
    let asked = 0;
    let now = Date.now();
    patch(Date, { now: () => now });
    answerReads({
        check: () => "Up · Checked 3:00 PM ET",
        update: () => {
            asked++;
            return { site_update: "An update is ready", site_update_seen: "3", site_update_request: 0 };
        },
    });
    onRpc("launchplane.product", "start", () => false);
    const open = async () => {
        const view = await mountView({ type: "form", resModel: "launchplane.product", resId: 1, arch });
        await advanceTime(1_000);
        await animationFrame();
        return view;
    };
    await open();
    await click("button[name=start]");
    await animationFrame();
    await animationFrame();
    expect("button[name=start]").toHaveCount(1);
    await open();
    expect("button[name=start]").toHaveCount(2);
    expect(asked).toBe(1);
    now += 6 * 60_000;
    await open();
    expect(asked).toBe(2);
});
