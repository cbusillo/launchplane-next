import { expect, test } from "@odoo/hoot";
import { advanceFrame, advanceTime, click } from "@odoo/hoot-dom";
import { defineMailModels } from "@mail/../tests/mail_test_helpers";
import { registry } from "@web/core/registry";
import { patch } from "@web/core/utils/patch";
import { mountWithCleanup, onRpc } from "@web/../tests/web_test_helpers";
import "@launchplane/home/home";

defineMailModels();

test("an open Home tab shows Backup unread when the host reading expires", async () => {
    const at = new Date("2026-12-04T18:00:00Z");
    const lane = { label: "" };
    let clock = 0;
    let reads = 0;
    onRpc("launchplane.product", "home_wake", () => "");
    patch(performance, { now: () => clock });
    onRpc("launchplane.product", "home_dashboard", () => {
        reads++;
        return {
            at: at.toISOString(),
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
    await click(".lp_home_desktop .lp_home_toggle");
    await advanceFrame();
    expect(".lp_home_desktop .lp_home_detail dd:nth-of-type(2)").toHaveText("3 min ago");

    clock = 2000;
    await advanceTime(1000);
    await advanceFrame();
    expect(".lp_home_desktop .lp_home_detail dd:nth-of-type(2)").toHaveText("Backup unread");
    expect(reads).toBe(1);
});

test("an open Home tab follows new, aging and processed source wakes", async () => {
    const at = new Date("2026-12-04T18:00:00Z");
    let clock = 0;
    let wake = "";
    patch(performance, { now: () => clock });
    onRpc("launchplane.product", "home_dashboard", () => ({
        at: at.toISOString(),
        rows: [],
        questions: null,
        oldestWake: "",
    }));
    onRpc("launchplane.product", "home_wake", () => wake);
    await mountWithCleanup(registry.category("actions").get("launchplane.home"));
    await advanceFrame();
    expect(".lp_home_wake").toHaveCount(0);

    wake = at.toISOString();
    clock = 1000;
    await advanceTime(1000);
    await advanceFrame();
    expect(".lp_home_wake").toHaveText("Oldest source event: just now");

    clock = 61000;
    await advanceTime(1000);
    await advanceFrame();
    expect(".lp_home_wake").toHaveText("Oldest source event: 1 min ago");

    wake = "";
    await advanceTime(1000);
    await advanceFrame();
    expect(".lp_home_wake").toHaveCount(0);
});
