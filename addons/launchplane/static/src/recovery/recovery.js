import { Component, onMounted, onWillDestroy, signal, t, useListener, usePlugin, useProps } from "@odoo/owl";
import { BusPlugin } from "@bus/services/bus_plugin";
import { AlertDialog, ConfirmationDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { Dialog } from "@web/core/dialog/dialog";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useBus, useService } from "@web/core/utils/hooks";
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

    function showError(message, code) {
        const title = code === "cancel_too_late"
            ? _t("Too late")
            : params.decision === "stop" ? _t("Couldn't stop") : _t("Couldn't start");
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
            showError(_t("No answer. Try again."));
            return false;
        }
        if (!reply.ok) {
            showError(
                result.error || _t("Refused. Reload the page."),
                result.code,
            );
            return result.code === "cancel_too_late";
        }
        void actions.doAction("soft_reload");
        return true;
    }

    if (params.decision === "hotfix") {
        const live = params.live ? _t("Replaces the %s.", params.live) : params.maintenance ? "" : _t("Live version unknown.");
        dialogs.add(HotfixDialog, {
            title: _t("Start hotfix?"),
            body: [_t("Puts the %s live before the Client approves it.", params.target), live, params.offline].filter(Boolean).join(" "),
            held: Boolean(params["hold_revision"]),
            submit,
        });
    } else if (params.decision === "rollback") {
        const data = params.copy_data ? _t("Today's data stays.") : "";
        dialogs.add(ConfirmationDialog, {
            title: _t("Go back to the %s?", params.target),
            body: [_t("Replaces the %s.", params.live), data, params.offline].filter(Boolean).join(" "),
            confirm: submit,
            confirmLabel: _t("Go back"),
            cancel: () => {},
            cancelLabel: cancel,
        });
    } else if (params.decision === "retry") {
        dialogs.add(ConfirmationDialog, {
            title: _t("Try %s again?", params.target),
            body: _t("Checks %s again. Today's data stays.", params.target),
            confirm: submit,
            confirmLabel: _t("Try again"),
            cancel: () => {},
            cancelLabel: cancel,
        });
    } else {
        dialogs.add(ConfirmationDialog, {
            title: _t("Stop going back to the %s?", params.target),
            body: _t("If it isn't too late, the current version stays."),
            confirm: submit,
            confirmLabel: _t("Stop"),
            cancel: () => {},
            cancelLabel: _t("Keep going"),
        });
    }
}

const REFRESH_EVERY = 30_000;
const LOOK_AGAIN_AFTER = 30 * 60_000;
const ANSWER_KEPT = 5 * 60_000;

function siteState({ site_running, site_review, site_work }) {
    return [site_running, site_review, site_work].join();
}

class WorkForm extends FormController {
    // GitHub allows few reads an hour, so opening a site again uses the answer it just gave.
    static updates = new Map();

    async onPagerUpdate(params) {
        this.buttonWorking = false;
        await super.onPagerUpdate(params);
        this.reloadSite();
    }

    show(id, values) {
        const record = this.model.root;
        if (record.resId === id && Object.keys(values).every((name) => name in record.data)) {
            record._applyValues(values);
        }
    }

    // Closing a window makes Odoo read the form again, without the answer about a new version.
    async onRootLoaded() {
        await super.onRootLoaded();
        const { resId, data } = this.model.root;
        const known = WorkForm.updates.get(resId);
        if (known?.state === siteState(data)) {
            this.show(resId, known.values);
        }
    }

    // Home keeps closed rows loaded. They ask no server until they open.
    get isShown() {
        return !document.hidden && Boolean(this.rootRef()?.checkVisibility());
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
        this.env.siteChanged?.();
    }

    setup() {
        super.setup();
        if (this.props.resModel === "launchplane.product" && !(this.props.resIds?.length > 1)) {
            // noinspection JSCheckFunctionSignatures
            usePager(() => null);
        }
        // Rereading on its own must not flash Odoo's Loading sign.
        this.model.orm = this.model.orm.silent;
        const bus = usePlugin(BusPlugin);
        const orm = useService("orm");
        const show = this.show.bind(this);
        const { updates } = WorkForm;
        const askForUpdate = async (id) => {
            try {
                const [{ site_update, site_update_seen, site_update_request }] = await orm.silent.read(
                    "launchplane.product", [id], ["site_update", "site_update_seen", "site_update_request"],
                    { context: { site_update_reading: id } },
                );
                return { site_update, site_update_seen, site_update_request };
            } catch {
                return { site_update: _t("Can't check for a new version."), site_update_seen: false, site_update_request: 0 };
            }
        };
        const showUpdate = async (id) => {
            const asked = updates.get(id);
            show(id, asked.values);
            asked.values = await asked.answer;
            if (updates.get(id) === asked) {
                show(id, asked.values);
            }
        };
        const lookForUpdate = (id, state = null, values = {}) => {
            updates.set(id, { state, at: Date.now(), values, answer: askForUpdate(id) });
            return showUpdate(id);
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
                show(id, { site_unread: _t("Couldn't refresh. Retrying.") });
                return;
            }
            if (!("site_update" in this.model.root.data)) {
                return;
            }
            const state = siteState(this.model.root.data);
            const update = updates.get(id) || { state: "" };
            update.state ??= state;
            if (update.state !== state) {
                void lookForUpdate(id, state);
            } else if (Date.now() - update.at > LOOK_AGAIN_AFTER) {
                void lookForUpdate(id, state, update.values);
            }
            show(id, update.values);
        };
        const refresh = useDebounced(async () => {
            const record = this.model.root;
            if (!this.isShown || this.buttonWorking) {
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
        const openSite = () => {
            const { data, resId, resModel } = this.model.root;
            if (resModel === "launchplane.product" && this.isShown) {
                if ("site_update" in data) {
                    void (Date.now() - updates.get(resId)?.at < ANSWER_KEPT ? showUpdate(resId) : lookForUpdate(resId));
                }
                refresh();
            }
        };
        useBus(this.env.bus, "LAUNCHPLANE:SITE-SHOWN", ({ detail }) => detail === this.model.root.resId && openSite());
        let timer, unsubscribe;
        onMounted(() => {
            openSite();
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
