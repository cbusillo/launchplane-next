import { expect, test } from "@odoo/hoot";
import { click, contains, defineMailModels, openDiscuss, start, startServer } from "@mail/../tests/mail_test_helpers";
import { messagingMenuHelpers } from "@mail/../tests/mock_server/controllers/discuss/messaging_menu";
import { getService, onRpc, patchWithCleanup, serverState } from "@web/../tests/web_test_helpers";
import "@launchplane/seat_chat/seats_tab";

defineMailModels();

const SEATS = ".o-mail-MessagingMenu-tab[data-id='launchplane_seats']";

async function openWith({ readsSeats }) {
    const pyEnv = await startServer();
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
    store.seats_with_a_chat = readsSeats ? [6, 7] : [];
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
