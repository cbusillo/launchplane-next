import { MessagingMenu } from "@mail/core/public_web/messaging_menu/messaging_menu";
import "@mail/webclient/web/webclient";
import { signal, useEffect } from "@odoo/owl";
import { useService } from "@web/core/utils/hooks";
import { patch } from "@web/core/utils/patch";
import { WebClient } from "@web/webclient/webclient";

const registered = signal(false);

patch(WebClient.prototype, {
    setup() {
        super.setup();
        registered.set(false);
        const notifications = useService("mail.notification.permission");
        let allowed = notifications.permission === "granted";
        // Safari doesn't say when someone allows notifications: https://bugs.webkit.org/show_bug.cgi?id=285457
        useEffect(() => {
            if (notifications.permission === "granted" && !allowed) {
                allowed = true;
                this._subscribePush();
            }
        });
    },
    _subscribePush(attempt = 1) {
        if (attempt > 1) {
            return super._subscribePush(attempt);
        }
        // Other browsers do say it, and two registrations at once would collide.
        this.registering ??= super._subscribePush(attempt).then(() => this._checkRegistration()).finally(() => (this.registering = null));
        return this.registering;
    },
    async _unsubscribePush() {
        await super._unsubscribePush();
        registered.set(false);
    },
    // Odoo keeps a failed registration to itself, so this asks whether the device really is on the list.
    async _checkRegistration() {
        const subscription = await (await this.pushManager())?.getSubscription();
        registered.set(Boolean(subscription) && (await this.orm.call("mail.push.device", "is_registered", [subscription.endpoint])));
    },
});

patch(MessagingMenu.prototype, {
    get deviceIsRegistered() {
        return registered() && this.showNotificationHubExtras;
    },
});
