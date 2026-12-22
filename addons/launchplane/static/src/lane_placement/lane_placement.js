import { Component, onWillStart, useState } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardWidgetProps } from "@web/views/widgets/standard_widget_props";

class LanePlacement extends Component {
    static template = "launchplane.LanePlacement";
    static props = standardWidgetProps;

    setup() {
        this.orm = useService("orm");
        this.notification = useService("notification");
        this.state = useState({ lane: "testing", host: "", hosts: [], busy: false });
        onWillStart(async () => {
            this.state.hosts = await this.orm.searchRead("launchplane.host", [], ["name"]);
        });
    }

    async assign() {
        this.state.busy = true;
        try {
            await this.orm.call("launchplane.product", "assign_lane_host", [
                [this.props.record.resId], this.state.lane.trim(), this.state.host,
            ]);
            this.notification.add(_t("Lane host assigned."), { type: "success" });
        } finally {
            this.state.busy = false;
        }
    }
}

registry.category("view_widgets").add("launchplane_lane_placement", { component: LanePlacement });
