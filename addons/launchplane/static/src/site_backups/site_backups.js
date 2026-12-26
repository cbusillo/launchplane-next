import { Component, onMounted, onWillDestroy, onWillStart, proxy, useProps } from "@odoo/owl";
import { ConfirmationDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardWidgetProps } from "@web/views/widgets/standard_widget_props";

const LOOK_EVERY = 10_000;
const UNREAD = _t("Launchplane couldn't read this site's backups. Reload this page to try again.");

class SiteBackups extends Component {
    static template = "launchplane.SiteBackups";
    props = useProps(standardWidgetProps);

    setup() {
        this.orm = useService("orm");
        this.actions = useService("action");
        this.dialogs = useService("dialog");
        this.state = proxy({ loading: true, rows: [], status: "", problem: "", opening: false, request: false, testing: "" });
        let timer;
        onWillStart(() => { void this.load(); });
        onMounted(() => {
            timer = setInterval(() => {
                if (this.state.opening && !document.hidden) {
                    void this.load();
                }
            }, LOOK_EVERY);
        });
        onWillDestroy(() => clearInterval(timer));
    }

    async load() {
        const id = this.props.record.resId;
        let answer;
        try {
            answer = await this.orm.silent.call("launchplane.product", "read_backups", [[id]]);
        } catch {
            answer = { problem: UNREAD };
        }
        if (id === this.props.record.resId) {
            Object.assign(this.state, { problem: "", loading: false }, answer);
        }
    }

    open(row) {
        this.dialogs.add(ConfirmationDialog, {
            title: _t("Open this backup in Testing?"),
            body: _t(
                "Testing will show the site as it was %s. Passwords are removed and some customer details may be hidden. This replaces what people entered in Testing. The live site stays as it is.",
                row.taken
            ),
            confirm: async () => {
                await this.orm.call("launchplane.product", "open_backup", [[this.props.record.resId], row.volume]);
                await this.load();
            },
            confirmLabel: _t("Open in Testing"),
            cancel: () => {},
            cancelLabel: _t("Cancel"),
        });
    }

    details() {
        return this.actions.doAction({
            type: "ir.actions.act_window",
            res_model: "launchplane.request",
            res_id: this.state.request,
            views: [[false, "form"]],
        });
    }
}

registry.category("view_widgets").add("launchplane_site_backups", { component: SiteBackups });
