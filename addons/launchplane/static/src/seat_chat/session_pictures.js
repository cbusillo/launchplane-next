import { Message as MessageModel } from "@mail/core/common/message_model";
import { _t } from "@web/core/l10n/translation";
import { patch } from "@web/core/utils/patch";

patch(MessageModel.prototype, {
    setup() {
        super.setup(...arguments);
        /** @type {{ file: string, stands: "here"|"missing"|"not_a_picture" }[]} */
        this.session_pictures = [];
    },
    get missingPictures() {
        const missing = this.session_pictures.filter(({ stands }) => stands !== "here");
        return missing.map(({ file }) => _t("%s isn't here. Open it in the terminal.", file));
    },
});
