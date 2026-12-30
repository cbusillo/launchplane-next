import { AnswerBox } from "@launchplane/answer_box/answer_box";
import { BusPlugin } from "@bus/services/bus_plugin";
import { ChatWindow } from "@mail/core/common/chat_window";
import { registerThreadAction } from "@mail/core/common/thread_actions";
import { Discuss } from "@mail/core/public_web/discuss_app/discuss_app";
import { DiscussApp } from "@mail/core/public_web/discuss_app/discuss_app_model";
import { DiscussContent } from "@mail/core/public_web/discuss_content";
import { ActionPanel } from "@mail/discuss/core/common/action_panel";
import { DiscussChannel } from "@mail/discuss/core/common/discuss_channel_model";
import { Component, markup, onMounted, onWillDestroy, proxy, t, useOnChange, usePlugin, useProps } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { useService } from "@web/core/utils/hooks";
import { patch } from "@web/core/utils/patch";

const ACTION = "launchplane-questions";
const CHAT_AND_QUESTIONS_WIDTH = 780;
const LINK = { fields: {} };
const SHOWN = {
    subject: {}, why: {}, brief: {}, choices: {}, answer: {}, withdrawn: {}, waiting_on: {},
    older_note: {}, current_id: LINK, reading_id: { fields: { display_name: {} } }, older_id: LINK, replaced_by_id: LINK,
    chat_message_id: LINK,
};
const lists = new Map();

class ChatQuestions {
    constructor(chat) {
        Object.assign(this, { chat, state: proxy({ rows: [], back: null }) });
    }

    get waiting() {
        return this.state.rows.filter((row) => row.waiting_on === "you").length;
    }

    // An answered question keeps its place until the panel opens again, so no button moves under a finger.
    async load({ fresh = false } = {}) {
        const kept = fresh ? [] : this.state.rows.map((row) => row.id);
        const domain = [["chat_id", "=", this.chat], "|", ["waiting_on", "=", "you"], ["id", "in", kept]];
        const found = await this.orm.webSearchRead("launchplane.question", domain, { specification: SHOWN, order: "id" });
        this.state.rows = found.records;
    }

    remember(thread) {
        const leadsBack = this.state.rows.some((row) => row.id === this.state.back?.from);
        const place = !leadsBack && thread.placeInView?.();
        if (place) {
            this.state.back = { place, from: null };
        }
    }

    showInChat(thread, row) {
        this.remember(thread);
        this.state.back = { place: this.state.back?.place, from: row.id };
        thread.highlightMessage = thread.store["mail.message"].insert({ id: row.chat_message_id.id });
    }

    goBack(thread) {
        const { place } = this.state.back;
        this.state.back = null;
        thread.returnTo?.(place);
    }

    recordOf(row) {
        return { resModel: "launchplane.question", resId: row.id, data: row, model: this, load: () => this.load() };
    }
}

function useChatQuestions(chat) {
    const orm = useService("orm").silent;
    if (!lists.has(chat)) {
        lists.set(chat, new ChatQuestions(chat));
    }
    const list = lists.get(chat);
    list.orm = orm;
    onWillDestroy(usePlugin(BusPlugin).subscribe("launchplane.questions", (change) => change.chat === chat && list.load()));
    return list;
}

// The chat is told of every change, so these buttons need not ask.
class ChatAnswerBox extends AnswerBox {
    setup() {
        super.setup();
        useOnChange(() => [this.data], () => this.settle(), { initialRun: false });
        onWillDestroy(() => (this.state.settling = false));
    }

    refresh() {}
}

class QuestionsPanel extends Component {
    static template = "launchplane.QuestionsPanel";
    static components = { ActionPanel, ChatAnswerBox };

    setup() {
        this.props = useProps({ channel: t.object(), close: t.function().optional() });
        this.list = useChatQuestions(this.props.channel.id);
        this.markup = markup;
        this.discuss = useService("mail.store").discuss;
        this.list.remember(this.props.channel.thread);
        this.list.load({ fresh: true });
    }

    get coversChat() {
        return Boolean(this.env.inChatWindow) || !this.discuss.fitsQuestions;
    }

    showInChat(row) {
        this.list.showInChat(this.props.channel.thread, row);
        if (this.coversChat) {
            this.props.close?.();
        }
    }
}

class QuestionsBar extends Component {
    static template = "launchplane.QuestionsBar";

    setup() {
        this.props = useProps({ channel: t.object(), open: t.function() });
        this.list = useChatQuestions(this.props.channel.id);
        this.list.load();
    }

    get label() {
        return this.list.waiting === 1 ? _t("1 question") : _t("%s questions", this.list.waiting);
    }
}

registerThreadAction(ACTION, {
    actionPanelComponent: QuestionsPanel,
    actionPanelComponentProps: ({ channel }) => ({ channel }),
    actionPanelOuterClass: "bg-inherit",
    badge: ({ channel }) => Boolean(lists.get(channel.id)?.waiting),
    badgeText: ({ channel }) => lists.get(channel.id)?.waiting || undefined,
    condition: ({ channel, owner }) => channel?.is_seat_chat && !owner.isDiscussSidebarChannelActions,
    icon: "help",
    name: _t("Questions"),
    sequence: 5,
    sequenceGroup: 10,
});

registerThreadAction("launchplane-chat-list", {
    condition: ({ channel, owner }) => channel?.is_seat_chat && owner.isDiscussContent && !owner.ui.isSmall,
    icon: ({ store }) => (store.discuss.showsChatList ? "left_panel_close" : "left_panel_open"),
    name: ({ store }) => (store.discuss.showsChatList ? _t("Hide chats") : _t("Show chats")),
    onSelected: ({ store }) => store.discuss.toggleChatList(),
    sequence: 1,
    sequenceGroup: 10,
});

patch(DiscussApp.prototype, {
    setup() {
        super.setup(...arguments);
        this.width = Infinity;
        this.hides_chat_list = this.localStorage(false);
        this.opensChatListAnyway = false;
    },
    get hasSeatChat() {
        return Boolean(this.thread?.channel?.is_seat_chat);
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

function openQuestions(owner) {
    owner.threadActions.actions.find((action) => action.id === ACTION)?.actionPanelOpen();
}

patch(DiscussChannel.prototype, {
    setup() {
        super.setup(...arguments);
        this.is_seat_chat = false;
    },
    get allowCalls() {
        return super.allowCalls && !this.is_seat_chat;
    },
});

Object.assign(DiscussContent.components, { QuestionsBar });
patch(DiscussContent.prototype, {
    setup() {
        super.setup(...arguments);
        useOnChange(
            () => [this.thread?.channel?.is_seat_chat && !this.ui.isSmall && this.thread.localId, this.store.discuss.fitsQuestions],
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

Object.assign(ChatWindow.components, { QuestionsBar });
patch(ChatWindow.prototype, {
    openQuestions() {
        openQuestions(this);
    },
});
