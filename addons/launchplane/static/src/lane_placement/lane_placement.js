import { Component, onWillStart, proxy, useProps } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardWidgetProps } from "@web/views/widgets/standard_widget_props";

class LanePlacement extends Component {
    static template = "launchplane.LanePlacement";
    props = useProps(standardWidgetProps);

    setup() {
        this.orm = useService("orm");
        this.state = proxy({ lane: "testing", host: "", hosts: [], busy: false, assigned: "" });
        onWillStart(async () => {
            this.state.hosts = await this.orm.searchRead("launchplane.host", [], ["name"]);
        });
    }

    async assign() {
        this.state.busy = true;
        this.state.assigned = "";
        try {
            if (!(await this.props.record.save())) {
                return;
            }
            await this.orm.call("launchplane.product", "assign_lane_host", [
                [this.props.record.resId], this.state.lane.trim(), this.state.host,
            ]);
            await this.props.record.load();
            this.state.assigned = this.state.lane.trim() + " → " + this.state.host;
        } finally {
            this.state.busy = false;
        }
    }
}

registry.category("view_widgets").add("launchplane_lane_placement", { component: LanePlacement });
