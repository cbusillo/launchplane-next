import { Thread } from "@mail/core/common/thread";
import { patch } from "@web/core/utils/patch";

const MY_LINE = "my line";
const FIRST_REPLY = "first reply";

// Odoo brings every new message into view, which pushes away what is being read. A session's chat follows
// only what was just sent and the first reply to it, and never while something is being typed.
patch(Thread.prototype, {
    async jumpToPresent() {
        this.following = MY_LINE;
        return super.jumpToPresent(...arguments);
    },

    // At "bottom" Odoo also marks a new message as read, seen or not. An exact place leaves it unread until reached.
    saveScroll() {
        super.saveScroll();
        const { thread } = this.props;
        if (thread.channel?.is_seat_chat && !this.following && thread.scrollTop === "bottom") {
            thread.scrollTop = this.scrollableRef().scrollTop;
        }
    },

    // The bars for new messages and questions come and go above the chat, so it scrolls by as much as they push it.
    applyScroll() {
        const { thread } = this.props;
        const top = this.scrollableRef()?.getBoundingClientRect().top;
        const pushed = top - (this.lastTop ?? top);
        this.lastTop = top;
        if (thread.channel?.is_seat_chat && pushed && typeof thread.scrollTop === "number") {
            thread.scrollTop += pushed;
            if (this.snapshot) {
                this.snapshot.scrollTop += pushed;
            }
        }
        super.applyScroll();
    },

    applyScrollContextually(thread) {
        const newest = thread.newestPersistentMessage;
        if (!thread.channel?.is_seat_chat || !this.snapshot || !(newest?.id > this.newestPersistentMessage?.id)) {
            return super.applyScrollContextually(thread);
        }
        const typing = Boolean(thread.composer?.composerText?.trim());
        const follows = newest.isSelfAuthored ? this.following === MY_LINE : this.following && !typing;
        thread.scrollTop = follows ? "bottom" : this.snapshot.scrollTop;
        const applied = super.applyScrollContextually(thread);
        if (applied && follows) {
            this.following = newest.isSelfAuthored ? FIRST_REPLY : undefined;
        }
        return applied;
    },
});
