import { DiscussChannel } from "@mail/discuss/core/common/discuss_channel_model";
import { MessagingMenu as MessagingMenuList } from "@mail/core/public_web/messaging_menu/messaging_menu";
import { MessagingMenuItem } from "@mail/core/public_web/messaging_menu/messaging_menu_item";
import { MENU_TABS, MessagingMenu } from "@mail/core/public_web/messaging_menu/messaging_menu_model";
import { MessagingMenuTab } from "@mail/core/public_web/messaging_menu/messaging_menu_tab_model";
import { fields } from "@mail/model/export";
import { Component, t, useProps } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { useService } from "@web/core/utils/hooks";
import { patch } from "@web/core/utils/patch";

MENU_TABS.SEATS = "launchplane_seats";

const ENDED = "launchplane_ended";
const ENDED_SHOWN = 10;
const SECTIONS = [
    { id: "seats", title: _t("Seats") },
    { id: "own", title: _t("Your sessions") },
    { id: ENDED, title: _t("Ended"), isFoldable: true, hasNoCount: true },
];

function sectionOf(channel) {
    return SECTIONS[channel.is_ended_session ? 2 : channel.is_own_session ? 1 : 0];
}

// Times of the same form sort as text.
function endedLastFirst(one, other) {
    return (other.session_ended_at || "").localeCompare(one.session_ended_at || "") || other.id - one.id;
}

// Nothing changes its place when somebody speaks: seats stand by name, the Director's own sessions by when they began.
function inFixedOrder(one, other) {
    const [section, another] = [sectionOf(one), sectionOf(other)];
    if (section !== another) {
        return SECTIONS.indexOf(section) - SECTIONS.indexOf(another);
    }
    if (section.id === "seats") {
        return one.displayName.localeCompare(other.displayName) || one.id - other.id;
    }
    return section.id === ENDED ? endedLastFirst(one, other) : other.id - one.id;
}

// A page that stays open while more sessions end still shows only the last ones.
function isAmongTheLastEnded(channel) {
    const ended = [...channel.store["discuss.channel"].records.values()].filter((each) => each.session_seat && each.session_ended_at);
    return ended.sort(endedLastFirst).slice(0, ENDED_SHOWN).includes(channel);
}

function isListed(channel) {
    if (!channel.session_seat || !channel.is_own_session) {
        return Boolean(channel.session_seat);
    }
    return channel.is_ended_session ? isAmongTheLastEnded(channel) : Boolean(channel.self_member_id?.is_pinned);
}

patch(MessagingMenuTab.prototype, {
    setup() {
        super.setup(...arguments);
        this.has_folded_ended = this.localStorage(false);
        // Folded at first. From then on, the browser remembers what he chose.
        this.onChange(
            () => [this.id],
            function foldEndedOnce(id) {
                if (id === MENU_TABS.SEATS && !this.has_folded_ended) {
                    this.has_folded_ended = true;
                    this.foldedChannelSectionIds = [...this.foldedChannelSectionIds, ENDED];
                }
            },
            { immediate: true }
        );
    },
});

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
                    includesChannel: isListed,
                    getChannelSection: sectionOf,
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
                const isHere = this.store.seats_with_a_chat?.includes(this.session_seat);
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
