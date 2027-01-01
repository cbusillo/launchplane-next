import { ChatWindow } from "@mail/core/common/chat_window";
import { Thread } from "@mail/core/common/thread";
import { DiscussContent } from "@mail/core/public_web/discuss_content";
import { Component, markup, onMounted, onWillDestroy, proxy, t, useOnChange, useProps } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { useService } from "@web/core/utils/hooks";
import { patch } from "@web/core/utils/patch";

const { DateTime } = luxon;
const FOLDED = '<div class="lp_formatted lp_update';

// One place above the box: a question that waits, or else what the seat did that nobody asked for.
export class SeatCard extends Component {
    static template = "launchplane.SeatCard";

    setup() {
        this.props = useProps({ channel: t.object(), openQuestions: t.function(), showsQuestions: t.boolean() });
        this.orm = useService("orm").silent;
        this.questions = useService("launchplane.seat_questions").of(this.props.channel.session_seat);
        this.state = proxy({ works: false, updates: [], isOpen: false, whole: {} });
        this.loads = 0;
        this.questions.load();
        this.load();
        const bus = useService("bus_service");
        let stop;
        const again = () => this.load();
        onMounted(() => {
            stop = bus.subscribe("launchplane.updates", ({ seat }) => seat === this.props.channel.session_seat && this.load());
            bus.addEventListener("BUS:RECONNECT", again);
        });
        onWillDestroy(() => {
            stop?.();
            bus.removeEventListener("BUS:RECONNECT", again);
        });
    }

    async load() {
        const load = ++this.loads;
        const found = await this.orm.call("discuss.channel", "seat_updates", [[this.props.channel.id]]);
        if (load === this.loads) {
            Object.assign(this.state, found);
            if (this.state.isOpen) {
                this.see();
            }
        }
    }

    get news() {
        return this.state.updates.filter((update) => !update.is_quiet);
    }

    get quiet() {
        return this.state.updates.length - this.news.length;
    }

    get unseen() {
        return this.news.filter((update) => update.is_new).length;
    }

    get questionsText() {
        return this.questions.waiting === 1 ? _t("1 question") : _t("%s questions", this.questions.waiting);
    }

    get quietText() {
        return this.quiet === 1 ? _t("and 1 check without news") : _t("and %s checks without news", this.quiet);
    }

    get shows() {
        if (this.props.showsQuestions && this.questions.waiting) {
            return "questions";
        }
        return this.news.length && (this.unseen || this.state.works || this.state.isOpen) ? "updates" : "";
    }

    time(update) {
        const at = DateTime.fromISO(update.at);
        return at.toLocaleString(at.hasSame(DateTime.now(), "day") ? DateTime.TIME_SIMPLE : { month: "short", day: "numeric" });
    }

    whole(update) {
        return markup(update.body);
    }

    toggle() {
        this.state.isOpen = !this.state.isOpen;
        if (this.state.isOpen) {
            this.see();
        } else {
            this.state.updates.forEach((update) => (update.is_new = false));
            this.state.whole = {};
        }
    }

    see() {
        return this.orm.call("discuss.channel", "see_seat_updates", [[this.props.channel.id], this.state.updates[0]?.id || 0]);
    }
}

// The messages stay where they are. Only the chat leaves them out, so search finds them and a jump there shows them.
patch(Thread.prototype, {
    setup() {
        super.setup(...arguments);
        useOnChange(
            () => [this.messageHighlight?.highlightedMessageId],
            (id) => id && (this.state.lookedFor = id)
        );
    },
    get orderedMessages() {
        const messages = super.orderedMessages;
        if (!this.props.thread.channel?.session_seat) {
            return messages;
        }
        return messages.filter((message) => message.id === this.state.lookedFor || !String(message.body || "").startsWith(FOLDED));
    },
});

Object.assign(DiscussContent.components, { SeatCard });
Object.assign(ChatWindow.components, { SeatCard });
