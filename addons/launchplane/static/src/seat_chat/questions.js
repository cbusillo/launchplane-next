import { AnswerBox, isPhone } from "@launchplane/answer_box/answer_box";
import { ChatWindow } from "@mail/core/common/chat_window";
import { Composer } from "@mail/core/common/composer";
import { registerThreadAction } from "@mail/core/common/thread_actions";
import { Discuss } from "@mail/core/public_web/discuss_app/discuss_app";
import { DiscussApp } from "@mail/core/public_web/discuss_app/discuss_app_model";
import { DiscussContent } from "@mail/core/public_web/discuss_content";
import { ActionPanel } from "@mail/discuss/core/common/action_panel";
import { DiscussChannel } from "@mail/discuss/core/common/discuss_channel_model";
import { Component, markRaw, markup, onMounted, onWillDestroy, proxy, t, useOnChange, useProps } from "@odoo/owl";
import { deserializeDateTime } from "@web/core/l10n/dates";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { patch } from "@web/core/utils/patch";

const ACTION = "launchplane-questions";
const CHAT_AND_QUESTIONS_WIDTH = 780;
const ALL_AT_ONCE = 20;
const REST_AFTER_A_SWITCH = 600;
const LINK = { fields: {} };
const SHOWN = {
    subject: {}, reason: {}, to_do: {}, brief: {}, choices: {}, answer: {}, withdrawn: {}, waiting_on: {},
    older_note: {}, current_id: { fields: { confirmed_at: {} } }, reading_id: { fields: { display_name: {} } }, older_id: LINK, replaced_by_id: LINK,
};

class SeatQuestions {
    constructor(orm, seat) {
        Object.assign(this, { orm, seat, loads: 0, histories: new Set(), state: proxy({ rows: [] }) });
    }

    get waiting() {
        return this.state.rows.filter((row) => row.waiting_on === "you").length;
    }

    // An answered question keeps its place until the panel opens again, so no button moves under a finger.
    async load({ fresh = false } = {}) {
        const kept = fresh ? [] : this.state.rows.map((row) => row.id);
        const domain = [["create_uid", "=", this.seat], "|", ["waiting_on", "=", "you"], ["id", "in", kept]];
        const load = ++this.loads;
        const found = await this.orm.webSearchRead("launchplane.question", domain, { specification: SHOWN, order: "id" });
        if (load === this.loads) {
            this.state.rows = found.records;
        }
        await Promise.all([...this.histories].map((history) => history.load()));
    }

    recordOf(row) {
        return { resModel: "launchplane.question", resId: row.id, data: row, model: this, load: () => this.load() };
    }
}

// Every question of a seat, for one open list. A question asked meanwhile would push the buttons down under a finger, so it
// shows only when All opens again.
class History {
    constructor(list) {
        Object.assign(this, { list, loads: 0, limit: ALL_AT_ONCE, state: proxy({ rows: null, hasMore: false }) });
    }

    async load() {
        const load = ++this.loads;
        const domain = [["create_uid", "=", this.list.seat], ...(this.upTo ? [["id", "<=", this.upTo]] : [])];
        const options = { specification: SHOWN, order: "id desc", limit: this.limit };
        const found = await this.list.orm.webSearchRead("launchplane.question", domain, options);
        if (load === this.loads) {
            this.upTo ||= found.records[0]?.id;
            Object.assign(this.state, { rows: found.records, hasMore: found.length > found.records.length });
        }
    }

    more() {
        this.limit += ALL_AT_ONCE;
        return this.load();
    }
}

class WaitingCounts {
    constructor(orm) {
        Object.assign(this, { orm, loads: 0, state: proxy({ bySeat: {} }) });
    }

    async load() {
        const load = ++this.loads;
        let groups;
        try {
            groups = await this.orm.formattedReadGroup("launchplane.question", [["waiting_on", "=", "you"]], ["create_uid"], ["__count"]);
        } catch (error) {
            this.loads = 0;
            throw error;
        }
        if (load === this.loads) {
            this.state.bySeat = Object.fromEntries(groups.map((group) => [group.create_uid[0], group.__count]));
        }
    }

    from(seats) {
        this.loads || this.load();
        return seats.reduce((sum, seat) => sum + (this.state.bySeat[seat] || 0), 0);
    }
}

const seats = new Map();
registry.category("services").add("launchplane.seat_questions", {
    dependencies: ["bus_service", "orm"],
    start(env, { bus_service: bus, orm }) {
        seats.clear();
        const counts = new WaitingCounts(orm.silent);
        // An answer may replace one that another seat's list shows.
        const load = (isMeant) => {
            [...seats.values()].filter(isMeant).forEach((list) => list.load());
            counts.loads && counts.load();
        };
        bus.subscribe("launchplane.questions", ({ seat }) => load((list) => list.seat === seat || list.histories.size));
        bus.addEventListener("BUS:RECONNECT", () => load(() => true));
        return {
            waitingFrom: (seats) => counts.from(seats),
            of(seat) {
                if (!seats.has(seat)) {
                    seats.set(seat, new SeatQuestions(orm.silent, seat));
                }
                return seats.get(seat);
            },
        };
    },
});

// The chat is told of every change, so these buttons need not ask.
class ChatAnswerBox extends AnswerBox {
    setup() {
        super.setup();
        useOnChange(() => [this.data], () => this.settle(), { initialRun: false });
        onWillDestroy(() => (this.state.settling = false));
    }

    refresh() {}

    get leadsToChat() {
        return false;
    }
}

class QuestionsOfChat extends Component {
    static template = "launchplane.QuestionsOfChat";
    static components = { ActionPanel, ChatAnswerBox };

    setup() {
        this.props = useProps({ channel: t.object(), close: t.function().optional() });
        this.list = useService("launchplane.seat_questions").of(this.props.channel.session_seat);
        this.orm = useService("orm");
        this.ui = useService("ui");
        this.notification = useService("notification");
        this.store = useService("mail.store");
        this.markup = markup;
        this.state = proxy({ history: null, settling: false });
        this.list.load({ fresh: true });
        useOnChange(() => [this.showsAll], () => this.settle(), { initialRun: false });
        onWillDestroy(() => {
            clearTimeout(this.timer);
            this.list.histories.delete(this.state.history);
        });
    }

    // Until its rows are here, All still shows the open ones.
    get showsAll() {
        return Boolean(this.state.history?.state.rows);
    }

    get rows() {
        return this.showsAll ? this.state.history.state.rows : this.list.state.rows;
    }

    get hasMore() {
        return this.showsAll && this.state.history.state.hasMore;
    }

    get rests() {
        return this.state.settling || (this.state.history && !this.showsAll);
    }

    get openText() {
        return this.list.waiting ? _t("Open %s", this.list.waiting) : _t("Open");
    }

    // Another question's buttons may now stand where a finger is on its way to.
    settle() {
        clearTimeout(this.timer);
        this.state.settling = true;
        this.timer = setTimeout(() => (this.state.settling = false), REST_AFTER_A_SWITCH);
    }

    async showAll() {
        if (this.state.history) {
            return;
        }
        const history = markRaw(new History(this.list));
        this.state.history = history;
        this.list.histories.add(history);
        try {
            await history.load();
        } catch (error) {
            this.showOpen();
            throw error;
        }
    }

    showOpen() {
        this.list.histories.delete(this.state.history);
        this.state.history = null;
        return this.list.load({ fresh: true });
    }

    async showInChat(row) {
        const found = await this.orm.call("launchplane.question", "find_in_chat", [[row.id]]);
        if (!found?.message) {
            this.notification.add(_t("The chat has nothing from that time."), { type: "info" });
            return;
        }
        if (this.ui.isSmall || !this.store.discuss.fitsQuestions) {
            this.props.close?.();
        }
        this.props.channel.thread.highlightMessage = found.message;
    }

    answeredOn(row) {
        const at = !row.reading_id && row.current_id?.confirmed_at;
        return at ? deserializeDateTime(at).toLocaleString({ month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "";
    }
}

// Odoo keeps one panel open from chat to chat, and each chat has its own list.
class QuestionsPanel extends Component {
    static template = "launchplane.QuestionsPanel";
    static components = { QuestionsOfChat };
    props = useProps({ channel: t.object(), close: t.function().optional() });
}

registerThreadAction(ACTION, {
    actionPanelComponent: QuestionsPanel,
    actionPanelComponentProps: ({ channel }) => ({ channel }),
    actionPanelOuterClass: "bg-inherit",
    badge: ({ channel }) => Boolean(seats.get(channel.session_seat)?.waiting),
    badgeText: ({ channel }) => seats.get(channel.session_seat)?.waiting || undefined,
    condition: ({ channel, owner }) => channel?.asksQuestions && !owner.isDiscussSidebarChannelActions,
    icon: "help",
    name: _t("Questions"),
    sequence: 5,
    sequenceGroup: 10,
});

registerThreadAction("launchplane-chat-list", {
    condition: ({ channel, owner }) => channel?.asksQuestions && owner.isDiscussContent && !owner.ui.isSmall,
    icon: ({ store }) => (store.discuss.showsChatList ? "left_panel_close" : "left_panel_open"),
    name: ({ store }) => (store.discuss.showsChatList ? _t("Hide chats") : _t("Show chats")),
    onSelected: ({ store }) => store.discuss.toggleChatList(),
    sequence: 1,
    sequenceGroup: 10,
});

// In a seat's chat, the chat and its questions come first. The list of chats folds away when there is no room for all three.
patch(DiscussApp.prototype, {
    setup() {
        super.setup(...arguments);
        this.width = Infinity;
        this.hides_chat_list = this.localStorage(false);
        this.opensChatListAnyway = false;
    },
    get hasSeatChat() {
        return Boolean(this.thread?.channel?.asksQuestions);
    },
    get fitsChatList() {
        return this.width - this.sidebarWidth >= CHAT_AND_QUESTIONS_WIDTH;
    },
    get showsChatList() {
        return !this.hasSeatChat || (this.fitsChatList ? !this.hides_chat_list : this.opensChatListAnyway);
    },
    get fitsQuestions() {
        return !this.hasSeatChat || this.width - (this.showsChatList ? this.sidebarWidth : 0) >= CHAT_AND_QUESTIONS_WIDTH;
    },
    toggleChatList() {
        if (this.fitsChatList) {
            this.hides_chat_list = !this.hides_chat_list;
        } else {
            this.opensChatListAnyway = !this.opensChatListAnyway;
        }
    },
    measure(width) {
        this.width = width;
        this.opensChatListAnyway &&= !this.fitsChatList;
    },
});

patch(Discuss.prototype, {
    setup() {
        super.setup();
        const observer = new ResizeObserver(([entry]) => this.store.discuss.measure(entry.contentRect.width));
        onMounted(() => observer.observe(this.root()));
        onWillDestroy(() => observer.disconnect());
    },
});

patch(DiscussChannel.prototype, {
    // The Director's own sessions ask in their chat, not with questions.
    get asksQuestions() {
        return Boolean(this.session_seat && !this.is_own_session);
    },
    get allowCalls() {
        return super.allowCalls && !this.session_seat;
    },
});

// Enter sends to a seat from a tablet too, as in the answer box.
patch(Composer.prototype, {
    onKeydown(ev) {
        if (this.props.composer.thread?.channel?.session_seat) {
            this.isMobileOS = isPhone();
        }
        return super.onKeydown(ev);
    },
});

function openQuestions(owner) {
    owner.threadActions.actions.find((action) => action.id === ACTION)?.actionPanelOpen();
}

patch(DiscussContent.prototype, {
    setup() {
        super.setup(...arguments);
        useOnChange(
            () => [this.thread?.channel?.asksQuestions && !this.ui.isSmall && this.thread.localId, this.store.discuss.fitsQuestions],
            (chat, fits) => chat && this.placeQuestions(fits)
        );
    },
    placeQuestions(fits) {
        const open = this.threadActions.activeAction;
        if (fits && !open) {
            openQuestions(this);
        } else if (!fits && open?.id === ACTION) {
            open.actionPanelClose();
        }
    },
    openQuestions() {
        openQuestions(this);
    },
});

patch(ChatWindow.prototype, {
    openQuestions() {
        openQuestions(this);
    },
});
