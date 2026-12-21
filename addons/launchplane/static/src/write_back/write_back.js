import { Component, onWillDestroy, proxy, signal, useProps } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardWidgetProps } from "@web/views/widgets/standard_widget_props";

// Odoo's form has no live update, so the page checks for new messages while it is in view.
const REFRESH_INTERVAL = 5_000;
// A change can move the answer buttons; they ignore taps until the page has settled.
const SETTLE_TIME = 1_500;

export class WriteBack extends Component {
    static template = "launchplane.WriteBack";
    props = useProps({ ...standardWidgetProps });
    rootRef = signal.ref();

    setup() {
        this.orm = useService("orm");
        this.state = proxy({ drafts: {}, sending: false });
        this.checking = false;
        this.newest = null;
        this.newestMessage().then((newest) => (this.newest ??= newest), () => {});
        const timer = setInterval(() => this.refresh(), REFRESH_INTERVAL);
        onWillDestroy(() => clearInterval(timer));
    }

    get draft() {
        return this.state.drafts[this.props.record.resId] || "";
    }

    set draft(text) {
        this.state.drafts[this.props.record.resId] = text;
    }

    async newestMessage() {
        const { record } = this.props;
        const [row] = await this.orm.read(record.resModel, [record.resId], ["message_ids"]);
        return `${record.resId}:${Math.max(0, ...(row?.message_ids || []))}`;
    }

    async refresh() {
        if (this.checking || this.state.sending || document.visibilityState !== "visible" || document.querySelector(".modal")) {
            return;
        }
        this.checking = true;
        try {
            const newest = await this.newestMessage();
            if (this.newest !== null && newest !== this.newest) {
                this.settle();
                await this.props.record.load();
            }
            this.newest = newest;
        } catch {
            // The next check tries again; a dropped connection should not open an error dialog every few seconds.
        } finally {
            this.checking = false;
        }
    }

    settle() {
        const sheet = this.rootRef()?.closest(".o_form_sheet");
        sheet?.classList.add("lp_settling");
        setTimeout(() => sheet?.classList.remove("lp_settling"), SETTLE_TIME);
    }

    async send() {
        const { record } = this.props;
        this.state.sending = true;
        try {
            await this.orm.call(record.resModel, "action_write_back", [record.resId], { text: this.draft });
            this.draft = "";
            await record.load();
            this.newest = await this.newestMessage();
        } finally {
            this.state.sending = false;
        }
    }
}

registry.category("view_widgets").add("launchplane_write_back", { component: WriteBack });
