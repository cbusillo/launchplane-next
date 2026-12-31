import { expect, test } from "@odoo/hoot";
import { defineMailModels, start } from "@mail/../tests/mail_test_helpers";
import { ActivityMenu } from "@mail/core/web/activity_menu";
import { getService, patchWithCleanup } from "@web/../tests/web_test_helpers";
import { browser } from "@web/core/browser/browser";
import "@launchplane/waiting_count/waiting_count";

defineMailModels();

test("the icon shows the clock's number and leaves chat messages out", async () => {
    patchWithCleanup(browser.navigator, { setAppBadge: async (count) => expect.step(`icon ${count}`) });
    await start();
    await expect.waitForSteps(["icon 0"]);
    const store = getService("mail.store");
    store.activityCounter = 2;
    await expect.waitForSteps(["icon 2"]);
    patchWithCleanup(store.messagingMenu, { _computeGlobalCounter: () => 7 });
    store.updateAppBadge();
    await expect.waitForSteps(["icon 2"]);
});

for (const [waiting, view] of [
    [[2004], { viewType: "form", props: { resId: 2004 } }],
    [[2004, 2005], {}],
]) {
    test(`a press on the clock with ${waiting.length} waiting opens ${view.viewType || "the list"}`, async () => {
        const clock = {
            env: { services: { orm: { search: async () => waiting } } },
            action: { doAction: (...opened) => expect.step(opened) },
        };
        await ActivityMenu.prototype.executeActivityAction.call(clock, { model: "launchplane.question" }, [], [], {}, false);
        expect.verifySteps([["launchplane.action_needs_you", { newWindow: false, clearBreadcrumbs: true, ...view }]]);
    });
}
