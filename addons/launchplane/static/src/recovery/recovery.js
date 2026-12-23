import { Component, onMounted, onWillDestroy, signal, t, useProps } from "@odoo/owl";
import { AlertDialog, ConfirmationDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { Dialog } from "@web/core/dialog/dialog";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { FormController } from "@web/views/form/form_controller";
import { formView } from "@web/views/form/form_view";

const PRIMARY = "btn-primary lp_recovery_primary";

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
    const keep = _t("Keep the current version");
    const live = params.live
        ? _t("On production now: %s.", params.live)
        : _t("The build on production could not be confirmed.");
    const data = _t("Today’s data stays. Visitors may see the back soon page during the switch.");

    function showError(message) {
        dialogs.add(AlertDialog, {
            title: params.decision === "stop" ? _t("Could not cancel rollback") : _t("Could not start production request"),
            body: message,
            confirmLabel: _t("Close"),
            confirmClass: PRIMARY,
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
            if (params.hold_revision) {
                fields.set("hold_revision", params.hold_revision);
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
                result.error || _t("Launchplane refused the request. Refresh the production lane and check what is running.")
            );
            return false;
        }
        void actions.doAction("soft_reload");
        return true;
    }

    if (params.decision === "hotfix") {
        const held = Boolean(params.hold_revision);
        const propose = _t("Put %s on production before the Client decides.", params.target);
        let body = `${live} ${propose}\n\n${data}`;
        if (params.back_soon) {
            const closed = _t("Visitors are seeing the back soon page.");
            const check = _t("Launchplane checks this version on a copy of today’s data before opening the site.");
            body = `${closed}\n${propose}\n\n${check}`;
        } else if (held && params.live) {
            body = `${_t("Put %s in place of %s before the Client decides.", params.target, params.live)} ${data}`;
        }
        dialogs.add(HotfixDialog, {
            title: held ? _t("Start hotfix") : _t("Start temporary hotfix?"),
            body,
            held,
            submit,
        });
    } else if (params.decision === "rollback") {
        const check = params.copy_data
            ? _t("Launchplane checks the earlier version on a copy of today’s data first.")
            : _t("Launchplane checks the earlier version before switching.");
        dialogs.add(ConfirmationDialog, {
            title: _t("Roll back"),
            body: `${live}\n${_t("Next: %s.", params.target)}\n\n${check}\n${data}`,
            confirm: submit,
            confirmLabel: _t("Roll back"),
            confirmClass: PRIMARY,
            cancel: () => {},
            cancelLabel: keep,
        });
    } else {
        dialogs.add(ConfirmationDialog, {
            title: _t("Cancel rollback"),
            body: `${live}\n${_t("Rollback target: %s.", params.target)}\n\n${_t(
                "If the rollback stops in time, the current version and today’s data stay in place."
            )}`,
            confirm: submit,
            confirmLabel: _t("Cancel rollback"),
            confirmClass: PRIMARY,
            cancel: () => {},
            cancelLabel: _t("Keep rolling back"),
        });
    }
}

class RecoveryLane extends FormController {
    setup() {
        super.setup();
        let reading = false;
        const refresh = async () => {
            const record = this.model.root;
            if (!record.data.recovery_refresh || reading || document.hidden || document.querySelector(".modal.show")) {
                return;
            }
            reading = true;
            try {
                await record.load();
            } catch {
                // A missed read leaves the previous result on the lane until the next check.
            } finally {
                reading = false;
            }
        };
        let timer;
        onMounted(() => {
            timer = setInterval(refresh, 5_000);
        });
        onWillDestroy(() => clearInterval(timer));
    }
}

registry.category("actions").add("launchplane.recovery", recoveryAction);
registry.category("views").add("launchplane_recovery_lane", { ...formView, Controller: RecoveryLane });
