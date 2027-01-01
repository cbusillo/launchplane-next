import { DiscussChannel } from "@mail/discuss/core/common/discuss_channel_model";
import { MessagingMenu as MessagingMenuList } from "@mail/core/public_web/messaging_menu/messaging_menu";
import { MessagingMenuItem } from "@mail/core/public_web/messaging_menu/messaging_menu_item";
import { MENU_TABS, MessagingMenu } from "@mail/core/public_web/messaging_menu/messaging_menu_model";
import { fields } from "@mail/model/export";
import { Component, t, useProps } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { useService } from "@web/core/utils/hooks";
import { patch } from "@web/core/utils/patch";

MENU_TABS.SEATS = "launchplane_seats";

patch(MessagingMenu.prototype, {
    setup() {
        super.setup(...arguments);
        this.seatsTab = fields.One("MessagingMenuTab", {
            compute() {
                if (!this.store.seats_with_a_chat?.length) {
                    return;
                }
                return {
                    id: MENU_TABS.SEATS,
                    recordType: "discuss.channel",
                    includesChannel: (channel) => Boolean(channel.session_seat),
                    // A seat keeps its place, whoever spoke last.
                    compareChannels: (one, other) => one.displayName.localeCompare(other.displayName) || one.id - other.id,
                    icon: "smart_toy",
                    sequence: 12,
                    label: _t("Seats"),
                    emptyState: { title: _t("No seat is connected yet.") },
                };
            },
            eager: true,
        });
    },
});

patch(DiscussChannel.prototype, {
    setup() {
        super.setup(...arguments);
        this.messagingMenuTabs = fields.Many("MessagingMenuTab", {
            inverse: "channels",
            compute() {
                const isASeat = this.store.seats_with_a_chat?.includes(this.session_seat);
                const isElsewhere = (tab) => isASeat && tab.id === MENU_TABS.CHAT;
                return [...this.store.MessagingMenuTab.records.values()].filter((tab) => tab.includesChannel(this) && !isElsewhere(tab));
            },
            eager: true,
        });
    },
});

class WaitingQuestions extends Component {
    static template = "launchplane.WaitingQuestions";
    props = useProps({ count: t.number() });

    get title() {
        return this.props.count === 1 ? _t("1 question waits for you") : _t("%s questions wait for you", this.props.count);
    }
}

Object.assign(MessagingMenuItem.components, { WaitingQuestions });
patch(MessagingMenuItem.prototype, {
    setup() {
        super.setup(...arguments);
        this.seatQuestions = useService("launchplane.seat_questions");
    },
    // Odoo fades a muted chat. A seat's questions count all the same.
    get notificationItemProps() {
        const row = super.notificationItemProps;
        return row && this.channel?.session_seat ? { ...row, muted: Math.min(row.muted, 1) } : row;
    },
    get attClass() {
        return { ...super.attClass, lp_seat_row: Boolean(this.channel?.session_seat) };
    },
    get waitingQuestions() {
        const seat = this.channel?.session_seat;
        return this.store.seats_with_a_chat?.includes(seat) ? this.seatQuestions.waitingFrom([seat]) : 0;
    },
});

Object.assign(MessagingMenuList.components, { WaitingQuestions });
patch(MessagingMenuList.prototype, {
    setup() {
        super.setup(...arguments);
        this.seatQuestions = useService("launchplane.seat_questions");
    },
    waitingQuestionsIn(tab) {
        return tab.id === MENU_TABS.SEATS ? this.seatQuestions.waitingFrom(this.store.seats_with_a_chat) : 0;
    },
});
