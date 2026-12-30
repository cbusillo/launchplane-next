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
