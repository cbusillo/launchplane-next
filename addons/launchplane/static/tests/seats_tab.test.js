import { expect, test } from "@odoo/hoot";
import { click, contains, defineMailModels, openDiscuss, start, startServer } from "@mail/../tests/mail_test_helpers";
import { messagingMenuHelpers } from "@mail/../tests/mock_server/controllers/discuss/messaging_menu";
import { getService, onRpc, patchWithCleanup, serverState } from "@web/../tests/web_test_helpers";
import "@launchplane/seat_chat/own_sessions";
import "@launchplane/seat_chat/questions";
import "@launchplane/seat_chat/seats_tab";

defineMailModels();

const SEATS = ".o-mail-MessagingMenu-tab[data-id='launchplane_seats']";

async function openWith({ readsSeats, pyEnv }) {
    pyEnv ??= await startServer();
    const ids = ["Workshop", "Catalog", "Alex"].map((name) => {
        const partner = pyEnv["res.partner"].create({ name });
        return pyEnv["discuss.channel"].create({
            channel_type: "chat",
            channel_member_ids: [[0, 0, { partner_id: serverState.partnerId }], [0, 0, { partner_id: partner }]],
        });
    });
    patchWithCleanup(messagingMenuHelpers, {
        _get_menu_tab_domain(env, tab) {
            return tab === "launchplane_seats" ? [["id", "in", ids.slice(0, 2)]] : super._get_menu_tab_domain(...arguments);
        },
    });
    onRpc("launchplane.question", "formatted_read_group", () => [
        { create_uid: [7, "Catalog"], __count: 2 },
        { create_uid: [1, "Launchplane"], __count: 1 },
    ]);
    onRpc("launchplane.question", "web_search_read", () => ({ length: 0, records: [] }));
    await start();
    await openDiscuss();
    const store = getService("mail.store");
    await store.fetchStoreData("/mail/messaging_menu/discuss.channel/load_more", { tab_id: "all", limit: 20 });
    ids.slice(0, 2).forEach((id, index) => (store["discuss.channel"].insert(id).session_seat = index + 6));
    store.seats_with_a_chat = readsSeats ? [6, 7, 9] : [];
}

test("seats have their own tab in a fixed order, with the questions that wait, and leave the chats with people", async () => {
    await openWith({ readsSeats: true });
    await contains(`${SEATS} .lp_waiting_questions:contains(2)`);
    await click(SEATS);
    await contains(".o-mail-MessagingMenuItem", { count: 2 });
    await contains(".o-mail-MessagingMenuItem:eq(0):contains(Catalog) .lp_waiting_questions:contains(2)");
    await contains(".o-mail-MessagingMenuItem:eq(1):contains(Workshop)");
    await contains(".o-mail-MessagingMenuItem .lp_waiting_questions", { count: 1 });
    await click(".o-mail-MessagingMenu-tab[data-id='chat']");
    await contains(".o-mail-MessagingMenuItem:contains(Alex)");
    await contains(".o-mail-MessagingMenuItem:contains(Catalog)", { count: 0 });
});

test("nobody else gets a tab for seats, and their chats stay where they were", async () => {
    await openWith({ readsSeats: false });
    await click(".o-mail-MessagingMenu-tab[data-id='chat']");
    await contains(".o-mail-MessagingMenuItem:contains(Catalog)");
    await contains(".o-mail-MessagingMenu-tab[data-id='chat']");
    expect(SEATS).toHaveCount(0);
});

test("the Director's own sessions stand below the seats, the newest first, and leave the tab when they end", async () => {
    const pyEnv = await startServer();
    const own = ["Fix the door (workshop)", "Plan the garden (garden)"].map((name) =>
        pyEnv["discuss.channel"].create({
            name,
            channel_type: "group",
            channel_member_ids: [[0, 0, { partner_id: serverState.partnerId }]],
        })
    );
    await openWith({ readsSeats: true, pyEnv });
    const store = getService("mail.store");
    for (const id of own) {
        Object.assign(store["discuss.channel"].insert(id), { session_seat: 9, is_own_session: true });
    }
    const chat = store["discuss.channel"].get(own[0]);
    expect([chat.hasMemberList, chat.isAllowedToLeave, chat.canHide]).toEqual([false, false, true]);
    await click(SEATS);
    await contains(".o-mail-MessagingMenu-sectionTitle:eq(0):text(Seats)");
    await contains(".o-mail-MessagingMenu-sectionTitle:eq(1):text(Your sessions)");
    await contains(".o-mail-MessagingMenuItem", { count: 4 });
    await contains(".o-mail-MessagingMenuItem:eq(1):contains(Workshop)");
    await contains(".o-mail-MessagingMenuItem:eq(2):contains(Plan the garden)");
    await contains(".o-mail-MessagingMenuItem:eq(3):contains(Fix the door)");
    const [ended] = pyEnv["discuss.channel.member"].search([["channel_id", "=", own[0]], ["partner_id", "=", serverState.partnerId]]);
    store["discuss.channel.member"].insert({ id: ended, unpin_dt: "2099-01-01 00:00:00" });
    await contains(".o-mail-MessagingMenuItem", { count: 3 });
    await click(".o-mail-MessagingMenu-tab[data-id='chat']");
    await contains(".o-mail-MessagingMenuItem:contains(Alex)");
    await contains(".o-mail-MessagingMenuItem:contains(Plan the garden)", { count: 0 });
});
