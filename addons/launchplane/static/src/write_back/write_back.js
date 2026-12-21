import { Component, onWillDestroy, proxy, useProps } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardWidgetProps } from "@web/views/widgets/standard_widget_props";

// Odoo's form has no live update, so the page reads the question again while it is in view.
const REFRESH_INTERVAL = 5_000;

export class WriteBack extends Component {
    static template = "launchplane.WriteBack";
    props = useProps({ ...standardWidgetProps });

    setup() {
        this.orm = useService("orm");
        this.state = proxy({ text: "", sending: false });
        const timer = setInterval(() => {
            if (document.visibilityState === "visible" && !this.state.sending) {
                this.props.record.load();
            }
        }, REFRESH_INTERVAL);
        onWillDestroy(() => clearInterval(timer));
    }

    async send() {
        const { record } = this.props;
        this.state.sending = true;
        try {
            await this.orm.call(record.resModel, "action_write_back", [record.resId], { text: this.state.text });
            this.state.text = "";
            await record.load();
        } finally {
            this.state.sending = false;
        }
    }
}

registry.category("view_widgets").add("launchplane_write_back", { component: WriteBack });
