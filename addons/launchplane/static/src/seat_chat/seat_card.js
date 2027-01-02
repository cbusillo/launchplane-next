import { ChatWindow } from "@mail/core/common/chat_window";
import { DiscussContent } from "@mail/core/public_web/discuss_content";
import { Component, proxy, t, useOnChange, useProps } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { useService } from "@web/core/utils/hooks";
import { isFolded, UpdateList, useUpdates } from "./updates";

const { DateTime } = luxon;
const AT_ONCE = 50;

// One place above the box: a question that waits, or else what the seat did that nobody asked for.
export class SeatCard extends Component {
    static template = "launchplane.SeatCard";
    static components = { UpdateList };

    setup() {
        this.props = useProps({ channel: t.object(), openQuestions: t.function(), showsQuestions: t.boolean() });
        this.orm = useService("orm").silent;
        this.questions = useService("launchplane.seat_questions").of(this.props.channel.session_seat);
        this.state = proxy({ works: false, news: [], unseen: 0, more: false, quiet: 0, since: 0, openedSince: undefined });
        this.limit = AT_ONCE;
        this.loads = 0;
        this.questions.load();
        this.load();
        useUpdates(this.props.channel, () => this.load());
        useOnChange(
            () => [this.lastSaid, ...this.loaded],
            () => this.load()
        );
    }

    async load() {
        const load = ++this.loads;
        const found = await this.orm.call("discuss.channel", "seat_updates", [[this.props.channel.id], this.limit, this.loaded]);
        if (load === this.loads) {
            const { unread, ...state } = found;
            Object.assign(this.state, state);
            this.props.channel.unread_updates = unread;
            if (this.isOpen && this.state.unseen && this.shows === "updates") {
                this.see();
            }
        }
    }

    get loaded() {
        const ids = this.props.channel.thread?.messages.map(({ id }) => id) || [];
        return [Math.floor(ids[0] || 0), Math.ceil(ids.at(-1) || 0)];
    }

    get lastSaid() {
        return this.props.channel.thread?.messages.findLast((message) => !isFolded(message))?.id || 0;
    }

    // What is said folds everything before it, also while it's still on its way.
    get since() {
        return Math.max(this.state.since, this.lastSaid);
    }

    get news() {
        const { news } = this.state;
        return news.at(-1)?.id > this.since ? news : news.filter((update) => update.id > this.since);
    }

    // Opened for what came since then. What comes after the next message he hasn't opened.
    get isOpen() {
        return this.state.openedSince === this.since;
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
        return this.news.length && (this.state.unseen || this.state.works || this.isOpen) ? "updates" : "";
    }

    time(update) {
        const at = DateTime.fromISO(update.at);
        return at.toLocaleString(at.hasSame(DateTime.now(), "day") ? DateTime.TIME_SIMPLE : { month: "short", day: "numeric" });
    }

    showMore() {
        this.limit += AT_ONCE;
        return this.load();
    }

    toggle() {
        this.state.openedSince = this.isOpen ? undefined : this.since;
        if (this.isOpen) {
            this.see();
        } else {
            Object.assign(this.state, { unseen: 0 });
            this.limit = AT_ONCE;
            this.load();
        }
    }

    see() {
        return this.orm.call("discuss.channel", "see_seat_updates", [[this.props.channel.id], this.news.map(({ id }) => id)]);
    }
}

Object.assign(DiscussContent.components, { SeatCard });
Object.assign(ChatWindow.components, { SeatCard });
