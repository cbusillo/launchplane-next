import json
import shlex
from collections.abc import Generator
from pathlib import Path
from uuid import uuid4

import pytest
from playwright.sync_api import Browser, expect

from tests.bed import (
    ask,
    needs_test_bed,
    odoo_directory,
    on_control,
    on_scratch,
    request_ended,
    stopped_executor,
    wait_for,
)
from tests.test_bed_planned_release import NEW, OLD, SEED, Site, in_worker
from tests.test_bed_stuck_site import PICTURES, SitePage, begun, reads
from tests.test_bed_stuck_site import browser as browser

pytestmark = [needs_test_bed, pytest.mark.isolated_bed(shared_as="bot")]
BOT = {"single_instance": True, "health_path": "/heartbeat", "port": 80}
# Launchplane hides these values wherever they appear, so they are as long as real ones.
KEYS = {
    "DISCORD_BLUE_GUILD_ID": "418273650918273641",
    "DISCORD_BLUE_BOT_CHANNEL_ID": "527384961027384952",
    "DISCORD_BLUE_SPAWNED_CHANNEL_ID": "638495072138495063",
    "DISCORD_BLUE_AUTO_JOIN_USER_IDS": "749506183249506174",
}
TRYING = "The previous version couldn't restart. Trying again."
VOLUME = """
from contextlib import closing
from launchplane.instance import LaneBuild
from launchplane.product import Product
from odoo.addons.launchplane.boundary import process_secrets
from odoo.addons.launchplane.hosts import default_host_record, host_connection
name, build, description = payload
run = Product.model_validate(description).run
with closing(host_connection(default_host_record(env)).connect(process_secrets)) as host:
    private = host.bot_inputs(LaneBuild(product=name, lane="production", build=build, run=run, published=True))
    print(json.dumps(host.bot_volume(name, private, production=True, create=True)))
"""
# Only a published build may run as a bot, and nothing publishes one for this practice.
ON_TESTING = """
from contextlib import closing
from odoo import fields
from launchplane.act import Lanes
from launchplane.instance import LaneBuild, new_generation
from launchplane.product import Product
from launchplane.telling import Witness
from odoo.addons.launchplane.backup_work import ProductionStorage
from odoo.addons.launchplane.boundary import process_secrets
from odoo.addons.launchplane.hosts import default_host_record, host_connection
name, build, description = payload
host_row, plain = default_host_record(env), Product.model_validate(description)
product, generation = env["launchplane.product"].search([("name", "=", name)]), new_generation()
with closing(host_connection(host_row).connect(process_secrets)) as host:
    proxy = ProductionStorage.for_registration(product).proxy(host)
    target = LaneBuild(product=name, lane="testing", build=build, settings_revision=plain.settings_revision, published=True)
    moved = Lanes(host, proxy, lambda _name: plain).move(target, generation, 1, Witness(generation=generation, attempt=1))
assert moved.outcome == "switched", moved
env["launchplane.request"].create({
    "product": name, "product_id": product.id, "lane": "testing", "host_id": host_row.id, "work": "moving", "build": build,
    "stands": "done", "ended_at": fields.Datetime.now(), "generation": generation, "release_verdict": "committed",
    "answer": moved.model_dump(mode="json"),
})
env.cr.commit()
print(json.dumps(True))
"""
# Stands in for Discord: while it is up, every running copy hears from it. A stopped copy forgets what it heard, as a bot
# that starts again has to connect first. It also counts the live copies.
DISCORD = """
echo '{"status":"down"}' > /tmp/NAME.down
ok='{"status":"ok","components":{"discord":{"status":"ok","gateway":{"reason":"recent_ack"}}}}'
while :; do
    if [ -e /tmp/NAME.up ]; then says=$ok; else says='{"status":"down"}'; fi
    for copy in $(docker ps -q --filter label=launchplane.product=NAME); do
        printf %s "$says" | docker exec -i "$copy" sh -c 'cat > /usr/local/apache2/htdocs/heartbeat' 2>/dev/null
    done
    for copy in $(docker ps -aq --filter label=launchplane.product=NAME --filter status=exited); do
        docker cp -q /tmp/NAME.down "$copy:/usr/local/apache2/htdocs/heartbeat" 2>/dev/null
    done
    docker ps -q --filter label=launchplane.product=NAME --filter label=launchplane.lane=production | wc -l >> /tmp/NAME.copies
    sleep 0.5
done
"""


class Discord:
    def __init__(self, name: str) -> None:
        self.name = name
        script = shlex.quote(DISCORD.replace("NAME", name))
        # A service, because a process left behind by the shell keeps the connection open.
        on_scratch(
            f"touch /tmp/{name}.up && printf %s {script} > /tmp/{name}.sh && systemd-run --collect --unit={name} sh /tmp/{name}.sh"
        )

    def goes_down(self) -> None:
        on_scratch(f"rm -f /tmp/{self.name}.up")

    def comes_back(self) -> None:
        on_scratch(f"touch /tmp/{self.name}.up")

    @property
    def most_copies(self) -> int:
        return int(on_scratch(f"sort -n /tmp/{self.name}.copies | tail -1"))


@pytest.fixture(scope="module")
def discord() -> Generator[Discord]:
    made = Discord(f"bot-{uuid4().hex[:8]}")
    yield made
    on_scratch(f"systemctl stop {made.name}")


@pytest.fixture(scope="module")
def bot(discord: Discord) -> Site:
    name = discord.name
    on_scratch(f"docker pull --quiet {OLD} && docker pull --quiet {NEW}")
    deploy = odoo_directory()
    live = f"{deploy}/private/production-settings/{name}"
    folders = {f"{live}/production/initial": "live", f"{deploy}/tls/testing-settings/{name}/testing": "test"}
    for folder, lane in folders.items():
        keys = KEYS | {"DISCORD_TOKEN": f"{lane}-token-{uuid4().hex}", "AGENT_SESSION_TOKEN": f"{lane}-bridge-{uuid4().hex}"}
        files = " && ".join(f"printf %s {value} > {folder}/{key}" for key, value in keys.items())
        on_control(f"mkdir -p {folder} && {files} && chmod -R a+rX {folder} && chmod a+rx $(dirname {folder})")
    with stopped_executor():
        pass
    volume = in_worker(VOLUME, name, OLD, BOT)
    on_scratch(f"docker run --rm --volume {volume}:/state {OLD} sh -c 'echo kept > /state/state.json'")
    made = Site(name, in_worker(SEED, [name], OLD, BOT)[name])
    in_worker(ON_TESTING, name, NEW, BOT)
    return made


def live_copies(bot: Site) -> dict[str, str]:
    marks = f"--filter label=launchplane.product={bot.name} --filter label=launchplane.lane=production"
    lines = on_scratch(f"docker ps -a {marks} --format '{{{{.Names}}}} {{{{.State}}}}'").splitlines()
    return dict(line.split() for line in lines)


def release_during_an_outage(bot: Site, pages: SitePage, discord: Discord, known: set[int]) -> int:
    [old] = live_copies(bot)
    page = pages.open(shows="Start hotfix")
    page.get_by_role("button", name="Start hotfix").click()
    window = page.get_by_role("dialog")
    window.get_by_role("textbox").fill("Fix the commands.")
    window.get_by_role("button", name="Start").click()
    number = begun(bot, known)
    wait_for(lambda: live_copies(bot).get(old) == "exited", seconds=180)
    discord.goes_down()
    wait_for(lambda: reads(number)["error"] == TRYING, seconds=300)
    assert live_copies(bot) == {old: "exited"}
    return number


def tries(number: int) -> int:
    return len(reads(number)["attempts"])


def test_a_bot_comes_back_by_itself_after_an_outage_and_a_cancel_ends_the_tries(
    bot: Site, browser: Browser, discord: Discord
) -> None:
    pages = SitePage(browser, bot)
    with pages.explained():
        [old] = live_copies(bot)
        first = release_during_an_outage(bot, pages, discord, set())
        page = pages.open(shows=TRYING)
        expect(page.get_by_text("Last try").first).to_be_visible()
        pages.picture("1-trying", shows=TRYING)

        # A restart of Launchplane keeps the wait, and only the previous version is tried again.
        before = tries(first)
        with stopped_executor():
            pass
        wait_for(lambda: tries(first) > before and reads(first)["error"] == TRYING, seconds=400)
        assert live_copies(bot) == {old: "exited"}
        discord.comes_back()
        wait_for(lambda: reads(first)["stands"] == "failed", seconds=600)
        assert live_copies(bot) == {old: "running"}
        pages.picture("2-back", shows="Start hotfix")

        second = release_during_an_outage(bot, pages, discord, {first})
        status, asked = ask(f"/requests/{second}/cancel", {})
        assert status in (200, 202, 409), asked
        ended = request_ended(second, seconds=120)
        assert ended["stands"] in ("failed", "cancelled"), ended
        assert live_copies(bot) == {old: "exited"}
        pages.picture("3-cancelled", shows="Example Shop")
        assert discord.most_copies == 1
        if PICTURES:
            (Path(PICTURES) / "ended.json").write_text(json.dumps([reads(first), reads(second)], indent=1))
