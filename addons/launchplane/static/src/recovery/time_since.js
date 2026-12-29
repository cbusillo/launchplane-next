import { Component, onWillDestroy, signal, useProps, xml } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { standardFieldProps } from "@web/views/fields/standard_field_props";

// Odoo's own durations stop at the minute and don't tick.
class TimeSince extends Component {
    static template = xml`<span t-out="this.text"/>`;
    props = useProps(standardFieldProps);
    now = signal(Date.now());

    setup() {
        const timer = setInterval(() => this.now.set(Date.now()), 1_000);
        onWillDestroy(() => clearInterval(timer));
    }

    get text() {
        const since = this.props.record.data[this.props.name];
        const seconds = since ? Math.max(0, Math.floor((this.now() - since.toMillis()) / 1_000)) : 0;
        const minutes = Math.floor(seconds / 60);
        const rest = `${seconds % 60} s`;
        return minutes ? `${minutes} min ${rest}` : rest;
    }
}

registry.category("fields").add("launchplane_time_since", { component: TimeSince, supportedTypes: ["datetime"] });
