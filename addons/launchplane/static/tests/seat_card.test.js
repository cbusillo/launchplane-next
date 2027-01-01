import { expect, test } from "@odoo/hoot";
import { click, contains, defineMailModels, openDiscuss, start, startServer } from "@mail/../tests/mail_test_helpers";
import { getService, onRpc } from "@web/../tests/web_test_helpers";
import "@launchplane/seat_chat/seat_card";

defineMailModels();

const update = (id, headline, more) => ({ id, at: "2027-01-01T01:00:00Z", headline, is_new: true, ...more });

async function openSeat({ works = false, news = [], unseen = 0, quiet = 0 }) {
    const pyEnv = await startServer();
    const channelId = pyEnv["discuss.channel"].create({ name: "Seat", channel_type: "channel" });
    for (const body of ["<p>An answer</p>", '<div class="lp_formatted lp_update"><p>Folded</p></div>']) {
        pyEnv["mail.message"].create({ body, model: "discuss.channel", res_id: channelId, message_type: "comment" });
    }
    const seen = [];
    onRpc("discuss.channel", "seat_updates", () => ({ works, news, unseen: seen.length ? 0 : unseen, quiet, more: false }));
    onRpc("discuss.channel", "read_seat_update", ({ args }) => `<p>All of ${args[1]}</p>`);
    onRpc("discuss.channel", "see_seat_updates", ({ args }) => seen.push(args[1]) && true);
    onRpc("launchplane.question", "web_search_read", () => ({ length: 0, records: [] }));
    onRpc("launchplane.question", "formatted_read_group", () => []);
    await start();
    getService("mail.store")["discuss.channel"].insert(channelId).session_seat = 5;
    await openDiscuss(channelId);
    return seen;
}

test("the card shows the newest headline, its list counts as seen, and a press shows the whole message", async () => {
    const seen = await openSeat({ news: [update(9, "Third"), update(8, "Second")], unseen: 2, quiet: 1 });
    await contains(".lp_seat_card_head:contains(Third):contains(2 new)");
    await click(".lp_seat_card_head");
    await contains(".lp_seat_update", { count: 2 });
    await contains(".lp_seat_card:contains(and 1 check without news)");
    await click(".lp_seat_update button:contains(Second)");
    await contains(".lp_seat_update:contains(All of 8)");
    expect(seen).toEqual([9]);
    await click(".lp_seat_card_head");
    await contains(".lp_seat_card", { count: 0 });
});

test("the chat leaves out what is folded, and an idle seat with nothing new has no card", async () => {
    await openSeat({ news: [update(9, "Seen already", { is_new: false })] });
    await contains(".o-mail-Message:contains(An answer)");
    expect(".o-mail-Message:contains(Folded)").toHaveCount(0);
    expect(".lp_seat_card").toHaveCount(0);
});

test("a seat that works shows its card even when everything was seen", async () => {
    await openSeat({ works: true, news: [update(9, "Seen already", { is_new: false })] });
    await contains(".lp_seat_card_head:contains(Seen already) .lp_works");
});
