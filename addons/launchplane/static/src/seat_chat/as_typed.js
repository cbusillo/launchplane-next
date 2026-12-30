import { Store } from "@mail/core/common/store_service";
import { patch } from "@web/core/utils/patch";

// Odoo swaps typed smileys for emoji as it sends. A session gets exactly what was typed.
patch(Store.prototype, {
    async getMessagePostParams({ body }) {
        const params = await super.getMessagePostParams(...arguments);
        params.post_data.body = body;
        return params;
    },
});
