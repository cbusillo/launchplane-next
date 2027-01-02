import { expect, test } from "@odoo/hoot";
import { queryFirst } from "@odoo/hoot-dom";
import { advanceTime } from "@odoo/hoot-mock";
import { contains, defineMailModels, openDiscuss, start, startServer } from "@mail/../tests/mail_test_helpers";
import { onRpc } from "@web/../tests/web_test_helpers";
import "@launchplane/seat_chat/session_prompt";

defineMailModels();

const COMMAND = "git push origin work/door\n  && echo '<b>done</b>'";
const ALLOW = ".lp_prompt_answer button:text(Allow once)";
const WAITING = { offer: 3, state: "waiting", is_over: false, note: "", by: "", at: "" };

let stands;

// A press alone. The helper for a click would first scroll to the button, and a card that moves takes no press.
async function press(button, ready) {
    await advanceTime(1200);
    await contains(`${button}:enabled`, { count: ready });
    await advanceTime(1200);
    queryFirst(button).click();
}

async function openWith(...prompts) {
    const pyEnv = await startServer();
    const chat = pyEnv["discuss.channel"].create({ name: "Fix the door", channel_type: "group" });
    const ids = prompts.map(({ words, boxes }) => {
        const escaped = words.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
        const body = `<div class="lp_prompt"><strong>Fix the door asks for your permission</strong>${boxes ?? `<pre class="lp_prompt_words">${escaped}</pre>`}</div>`;
        return pyEnv["mail.message"].create({ body, model: "discuss.channel", res_id: chat, message_type: "comment" });
    });
    stands = Object.fromEntries(ids.map((id, index) => [id, { id, ...WAITING, ...prompts[index].prompt }]));
    onRpc("launchplane.session.prompt", "how_it_stands", ({ args }) => stands[args[0]]);
    onRpc("launchplane.session.prompt", "answer_it", ({ args }) => {
        expect.step([ids.indexOf(args[0]), ...args.slice(1)]);
        Object.assign(stands[args[0]], { state: "sending" });
        return true;
    });
    await start();
    await openDiscuss(chat);
    await contains(".lp_prompt_answer", { count: prompts.length });
    return ids;
}

// On a phone two cards make the chat scroll by itself, and a card that moves takes no press.
test.tags("desktop");
test("a press counts once the card has stood still, and sends the words that stand there", async () => {
    await openWith({ words: COMMAND }, { words: "rm -r build" });
    await contains(`${ALLOW}:disabled`, { count: 2 });
    await advanceTime(1200);
    await contains(`${ALLOW}:enabled`, { count: 2 });
    await press(ALLOW, 2);
    await expect.waitForSteps([[0, 3, true, COMMAND]]);
    await contains(".lp_prompt_answer:eq(0):text(Sending…)");
    await contains(ALLOW, { count: 1 });
    await advanceTime(1200);
    await press(".lp_prompt_answer .btn-secondary", 1);
    await expect.waitForSteps([[1, 3, false, "rm -r build"]]);
});

test("a press sends every part that stands on the card, just as it stands there", async () => {
    const part = (name, words) =>
        `<div class="lp_prompt_part"><span class="lp_prompt_name">${name}</span> <code class="lp_prompt_words lp_box">${words}</code></div>`;
    await openWith({ words: "", boxes: part("Tool", "Edit") + part("Old", "\n\n  old &amp; &lt;b&gt;\n") + part("New (empty)", "") });
    await press(ALLOW, 1);
    await expect.waitForSteps([[0, 3, true, "Tool\x1fEdit\x1eOld\x1f\n\n  old & <b>\n\x1eNew (empty)\x1f"]]);
});

test("a card that has just moved takes no press, also between two looks", async () => {
    await openWith({ words: "ls" });
    await advanceTime(1200);
    await contains(`${ALLOW}:enabled`);
    const button = document.querySelector(".lp_prompt_answer .btn-primary");
    button.closest(".o-mail-Message").style.transform = "translateY(4px)";
    button.click();
    await advanceTime(200);
    await contains(`${ALLOW}:disabled`);
    expect.verifySteps([]);
    await advanceTime(1200);
    await contains(`${ALLOW}:enabled`);
    await press(ALLOW, 1);
    await expect.waitForSteps([[0, 3, true, "ls"]]);
});

test("a message that grows around its buttons doesn't swallow a press", async () => {
    await openWith({ words: "ls" });
    await advanceTime(1200);
    await contains(`${ALLOW}:enabled`);
    const button = document.querySelector(".lp_prompt_answer .btn-primary");
    button.parentElement.style.width = "calc(100% + 30px)";
    button.click();
    await expect.waitForSteps([[0, 3, true, "ls"]]);
});

test("a page that missed what happened asks again, and nothing brings back what is over", async () => {
    const [id] = await openWith({ words: "ls" });
    stands[id] = { ...stands[id], state: "unsure", answer: "allowed" };
    await advanceTime(16_000);
    await contains(".lp_prompt_answer:contains(never confirmed it)");
    stands[id] = { ...stands[id], state: "terminal", is_over: true };
    await advanceTime(16_000);
    await contains(".lp_prompt_answer:text(Answered in the terminal)");
    stands[id] = { ...stands[id], state: "waiting", is_over: false };
    await advanceTime(16_000);
    await contains(".lp_prompt_answer:text(Answered in the terminal)");
});

test("a prompt that is over has no buttons and says what became of it", async () => {
    const at = "2027-01-01T20:03:00Z";
    await openWith(
        { words: "ls", prompt: { state: "allowed", by: "Chris", at } },
        { words: "ls", prompt: { state: "denied", by: "Chris", at } },
        { words: "ls", prompt: { state: "terminal" } },
        { words: "ls", prompt: { state: "gone" } },
        { words: "ls", prompt: { state: "away" } },
        { words: "ls", prompt: { state: "unsure", answer: "allowed", by: "Chris", at } },
        { words: "", prompt: { state: "elsewhere", note: "It's too long to show whole." } }
    );
    await contains(".lp_prompt_answer button", { count: 0 });
    for (const [index, said] of [
        "Allowed by Chris",
        "Not allowed by Chris",
        "Answered in the terminal",
        "The session moved on",
        "isn't connected right now",
        "but the session never confirmed it. Look in the terminal.",
        "It's too long to show whole. Look at it in the terminal.",
    ].entries()) {
        await contains(`.lp_prompt_answer:eq(${index}):contains(${said})`);
    }
});
