import { Thread } from "@mail/core/common/thread";
import { patch } from "@web/core/utils/patch";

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

    applyScroll() {
        super.applyScroll();
        const { thread } = this.props;
        const box = this.scrollableRef();
        if (!thread.channel?.is_seat_chat || !box) {
            return;
        }
        thread.placeInView = () => this.placeInView();
        thread.returnTo = (place) => this.returnTo(place);
        // The bars for new messages and questions push the chat down as they appear above it.
        const { top } = box.getBoundingClientRect();
        const gliding = this.isSmoothScrolling || this.messageHighlight?.highlightedMessageId;
        if (!this.isAtBottom && !gliding) {
            box.scrollTop += top - (this.lastTop ?? top);
        }
        this.lastTop = top;
    },
});
