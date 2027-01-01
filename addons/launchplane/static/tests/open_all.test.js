import { animationFrame, expect, test } from "@odoo/hoot";
import { click, contains, defineMailModels, openDiscuss, start, startServer } from "@mail/../tests/mail_test_helpers";
import { getService, MockServer, onRpc, serverState } from "@web/../tests/web_test_helpers";
import "@launchplane/seat_chat/questions";

defineMailModels();

const WORKSHOP = { id: 5, display_name: "Workshop" };
const WEBSITES = { id: 6, display_name: "Websites" };
const row = (id, more) => ({
    id, subject: `Question ${id}`, reason: "", to_do: false, brief: "", choices: [{ label: "Yes", recommended: true }], answer: false, withdrawn: false,
    waiting_on: "you", older_note: false, current_id: false, reading_id: false, older_id: false, replaced_by_id: false, create_uid: WORKSHOP, ...more,
});
const ANSWERED = { answer: "Paint it blue.", waiting_on: "answered", current_id: { id: 1, confirmed_at: "2027-01-01 01:00:00" } };

async function openQuestions(questions, { allWaits } = {}) {
    const pyEnv = await startServer();
    const channelId = pyEnv["discuss.channel"].create({ name: "Seat", channel_type: "channel" });
    onRpc("launchplane.question", "web_search_read", async ({ kwargs: { domain, order, limit = 100 } }) => {
        if (!domain.some(([field, operator]) => field === "id" && operator === "in")) {
            await allWaits?.promise;
        }
        const upTo = domain.find(([field, operator]) => field === "id" && operator === "<=")?.[2] ?? Infinity;
        const seat = domain.find(([field]) => field === "create_uid")?.[2];
        const asked = questions.filter((each) => !seat || (each.create_uid?.id || seat) === seat);
        const kept = domain.find(([field, operator]) => field === "id" && operator === "in")?.[2];
        const wanted = asked.filter((each) => (kept ? each.waiting_on === "you" || kept.includes(each.id) : each.id <= upTo));
        const all = order === "id desc" ? wanted.toReversed() : wanted;
        return { length: all.length, records: all.slice(0, limit) };
    });
    onRpc("launchplane.question", "read", () => [{ message_ids: [] }]);
    onRpc("launchplane.question", "formatted_read_group", () => []);
    onRpc("discuss.channel", "seat_updates", () => ({ works: false, news: [], unseen: 0, quiet: 0, more: false }));
    await start();
    getService("mail.store")["discuss.channel"].insert(channelId).session_seat = 5;
    await openDiscuss(channelId);
    await contains(".o-mail-Composer-input");
    await click("button[name='launchplane-questions']");
}

const ALL = ".btn-group[aria-label='Which questions'] button:text(All)";
const ALL_SEATS = ".btn-group[aria-label='Whose questions'] button:text(All seats)";
const SHORT = ".lp_question_short";
const asked = () =>
    [...document.querySelectorAll(".lp_chat_question")].map((each) => each.querySelector("h3, .lp_question_short").textContent.trim());

// On a phone the way to the list is a menu of Odoo's.
test.tags("desktop");
test("All shows every question newest first, with its answer or that it was withdrawn, and Open only what waits", async () => {
    const questions = [row(1), row(2, ANSWERED), row(3, { withdrawn: "Settled itself.", waiting_on: "withdrawn" }), row(4)];
    await openQuestions(questions);
    await contains(".lp_chat_question", { count: 2 });
    expect(asked()).toEqual(["Q1Question 1", "Q4Question 4"]);
    await contains("button:contains(Open 2)");
    await click(ALL);
    await contains(".lp_chat_question", { count: 4 });
    expect(asked()).toEqual(["Q4Question 4", "Q3Question 3", "Q2Question 2Paint it blue.", "Q1Question 1"]);
    await contains("button:contains(Retract answer)", { count: 0 });
    await click(SHORT);
    await contains(".lp_chat_question:contains(Paint it blue.) button:contains(Retract answer)");
    await contains(".lp_withdrawn:contains(Settled itself.)", { count: 1 });
    questions.push(row(5));
    await getService("launchplane.seat_questions").of(5).load();
    await contains("button:contains(Open 3)");
    await contains(".lp_chat_question", { count: 4 });
    await click("button:contains(Open 3)");
    await contains(".lp_chat_question", { count: 3 });
});

test.tags("desktop");
test("with nothing open, one press leads to all, twenty at a time", async () => {
    await openQuestions(Array.from({ length: 25 }, (_, index) => row(index + 1, ANSWERED)));
    await click("button:contains(Show all)");
    await contains(".lp_chat_question", { count: 20 });
    await click("button:contains(Show more)");
    await contains(".lp_chat_question", { count: 25 });
    await contains("button:contains(Show more)", { count: 0 });
});

test.tags("desktop");
test("no press lands on another question while All replaces the open ones, and an update meanwhile isn't lost", async () => {
    const questions = [row(1), row(2, ANSWERED)];
    const allWaits = Promise.withResolvers();
    await openQuestions(questions, { allWaits });
    await contains(".lp_chat_question", { count: 1 });
    await click(ALL);
    await contains(".lp_chat_question.pe-none", { count: 1 });
    questions[0] = row(1, { ...ANSWERED, answer: "Not at all." });
    const loaded = getService("launchplane.seat_questions").of(5).load();
    allWaits.resolve();
    await loaded;
    await contains(".lp_chat_question", { count: 2 });
    await contains(".lp_chat_question:contains(Not at all.)");
    await contains(".lp_chat_question.pe-none", { count: 0 });
});

test.tags("desktop");
test("the list goes along to another seat's chat, starts there at Open, and its buttons answer that seat's question", async () => {
    const questions = [row(1), row(2, ANSWERED), row(3, { create_uid: WEBSITES })];
    await openQuestions(questions);
    await click(ALL);
    await contains(".lp_chat_question", { count: 2 });
    const store = getService("mail.store");
    const [other] = await getService("orm").create("discuss.channel", [{ name: "Another seat", channel_type: "channel" }]);
    store["discuss.channel"].insert(other).session_seat = 6;
    // Inside the open page, as a press in the list of chats does it.
    store["discuss.channel"].get(other).thread.setAsDiscussThread();
    await contains(".lp_chat_question", { count: 1 });
    expect(asked()).toEqual(["Q3Question 3"]);
    await contains("button:contains(Open 1)[aria-pressed='true']");
    onRpc("launchplane.question", "action_choose", ({ args }) => {
        expect.step(args[0]);
        return true;
    });
    await click(".lp_chat_question button:text(Yes)");
    await expect.waitForSteps([3]);
});

test.tags("desktop");
test("all seats show the newest question first with whose it is, and one of another seat says where words go", async () => {
    await openQuestions([row(1, { create_uid: WEBSITES }), row(2), row(3, { create_uid: WEBSITES }), row(4, { ...ANSWERED, create_uid: WEBSITES })]);
    await contains(".lp_chat_question", { count: 1 });
    await contains(".lp_chat_question:contains(Workshop)", { count: 0 });
    await click(ALL_SEATS);
    await contains(".lp_chat_question", { count: 3 });
    expect(asked()).toEqual(["Q3Question 3", "Q2Question 2", "Q1Question 1"]);
    await contains("button:contains(Open 3)");
    await contains(".lp_chat_question:contains(Websites):contains(Words in this chat go to)", { count: 2 });
    await contains(".lp_chat_question:contains(Workshop):contains(Words in this chat go to)", { count: 0 });
    await click(ALL);
    await contains(".lp_chat_question", { count: 4 });
    await contains(`${SHORT}:contains(Websites Q4)`);
    await click("button:text(This seat)");
    await contains(".lp_chat_question", { count: 1 });
    await contains(`${ALL}[aria-pressed='true']`);
});

test.tags("desktop");
test("an answer makes one line of its question in the same place, which keeps what is left to do and opens again", async () => {
    const questions = [row(1), row(2), row(3)];
    await openQuestions(questions);
    await contains(".lp_chat_question", { count: 3 });
    const answered = { ...ANSWERED, to_do: "<div>You do: open the door</div>" };
    const answers = async (more) => {
        questions[1] = row(2, { ...answered, ...more });
        await getService("launchplane.seat_questions").of(5).load();
    };
    await answers();
    await contains(SHORT, { count: 1 });
    expect(asked()).toEqual(["Q1Question 1", "Q2Question 2Paint it blue.", "Q3Question 3"]);
    await contains(".lp_chat_question.pe-none", { count: 3 });
    await contains(".lp_chat_question:eq(1):contains(You do: open the door)");
    await contains(".lp_chat_question.pe-none", { count: 0 });
    await click(SHORT);
    await contains(".lp_chat_question:eq(1) button:contains(Change answer)");
    await answers({ answer: "Paint it red.", current_id: { id: 9, confirmed_at: "2027-01-01 02:00:00" } });
    await contains(`${SHORT}:contains(Paint it red.)`);
});

test.tags("desktop");
test("the way into the chat of another seat's question opens that seat's chat at the message", async () => {
    await openQuestions([row(1, { create_uid: WEBSITES })]);
    const [other] = await getService("orm").create("discuss.channel", [{ name: "Websites", channel_type: "channel" }]);
    const message = await getService("orm").create("mail.message", [{ body: "About Q1", model: "discuss.channel", res_id: other }]);
    onRpc("launchplane.question", "find_in_chat", () => ({ chat: other, message: message[0] }));
    await click(ALL_SEATS);
    await click(".lp_chat_question button[title='In the chat']");
    await contains(".o-mail-DiscussContent-threadName[title='Websites'], .o-mail-DiscussContent-header:contains(Websites)");
    await contains(".o-mail-Message:contains(About Q1)");
});

function tells(seat) {
    const [director] = MockServer.env["res.partner"].browse(serverState.partnerId);
    MockServer.env["bus.bus"]._sendone(director, "launchplane.questions", { seat });
}

test.tags("desktop");
test("all seats hear when any question changes, and no press lands on another one when a new one comes on top", async () => {
    const questions = [row(1), row(2, { create_uid: WEBSITES })];
    await openQuestions(questions);
    await click(ALL_SEATS);
    await contains("button:contains(Open 2)");
    await contains(".lp_chat_question.pe-none", { count: 0 });
    questions.push(row(3, { create_uid: WEBSITES }));
    tells(WEBSITES.id);
    await contains("button:contains(Open 3)");
    await contains(".lp_chat_question.pe-none", { count: 3 });
    await contains(".lp_chat_question.pe-none", { count: 0 });
});

test.tags("desktop");
test("the list of all seats loads only while it is shown, and a seat's own hears when another one replaces its answer", async () => {
    const questions = [row(1), row(2)];
    await openQuestions(questions);
    await contains(".lp_chat_question", { count: 2 });
    onRpc("launchplane.question", "web_search_read", ({ kwargs: { domain } }) => {
        expect.step(domain.some(([field]) => field === "create_uid") ? "this seat" : "all seats");
    });
    await click(ALL_SEATS);
    await expect.waitForSteps(["all seats"]);
    await click("button:text(This seat)");
    await expect.waitForSteps(["this seat"]);
    questions[0] = row(1, ANSWERED);
    tells(WORKSHOP.id);
    await expect.waitForSteps(["this seat"]);
    await contains(SHORT, { count: 1 });
    questions[0] = row(1, { ...ANSWERED, older_note: "<div>Green stands now.</div>", replaced_by_id: { id: 8 } });
    tells(WEBSITES.id);
    await expect.waitForSteps(["this seat"]);
    await contains(".lp_chat_question:contains(Green stands now.)");
    await contains(SHORT, { count: 0 });
});

test.tags("desktop");
test("an answer being changed in one list isn't open in the other", async () => {
    await openQuestions([row(1, ANSWERED)]);
    await click(ALL);
    await click(SHORT);
    await click("button:contains(Change answer)");
    await contains("button:contains(Keep it)");
    await click(ALL_SEATS);
    await contains("button:contains(Change answer)");
    await contains("button:contains(Keep it)", { count: 0 });
});

test.tags("desktop");
test("a load of All that fails leads back to Open, unless another list is shown by then", async () => {
    await openQuestions([row(1), row(2, ANSWERED)]);
    await contains(".lp_chat_question", { count: 1 });
    let fails = Promise.withResolvers();
    onRpc("launchplane.question", "web_search_read", async ({ kwargs: { domain } }) => {
        const waits = fails?.promise;
        if (waits && !domain.some(([field, operator]) => field === "id" && operator === "in")) {
            fails = undefined;
            await waits;
            throw new Error("Too late");
        }
    });
    expect.errors(2);
    const first = fails;
    await click(ALL);
    await contains(`${ALL}[aria-pressed='true']`);
    await click(ALL_SEATS);
    await contains(".lp_chat_question", { count: 2 });
    first.resolve();
    await expect.waitForErrors([/Too late/]);
    await animationFrame();
    expect(`${ALL}[aria-pressed='true']`).toHaveCount(1);
    await click("button:contains(Open 1)");
    await contains(".lp_chat_question", { count: 1 });
    fails = Promise.withResolvers();
    fails.resolve();
    await click(ALL);
    await expect.waitForErrors([/Too late/]);
    await animationFrame();
    expect(`${ALL}[aria-pressed='false']`).toHaveCount(1);
});
