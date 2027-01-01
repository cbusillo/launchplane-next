import { expect, test } from "@odoo/hoot";
import { manuallyDispatchProgrammaticEvent, tick } from "@odoo/hoot-dom";
import { contains, defineMailModels, getIndexedDB, insertText, openDiscuss, start, startServer, triggerHotkey } from "@mail/../tests/mail_test_helpers";
import { getService, makeServerError, onRpc } from "@web/../tests/web_test_helpers";
import "@launchplane/seat_chat/refused";

defineMailModels();

const REASON = "This looks like it has a secret in it.";

async function sendWords({ seat, answer, next = "" }) {
    const pyEnv = await startServer();
    const channelId = pyEnv["discuss.channel"].create({ name: "Seat", channel_type: "channel" });
    let posts = 0;
    const typed = Promise.withResolvers();
    onRpc("/mail/message/post", async () => {
        posts++;
        await typed.promise;
        throw answer();
    });
    onRpc("launchplane.question", "web_search_read", () => ({ length: 0, records: [] }));
    onRpc("launchplane.question", "formatted_read_group", () => []);
    onRpc("discuss.channel", "seat_updates", () => ({ works: false, news: [], unseen: 0, quiet: 0, more: false }));
    await start();
    await openDiscuss(channelId);
    await contains(".o-mail-Composer-input");
    const channel = getService("mail.store")["discuss.channel"].get(channelId);
    channel.session_seat = seat;
    await insertText(".o-mail-Composer-input", "First line");
    await triggerHotkey("Enter");
    await contains(".o-mail-Composer-input", { value: "" });
    if (next) {
        await insertText(".o-mail-Composer-input", next);
    }
    typed.resolve();
    return { composer: channel.composer, posts: () => posts };
}

test("words that Launchplane refuses go back into the box with the reason, and no draft of them is stored", async () => {
    const { composer, posts } = await sendWords({ seat: 5, answer: () => makeServerError({ message: REASON }) });
    await contains(`.o_notification:contains(${REASON})`);
    await contains(".o-mail-Composer-input", { value: "First line" });
    await contains(".o-mail-Message", { count: 0 });
    await manuallyDispatchProgrammaticEvent(window, "beforeunload");
    await tick();
    expect(await getIndexedDB("composer", composer.localId)).toBe(undefined);
    expect(posts()).toBe(1);
});

test("refused words stand apart from what was typed since", async () => {
    await sendWords({ seat: 5, answer: () => makeServerError({ message: REASON }), next: "Second" });
    await contains(".o-mail-Composer-input", { value: "First line\n\nSecond" });
});

test("refused words in another chat stay as Odoo has them", async () => {
    await sendWords({ seat: false, answer: () => makeServerError({ message: REASON }) });
    await contains(".o-mail-Message", { text: "First line" });
    await contains(".o-mail-Composer-input", { value: "" });
});
