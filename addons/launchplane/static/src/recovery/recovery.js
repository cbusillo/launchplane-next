import { Component, onMounted, onWillDestroy, signal, t, useListener, usePlugin, useProps } from "@odoo/owl";
import { BusPlugin } from "@bus/services/bus_plugin";
import { AlertDialog, ConfirmationDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { Dialog } from "@web/core/dialog/dialog";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { useDebounced } from "@web/core/utils/timing";
import { usePager } from "@web/search/pager_hook";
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
        ? _t("The %s is live now.", params.live)
        : _t("Launchplane can't tell which version is live.");
    const maintenance = _t("Site offline. Visitors see the maintenance page.");
    const current = params.maintenance ? maintenance : live;

    function showError(message, code) {
        const title = code === "cancel_too_late"
            ? _t("Too late to stop")
            : params.decision === "stop" ? _t("Could not stop going back")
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
                result.error || _t("Launchplane refused the request. Reload this page."),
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
        const propose = _t("This puts the %s live before the client approves it.", params.target);
        const check = _t("Launchplane tests this version on a copy of today's data before opening it.");
        dialogs.add(HotfixDialog, {
            title: _t("Start hotfix?"),
            body: params.maintenance ? `${current} ${propose}\n\n${check}` : `${current} ${propose}`,
            held: Boolean(params["hold_revision"]),
            submit,
        });
    } else if (params.decision === "rollback") {
        const check = params.copy_data
            ? _t("Launchplane tests the %s on a copy of today's data first. Your current data is kept.", params.target)
            : _t("Launchplane tests the %s first.", params.target);
        const visitors = params.bot
            ? _t("The bot will be offline during the switch.")
            : _t("Visitors will see “Back soon” during the switch.");
        dialogs.add(ConfirmationDialog, {
            title: _t("Go back to the %s?", params.target),
            body: _t("Replace the %s with the %s? %s %s", params.live, params.target, check, visitors),
            confirm: submit,
            confirmLabel: _t("Go back to the %s", params.target),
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
            title: _t("Stop going back"),
            body: `${current}\n${_t("Going back to the %s.", params.target)}\n\n${_t(
                "If you stop in time, the current version and today’s data stay in place."
            )}`,
            confirm: submit,
            confirmLabel: _t("Stop going back"),
            cancel: () => {},
            cancelLabel: cancel,
        });
    }
}

const REFRESH_EVERY = 30_000;
const LOOK_AGAIN_AFTER = 30 * 60_000;

class WorkForm extends FormController {
    async onPagerUpdate(params) {
        this.buttonWorking = false;
        await super.onPagerUpdate(params);
        this.reloadSite();
    }

    // Odoo turns the buttons back on after its own reload. A refresh in between would replace that reload and leave them off.
    async beforeExecuteActionButton(clickParams) {
        const proceed = await super.beforeExecuteActionButton(clickParams);
        this.buttonWorking = proceed !== false;
        return proceed;
    }

    async afterExecuteActionButton(clickParams) {
        this.buttonWorking = false;
        await super.afterExecuteActionButton(clickParams);
        this.reloadSite();
    }

    setup() {
        super.setup();
        if (this.props.resModel === "launchplane.product" && !(this.props.resIds?.length > 1)) {
            // noinspection JSCheckFunctionSignatures
            usePager(() => null);
        }
        const bus = usePlugin(BusPlugin);
        const orm = useService("orm");
        const show = (id, values) => {
            const record = this.model.root;
            if (record.resId === id && Object.keys(values).every((name) => name in record.data)) {
                record._applyValues(values);
            }
        };
        let update = {};
        const lookForUpdate = async (id, state = null, shown = {}) => {
            const asked = { id, state, at: Date.now(), values: shown };
            update = asked;
            let values;
            try {
                [values] = await orm.silent.read("launchplane.product", [id], ["site_update", "site_update_seen", "site_update_request"], {
                    context: { site_update_reading: id },
                });
            } catch {
                values = { site_update: _t("Launchplane can't tell if a new version is ready. Reload this page."), site_update_seen: false, site_update_request: 0 };
            }
            if (update === asked) {
                delete values.id;
                asked.values = values;
                show(id, values);
            }
        };
        const refreshSite = async (id) => {
            const asked = this.model.root;
            try {
                if ("site_check" in asked.data) {
                    const [{ site_check }] = await orm.silent.read("launchplane.product", [id], ["site_check"]);
                    show(id, { site_check, site_unread: false });
                }
                if (this.model.root !== asked || this.buttonWorking) {
                    return;
                }
                if (document.querySelector(".o_dialog")) {
                    show(id, { site_now: false });
                    return;
                }
                await this.model.load({ context: { ...asked.context, site_reading: id } });
            } catch {
                show(id, { site_unread: _t("This page could not refresh. It keeps trying.") });
                return;
            }
            if (!("site_update" in this.model.root.data)) {
                return;
            }
            const { site_running, site_review, site_work } = this.model.root.data;
            const state = [site_running, site_review, site_work].join();
            update.state ??= state;
            if (update.id !== id || update.state !== state) {
                void lookForUpdate(id, state);
            } else if (Date.now() - update.at > LOOK_AGAIN_AFTER) {
                void lookForUpdate(id, state, update.values);
            }
            show(id, update.values);
        };
        const refresh = useDebounced(async () => {
            const record = this.model.root;
            if (document.hidden || this.buttonWorking) {
                return;
            }
            if (record.resModel === "launchplane.product") {
                await refreshSite(record.resId);
            } else if (!document.querySelector(".o_dialog") && (record.data["release_unsettled"] || ["waiting", "working"].includes(record.data["stands"]))) {
                await record.safeLoad().catch(() => {});
            }
        }, 150);
        this.reloadSite = refresh;
        useListener(document, "visibilitychange", refresh);
        let timer, unsubscribe;
        onMounted(() => {
            const { data, resId, resModel } = this.model.root;
            if (resModel === "launchplane.product") {
                if ("site_update" in data) {
                    void lookForUpdate(resId);
                }
                refresh();
            }
            unsubscribe = bus.subscribe("launchplane.progress", (ids) => {
                const record = this.model.root;
                const current = record.resModel === "launchplane.request" ? [record.resId] : record.data["site_updates"]?.resIds || [];
                if (current.some((id) => ids.includes(id))) {
                    refresh();
                }
            });
            // Catch a missed notification or a route change made outside Odoo.
            timer = setInterval(refresh, REFRESH_EVERY);
        });
        onWillDestroy(() => {
            unsubscribe?.();
            clearInterval(timer);
        });
    }
}

registry.category("actions").add("launchplane.recovery", recoveryAction);
registry.category("views").add("launchplane_work", { ...formView, Controller: WorkForm });
