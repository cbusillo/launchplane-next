import { animationFrame, expect, test } from "@odoo/hoot";
import { click, contains, defineMailModels, mailModels, openDiscuss, start, startServer } from "@mail/../tests/mail_test_helpers";
import { Command, getService, MockServer, onRpc, patchWithCleanup, serverState } from "@web/../tests/web_test_helpers";
import { Thread } from "@mail/core/common/thread";
import "@launchplane/seat_chat/seat_card";

defineMailModels();

const update = (id, headline, more) => ({ id, at: "2027-01-01T01:00:00Z", headline, is_new: true, ...more });

async function openSeat({ works = false, news = [], unseen = 0, quiet = 0, unread = [], between = [], readUpTo = 0 }) {
    const pyEnv = await startServer();
    const channelId = pyEnv["discuss.channel"].create({
        name: "Seat",
        channel_type: "channel",
        channel_member_ids: [Command.create({ partner_id: serverState.partnerId, new_message_separator: readUpTo })],
    });
    const author_id = pyEnv["res.partner"].create({ name: "Workshop" });
    const write = (body, message_type, more) =>
        pyEnv["mail.message"].create({ author_id, body, message_type, model: "discuss.channel", res_id: channelId, ...more });
    let since = write("<p>An answer</p>", "comment", { author_id: serverState.partnerId });
    const inBetween = between.map(([body, date]) => write(body, "notification", { date }));
    if (between.length) {
        since = write("<p>Thanks</p>", "comment", { author_id: serverState.partnerId, date: "2027-01-01 01:36:00" });
    }
    const folded = write('<div class="lp_formatted lp_update"><p>Folded</p></div>', "notification");
    write('<div class="lp_formatted lp_update"><p>Another</p></div>', "notification");
    const seen = [];
    onRpc("discuss.channel", "seat_updates", ({ args: [, , [first, last]] }) => {
        const among = unread.map((at) => inBetween[at]).filter((id) => first <= id && id <= last);
        return { works, news, unseen: seen.length ? 0 : unseen, quiet, more: false, since, unread: among };
    });
    onRpc("discuss.channel", "seat_updates_among", ({ args }) => args[1].map((id) => update(id, `News ${inBetween.indexOf(id)}`)));
    onRpc("discuss.channel", "read_seat_update", ({ args }) => `<p>All of ${args[1]}</p>`);
    onRpc("discuss.channel", "see_seat_updates", ({ args }) => seen.push(args[1]) && true);
    onRpc("launchplane.question", "web_search_read", () => ({ length: 0, records: [] }));
    onRpc("launchplane.question", "formatted_read_group", () => []);
    await start();
    getService("mail.store")["discuss.channel"].insert(channelId).session_seat = 5;
    await openDiscuss(channelId);
    return { seen, folded, inBetween, thread: getService("mail.store")["discuss.channel"].get(channelId).thread };
}

test("the card shows the newest headline, its list counts as seen, and a press shows the whole message", async () => {
    const { seen } = await openSeat({ news: [update(9, "Third"), update(8, "Second")], unseen: 2, quiet: 1 });
    await contains(".lp_seat_card_head:contains(Third):contains(2 new)");
    await click(".lp_seat_card_head");
    await contains(".lp_seat_update", { count: 2 });
    await contains(".lp_seat_card:contains(and 1 check without news)");
    await click(".lp_seat_update button:contains(Second)");
    await contains(".lp_seat_update:contains(All of 8)");
    expect(seen).toEqual([[9, 8]]);
    await click(".lp_seat_card_head");
    await contains(".lp_seat_card", { count: 0 });
});

test("an open card closes with what is said next, also when new updates arrive together with it", async () => {
    const { seen } = await openSeat({ news: [update(9, "Third")], unseen: 1 });
    await click(".lp_seat_card_head");
    await contains(".lp_seat_update .fw-bold:contains(Third)");
    const [director] = MockServer.env["res.partner"].browse(serverState.partnerId);
    onRpc("discuss.channel", "seat_updates", () => ({ works: false, news: [update(12, "Fourth")], unseen: 1, since: 11, unread: [12] }));
    MockServer.env["bus.bus"]._sendone(director, "launchplane.updates", { seat: 5 });
    await contains(".lp_seat_card_head[aria-expanded=false]:contains(Fourth)");
    expect(seen).toEqual([[9]]);
});

test("a message on its way folds the card at once, before Launchplane has it", async () => {
    const { thread } = await openSeat({ news: [update(9, "Third")], unseen: 1 });
    await contains(".lp_seat_card");
    thread.messages.add({ id: 9.01, body: "<p>On its way</p>", thread, model: "discuss.channel", res_id: thread.id });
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

const FOLDED = '<div class="lp_formatted lp_update"><p>Folded</p></div>';
const QUIET = '<div class="lp_formatted lp_update lp_quiet"><p>Healthy</p></div>';

test("what the seat did between two messages is one line there, which opens to its headlines and then the whole update", async () => {
    const between = [[FOLDED, "2027-01-01 01:29:00"], [QUIET, "2027-01-01 01:30:00"], [FOLDED, "2027-01-01 01:33:00"]];
    const { seen, inBetween } = await openSeat({ between, unread: [2] });
    await contains(".lp_folded", { count: 1 });
    await contains(".o-mail-Message:contains(An answer) ~ .lp_folded:has(~ .o-mail-Message:contains(Thanks))");
    await contains(".lp_folded_head[aria-expanded=false]:contains(/2 updates · .*:29 to .*:33/) .fw-bold");
    await click(".lp_folded_head");
    await contains(".lp_folded .lp_seat_update", { count: 2 });
    await contains(".lp_folded .lp_seat_update:first:contains(News 0)");
    await click(".lp_folded .lp_seat_update button:contains(News 2)");
    await contains(`.lp_folded .lp_seat_update:contains(All of ${inBetween[2]})`);
    expect(seen).toEqual([[inBetween[0], inBetween[2]]]);
    await contains(".lp_folded_head .fw-bold", { count: 0 });
});

test("a line that is closed before its headlines arrive stays unread", async () => {
    const { seen } = await openSeat({ between: [[FOLDED, "2027-01-01 01:29:00"]], unread: [0] });
    const arrives = Promise.withResolvers();
    onRpc("discuss.channel", "seat_updates_among", async ({ args }) => (await arrives.promise, args[1].map((id) => update(id, "Late"))));
    await click(".lp_folded_head");
    await contains(".lp_folded_head[aria-expanded=true]");
    await click(".lp_folded_head");
    await contains(".lp_folded_head[aria-expanded=false]");
    arrives.resolve();
    await animationFrame();
    await contains(".lp_folded_head .fw-bold");
    expect(seen).toEqual([]);
});

test("what was new stays marked while its line is open", async () => {
    await openSeat({ between: [[FOLDED, "2027-01-01 01:29:00"]], unread: [0] });
    await click(".lp_folded_head");
    await contains(".lp_folded .lp_seat_update .fw-bold");
    onRpc("discuss.channel", "seat_updates_among", ({ args }) => args[1].map((id) => update(id, "Read by now", { is_new: false })));
    const [director] = MockServer.env["res.partner"].browse(serverState.partnerId);
    MockServer.env["bus.bus"]._sendone(director, "launchplane.updates", { seat: 5 });
    await contains(".lp_folded .lp_seat_update .fw-bold:contains(Read by now)");
});

test("a line says its day when it doesn't stand under it, or when it goes on past midnight", async () => {
    await openSeat({ between: [[FOLDED, "2026-12-29 12:10:00"], [FOLDED, "2026-12-29 12:20:00"]] });
    await contains(".lp_folded_head:contains(/2 updates · Dec 29, .*:10 to .*:20/)");
});

test("checks without news between two messages get no line", async () => {
    await openSeat({ between: [[QUIET, "2027-01-01 01:30:00"]] });
    await contains(".o-mail-Message:contains(Thanks)");
    expect(".lp_folded").toHaveCount(0);
});

test("a line is not bold once all of it was read", async () => {
    await openSeat({ between: [[FOLDED, "2027-01-01 01:29:00"]] });
    await contains(".lp_folded_head:contains(1 update)");
    expect(".lp_folded_head .fw-bold").toHaveCount(0);
});

for (const [where, readUpTo] of [["its first unread message", 0], ["its end", 10_000]]) {
    test(`a chat that opens at ${where} loads past a hundred updates to what was said beyond them, and its line counts each once`, async () => {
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
        await openSeat({ between: [...Array(100).keys()].map(() => [FOLDED, "2027-01-01 00:10:00"]), readUpTo, unread: [0] });
        await contains(".o-mail-Message:contains(An answer)");
        await contains(".o-mail-Message:contains(Thanks)");
        await contains(".lp_folded_head:contains(100 updates) .fw-bold", { count: 1 });
    });
}

test("a line waits until its beginning is loaded, so it never counts only a part", () => {
    const said = { id: 1, body: "<p>Said</p>" };
    const update = { id: 2, body: FOLDED };
    const foldsIn = (loadOlder, ...messages) =>
        [...Thread.prototype.foldsIn.call({ props: { thread: { loadOlder } } }, messages)].map(([id, { length }]) => [id, length]);
    expect(foldsIn(true, update, said)).toEqual([]);
    expect(foldsIn(false, update, said)).toEqual([[1, 1]]);
    expect(foldsIn(true, { ...said, id: 0 }, update, said)).toEqual([[1, 1]]);
});

test("a jump to an update inside a line shows it and leaves the line as it was", async () => {
    const between = [[FOLDED, "2027-01-01 01:29:00"], [FOLDED, "2027-01-01 01:31:00"], [FOLDED, "2027-01-01 01:33:00"]];
    const { thread, inBetween } = await openSeat({ between });
    await contains(".lp_folded_head:contains(3 updates)");
    thread.highlightMessage = inBetween[1];
    await contains(".o-mail-Message:contains(Folded) .o-mail-Message-bubble");
    await contains(".lp_folded_head:contains(3 updates)", { count: 1 });
});
