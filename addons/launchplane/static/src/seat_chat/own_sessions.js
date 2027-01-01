import { threadActionsRegistry } from "@mail/core/common/thread_actions";
import "@mail/discuss/core/common/thread_actions";
import { DiscussChannel } from "@mail/discuss/core/common/discuss_channel_model";
import { patch } from "@web/core/utils/patch";

// For Odoo one of the Director's own sessions is a group. Nobody else belongs in it.
patch(DiscussChannel.prototype, {
    get hasMemberList() {
        return super.hasMemberList && !this.is_own_session;
    },
    // Who leaves a group loses it for good. Hiding the chat is enough.
    get isAllowedToLeave() {
        return super.isAllowedToLeave && !this.is_own_session;
    },
});

patch(threadActionsRegistry.get("invite-people"), {
    condition({ channel }) {
        return !channel?.is_own_session && super.condition(...arguments);
    },
});
