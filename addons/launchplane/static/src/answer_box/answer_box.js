import { Component, onWillDestroy, proxy, signal, t, useProps } from "@odoo/owl";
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
    props = useProps({ ...standardWidgetProps, part: t.string() });
    boxRef = signal.ref();

    setup() {
        this.orm = useService("orm");
        this.state = proxy({ drafts: {}, changing: {}, busy: false, settling: false });
        this.checking = false;
        this.newest = {};
        this.settleTimer = null;
        const resId = this.props.record.resId;
        if (this.props.part !== "answer") {
            return;
        }
        this.newestMessage().then((newest) => (this.newest[resId] ??= newest), () => {});
        const timer = setInterval(() => this.refresh(), REFRESH_INTERVAL);
        onWillDestroy(() => {
            clearInterval(timer);
            clearTimeout(this.settleTimer);
        });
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

    get answerId() {
        return this.data.current_id?.id || false;
    }

    // Change answer stays open only for the answer it was opened on; a new answer closes it.
    get changing() {
        return this.answerId !== false && this.state.changing[this.props.record.resId] === this.answerId;
    }

    set changing(value) {
        this.state.changing[this.props.record.resId] = value ? this.answerId : false;
    }

    async newestMessage() {
        const { record } = this.props;
        const [row] = await this.orm.read(record.resModel, [record.resId], ["message_ids"]);
        return Math.max(0, ...(row?.message_ids || []));
    }

    async refresh() {
        if (this.checking || this.state.busy || document.visibilityState !== "visible" || document.querySelector(".modal")) {
            return;
        }
        this.checking = true;
        const resId = this.props.record.resId;
        try {
            const newest = await this.newestMessage();
            if (this.state.busy || resId !== this.props.record.resId) {
                return;
            }
            if (resId in this.newest && newest !== this.newest[resId]) {
                await this.props.record.load();
                this.settle();
            }
            this.newest[resId] = newest;
        } catch {
            // The next check tries again; a dropped connection should not open an error dialog every few seconds.
        } finally {
            this.checking = false;
        }
    }

    settle() {
        clearTimeout(this.settleTimer);
        this.state.settling = true;
        this.settleTimer = setTimeout(() => (this.state.settling = false), SETTLE_TIME);
    }

    async run(method, kwargs = {}, done = () => {}) {
        const { record } = this.props;
        this.state.busy = true;
        try {
            await this.orm.call(record.resModel, method, [record.resId], kwargs);
            done();
            this.changing = false;
            await record.load();
            this.newest[record.resId] = await this.newestMessage();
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
        if (this.state.busy || !this.draft.trim()) {
            return;
        }
        const resId = this.props.record.resId;
        await this.run("action_write_back", { text: this.draft }, () => (this.state.drafts[resId] = ""));
        this.boxRef()?.focus();
    }

    // On a computer Enter sends and Shift+Enter starts a line; on a phone return starts a line.
    onKeydown(ev) {
        if (ev.key !== "Enter") {
            return;
        }
        ev.stopPropagation();
        const command = ev.metaKey || ev.ctrlKey;
        const touch = window.matchMedia("(pointer: coarse)").matches;
        if (ev.isComposing || ev.keyCode === 229 || (!command && (ev.shiftKey || touch))) {
            return;
        }
        ev.preventDefault();
        this.send();
    }
}

registry.category("view_widgets").add("launchplane_answer_box", {
    component: AnswerBox,
    extractProps: ({ attrs }) => ({ part: attrs.part }),
});
