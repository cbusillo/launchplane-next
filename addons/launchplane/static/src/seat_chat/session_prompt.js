import { Message } from "@mail/core/common/message";
import { Message as MessageModel } from "@mail/core/common/message_model";
import { Component, onMounted, onWillDestroy, proxy, signal, t, useProps } from "@odoo/owl";
import { browser } from "@web/core/browser/browser";
import { _t } from "@web/core/l10n/translation";
import { useService } from "@web/core/utils/hooks";
import { patch } from "@web/core/utils/patch";

const { DateTime } = luxon;
// Long enough to see what slid under the thumb.
const STANDS_STILL = 1000;
const LOOKS = 100;
const ASKS_AGAIN = 15_000;
// The same signs stand in what Launchplane keeps.
const BETWEEN_PARTS = "\x1e";
const AFTER_A_NAME = "\x1f";

function asItStands(words) {
    const name = words.closest(".lp_prompt_part")?.querySelector(".lp_prompt_name");
    return name ? `${name.textContent}${AFTER_A_NAME}${words.textContent}` : words.textContent;
}

export class SessionPrompt extends Component {
    static template = "launchplane.SessionPrompt";

    setup() {
        this.props = useProps({ message: t.object() });
        this.orm = useService("orm");
        this.state = proxy({ isStill: false, isBusy: false });
        this.buttons = signal.ref(HTMLDivElement);
        this.place = "";
        this.movedAt = Date.now();
        const bus = useService("bus_service");
        const ask = () => this.ask();
        const stops = [];
        onMounted(() => {
            const looks = browser.setInterval(() => (this.state.isStill = this.standsStill()), LOOKS);
            const asks = browser.setInterval(() => this.isOver || this.ask(), ASKS_AGAIN);
            const told = bus.subscribe("launchplane.prompt", ({ message }) => message === this.props.message.id && this.ask());
            bus.addEventListener("BUS:RECONNECT", ask);
            stops.push(
                () => browser.clearInterval(looks),
                () => browser.clearInterval(asks),
                () => told?.(),
                () => bus.removeEventListener("BUS:RECONNECT", ask)
            );
            if (!this.prompt) {
                this.ask();
            }
        });
        onWillDestroy(() => stops.forEach((stop) => stop()));
    }

    get prompt() {
        return this.props.message.session_prompt;
    }

    get isOver() {
        return Boolean(this.prompt?.is_over);
    }

    // The buttons themselves: the message around them grows when the mouse is over it. Asked also at the moment of a press.
    standsStill() {
        const boxes = [...(this.buttons()?.children || [])].map((button) => button.getBoundingClientRect());
        const place = boxes.map(({ top, left, width, height }) => [top, left, width, height].join()).join();
        if (place !== this.place || !place) {
            [this.place, this.movedAt] = [place, Date.now()];
        }
        return Date.now() - this.movedAt >= STANDS_STILL;
    }

    async ask() {
        const found = await this.orm.silent.call("launchplane.session.prompt", "how_it_stands", [this.props.message.id]).catch(() => false);
        // An answer that was on its way for long never brings back what is over.
        if (found && !this.isOver) {
            this.props.message.session_prompt = found;
        }
    }

    get outcome() {
        const { state, answer, by, at, note } = this.prompt || {};
        const when = at ? DateTime.fromISO(at).toLocaleString({ month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "";
        const allowed = _t("Allowed by %(by)s, %(when)s", { by, when });
        const denied = _t("Not allowed by %(by)s, %(when)s", { by, when });
        const said = {
            allowed,
            denied,
            terminal: _t("Answered in the terminal"),
            gone: note || _t("The session moved on"),
            unsure: _t("%s, but the session never confirmed it. Look in the terminal.", answer === "allowed" ? allowed : denied),
            sending: _t("Sending…"),
            away: _t("The session isn't connected right now. Answer in the terminal, or wait until it is back."),
            elsewhere: _t("%s Look at it in the terminal.", note),
        };
        return said[state] || "";
    }

    async answer(allow) {
        this.state.isStill = this.standsStill();
        if (!this.state.isStill || this.state.isBusy) {
            return;
        }
        this.state.isBusy = true;
        const { id, offer } = this.prompt;
        const words = this.buttons().closest(".o-mail-Message").querySelectorAll(".lp_prompt_words");
        const shown = [...words].map(asItStands).join(BETWEEN_PARTS);
        try {
            await this.orm.call("launchplane.session.prompt", "answer_it", [id, offer, allow, shown]);
        } finally {
            this.state.isBusy = false;
            this.ask();
        }
    }
}

patch(MessageModel.prototype, {
    setup() {
        super.setup(...arguments);
        /** @type {{ id: number, offer: number, state: string, is_over: boolean, answer: string, note: string, by: string, at: string }|false} */
        this.session_prompt = false;
    },
    get hasSessionPrompt() {
        return Boolean(this.session_prompt) || String(this.body ?? "").includes('class="lp_prompt"');
    },
});

Object.assign(Message.components, { SessionPrompt });
