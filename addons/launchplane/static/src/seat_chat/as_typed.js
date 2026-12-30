import { isPhone } from "@launchplane/answer_box/answer_box";
import { Composer } from "@mail/core/common/composer";
import { Store } from "@mail/core/common/store_service";
import { patch } from "@web/core/utils/patch";

// Odoo swaps typed smileys for emoji as it sends. A session gets exactly what was typed.
patch(Store.prototype, {
    async getMessagePostParams({ body, thread }) {
        const params = await super.getMessagePostParams(...arguments);
        if (thread?.channel?.is_seat_chat) {
            params.post_data.body = body;
        }
        return params;
    },
});

patch(Composer.prototype, {
    onKeydown(ev) {
        if (this.props.composer.thread?.channel?.is_seat_chat) {
            this.isMobileOS = isPhone();
        }
        return super.onKeydown(ev);
    },
});
