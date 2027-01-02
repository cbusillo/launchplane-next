import { Thread } from "@mail/core/common/thread";
import { Component, markup, onMounted, onWillDestroy, proxy, t, useOnChange, useProps } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { useService } from "@web/core/utils/hooks";
import { patch } from "@web/core/utils/patch";

const { DateTime, Interval } = luxon;
const FOLDED = '<div class="lp_formatted lp_update';
const QUIET = `${FOLDED} lp_quiet`;
const DAY_AND_TIME = { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" };

const startsWith = (message, start) => String(message?.body || "").startsWith(start);
export const isFolded = (message) => startsWith(message, FOLDED);

// Runs again whenever something about this seat's updates may have changed.
export function useUpdates(channel, again) {
    const bus = useService("bus_service");
    let stop;
    onMounted(() => {
        stop = bus.subscribe("launchplane.updates", ({ seat }) => seat === channel.session_seat && again());
        bus.addEventListener("BUS:RECONNECT", again);
    });
    onWillDestroy(() => {
        stop?.();
        bus.removeEventListener("BUS:RECONNECT", again);
    });
}

export class UpdateList extends Component {
    static template = "launchplane.UpdateList";

    setup() {
        this.props = useProps({ channel: t.object(), updates: t.array(), showsDay: t.boolean() });
        this.orm = useService("orm").silent;
        this.state = proxy({ whole: {} });
        this.wasNew = new Set();
        // A picture may have arrived in one that stands open.
        useOnChange(
            () => [this.props.updates],
            () => Object.keys(this.state.whole).filter((id) => this.state.whole[id]).forEach((id) => this.read(Number(id)))
        );
    }

    time(update) {
        const at = DateTime.fromISO(update.at);
        const isDay = this.props.showsDay && !at.hasSame(DateTime.now(), "day");
        return at.toLocaleString(isDay ? DAY_AND_TIME : DateTime.TIME_SIMPLE);
    }

    // Opening the list counts as reading it. What was new stays marked as long as the list is open.
    isNew(update) {
        if (update.is_new) {
            this.wasNew.add(update.id);
        }
        return this.wasNew.has(update.id);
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
}

// What the seat did between two messages, as one thin line at that place.
export class FoldedUpdates extends Component {
    static template = "launchplane.FoldedUpdates";
    static components = { UpdateList };

    setup() {
        this.props = useProps({ channel: t.object(), messages: t.array(), isUnderAnEarlierDay: t.boolean() });
        this.orm = useService("orm").silent;
        this.state = proxy({ isOpen: false, updates: [] });
        this.loads = 0;
        const again = () => this.state.isOpen && this.load();
        useUpdates(this.props.channel, again);
        useOnChange(() => [this.ids.join()], again);
    }

    get ids() {
        return this.props.messages.map((message) => message.id);
    }

    get isUnread() {
        const ids = new Set(this.ids);
        return Boolean(this.props.channel.unread_updates?.some((id) => ids.has(id)));
    }

    get showsDay() {
        const { messages, isUnderAnEarlierDay } = this.props;
        return isUnderAnEarlierDay || messages[0].dateDay !== messages.at(-1).dateDay;
    }

    get text() {
        const { messages } = this.props;
        const count = messages.length === 1 ? _t("1 update") : _t("%s updates", messages.length);
        const between = Interval.fromDateTimes(messages[0].datetime, messages.at(-1).datetime);
        return `${count} · ${between.toLocaleString(this.showsDay ? DAY_AND_TIME : DateTime.TIME_SIMPLE).split(/\s*–\s*/).join(_t(" to "))}`;
    }

    async load() {
        const load = ++this.loads;
        const updates = await this.orm.call("discuss.channel", "seat_updates_among", [[this.props.channel.id], this.ids]);
        if (load !== this.loads || !this.state.isOpen) {
            return;
        }
        this.state.updates = updates;
        const seen = new Set(updates.filter((update) => update.is_new).map(({ id }) => id));
        if (seen.size) {
            const { channel } = this.props;
            await this.orm.call("discuss.channel", "see_seat_updates", [[channel.id], [...seen]]);
            channel.unread_updates = channel.unread_updates?.filter((id) => !seen.has(id));
        }
    }

    async toggle() {
        this.state.isOpen = !this.state.isOpen;
        if (this.state.isOpen) {
            await this.load();
        }
    }
}

// The messages stay where they are. Only the chat folds them, so search finds them and a jump there shows them.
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
        this.foldedBefore = new Map();
        if (!this.props.thread.channel?.session_seat) {
            return messages;
        }
        this.foldedBefore = this.foldsIn(messages);
        return messages.filter((message) => message.id === this.state.lookedFor || !isFolded(message));
    },
    // What comes after the last message stands in the card. What comes before the first one waits until all of it is loaded.
    foldsIn(messages) {
        const found = new Map();
        let between = [];
        let isWhole = !this.props.thread.loadOlder;
        for (const message of messages) {
            if (!isFolded(message)) {
                if (isWhole && between.length) {
                    found.set(message.id, between);
                }
                between = [];
                isWhole = true;
            } else if (!startsWith(message, QUIET)) {
                between.push(message);
            }
        }
        return found;
    },
    isSquashed(message) {
        return !this.foldedBefore?.has(message.id) && super.isSquashed(...arguments);
    },
});

Object.assign(Thread.components, { FoldedUpdates });
