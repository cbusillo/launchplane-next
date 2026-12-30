import { expect, test } from "@odoo/hoot";
import { edit, press } from "@odoo/hoot-dom";
import { mockUserAgent } from "@odoo/hoot-mock";
import { defineMailModels } from "@mail/../tests/mail_test_helpers";
import { contains, defineModels, fields, models, mountView, onRpc, patchWithCleanup } from "@web/../tests/web_test_helpers";
import "@launchplane/answer_box/answer_box";

class Question extends models.Model {
    _name = "launchplane.question";
    subject = fields.Char();
    _records = [{ id: 1, subject: "Paint it?" }];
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
