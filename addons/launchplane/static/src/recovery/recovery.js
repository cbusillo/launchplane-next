import { Component, onMounted, onWillDestroy, signal, t, usePlugin, useProps } from "@odoo/owl";
import { BusPlugin } from "@bus/services/bus_plugin";
import { AlertDialog, ConfirmationDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { Dialog } from "@web/core/dialog/dialog";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { useDebounced } from "@web/core/utils/timing";
import { FormController } from "@web/views/form/form_controller";
import { formView } from "@web/views/form/form_view";

class HotfixDialog extends Component {
    static template = "launchplane.HotfixDialog";
    static components = { Dialog };
    props = useProps({ title: t.string(), body: t.string(), held: t.boolean(), submit: t.function(), close: t.function() });
    reason = signal("");
    busy = signal(false);

    async submit() {
        if (this.busy() || !this.reason().trim()) {
            return;
        }
        this.busy.set(true);
        try {
            if (await this.props.submit(this.reason().trim())) {
                this.props.close();
            }
        } finally {
            this.busy.set(false);
        }
    }
}

function recoveryAction(env, { params }) {
    const dialogs = useService("dialog");
    const actions = useService("action");
    const key = crypto.randomUUID();
    const cancel = _t("Cancel");
    const live = params.live
        ? _t("%s is live now.", params.live)
        : _t("Launchplane can't tell which version is live.");
    const maintenance = _t("Site offline. Visitors see the maintenance page.");
    const current = params.maintenance ? maintenance : live;

    function showError(message, code) {
        const title = code === "cancel_too_late"
            ? _t("Too late to cancel")
            : params.decision === "stop" ? _t("Could not cancel rollback")
                : params.decision === "retry" ? _t("Could not start retry") : _t("Could not start production request");
        dialogs.add(AlertDialog, {
            title,
            body: message,
            confirmLabel: _t("Close"),
        });
    }

    async function submit(reason) {
        const fields = new URLSearchParams({ csrf_token: params.csrf });
        if (params.number) {
            fields.set("number", params.number);
        }
        if (params.build) {
            fields.set("build", params.build);
            fields.set("reason", reason);
            if (params["hold_revision"]) {
                fields.set("hold_revision", params["hold_revision"]);
            }
        }
        let reply, result;
        try {
            reply = await fetch(params.url, {
                method: "POST",
                headers: { "Idempotency-Key": key, Accept: "application/json" },
                body: fields,
            });
            result = await reply.json();
        } catch {
            showError(_t("Launchplane could not confirm the answer. Try again to check this same request."));
            return false;
        }
        if (!reply.ok) {
            showError(
                result.error || _t("Launchplane refused the request. Refresh the production lane."),
                result.code,
            );
            return result.code === "cancel_too_late";
        }
        const reload = () => { void actions.doAction("soft_reload"); };
        if (params.decision === "retry") {
            dialogs.add(AlertDialog, {
                title: _t("Trying %s again", params.target),
                body: result.message,
                confirmLabel: _t("Close"),
                confirm: reload,
                dismiss: reload,
            });
        } else {
            reload();
        }
        return true;
    }

    if (params.decision === "hotfix") {
        const propose = _t('This puts "%s" live before the client approves it.', params.target);
        const check = _t("Launchplane tests this version on a copy of today's data before opening the site.");
        dialogs.add(HotfixDialog, {
            title: _t("Start hotfix?"),
            body: params.maintenance ? `${current} ${propose}\n\n${check}` : `${current} ${propose}`,
            held: Boolean(params["hold_revision"]),
            submit,
        });
    } else if (params.decision === "rollback") {
        const check = params.copy_data
            ? _t("Launchplane tests %s on a copy of today's data first. Your current data is kept.", params.target)
            : _t("Launchplane tests %s first.", params.target);
        const visitors = _t("Visitors may see the maintenance page during the switch.");
        dialogs.add(ConfirmationDialog, {
            title: _t("Roll back to %s?", params.target),
            body: `${live} ${check} ${visitors}`,
            confirm: submit,
            confirmLabel: _t("Roll back to %s", params.target),
            cancel: () => {},
            cancelLabel: cancel,
        });
    } else if (params.decision === "retry") {
        dialogs.add(ConfirmationDialog, {
            title: _t("Try %s again?", params.target),
            body: _t("Launchplane will check %s again and keep the current data.", params.target),
            confirm: submit,
            confirmLabel: _t("Try %s again", params.target),
            cancel: () => {},
            cancelLabel: cancel,
        });
    } else {
        dialogs.add(ConfirmationDialog, {
            title: _t("Cancel rollback"),
            body: `${current}\n${_t("Rollback target: %s.", params.target)}\n\n${_t(
                "If the rollback stops in time, the current version and today’s data stay in place."
            )}`,
            confirm: submit,
            confirmLabel: _t("Cancel rollback"),
            cancel: () => {},
            cancelLabel: _t("Keep rolling back"),
        });
    }
}

class RecoveryLane extends FormController {
    setup() {
        super.setup();
        const bus = usePlugin(BusPlugin);
        const refresh = useDebounced(async () => {
            const record = this.model.root;
            const active = record.data["recovery_refresh"] || record.data["release_unsettled"] || ["waiting", "working"].includes(record.data["stands"]);
            if (active && !document.hidden && !document.querySelector(".modal.show")) {
                await record.safeLoad().catch(() => {});
            }
        }, 150);
        let timer, unsubscribe;
        onMounted(() => {
            unsubscribe = bus.subscribe("launchplane.progress", (ids) => {
                const record = this.model.root;
                const id = record.resModel === "launchplane.request" ? record.resId : record.data["recovery_request_id"]?.id;
                if (ids.includes(id)) {
                    refresh();
                }
            });
            // Catch a missed notification or a route change made outside Odoo.
            timer = setInterval(refresh, 30_000);
        });
        onWillDestroy(() => {
            unsubscribe?.();
            clearInterval(timer);
        });
    }
}

registry.category("actions").add("launchplane.recovery", recoveryAction);
registry.category("views").add("launchplane_recovery_lane", { ...formView, Controller: RecoveryLane });
