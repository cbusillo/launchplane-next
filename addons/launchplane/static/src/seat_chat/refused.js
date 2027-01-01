import { Composer } from "@mail/core/common/composer";
import { Store } from "@mail/core/common/store_service";
import { _t } from "@web/core/l10n/translation";
import { rpcBus, RPCError } from "@web/core/network/rpc";
import { createElementWithContent } from "@web/core/utils/html";
import { patch } from "@web/core/utils/patch";

function wordsOf(body) {
    const page = createElementWithContent("div", body);
    page.querySelectorAll("br").forEach((end) => end.replaceWith("\n"));
    return page.textContent;
}

// Odoo leaves a refused message gray in the chat, with the reason in a tooltip that a tablet never shows.
patch(Store.prototype, {
    async doMessagePost(params, message) {
        const thread = message?.thread;
        if (!thread?.channel?.session_seat) {
            return super.doMessagePost(...arguments);
        }
        thread.closeNotSent?.();
        let refusal;
        const listen = ({ detail }) => {
            if (detail.data.params === params && detail.error instanceof RPCError) {
                refusal = detail.error;
            }
        };
        rpcBus.addEventListener("RPC:RESPONSE", listen);
        const posted = await super.doMessagePost(...arguments);
        rpcBus.removeEventListener("RPC:RESPONSE", listen);
        if (refusal) {
            const attachments = [...message.attachment_ids];
            message.delete();
            thread.composer.holdsRefusedWords = true;
            const since = thread.composer.composerText;
            thread.composer.insertText(wordsOf(params.post_data.body) + (since && "\n\n"), 0);
            thread.composer.attachments.push(...attachments);
            thread.closeNotSent?.();
            thread.closeNotSent = this.env.services.notification.add(refusal.data?.message || refusal.message, {
                title: _t("Not sent"),
                type: "warning",
                sticky: true,
                className: "lp_not_sent",
            });
        }
        return posted;
    },
});

patch(Composer.prototype, {
    // Words refused as a secret may not be stored in the browser as a draft.
    saveContent() {
        const composer = this.props.composer;
        composer.holdsRefusedWords &&= Boolean(composer.composerText);
        return composer.holdsRefusedWords ? undefined : super.saveContent(...arguments);
    },
});
