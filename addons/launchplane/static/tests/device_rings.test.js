import { expect, mockPermission, test } from "@odoo/hoot";
import { click, contains, defineMailModels, MENU_ACTIVE_IDS, openMessagingMenu, start } from "@mail/../tests/mail_test_helpers";
import { onRpc, patchWithCleanup } from "@web/../tests/web_test_helpers";
import { browser } from "@web/core/browser/browser";
import { WebClient } from "@web/webclient/webclient";
import "@launchplane/device_rings/device_rings";

defineMailModels();
const ENDPOINT = "https://push.example.test/this-device";
const LINE = "div[role='status']:text('This device is registered for notifications.')";

// Allows notifications the way Safari does: the answer comes, but no event.
async function allowOnSafari({ listed }) {
    mockPermission("notifications", "prompt");
    patchWithCleanup(browser.Notification, { requestPermission: async () => "granted" });
    patchWithCleanup(WebClient.prototype, {
        async pushManager() {
            const subscription = {
                endpoint: ENDPOINT,
                options: { applicationServerKey: new Uint8Array([1]).buffer },
                toJSON: () => ({ endpoint: ENDPOINT, keys: {} }),
            };
            return { getSubscription: async () => subscription };
        },
        registerServiceWorker() {
            this.serviceWorkerActivationResolvers.resolve();
        },
    });
    onRpc("mail.push.device", "register_devices", ({ kwargs }) => {
        expect.step(`registers ${kwargs.endpoint}`);
        return true;
    });
    onRpc("mail.push.device", "is_registered", ({ args }) => args[0] === ENDPOINT && listed);
    await start();
    await openMessagingMenu(MENU_ACTIVE_IDS.CHAT);
    await contains(LINE, { count: 0 });
    await click(".o-mail-NotificationItem:contains(Turn on notifications)");
    await expect.waitForSteps([`registers ${ENDPOINT}`]);
}

test("a device registers as soon as someone allows it, and says so", async () => {
    await allowOnSafari({ listed: true });
    await contains(LINE);
});

test("a device that isn't on the list isn't shown as registered", async () => {
    await allowOnSafari({ listed: false });
    await contains(".o-mail-NotificationItem:contains(Turn on notifications)", { count: 0 });
    await contains(LINE, { count: 0 });
});
