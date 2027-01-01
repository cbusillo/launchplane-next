import { expect, test } from "@odoo/hoot";
import { click, contains, defineMailModels, openDiscuss, start, startServer } from "@mail/../tests/mail_test_helpers";
import { getService, onRpc } from "@web/../tests/web_test_helpers";
import "@launchplane/seat_chat/questions";

defineMailModels();

const row = (id, more) => ({
    id, subject: `Question ${id}`, reason: "", to_do: false, brief: "", choices: [{ label: "Yes", recommended: true }], answer: false, withdrawn: false,
    waiting_on: "you", older_note: false, current_id: false, reading_id: false, older_id: false, replaced_by_id: false, ...more,
});
const ANSWERED = { answer: "Paint it blue.", waiting_on: "answered", current_id: { id: 1, confirmed_at: "2027-01-01 01:00:00" } };

async function openQuestions(questions, { allWaits } = {}) {
    const pyEnv = await startServer();
    const channelId = pyEnv["discuss.channel"].create({ name: "Seat", channel_type: "channel" });
    onRpc("launchplane.question", "web_search_read", async ({ kwargs: { domain, order, limit = 100 } }) => {
        if (order === "id desc") {
            await allWaits?.promise;
        }
        const upTo = domain.find(([field, operator]) => field === "id" && operator === "<=")?.[2] ?? Infinity;
        const all = order === "id desc" ? questions.filter(({ id }) => id <= upTo).toReversed() : questions.filter((each) => each.waiting_on === "you");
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
const asked = () => [...document.querySelectorAll(".lp_chat_question h3")].map((title) => title.textContent);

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
    expect(asked()).toEqual(["Q4Question 4", "Q3Question 3", "Q2Question 2", "Q1Question 1"]);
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
