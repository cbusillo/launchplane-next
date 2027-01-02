import { ChatWindow } from "@mail/core/common/chat_window";
import { Thread } from "@mail/core/common/thread";
import { DiscussContent } from "@mail/core/public_web/discuss_content";
import { Component, markup, onMounted, onWillDestroy, proxy, t, useOnChange, useProps } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { useService } from "@web/core/utils/hooks";
import { patch } from "@web/core/utils/patch";

const { DateTime } = luxon;
const AT_ONCE = 50;
const FOLDED = '<div class="lp_formatted lp_update';

// One place above the box: a question that waits, or else what the seat did that nobody asked for.
export class SeatCard extends Component {
    static template = "launchplane.SeatCard";

    setup() {
        this.props = useProps({ channel: t.object(), openQuestions: t.function(), showsQuestions: t.boolean() });
        this.orm = useService("orm").silent;
        this.questions = useService("launchplane.seat_questions").of(this.props.channel.session_seat);
        this.state = proxy({ works: false, news: [], unseen: 0, more: false, quiet: 0, isOpen: false, whole: {} });
        this.limit = AT_ONCE;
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
        const found = await this.orm.call("discuss.channel", "seat_updates", [[this.props.channel.id], this.limit]);
        if (load === this.loads) {
            Object.assign(this.state, found);
            // A picture may have arrived in one that stands open.
            Object.keys(this.state.whole).filter((id) => this.state.whole[id]).forEach((id) => this.read(Number(id)));
            if (this.state.isOpen && this.shows === "updates") {
                this.see();
            }
        }
    }

    get questionsText() {
        return this.questions.waiting === 1 ? _t("1 question") : _t("%s questions", this.questions.waiting);
    }

    get quietText() {
        return this.state.quiet === 1 ? _t("and 1 check without news") : _t("and %s checks without news", this.state.quiet);
    }

    get shows() {
        if (this.props.showsQuestions && this.questions.waiting) {
            return "questions";
        }
        return this.state.news.length && (this.state.unseen || this.state.works || this.state.isOpen) ? "updates" : "";
    }

    time(update) {
        const at = DateTime.fromISO(update.at);
        return at.toLocaleString(at.hasSame(DateTime.now(), "day") ? DateTime.TIME_SIMPLE : { month: "short", day: "numeric" });
    }

    async show(update) {
        if (this.state.whole[update.id]) {
            this.state.whole[update.id] = "";
        } else {
            await this.read(update.id);
        }
    }

    async read(id) {
        this.state.whole[id] = markup(await this.orm.call("discuss.channel", "read_seat_update", [[this.props.channel.id], id]));
    }

    showMore() {
        this.limit += AT_ONCE;
        return this.load();
    }

    toggle() {
        this.state.isOpen = !this.state.isOpen;
        if (this.state.isOpen) {
            this.see();
        } else {
            Object.assign(this.state, { unseen: 0, whole: {} });
            this.limit = AT_ONCE;
            this.load();
        }
    }

    see() {
        return this.orm.call("discuss.channel", "see_seat_updates", [[this.props.channel.id], this.state.news[0]?.id || 0]);
    }
}

function isFolded(message) {
    return String(message?.body || "").startsWith(FOLDED);
}

// The messages stay where they are. Only the chat leaves them out, so search finds them and a jump there shows them.
patch(Thread.prototype, {
    setup() {
        super.setup(...arguments);
        useOnChange(
            () => [this.messageHighlight?.highlightedMessageId],
            (id) => id && (this.state.lookedFor = id)
        );
        // Odoo draws a folded message as a small centered note. Once he opens it, it reads like any other of the seat's.
        useOnChange(
            () => [this.opened, this.opened?.message_type],
            (opened) => opened && (opened.message_type = "comment")
        );
        // Odoo loads on when an end of the chat comes into view. What is folded moves nothing, so that end just stays there.
        useOnChange(
            () => [this.props.thread.messages[0], this.loadOlderState.isVisible, this.props.thread.status],
            (first, isInView) => isInView && this.loadPast(first, "older")
        );
        useOnChange(
            () => [this.props.thread.messages.at(-1), this.loadNewerState.isVisible, this.props.thread.status],
            (last, isInView) => isInView && this.loadPast(last, "newer")
        );
    },
    loadPast(message, epoch) {
        if (this.props.thread.channel?.session_seat && isFolded(message) && this.shouldTriggerLoadOnVisible) {
            this.props.thread.fetchMoreMessages({ epoch, routeParams: this.messageFetchRouteParams });
        }
    },
    get opened() {
        const message = this.store["mail.message"].get(this.state.lookedFor);
        return this.props.thread.channel?.session_seat && isFolded(message) ? message : undefined;
    },
    get orderedMessages() {
        const messages = super.orderedMessages;
        if (!this.props.thread.channel?.session_seat) {
            return messages;
        }
        return messages.filter((message) => message.id === this.state.lookedFor || !isFolded(message));
    },
});

Object.assign(DiscussContent.components, { SeatCard });
Object.assign(ChatWindow.components, { SeatCard });
