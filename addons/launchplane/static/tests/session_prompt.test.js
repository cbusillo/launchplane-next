import { expect, test } from "@odoo/hoot";
import { advanceTime } from "@odoo/hoot-mock";
import { click, contains, defineMailModels, openDiscuss, start, startServer } from "@mail/../tests/mail_test_helpers";
import { getService, onRpc } from "@web/../tests/web_test_helpers";
import "@launchplane/seat_chat/session_prompt";

defineMailModels();

const COMMAND = "git push origin work/door\n  && echo '<b>done</b>'";
const ALLOW = ".lp_prompt_answer button:text(Allow once)";
const WAITING = { state: "waiting", note: "", by: "", at: "" };

async function openWith(...prompts) {
    const pyEnv = await startServer();
    const chat = pyEnv["discuss.channel"].create({ name: "Fix the door", channel_type: "group" });
    const ids = prompts.map(({ words }) => {
        const escaped = words.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
        const body = `<div class="lp_prompt"><strong>Fix the door asks for your permission</strong><pre class="lp_prompt_words">${escaped}</pre></div>`;
        return pyEnv["mail.message"].create({ body, model: "discuss.channel", res_id: chat, message_type: "comment" });
    });
    await start();
    await openDiscuss(chat);
    await contains(".lp_prompt", { count: prompts.length });
    const messages = ids.map((id) => getService("mail.store")["mail.message"].get(id));
    messages.forEach((message, index) => (message.session_prompt = { id: index + 1, ...WAITING, ...prompts[index].prompt }));
    await contains(".lp_prompt_answer", { count: prompts.length });
    return messages;
}

test("a press counts once the card has stood still, and sends the words that stand there", async () => {
    onRpc("launchplane.session.prompt", "answer_it", ({ args }) => {
        expect.step(args);
        return { id: args[0], state: "sending", note: "", by: "", at: "" };
    });
    await openWith({ words: COMMAND }, { words: "rm -r build" });
    await contains(`${ALLOW}:disabled`, { count: 2 });
    await advanceTime(1200);
    await contains(`${ALLOW}:enabled`, { count: 2 });
    await click(`${ALLOW}:eq(0)`);
    await expect.waitForSteps([[1, true, COMMAND]]);
    await contains(".lp_prompt_answer:eq(0):text(Sending…)");
    await contains(ALLOW, { count: 1 });
    await advanceTime(1200);
    await click(".lp_prompt_answer .btn-secondary:enabled");
    await expect.waitForSteps([[2, false, "rm -r build"]]);
});

test("a card that moved waits again before it takes a press", async () => {
    await openWith({ words: "ls" });
    await advanceTime(1200);
    await contains(`${ALLOW}:enabled`);
    document.querySelector(".lp_prompt_answer").closest(".o-mail-Message").style.transform = "translateY(40px)";
    await advanceTime(200);
    await contains(`${ALLOW}:disabled`);
    await advanceTime(1200);
    await contains(`${ALLOW}:enabled`);
});

test("a prompt that is over has no buttons and says what became of it", async () => {
    const at = "2027-01-01T20:03:00Z";
    await openWith(
        { words: "ls", prompt: { state: "allowed", by: "Chris", at } },
        { words: "ls", prompt: { state: "denied", by: "Chris", at } },
        { words: "ls", prompt: { state: "terminal" } },
        { words: "ls", prompt: { state: "gone" } },
        { words: "ls", prompt: { state: "away" } },
        { words: "", prompt: { state: "elsewhere", note: "It's too long to show whole." } }
    );
    await contains(".lp_prompt_answer button", { count: 0 });
    for (const [index, said] of [
        "Allowed by Chris",
        "Not allowed by Chris",
        "Answered in the terminal",
        "The session moved on",
        "isn't connected right now",
        "It's too long to show whole. Look at it in the terminal.",
    ].entries()) {
        await contains(`.lp_prompt_answer:eq(${index}):contains(${said})`);
    }
});
