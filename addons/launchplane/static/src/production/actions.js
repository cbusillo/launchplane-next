import { Component, proxy, useProps } from "@odoo/owl";
import { ConfirmationDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardWidgetProps } from "@web/views/widgets/standard_widget_props";

class ProductionActions extends Component {
    static template = "launchplane.ProductionActions";
    props = useProps(standardWidgetProps);

    setup() {
        this.dialog = useService("dialog");
        this.state = proxy({ reason: "", folder: "", busy: false, result: null, cancelled: {} });
        this.keys = new Map();
    }

    get actions() {
        return this.props.record.data.director_actions;
    }

    confirm(kind, pending) {
        const { current, tested } = this.actions;
        const starting = !pending;
        const number = pending?.number;
        const product = encodeURIComponent(this.props.record.data.product);
        const url = starting ? `/lanes/${product}/production/${kind}` : `/requests/${number}/${kind}/cancel`;
        const data = kind === "hotfix"
            ? { build: tested.build, reason: this.state.reason.trim() }
            : kind === "bot-settings"
                ? { number: current.number, settings: this.state.folder.trim() }
                : { number: current.number };
        const [title, body] = pending
            ? this.cancelPrompt(pending)
            : this.startPrompt(kind, data.settings);
        const operation = pending
            ? title
            : this.pendingTitle({ kind, target: kind === "rollback" ? this.actions.earlier : tested });
        const keepLabel = kind === "bot-settings"
            ? _t("Keep the current settings")
            : _t("Keep the current version");
        this.dialog.add(ConfirmationDialog, {
            title,
            body,
            confirmLabel: title,
            cancelLabel: pending ? _t("Go back") : keepLabel,
            cancel: () => undefined,
            confirm: () => this.submit(url, starting ? data : {}, pending, operation),
        });
    }

    startPrompt(kind, folder) {
        const { current, tested, earlier, rollback_pauses, hotfix_pauses } = this.actions;
        if (kind === "bot-settings") {
            return [
                _t("Apply bot settings"),
                _t("The bot keeps %s and starts using the private folder %s.", current.name, folder),
            ];
        }
        const rollback = kind === "rollback";
        const next = rollback ? earlier : tested;
        const change = rollback
            ? _t("“%s” is live now. Launchplane will put “%s” back and keep today's data.", current.name, next.name)
            : _t("“%s” is live now. Launchplane will put “%s” on the live site before the Client decides.", current.name, next.name);
        const pause = (rollback ? rollback_pauses : hotfix_pauses)
            ? _t("Visitors may see the back soon page while Launchplane switches builds.")
            : rollback
                ? _t("Visitors may see the back soon page if it fails its public check.")
                : _t("Visitors may see the back soon page if the new build fails its public check.");
        return [rollback ? _t("Roll back") : _t("Start hotfix"), `${change} ${pause}`];
    }

    pendingTitle(move) {
        if (move.kind === "rollback") {
            return _t("Rolling back to %s", move.target.name);
        }
        if (move.kind === "hotfix") {
            return _t("Starting hotfix %s", move.target.name);
        }
        return _t("Changing bot settings");
    }

    cancelPrompt(pending) {
        const title = pending.kind === "rollback" ? _t("Cancel rollback") : _t("Cancel settings change");
        return [
            title,
            _t("If Launchplane can stop this change, the site will keep its current build and settings."),
        ];
    }

    async submit(url, data, pending, operation) {
        this.state.busy = true;
        this.state.result = null;
        const body = new URLSearchParams({ ...data, csrf_token: odoo.csrf_token });
        const key = JSON.stringify([url, data]);
        if (!this.keys.has(key)) {
            this.keys.set(key, crypto.randomUUID());
        }
        try {
            const response = await fetch(url, {
                method: "POST",
                headers: { "Idempotency-Key": this.keys.get(key) },
                body,
            });
            const answer = await response.json();
            const request = /^\/requests\/(\d+)$/.exec(response.headers.get("Location"))?.[1];
            this.state.result = {
                operation,
                number: request ?? pending?.number,
                text: answer.error || answer.wait_reason || answer.waiting || (pending
                    ? answer.stands === "cancelled" ? _t("Cancelled. The site keeps its build and settings.") : _t("Waiting for the worker to stop the request.")
                    : answer.stands === "waiting" ? _t("Waiting for the production worker.") : _t("Open the request for its current status.")),
                actor: answer.next_actor,
                failed: !response.ok || Boolean(answer.error) || answer.stands === "failed",
            };
            if (pending && response.ok) {
                this.state.cancelled[pending.number] = true;
            }
        } catch {
            this.state.result = {
                operation,
                text: _t("Could not confirm the result. Try the same action again to check."),
                failed: true,
            };
        } finally {
            this.state.busy = false;
        }
    }
}

registry.category("view_widgets").add("launchplane_production_actions", {
    component: ProductionActions,
});
