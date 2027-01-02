import { Composer } from "@mail/core/common/composer";
import { patch } from "@web/core/utils/patch";

// Safari turns an iPhone's own format into the first kind named here. Without a list it may send a photo that no session can open.
export const PICTURES = "image/jpeg,image/png,image/webp,image/gif";

patch(Composer.prototype, {
    get acceptedFiles() {
        return this.thread?.channel?.session_seat ? PICTURES : undefined;
    },
});
