import { Thread } from "@mail/core/common/thread";
import { patch } from "@web/core/utils/patch";

const MY_LINE = "my line";
const FIRST_REPLY = "first reply";

function isSeatChat(thread) {
    return Boolean(thread.channel?.is_seat_chat);
}

// Odoo brings every new message into view, which pushes away what is being read. A session's chat follows
// only what was just sent and the first reply to it, and never while something is being typed.
patch(Thread.prototype, {
    placeInView() {
        const top = this.scrollableRef()?.getBoundingClientRect().top;
        for (const message of this.props.thread.messages) {
            const shown = this.messageRefs.get(message.id)?.()?.getBoundingClientRect();
            if (shown && shown.bottom > top) {
                return { id: message.id, top: shown.top };
            }
        }
    },

    async returnTo(place) {
        const { thread } = this.props;
        this.messageHighlight?.clear();
        if (place && !this.messageRefs.get(place.id)?.()) {
            await thread.loadAround({ messageId: place.id, routeParams: this.messageFetchRouteParams });
            await new Promise((drawn) => requestAnimationFrame(() => requestAnimationFrame(drawn)));
        }
        const message = place && this.messageRefs.get(place.id)?.();
        if (message) {
            this.scrollableRef().scrollTop += message.getBoundingClientRect().top - place.top;
        }
    },

    async jumpToPresent({ immediate = false } = {}) {
        if (immediate && isSeatChat(this.props.thread)) {
            this.following = MY_LINE;
        }
        return super.jumpToPresent(...arguments);
    },

    // At "bottom" Odoo also marks a new message as read, seen or not. An exact place leaves it unread until reached.
    saveScroll() {
        super.saveScroll();
        const { thread } = this.props;
        if (!isSeatChat(thread)) {
            return;
        }
        if (this.following === FIRST_REPLY && thread.scrollTop !== "bottom") {
            this.following = undefined;
        }
        if (!this.following && thread.scrollTop === "bottom") {
            thread.scrollTop = this.scrollableRef().scrollTop;
        }
    },

    // The bars for new messages and questions come and go above the chat, so it scrolls by as much as they push it.
    applyScroll() {
        const { thread } = this.props;
        if (isSeatChat(thread)) {
            thread.placeInView = () => this.placeInView();
            thread.returnTo = (place) => this.returnTo(place);
            const top = this.scrollableRef()?.getBoundingClientRect().top;
            const pushed = top - (this.lastTop ?? top);
            this.lastTop = top;
            if (pushed && typeof thread.scrollTop === "number") {
                thread.scrollTop += pushed;
                if (this.snapshot) {
                    this.snapshot.scrollTop += pushed;
                }
            }
        }
        super.applyScroll();
    },

    applyScrollContextually(thread) {
        const newest = thread.newestPersistentMessage;
        if (!isSeatChat(thread) || !this.snapshot || !(newest?.id > this.newestPersistentMessage?.id)) {
            return super.applyScrollContextually(thread);
        }
        const mine = newest.isSelfAuthored;
        const typing = Boolean(thread.composer?.composerText?.trim());
        const follows = mine ? this.following === MY_LINE : this.following && !typing;
        const missed = mine && follows && this.firstUnread && this.messageRefs.get(this.firstUnread)?.();
        thread.scrollTop = follows ? "bottom" : this.snapshot.scrollTop;
        const applied = super.applyScrollContextually(thread);
        if (applied) {
            this.following = mine && follows ? FIRST_REPLY : mine ? this.following : undefined;
            this.firstUnread = mine ? undefined : this.firstUnread || (follows ? undefined : newest.id);
        }
        if (applied && missed) {
            missed.scrollIntoView({ block: "start" });
        }
        return applied;
    },

    onScroll() {
        super.onScroll(...arguments);
        const { thread } = this.props;
        if (!isSeatChat(thread) || !this.isAtBottom || thread.loadNewer || this.following === MY_LINE) {
            return;
        }
        this.firstUnread = undefined;
        // Odoo counts it as read only with the cursor in the chat, and it may be on a question's button.
        if (document.hasFocus() && thread.isUnread && !thread.channel.markedAsUnread && !thread.markingAsRead) {
            thread.markAsRead();
        }
    },
});
