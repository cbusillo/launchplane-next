import { expect, test } from "@odoo/hoot";
import { queryAllTexts } from "@odoo/hoot-dom";
import { mockDate } from "@odoo/hoot-mock";
import { defineMailModels } from "@mail/../tests/mail_test_helpers";
import { defineModels, fields, models, mountView } from "@web/../tests/web_test_helpers";
import "@launchplane/recovery/time_or_date";

class Question extends models.Model {
    _name = "launchplane.question";
    since = fields.Datetime();
    _records = [
        { id: 1, since: "2026-12-30 00:10:00" },
        { id: 2, since: "2026-12-29 02:05:00" },
        { id: 3, since: "2026-12-29 02:00:00" },
        { id: 4, since: "2026-12-25 03:00:00" },
        { id: 5, since: "2025-12-24 17:00:00" },
    ];
}

defineMailModels();
defineModels([Question]);

const field = /* language=XML */ `<field name="since" widget="launchplane_time_or_date"/>`;
const shown = ["7:10 PM", "9:05 PM", "Dec 28", "Dec 24", "Dec 24, 2025"];

test("a list shows the reader's own time for 24 hours, then the date, with only another year named", async () => {
    mockDate("2026-12-30 02:00:00", "America/New_York");
    await mountView({ type: "list", resModel: "launchplane.question", arch: `<list>${field}</list>` });
    expect(queryAllTexts(".o_data_cell[name=since]")).toEqual(shown);
});

test("a phone card shows the same time or date as the list", async () => {
    mockDate("2026-12-30 02:00:00", "America/New_York");
    await mountView({
        type: "kanban", resModel: "launchplane.question",
        arch: `<kanban><templates><t t-name="card">${field}</t></templates></kanban>`,
    });
    expect(queryAllTexts(".o_kanban_record:not(.o_kanban_ghost) [name=since]")).toEqual(shown);
});
