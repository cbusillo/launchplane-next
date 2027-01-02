import { Message as MessageModel } from "@mail/core/common/message_model";
import { _t } from "@web/core/l10n/translation";
import { patch } from "@web/core/utils/patch";

patch(MessageModel.prototype, {
    setup() {
        super.setup(...arguments);
        /** @type {{ file: string, caption: string, stands: "here"|"missing"|"not_a_picture" }[]} */
        this.session_pictures = [];
    },
    // A picture that is here shows by itself. What its message doesn't say already stands below.
    get linesOfSessionPictures() {
        const missing = (file) => _t("%s isn't here. Open it in the terminal.", file);
        return this.session_pictures
            .map(({ file, caption, stands }) => [caption, stands === "here" ? "" : missing(file)].filter(Boolean).join("\n"))
            .filter(Boolean);
    },
});
