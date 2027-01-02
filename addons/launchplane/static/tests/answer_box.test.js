import { expect, test } from "@odoo/hoot";
import { edit, press } from "@odoo/hoot-dom";
import { animationFrame, mockMatchMedia, mockUserAgent } from "@odoo/hoot-mock";
import { contains as holds, defineMailModels, pasteFiles } from "@mail/../tests/mail_test_helpers";
import { contains, defineModels, fields, mockService, models, mountView, onRpc, patchWithCleanup } from "@web/../tests/web_test_helpers";
import { location } from "@web/core/browser/browser";
import { _makeUser, user } from "@web/core/user";
import "@house_standard/color_scheme";
import "@launchplane/answer_box/answer_box";

const LEFT_TO_DO = `<div>You do: buy paint. <a class="btn" href="https://paint.example.test">Open paint.example.test</a></div>`;

class Question extends models.Model {
    _name = "launchplane.question";
    subject = fields.Char();
    answer = fields.Char();
    to_do = fields.Html();
    _records = [
        { id: 1, subject: "Paint it?", to_do: LEFT_TO_DO },
        { id: 2, subject: "Paint it?", to_do: LEFT_TO_DO, answer: "Blue" },
    ];
}

defineMailModels();
defineModels([Question]);

const devices = { iPad: { width: 834, height: 1194, sends: true }, iPhone: { width: 393, height: 852, sends: false } };

for (const [device, { width, height, sends }] of Object.entries(devices)) {
    test(`Enter ${sends ? "sends" : "starts a line"} on an ${device}, whatever the window's width`, async () => {
        mockUserAgent("ios");
        patchWithCleanup(screen, { width, height });
        onRpc("launchplane.question", "action_write_back", ({ kwargs }) => {
            expect.step(kwargs.text);
            return true;
        });
        await mountView({
            type: "form",
            resModel: "launchplane.question",
            resId: 1,
            arch: /* language=XML */ `<form><field name="subject"/><widget name="launchplane_answer_box" part="write"/></form>`,
        });
        await contains("textarea").click();
        await edit("Blue, please");
        await press("Enter");
        await expect.waitForSteps(sends ? ["Blue, please"] : []);
    });
}

test("a reply being typed survives the device turning dark", async () => {
    mockService("color_scheme", () => ({}));
    patchWithCleanup(user, _makeUser({ user_settings: { dark_mode_device_dependent: true } }));
    patchWithCleanup(location, { reload: () => expect.step("reload") });
    await mountView({
        type: "form",
        resModel: "launchplane.question",
        resId: 1,
        arch: /* language=XML */ `<form><field name="subject"/><widget name="launchplane_answer_box" part="write"/></form>`,
    });
    await contains("textarea").click();
    await edit("Blue, please");
    mockMatchMedia({ "prefers-color-scheme": "dark" });
    await animationFrame();
    expect.verifySteps([]);
    expect("textarea").toHaveValue("Blue, please");

    await edit("");
    mockMatchMedia({ "prefers-color-scheme": "light" });
    await animationFrame();
    expect.verifySteps(["reload"]);
});

test("what is left to do shows with its link once the question is answered", async () => {
    onRpc("launchplane.question", "read", () => [{ id: 1, message_ids: [] }]);
    const open = (resId) =>
        mountView({
            type: "form",
            resModel: "launchplane.question",
            resId,
            arch: /* language=XML */ `<form><field name="answer" invisible="1"/><field name="to_do" invisible="1"/><widget name="launchplane_answer_box" part="answer"/></form>`,
        });
    await open(1);
    expect("a[href='https://paint.example.test']").toHaveCount(0);
    await open(2);
    expect("a[href='https://paint.example.test']").toHaveCount(1);
});

test("retracting sends the answer it takes back, and asks nothing first", async () => {
    onRpc("launchplane.question", "read", () => [{ id: 2, message_ids: [] }]);
    onRpc("launchplane.question", "action_retract", ({ args }) => {
        expect.step(`retracts ${args[0]}`);
        return true;
    });
    await mountView({
        type: "form",
        resModel: "launchplane.question",
        resId: 2,
        arch: /* language=XML */ `<form><field name="answer" invisible="1"/><field name="to_do" invisible="1"/><widget name="launchplane_answer_box" part="answer"/></form>`,
    });
    await contains("button:contains(Retract answer)").click();
    await expect.waitForSteps(["retracts 2"]);
});

test("a picture pasted into the box goes along, also without words, and another file stays out", async () => {
    onRpc("launchplane.question", "action_write_back", ({ kwargs }) => {
        expect.step(`${kwargs.text || "no words"}, ${kwargs.pictures.length} picture`);
        return true;
    });
    await mountView({
        type: "form",
        resModel: "launchplane.question",
        resId: 1,
        arch: /* language=XML */ `<form><field name="subject"/><widget name="launchplane_answer_box" part="write"/></form>`,
    });
    expect("button:contains(Send)").not.toBeEnabled();
    await pasteFiles("textarea", [new File(["words"], "notes.txt", { type: "text/plain" })]);
    await holds(".o_notification:text('Only pictures can go here: PNG, JPEG, WebP or GIF.')");
    expect("button:contains(Send)").not.toBeEnabled();

    const picture = () => new File(["picture"], "corner.png", { type: "image/png" });
    await pasteFiles("textarea", [picture()]);
    await holds(".o-mail-AttachmentContainer:not(.o-isUploading)");
    await contains("button:contains(Send)").click();
    await expect.waitForSteps(["no words, 1 picture"]);
    await holds(".o-mail-AttachmentContainer", { count: 0 });

    await pasteFiles("textarea", [picture()]);
    await holds(".o-mail-AttachmentContainer:not(.o-isUploading)");
    await contains("textarea").click();
    await edit("This corner");
    await contains("button:contains(Send)").click();
    await expect.waitForSteps(["This corner, 1 picture"]);
});

test("a picture waiting on one question keeps the page while another question shows", async () => {
    mockService("color_scheme", () => ({}));
    patchWithCleanup(user, _makeUser({ user_settings: { dark_mode_device_dependent: true } }));
    patchWithCleanup(location, { reload: () => expect.step("reload") });
    await mountView({
        type: "form",
        resModel: "launchplane.question",
        resId: 1,
        resIds: [1, 2],
        arch: /* language=XML */ `<form><field name="subject"/><widget name="launchplane_answer_box" part="write"/></form>`,
    });
    await pasteFiles("textarea", [new File(["picture"], "corner.png", { type: "image/png" })]);
    await holds(".o-mail-AttachmentContainer:not(.o-isUploading)");
    await contains(".o_pager_next").click();
    await holds(".o-mail-AttachmentContainer", { count: 0 });
    mockMatchMedia({ "prefers-color-scheme": "dark" });
    await animationFrame();
    expect.verifySteps([]);
});
