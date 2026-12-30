import { Component, useProps, xml } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { dateField } from "@web/views/fields/datetime/datetime_field";
import { formatDateTime } from "@web/views/fields/formatters";
import { standardFieldProps } from "@web/views/fields/standard_field_props";

class TimeOrDate extends Component {
    static template = xml`<span t-out="this.text"/>`;
    props = useProps(standardFieldProps);

    get text() {
        const at = this.props.record.data[this.props.name];
        const isUnderADayOld = at > luxon.DateTime.now().minus({ hours: 24 });
        return formatDateTime(at, { showTime: isUnderADayOld, showDate: !isUnderADayOld });
    }
}

registry.category("fields").add("launchplane_time_or_date", {
    component: TimeOrDate,
    supportedTypes: ["datetime"],
    listViewWidth: dateField.listViewWidth,
});
