import { Component, useProps, xml } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { dateTimeField } from "@web/views/fields/datetime/datetime_field";
import { formatDateTime } from "@web/views/fields/formatters";
import { standardFieldProps } from "@web/views/fields/standard_field_props";

class TimeOrDate extends Component {
    static template = xml`<span t-out="this.text"/>`;
    props = useProps(standardFieldProps);

    get text() {
        const at = this.props.record.data[this.props.name];
        const now = luxon.DateTime.now();
        const isUnderADayOld = at > now.minus({ hours: 24 });
        const text = formatDateTime(at, { showTime: isUnderADayOld, showDate: !isUnderADayOld });
        return isUnderADayOld && at < now.startOf("day") ? `Yesterday, ${text}` : text;
    }
}

registry.category("fields").add("launchplane_time_or_date", {
    component: TimeOrDate,
    supportedTypes: ["datetime"],
    listViewWidth: dateTimeField.listViewWidth,
});
