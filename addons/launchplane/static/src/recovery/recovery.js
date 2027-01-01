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
import { useKeepDraft } from "../answer_box/keep_draft";

class HotfixDialog extends Component {
    static template = "launchplane.HotfixDialog";
    static components = { Dialog };
    props = useProps({ title: t.string(), body: t.string(), held: t.boolean(), submit: t.function(), close: t.function() });
    reason = signal("");
    busy = signal(false);

    setup() {
        useKeepDraft(() => Boolean(this.reason().trim()));
    }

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

    if (params.decision === "hotfix" && params.again) {
        const held = params["hold_revision"] ? _t("Updates are paused. This one goes anyway.") : "";
        const what = params["approved"]
            ? _t("Puts the %s live. Today's data stays.", params.target)
            : _t("Puts the %s live before the Client approves it. Today's data stays.", params.target);
        dialogs.add(ConfirmationDialog, {
            title: _t("Try this update again?"),
            body: [held, what].filter(Boolean).join(" "),
            confirm: () => submit(params.again),
            confirmLabel: _t("Try again"),
            cancel: () => {},
            cancelLabel: cancel,
        });
    } else if (params.decision === "hotfix") {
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
// Just under four refreshes, so the fourth one reads again.
const READ_CHANGES_EVERY = 3.5 * REFRESH_EVERY;
const RELEASE_FIELDS = ["site_release", "site_release_line", "site_release_kept", "site_release_changes", "site_release_request", "site_release_cancel", "site_release_time", "site_release_state", "site_release_busy", "site_release_first", "site_step", "site_step_times", "site_step_now", "site_step_request", "site_offline_since"];

function siteState({ site_running, site_review, site_work }) {
    return [site_running, site_review, site_work].join();
}

class WorkForm extends FormController {
    async onRootLoaded() {
        await super.onRootLoaded();
        this.keepUpdate?.();
    }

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
            const asked = { id, state, hold: this.model.root.data["site_testing_hold"], at: Date.now(), values: shown };
            update = asked;
            let values;
            try {
                [values] = await orm.silent.read("launchplane.product", [id], ["site_update", "site_update_seen", "site_update_again", "site_update_left", "site_update_request", "site_update_check"], {
                    context: { site_update_reading: id },
                });
            } catch {
                values = { site_update: _t("Can't check for a new version."), site_update_seen: false, site_update_again: false, site_update_left: false, site_update_request: 0, site_update_check: false };
            }
            if (update === asked) {
                delete values.id;
                asked.values = values;
                show(id, values);
            }
        };
        let changes = {};
        const lookForChanges = async (id) => {
            const same = changes.id === id;
            const { site_changes } = this.model.root.data;
            // A reading drops a merged change, so it waits while a window or a button is still working on one.
            const working = this.buttonWorking || document.querySelector(".o_dialog");
            if (!site_changes || working || (same && (changes.reading || Date.now() - changes.at < READ_CHANGES_EVERY))) {
                return;
            }
            const asked = { id, at: Date.now(), note: same ? changes.note : null, reading: true };
            changes = asked;
            try {
                asked.note = await orm.silent.call("launchplane.product", "read_changes", [[id]]);
            } catch {
                asked.note = _t("Couldn't read the changes. Trying again.");
            }
            asked.reading = false;
            if (changes === asked) {
                refresh();
            }
        };
        let releaseReads = 0;
        let closing;
        // While a window is open the box and the list hold still. Both are read again as soon as it closes.
        const waitForWindow = () => {
            if (!document.querySelector(".o_dialog")) {
                return false;
            }
            clearTimeout(closing);
            closing = setTimeout(() => waitForWindow() || refresh(), 250);
            return true;
        };
        // The list keeps to the box's reading. After a new step only the servers can say which version is running.
        const showStep = (id, release) => {
            const { site_now, site_release_line, site_release_request, site_running, site_step, site_updates } = this.model.root.data;
            const rows = site_updates?.records || [];
            const showState = (number, site_state) => rows.find((row) => row.resId === number)?._applyValues({ site_state });
            if (release.site_release_request === site_release_request && (release.site_release_line !== site_release_line || release.site_step !== site_step)) {
                showState(site_running, false);
                show(id, { site_running: 0, site_live: "" });
            }
            if (!release.site_release_busy && site_now === "Updating") {
                show(id, { site_now: false });
            }
            showState(release.site_release_request, release.site_release_state);
        };
        // The records answer first. The rest of the page waits for the servers.
        const showRelease = async (id) => {
            if (!RELEASE_FIELDS.every((name) => name in this.model.root.data)) {
                return;
            }
            const reading = ++releaseReads;
            const [release] = await orm.silent.read("launchplane.product", [id], RELEASE_FIELDS);
            if (reading !== releaseReads || waitForWindow()) {
                return;
            }
            delete release.id;
            // Only a fresh reading of the server can say which version still runs.
            release.site_release_kept = false;
            const { site_release_request, site_release_busy } = this.model.root.data;
            showStep(id, release);
            // The other lines still tell the last step. The servers answer for them next.
            if (release.site_release_request !== site_release_request || release.site_release_busy !== site_release_busy) {
                update = {};
                show(id, { site_update: "", site_update_seen: false, site_update_again: false, site_update_left: false, site_update_request: 0, site_update_check: false });
                show(id, { site_progress: "" });
            }
            show(id, release);
        };
        // Closing a window makes Odoo read the form again, without the answer about a new version.
        this.keepUpdate = () => {
            const { data, resId } = this.model.root;
            if (update.id === resId && update.hold === data["site_testing_hold"] && (update.state === null || update.state === siteState(data))) {
                show(resId, update.values);
            }
            if (changes.id === resId && changes.note !== null) {
                const none = data["site_changes"]?.records.length ? "" : _t("No open changes");
                show(resId, { site_changes_note: changes.note || none });
            }
        };
        // A reload would send someone reading older rows back to the first page.
        const keepUptimePage = async (shown) => {
            if (shown?.offset || shown?.orderBy.length) {
                await this.model.root.data["site_uptime"].load({ offset: shown.offset, orderBy: shown.orderBy });
            }
        };
        const refreshSite = async (id) => {
            const asked = this.model.root;
            void lookForChanges(id);
            try {
                if ("site_check" in asked.data) {
                    const [{ site_check }] = await orm.silent.read("launchplane.product", [id], ["site_check"]);
                    show(id, { site_check, site_unread: false });
                }
                if (this.model.root !== asked || this.buttonWorking) {
                    return;
                }
                if (waitForWindow()) {
                    show(id, { site_now: false });
                    return;
                }
                const reading = ++releaseReads;
                await this.model.load({ context: { ...asked.context, site_reading: id } });
                await keepUptimePage(asked.data["site_uptime"]);
                if (reading !== releaseReads) {
                    void showRelease(id).catch(() => {});
                }
            } catch {
                show(id, { site_unread: _t("Couldn't refresh. Retrying.") });
                return;
            }
            if (!("site_update" in this.model.root.data)) {
                return;
            }
            const state = siteState(this.model.root.data);
            update.state ??= state;
            if (update.id !== id || update.state !== state || update.hold !== this.model.root.data["site_testing_hold"]) {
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
        // An answer from a Client starts a request this page has not seen.
        const followRelease = (ids, { orAnother = false } = {}) => {
            const { data, resId, resModel } = this.model.root;
            const shown = [data["site_release_request"], data["site_step_request"]].some((id) => ids.includes(id));
            if (resModel === "launchplane.product" && !document.hidden && (shown || (orAnother && data["site_release_busy"]))) {
                void showRelease(resId).catch(() => {});
            }
        };
        let timer, unsubscribe, unsubscribeSteps;
        onMounted(() => {
            const { data, resId, resModel } = this.model.root;
            if (resModel === "launchplane.product") {
                if ("site_update" in data) {
                    void lookForUpdate(resId);
                }
                refresh();
            }
            unsubscribeSteps = bus.subscribe("launchplane.step", (ids) => followRelease(ids));
            unsubscribe = bus.subscribe("launchplane.progress", (ids) => {
                const record = this.model.root;
                const { data, resId } = record;
                const site = record.resModel === "launchplane.product";
                followRelease(ids, { orAnother: true });
                const current = site ? [...(data["site_updates"]?.resIds || []), data["site_release_request"]] : [resId];
                if (current.some((id) => ids.includes(id))) {
                    refresh();
                }
            });
            // Catch a missed notification or a route change made outside Odoo.
            timer = setInterval(refresh, REFRESH_EVERY);
        });
        onWillDestroy(() => {
            unsubscribe?.();
            unsubscribeSteps?.();
            clearTimeout(closing);
            clearInterval(timer);
        });
    }
}

registry.category("actions").add("launchplane.recovery", recoveryAction);
registry.category("views").add("launchplane_work", { ...formView, Controller: WorkForm });
