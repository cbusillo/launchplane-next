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
    await click(".lp_home_identity button");
    await advanceFrame();
    expect(".lp_home_detail dd:nth-of-type(2)").toHaveText("3 min ago");

    clock = 2000;
    await advanceTime(1000);
    await advanceFrame();
    expect(".lp_home_detail dd:nth-of-type(2)").toHaveText("Backup unread");
    expect(reads).toBe(1);
});
