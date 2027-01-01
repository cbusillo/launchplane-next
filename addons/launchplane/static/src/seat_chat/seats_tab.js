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

// Nothing changes its place when somebody speaks: seats stand by name, the Director's own sessions by when they began.
function inFixedOrder(one, other) {
    if (one.is_own_session || other.is_own_session) {
        return Boolean(one.is_own_session) - Boolean(other.is_own_session) || other.id - one.id;
    }
    return one.displayName.localeCompare(other.displayName) || one.id - other.id;
}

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
                    // A seat always stays in the list, one of the Director's own sessions until it ends.
                    includesChannel: (channel) =>
                        Boolean(channel.session_seat) && (!channel.is_own_session || Boolean(channel.self_member_id?.is_pinned)),
                    getChannelSection: (channel) =>
                        channel.is_own_session ? { id: "own", title: _t("Your sessions") } : { id: "seats", title: _t("Seats") },
                    compareChannels: inFixedOrder,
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
                const isHere = this.is_own_session || this.store.seats_with_a_chat?.includes(this.session_seat);
                const isElsewhere = (tab) => isHere && tab.id === MENU_TABS.CHAT;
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
