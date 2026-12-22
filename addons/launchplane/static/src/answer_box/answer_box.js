import { Component, onWillDestroy, proxy, useProps } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardWidgetProps } from "@web/views/widgets/standard_widget_props";

// Odoo's form has no live update, so the page checks for new messages while it is in view.
const REFRESH_INTERVAL = 5_000;
// A change can move the buttons; they ignore taps until the page has settled.
const SETTLE_TIME = 1_500;

// Holds the answer and the box to write back. A native form cannot keep "Change answer" open
// without storing a status, and it saves the record before a button runs, which the Director cannot do.
export class AnswerBox extends Component {
    static template = "launchplane.AnswerBox";
    props = useProps({ ...standardWidgetProps });

    setup() {
        this.orm = useService("orm");
        this.state = proxy({ drafts: {}, changing: {}, busy: false, settling: false });
        this.checking = false;
        this.newest = null;
        this.newestMessage().then((newest) => (this.newest ??= newest), () => {});
        const timer = setInterval(() => this.refresh(), REFRESH_INTERVAL);
        onWillDestroy(() => clearInterval(timer));
    }

    get data() {
        return this.props.record.data;
    }

    get locked() {
        return this.state.busy || this.state.settling;
    }

    get draft() {
        return this.state.drafts[this.props.record.resId] || "";
    }

    set draft(text) {
        this.state.drafts[this.props.record.resId] = text;
    }

    get changing() {
        return Boolean(this.state.changing[this.props.record.resId]);
    }

    set changing(value) {
        this.state.changing[this.props.record.resId] = value;
    }

    async newestMessage() {
        const { record } = this.props;
        const [row] = await this.orm.read(record.resModel, [record.resId], ["message_ids"]);
        return `${record.resId}:${Math.max(0, ...(row?.message_ids || []))}`;
    }

    async refresh() {
        if (this.checking || this.state.busy || document.visibilityState !== "visible" || document.querySelector(".modal")) {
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
        this.state.settling = true;
        setTimeout(() => (this.state.settling = false), SETTLE_TIME);
    }

    async run(method, kwargs = {}) {
        const { record } = this.props;
        this.state.busy = true;
        try {
            await this.orm.call(record.resModel, method, [record.resId], kwargs);
            this.changing = false;
            await record.load();
            this.newest = await this.newestMessage();
        } finally {
            this.state.busy = false;
        }
    }

    get choices() {
        const choices = (this.data.choices || []).map((choice, position) => ({ ...choice, position }));
        return choices.sort((first, second) => Number(second.recommended === true) - Number(first.recommended === true));
    }

    choose(method, kwargs = {}) {
        const context = {
            current_id: this.data.current_id?.id || false,
            reading_id: this.data.reading_id?.id || false,
            changing: this.changing,
        };
        return this.run(method, { ...kwargs, context });
    }

    async send() {
        await this.run("action_write_back", { text: this.draft });
        this.draft = "";
    }
}

registry.category("view_widgets").add("launchplane_answer_box", { component: AnswerBox });
