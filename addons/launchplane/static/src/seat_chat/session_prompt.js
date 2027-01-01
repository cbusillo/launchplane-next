import { Message } from "@mail/core/common/message";
import { Message as MessageModel } from "@mail/core/common/message_model";
import { Component, onMounted, onWillDestroy, proxy, t, useProps } from "@odoo/owl";
import { browser } from "@web/core/browser/browser";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { patch } from "@web/core/utils/patch";

const { DateTime } = luxon;
// Long enough to see what slid under the thumb.
const STANDS_STILL = 1000;
const LOOKS = 100;

export class SessionPrompt extends Component {
    static template = "launchplane.SessionPrompt";

    setup() {
        this.props = useProps({ message: t.object() });
        this.orm = useService("orm");
        this.state = proxy({ isStill: false, isBusy: false });
        let top;
        let movedAt = Date.now();
        let looks;
        onMounted(() => {
            looks = browser.setInterval(() => {
                const now = this.card?.getBoundingClientRect().top;
                if (now !== top) {
                    [top, movedAt] = [now, Date.now()];
                }
                this.state.isStill = Date.now() - movedAt >= STANDS_STILL;
            }, LOOKS);
        });
        onWillDestroy(() => browser.clearInterval(looks));
    }

    get prompt() {
        return this.props.message.session_prompt;
    }

    // The whole message, so that what it says is what the press answers.
    get card() {
        return document.querySelector(`.o-mail-Message[data-persistent]:has(.lp_prompt_answer[data-prompt='${this.prompt.id}'])`);
    }

    get outcome() {
        const { state, by, at, note } = this.prompt;
        const when = at ? DateTime.fromISO(at).toLocaleString({ month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "";
        const said = {
            allowed: _t("Allowed by %(by)s, %(when)s", { by, when }),
            denied: _t("Not allowed by %(by)s, %(when)s", { by, when }),
            terminal: _t("Answered in the terminal"),
            gone: note || _t("The session moved on"),
            sending: _t("Sending…"),
            away: _t("The session isn't connected right now. Answer in the terminal, or wait until it is back."),
            elsewhere: _t("%s Look at it in the terminal.", note),
        };
        return said[state] || "";
    }

    async answer(allow) {
        if (!this.state.isStill || this.state.isBusy) {
            return;
        }
        this.state.isBusy = true;
        const words = this.card.querySelector(".lp_prompt_words").textContent;
        try {
            this.props.message.session_prompt = await this.orm.call("launchplane.session.prompt", "answer_it", [this.prompt.id, allow, words]);
        } finally {
            this.state.isBusy = false;
        }
    }
}

patch(MessageModel.prototype, {
    setup() {
        super.setup(...arguments);
        /** @type {{ id: number, state: string, note: string, by: string, at: string }|false} */
        this.session_prompt = false;
    },
});

Object.assign(Message.components, { SessionPrompt });

registry.category("services").add("launchplane.session_prompts", {
    dependencies: ["bus_service", "mail.store"],
    start(env, { bus_service: bus, "mail.store": store }) {
        bus.subscribe("launchplane.prompt", ({ message, prompt }) => {
            const shown = store["mail.message"].get(message);
            if (shown) {
                shown.session_prompt = prompt;
            }
        });
    },
});
