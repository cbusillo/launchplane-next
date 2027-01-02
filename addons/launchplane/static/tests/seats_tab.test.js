import { expect, test } from "@odoo/hoot";
import { click, contains, defineMailModels, openDiscuss, start, startServer } from "@mail/../tests/mail_test_helpers";
import { messagingMenuHelpers } from "@mail/../tests/mock_server/controllers/discuss/messaging_menu";
import { getService, onRpc, patchWithCleanup, serverState } from "@web/../tests/web_test_helpers";
import "@launchplane/seat_chat/own_sessions";
import "@launchplane/seat_chat/questions";
import "@launchplane/seat_chat/seats_tab";

defineMailModels();

const SEATS = ".o-mail-MessagingMenu-tab[data-id='launchplane_seats']";
const SECTION = ".o-mail-MessagingMenu-sectionTitle";
const ROW = ".o-mail-MessagingMenuItem";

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
    onRpc("discuss.channel", "seat_updates", () => ({ works: false, news: [], unseen: 0, quiet: 0, more: false }));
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

// Seat 9 stands for the account of the Director's own sessions.
async function openWithOwnSessions(names) {
    const pyEnv = await startServer();
    const own = names.map((name) =>
        pyEnv["discuss.channel"].create({
            name,
            channel_type: "group",
            channel_member_ids: [[0, 0, { partner_id: serverState.partnerId }]],
        })
    );
    await openWith({ readsSeats: true, pyEnv });
    const store = getService("mail.store");
    const chats = own.map((id) => store["discuss.channel"].insert(id));
    chats.forEach((chat) => Object.assign(chat, { session_seat: 9, is_own_session: true }));
    return chats;
}

function ends(chat, minute, hasWords = true) {
    const at = `2027-01-01 12:${String(minute).padStart(2, "0")}:00`;
    Object.assign(chat, { is_ended_session: true, session_ended_at: hasWords && at });
}

test("the Director's own sessions stand below the seats, the newest first, and the ended ones below them, folded", async () => {
    const [door, garden, roof] = await openWithOwnSessions(["Fix the door", "Plan the garden", "Look at the roof"]);
    expect([door.hasMemberList, door.isAllowedToLeave, door.canHide]).toEqual([false, false, true]);
    await click(SEATS);
    await contains(`${SECTION}:eq(0):text(Seats)`);
    await contains(`${SECTION}:eq(1):text(Your sessions)`);
    await contains(SECTION, { count: 2 });
    await contains(`${ROW}:eq(2):contains(Look at the roof)`);
    await contains(`${ROW}:eq(3):contains(Plan the garden)`);
    await contains(`${ROW}:eq(4):contains(Fix the door)`);
    ends(roof, 1);
    ends(door, 2);
    await contains(ROW, { count: 3 });
    await contains(`${SECTION}:eq(2)[aria-expanded='false']:contains(Ended)`);
    await contains(`${SECTION} .badge`, { count: 0 });
    await click(`${SECTION}:eq(2)`);
    await contains(ROW, { count: 5 });
    await contains(`${ROW}:eq(3):contains(Fix the door)`);
    await contains(`${ROW}:eq(4):contains(Look at the roof)`);
    Object.assign(door, { is_ended_session: false, session_ended_at: false });
    await contains(`${ROW}:eq(2):contains(Plan the garden)`);
    await contains(`${ROW}:eq(3):contains(Fix the door)`);
    garden.self_member_id.unpin_dt = luxon.DateTime.fromISO("2099-01-01");
    await contains(ROW, { count: 4 });
    await click(".o-mail-MessagingMenu-tab[data-id='chat']");
    await contains(`${ROW}:contains(Alex)`);
    await contains(`${ROW}:contains(Fix the door)`, { count: 0 });
});

test("a page that stays open shows only the last ten that ended, and none without a word in it", async () => {
    const chats = await openWithOwnSessions(Array.from({ length: 12 }, (_each, index) => `Session ${index + 10}`));
    ends(chats[0], 0);
    ends(chats[11], 11, false);
    await click(SEATS);
    await click(`${SECTION}:contains(Ended)`);
    await contains(`${ROW}:contains(Session 10)`);
    await contains(`${ROW}:contains(Session 21)`, { count: 0 });
    chats.slice(1, 11).forEach((chat, index) => ends(chat, index + 1));
    // A page may hear that a chat ended which it never loaded.
    getService("mail.store")["discuss.channel"].insert({ id: 9999, is_ended_session: true, session_ended_at: "2027-01-01 13:00:00" });
    await contains(ROW, { count: 12 });
    await contains(`${ROW}:eq(2):contains(Session 20)`);
    await contains(`${ROW}:eq(11):contains(Session 11)`);
    await contains(`${ROW}:contains(Session 21)`, { count: 0 });
});

test("an ended session can be read but not written to, and says so", async () => {
    const [door] = await openWithOwnSessions(["Fix the door"]);
    door.thread.setAsDiscussThread();
    await contains(".o-mail-Composer-input");
    ends(door, 1);
    await contains(".o-mail-Composer-input", { count: 0 });
    await contains(".bg-200:contains(This session has ended. Resume it in the terminal to write to it.)");
});
