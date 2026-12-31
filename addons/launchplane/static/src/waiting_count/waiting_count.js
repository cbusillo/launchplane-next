import { Store } from "@mail/core/common/store_service";
import { ActivityMenu } from "@mail/core/web/activity_menu";
import "@mail/core/web/store_service_patch";
import { browser } from "@web/core/browser/browser";
import { patch } from "@web/core/utils/patch";

// The app's icon shows the clock's number. Odoo would count unread chat messages there.
patch(Store.prototype, {
    setup() {
        super.setup(...arguments);
        this.onChange(
            () => [this.activityCounter, this.activity_groups],
            function showWaitingCount() {
                this.updateAppBadge();
            }
        );
    },
    onStarted() {
        super.onStarted(...arguments);
        // A push may have changed the icon while the app was in the background.
        document.addEventListener("visibilitychange", () => {
            if (document.visibilityState === "visible" && this.activity_groups) {
                this.fetchStoreData("systray_get_activities").then(
                    () => this.updateAppBadge(),
                    () => {}
                );
            }
        });
    },
    updateAppBadge() {
        if (this.activity_groups) {
            browser.navigator.setAppBadge?.(this.activityCounter).catch(() => {});
        }
    },
});

patch(ActivityMenu.prototype, {
    async executeActivityAction(group, domain, views, context, newWindow) {
        if (group.model !== "launchplane.question") {
            return super.executeActivityAction(...arguments);
        }
        const waiting = await this.env.services.orm.search(group.model, [["waiting_on", "=", "you"]], { limit: 2 });
        const onlyOne = waiting.length === 1 && { viewType: "form", props: { resId: waiting[0] } };
        return this.action.doAction("launchplane.action_needs_you", { newWindow, clearBreadcrumbs: true, ...onlyOne });
    },
});
