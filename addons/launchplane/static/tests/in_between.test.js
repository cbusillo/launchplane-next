import { advanceTime, expect, test } from "@odoo/hoot";
import { click, contains, defineMailModels, mailModels, openDiscuss, start, startServer } from "@mail/../tests/mail_test_helpers";
import { Command, getService, MockServer, onRpc, patchWithCleanup, serverState } from "@web/../tests/web_test_helpers";
import { Thread } from "@mail/core/common/thread";
import "@launchplane/seat_chat/bottom_line";

defineMailModels();

const ROUTINE = '<div class="lp_formatted lp_update"><p>A routine end</p></div>';
const QUIET = '<div class="lp_formatted lp_update lp_quiet"><p>Healthy</p></div>';
const at = (time) => `2027-01-01T${time}Z`;

// A chat with "An answer", what stands between, and "Thanks". Notes stand after the message of that number, 0 for the answer.
async function openSeat({ between = [], notes = [], state = "idle", since = at("15:12:00"), waiting = 0, prompts = [], firstNoteIsBeforeAll = false, knows = Promise.resolve(), readUpTo = 10_000 }) {
    const pyEnv = await startServer();
    const channelId = pyEnv["discuss.channel"].create({
        name: "Seat",
        channel_type: "channel",
        channel_member_ids: [Command.create({ partner_id: serverState.partnerId, new_message_separator: readUpTo })],
    });
    const author_id = pyEnv["res.partner"].create({ name: "Workshop" });
    const write = (body, message_type, more) =>
        pyEnv["mail.message"].create({ author_id, body, message_type, model: "discuss.channel", res_id: channelId, ...more });
    const me = { author_id: serverState.partnerId };
    const ids = [write("<p>An answer</p>", "comment", { ...me, date: "2027-01-01 01:20:00" })];
    ids.push(...between.map(([body, date]) => write(body, "notification", { date })));
    ids.push(write("<p>Thanks</p>", "comment", { ...me, date: "2027-01-01 01:36:00" }));
    const told = notes.map(([after, from, to]) => ({ after: firstNoteIsBeforeAll ? 0 : ids.at(after), from: at(from), to: at(to) }));
    onRpc("discuss.channel", "seat_state", () => ({ state, since, notes: told, prompts: prompts.map((at_) => ids.at(at_)) }));
    const ends = between.map(([body, date], index) => ({ after: ids[index + 1], at: `${date.replace(" ", "T")}Z`, end: body }));
    const texts = told.map((note) => ({ after: note.after, at: note.from, text: `Words of ${ids.indexOf(note.after)}` }));
    onRpc("discuss.channel", "read_in_between", ({ args }) =>
        [...texts, ...ends].filter((row) => args[1].includes(row.after)).sort((one, other) => one.at.localeCompare(other.at))
    );
    const rows = [...Array(waiting).keys()].map((id) => ({ id: id + 1, waiting_on: "you", subject: "Paint it?" }));
    onRpc("launchplane.question", "web_search_read", async () => (await knows, { length: rows.length, records: rows }));
    onRpc("launchplane.question", "formatted_read_group", () => []);
    await start();
    getService("mail.store")["discuss.channel"].insert(channelId).session_seat = 5;
    await openDiscuss(channelId);
    return { ids, thread: getService("mail.store")["discuss.channel"].get(channelId).thread };
}

test("short texts and routine ends stand between the messages as one line, and opened in order of time", async () => {
    await openSeat({ between: [[ROUTINE, "2027-01-01 01:29:00"]], notes: [[0, "01:25:00", "01:27:00"], [1, "01:31:00", "01:33:00"]] });
    await contains(".o-mail-Message:contains(An answer) ~ .lp_in_between:has(~ .o-mail-Message:contains(Thanks))", { count: 1 });
    await contains(".lp_in_between button[aria-expanded=false]:contains(/In between · .*:25 to .*:33/)");
    await click(".lp_in_between button");
    await contains(".lp_on_the_way:contains(Words of 0) + .lp_routine_end:contains(A routine end) + .lp_on_the_way:contains(Words of 1)");
});

test("checks without news and nothing else between two messages get no line", async () => {
    await openSeat({ between: [[QUIET, "2027-01-01 01:30:00"]] });
    await contains(".o-mail-Message:contains(Thanks)");
    await contains(".lp_bottom_line:contains(Idle since)");
    expect(".lp_in_between").toHaveCount(0);
});

test("what came after the last message has its line too, and an open one takes in what is written next", async () => {
    const { ids } = await openSeat({ notes: [[-1, "01:40:00", "01:41:00"]] });
    await contains(".o-mail-Message:contains(Thanks) ~ .lp_in_between");
    await click(".lp_in_between button");
    await contains(".lp_on_the_way:contains(Words of 1)");
    onRpc("discuss.channel", "read_in_between", () => [{ at: at("01:45:00"), text: "Just now" }]);
    const note = { after: ids.at(-1), from: at("01:40:00"), to: at("01:45:00") };
    onRpc("discuss.channel", "seat_state", () => ({ state: "works", since: false, notes: [note] }));
    const [director] = MockServer.env["res.partner"].browse(serverState.partnerId);
    MockServer.env["bus.bus"]._sendone(director, "launchplane.updates", { seat: 5 });
    await contains(".lp_on_the_way:contains(Just now)");
    await contains(".lp_in_between button:contains(/:40 to .*:45/)");
});

test("what was written before the first message has its line above it", async () => {
    await openSeat({ notes: [[0, "01:25:00", "01:26:00"]], firstNoteIsBeforeAll: true });
    await contains(".lp_in_between ~ .o-mail-Message:contains(An answer)");
});

test("the line above the box looks again each minute, because a session that is lost tells nobody", async () => {
    await openSeat({ state: "works", since: false });
    await contains(".lp_bottom_line:contains(Working)");
    let looks = 0;
    onRpc("discuss.channel", "seat_state", () => ({ looks: ++looks, state: "away", since: at("15:12:00"), notes: [], prompts: [] }));
    for (let minute = 1; minute <= 5; minute++) {
        await advanceTime(60_000);
        await contains(".lp_bottom_line:contains(Not connected since)");
    }
    expect(looks).toBeGreaterThan(4);
});

test("the bottom line is always there and says the state", async () => {
    await openSeat({ state: "works", since: false });
    await contains(".lp_bottom_line:contains(Working) .lp_works");
    await contains(".lp_bottom_line:contains(No questions for you)");
});

test("nothing is said about questions before Launchplane has told which ones wait", async () => {
    const { promise, resolve } = Promise.withResolvers();
    await openSeat({ knows: promise });
    await contains(".lp_bottom_line:contains(Idle since)");
    expect(".lp_bottom_line:contains(questions)").toHaveCount(0);
    resolve();
    await contains(".lp_bottom_line:contains(No questions for you)");
});

test("a waiting prompt counts in its own words and leads to where it stands", async () => {
    const { thread, ids } = await openSeat({ prompts: [0] });
    await contains(".lp_bottom_line button:contains(1 prompt for you)");
    expect(".lp_bottom_line:contains(No questions)").toHaveCount(0);
    await click(".lp_bottom_line button");
    await contains(".o-mail-Message.o-highlighted:contains(An answer)");
    expect(thread.messages[0].id).toBe(ids[0]);
});

test("a session that is gone says so, and waiting questions are one button", async () => {
    await openSeat({ state: "away", waiting: 2 });
    await contains(".lp_bottom_line:contains(Not connected since)");
    await contains(".lp_bottom_line button:contains(2 questions for you)", { count: 1 });
});

test("a line says its day when it doesn't stand under it", async () => {
    await openSeat({ between: [[ROUTINE, "2026-12-29 12:10:00"], [ROUTINE, "2026-12-29 12:20:00"]] });
    await contains(".lp_in_between button:contains(/In between · Dec 29, .*:10 to .*:20/)");
});

test("a line waits until its beginning is loaded, so it never shows only a part", () => {
    const said = (id) => ({ id, body: "<p>Said</p>", datetime: luxon.DateTime.fromISO(at("01:00:00")) });
    const end = { ...said(2), body: ROUTINE };
    const gapsIn = (loadOlder, ...messages) => [
        ...Thread.prototype.gapsIn.call({ props: { thread: { loadOlder, channel: {} } } }, messages).keys(),
    ];
    expect(gapsIn(true, end, said(3))).toEqual([]);
    expect(gapsIn(false, end, said(3))).toEqual([3]);
    expect(gapsIn(true, said(1), end, said(3))).toEqual([3]);
});

test("a jump to a routine end shows it in full and leaves the line as it was", async () => {
    const { thread, ids } = await openSeat({ between: [[ROUTINE, "2027-01-01 01:29:00"], [ROUTINE, "2027-01-01 01:31:00"]] });
    await contains(".lp_in_between");
    thread.highlightMessage = ids[1];
    await contains(".o-mail-Message:contains(A routine end) .o-mail-Message-bubble");
    await contains(".lp_in_between button:contains(/:29 to .*:31/)", { count: 1 });
});

for (const [where, readUpTo] of [["its first unread message", 0], ["its end", 10_000]]) {
    test(`a chat that opens at ${where} loads past a hundred updates to what was said beyond them, and its line has each once`, async () => {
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
        await openSeat({ between: [...Array(100).keys()].map(() => [ROUTINE, "2027-01-01 00:10:00"]), readUpTo });
        await contains(".o-mail-Message:contains(An answer)");
        await contains(".o-mail-Message:contains(Thanks)");
        await contains(".lp_in_between", { count: 1 });
        await click(".lp_in_between button");
        await contains(".lp_routine_end", { count: 100 });
    });
}
