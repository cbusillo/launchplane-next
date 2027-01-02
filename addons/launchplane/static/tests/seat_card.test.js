import { expect, test } from "@odoo/hoot";
import { click, contains, defineMailModels, mailModels, openDiscuss, start, startServer } from "@mail/../tests/mail_test_helpers";
import { Command, getService, MockServer, onRpc, patchWithCleanup, serverState } from "@web/../tests/web_test_helpers";
import "@launchplane/seat_chat/seat_card";

defineMailModels();

const update = (id, headline, more) => ({ id, at: "2027-01-01T01:00:00Z", headline, is_new: true, ...more });

async function openSeat({ works = false, news = [], unseen = 0, quiet = 0, between = 0, readUpTo = 0 }) {
    const pyEnv = await startServer();
    const channelId = pyEnv["discuss.channel"].create({
        name: "Seat",
        channel_type: "channel",
        channel_member_ids: [Command.create({ partner_id: serverState.partnerId, new_message_separator: readUpTo })],
    });
    const author_id = pyEnv["res.partner"].create({ name: "Workshop" });
    const write = (body, message_type, more) =>
        pyEnv["mail.message"].create({ author_id, body, message_type, model: "discuss.channel", res_id: channelId, ...more });
    write("<p>An answer</p>", "comment", { author_id: serverState.partnerId });
    for (let count = 0; count < between; count++) {
        write('<div class="lp_formatted lp_update"><p>In between</p></div>', "notification");
    }
    if (between) {
        write("<p>The newest answer</p>", "comment");
    }
    const folded = write('<div class="lp_formatted lp_update"><p>Folded</p></div>', "notification");
    write('<div class="lp_formatted lp_update"><p>Another</p></div>', "notification");
    const seen = [];
    onRpc("discuss.channel", "seat_updates", () => ({ works, news, unseen: seen.length ? 0 : unseen, quiet, more: false }));
    onRpc("discuss.channel", "read_seat_update", ({ args }) => `<p>All of ${args[1]}</p>`);
    onRpc("discuss.channel", "see_seat_updates", ({ args }) => seen.push(args[1]) && true);
    onRpc("launchplane.question", "web_search_read", () => ({ length: 0, records: [] }));
    onRpc("launchplane.question", "formatted_read_group", () => []);
    await start();
    getService("mail.store")["discuss.channel"].insert(channelId).session_seat = 5;
    await openDiscuss(channelId);
    return { seen, folded, thread: getService("mail.store")["discuss.channel"].get(channelId).thread };
}

test("the card shows the newest headline, its list counts as seen, and a press shows the whole message", async () => {
    const { seen } = await openSeat({ news: [update(9, "Third"), update(8, "Second")], unseen: 2, quiet: 1 });
    await contains(".lp_seat_card_head:contains(Third):contains(2 new)");
    await click(".lp_seat_card_head");
    await contains(".lp_seat_update", { count: 2 });
    await contains(".lp_seat_card:contains(and 1 check without news)");
    await click(".lp_seat_update button:contains(Second)");
    await contains(".lp_seat_update:contains(All of 8)");
    expect(seen).toEqual([9]);
    await click(".lp_seat_card_head");
    await contains(".lp_seat_card", { count: 0 });
});

test("the chat leaves out what is folded, and an idle seat with nothing new has no card", async () => {
    await openSeat({ news: [update(9, "Seen already", { is_new: false })] });
    await contains(".o-mail-Message:contains(An answer)");
    expect(".o-mail-Message:contains(Folded)").toHaveCount(0);
    expect(".lp_seat_card").toHaveCount(0);
});

test("a seat that works shows its card even when everything was seen", async () => {
    await openSeat({ works: true, news: [update(9, "Seen already", { is_new: false })] });
    await contains(".lp_seat_card_head:contains(Seen already) .lp_works");
});

test("a folded message that he jumps to reads like any other of the seat's, and the rest stays folded", async () => {
    const { folded, thread } = await openSeat({});
    await contains(".o-mail-Message:contains(An answer)");
    thread.highlightMessage = folded;
    await contains(".o-mail-Message:contains(Folded) .o-mail-Message-bubble");
    await contains(".o-mail-Message:contains(Folded) .o-mail-Message-author:contains(Workshop)");
    await contains(".o-mail-NotificationMessage", { count: 0 });
    expect(".o-mail-Message:contains(Another)").toHaveCount(0);
});

test("a picture that arrives in an update which stands open shows at once", async () => {
    await openSeat({ news: [update(8, "Second")], unseen: 1 });
    await click(".lp_seat_card_head");
    await click(".lp_seat_update button:contains(Second)");
    await contains(".lp_seat_update:contains(All of 8)");
    onRpc("discuss.channel", "read_seat_update", () => "<p>With its picture</p>");
    const [director] = MockServer.env["res.partner"].browse(serverState.partnerId);
    MockServer.env["bus.bus"]._sendone(director, "launchplane.updates", { seat: 5 });
    await contains(".lp_seat_update:contains(With its picture)");
});

for (const [where, readUpTo] of [["its first unread message", 0], ["its end", 10_000]]) {
    test(`a chat that opens at ${where} loads past a hundred updates to what was said beyond them`, async () => {
        // Odoo's server hands out the next messages. The one for tests hands out the newest and leaves a hole.
        patchWithCleanup(mailModels.MailMessage.prototype, {
            _message_fetch(asked) {
                const { after, limit = 30 } = asked;
                if (!after) {
                    return super._message_fetch(...arguments);
                }
                asked.limit = 10_000;
                const found = super._message_fetch(asked);
                return { ...found, messages: found.messages.slice(-limit) };
            },
        });
        await openSeat({ between: 100, readUpTo });
        await contains(".o-mail-Message:contains(An answer)");
        await contains(".o-mail-Message:contains(The newest answer)");
    });
}
