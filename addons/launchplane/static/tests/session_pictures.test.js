import { expect, test } from "@odoo/hoot";
import { contains, defineMailModels, openDiscuss, start, startServer } from "@mail/../tests/mail_test_helpers";
import { getService } from "@web/../tests/web_test_helpers";
import "@launchplane/seat_chat/session_pictures";

defineMailModels();

test("a message says which file is missing and what each picture is, and nothing once it's here", async () => {
    const pyEnv = await startServer();
    const channelId = pyEnv["discuss.channel"].create({ name: "Seat", channel_type: "channel" });
    const id = pyEnv["mail.message"].create({ body: "<p>The new door</p>", model: "discuss.channel", res_id: channelId, message_type: "comment" });
    await start();
    await openDiscuss(channelId);
    await contains(".o-mail-Message:contains(The new door)");
    const LINES = ".lp_session_pictures";
    expect(LINES).toHaveCount(0);
    const message = getService("mail.store")["mail.message"].get(id);
    message.session_pictures = [
        { file: "door.png", caption: "", stands: "missing" },
        { file: "back.png", caption: "From behind", stands: "here" },
        { file: "plan.pdf", caption: "", stands: "not_a_picture" },
    ];
    await contains(`${LINES} > div`, { count: 3 });
    await contains(`${LINES} > div:eq(0):text(door.png isn't here. Open it in the terminal.)`);
    await contains(`${LINES} > div:eq(1):text(From behind)`);
    await contains(`${LINES} > div:eq(2):text(plan.pdf isn't here. Open it in the terminal.)`);
    message.session_pictures = [{ file: "door.png", caption: "", stands: "here" }];
    await contains(LINES, { count: 0 });
});
