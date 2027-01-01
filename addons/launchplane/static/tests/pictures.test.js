import { expect, test } from "@odoo/hoot";
import { contains, defineMailModels, openDiscuss, start, startServer } from "@mail/../tests/mail_test_helpers";
import { getService, onRpc } from "@web/../tests/web_test_helpers";
import "@launchplane/seat_chat/pictures";

defineMailModels();

const PICKER = ".o-mail-Composer input[type=file]";

for (const seat of [5, false]) {
    test(seat ? "a seat's chat asks the device for pictures a session can open" : "another chat takes any file", async () => {
        const pyEnv = await startServer();
        const channelId = pyEnv["discuss.channel"].create({ name: "Chat", channel_type: "channel" });
        onRpc("launchplane.question", "web_search_read", () => ({ length: 0, records: [] }));
        onRpc("launchplane.question", "formatted_read_group", () => []);
        onRpc("discuss.channel", "seat_updates", () => ({ works: false, news: [], unseen: 0, quiet: 0, more: false }));
        await start();
        getService("mail.store")["discuss.channel"].insert(channelId).session_seat = seat;
        await openDiscuss(channelId);
        await contains(PICKER, { visible: false });
        const accepted = document.querySelector(PICKER).accept;
        expect(seat ? accepted.startsWith("image/jpeg,") : accepted === "*").toBe(true);
    });
}
