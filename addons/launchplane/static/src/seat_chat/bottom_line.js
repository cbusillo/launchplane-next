import { ChatWindow } from "@mail/core/common/chat_window";
import { DiscussContent } from "@mail/core/public_web/discuss_content";
import { Component, onMounted, onWillDestroy, t, useOnChange, useProps } from "@odoo/owl";
import { browser } from "@web/core/browser/browser";
import { _t } from "@web/core/l10n/translation";
import { useService } from "@web/core/utils/hooks";
import { useSeatNews } from "./updates";

const { DateTime } = luxon;
const EVERY_MINUTE = 60_000;

// Always there above the box: whether the seat works, and how many questions wait for him.
export class BottomLine extends Component {
    static template = "launchplane.BottomLine";

    setup() {
        this.props = useProps({ channel: t.object(), openQuestions: t.function() });
        this.orm = useService("orm").silent;
        this.questions = useService("launchplane.seat_questions").of(this.props.channel.session_seat);
        this.loads = 0;
        this.questions.load();
        this.load();
        useSeatNews(this.props.channel, () => this.load());
        // A session that is lost tells nobody.
        let again;
        onMounted(() => (again = browser.setInterval(() => this.load(), EVERY_MINUTE)));
        onWillDestroy(() => browser.clearInterval(again));
        useOnChange(
            () => this.loaded,
            () => this.load()
        );
    }

    get loaded() {
        const { thread } = this.props.channel;
        const ids = thread?.messages.map(({ id }) => id) || [];
        // Once all of it is loaded, also what was written before the first message.
        return [thread?.loadOlder ? Math.floor(ids[0] || 0) : 0, Math.ceil(ids.at(-1) || 0)];
    }

    async load() {
        const load = ++this.loads;
        const found = await this.orm.call("discuss.channel", "seat_state", [[this.props.channel.id], ...this.loaded]);
        if (load === this.loads) {
            this.props.channel.seat_state = found;
        }
    }

    get works() {
        return this.props.channel.seat_state?.state === "works";
    }

    get stateText() {
        const { state, since } = this.props.channel.seat_state || {};
        if (!state || state === "works") {
            return state ? _t("Working") : "";
        }
        if (!since) {
            return state === "idle" ? _t("Idle") : _t("Not connected");
        }
        const at = DateTime.fromISO(since);
        const day = at.hasSame(DateTime.now(), "day") ? {} : { month: "short", day: "numeric" };
        const time = at.toLocaleString({ ...day, hour: "numeric", minute: "2-digit" });
        return state === "idle" ? _t("Idle since %s", time) : _t("Not connected since %s", time);
    }

    get prompts() {
        return this.props.channel.seat_state?.prompts || [];
    }

    get promptsText() {
        return this.prompts.length === 1 ? _t("1 prompt for you") : _t("%s prompts for you", this.prompts.length);
    }

    // Nothing is said about questions until Launchplane has told which ones wait.
    get needsNothing() {
        const knows = Boolean(this.props.channel.seat_state?.state) && this.questions.state.isLoaded;
        return knows && !this.questions.waiting && !this.prompts.length;
    }

    showPrompt() {
        this.props.channel.thread.highlightMessage = this.prompts[0];
    }

    get questionsText() {
        const { waiting } = this.questions;
        return waiting === 1 ? _t("1 question for you") : _t("%s questions for you", waiting);
    }
}

Object.assign(DiscussContent.components, { BottomLine });
Object.assign(ChatWindow.components, { BottomLine });
