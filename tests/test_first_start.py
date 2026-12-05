from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call

import pytest
from pydantic import ValidationError

from launchplane.act import Cancelled, Stopped
from launchplane.container_host import ContainerHost, data_set_labels
from launchplane.data_set import FIRST_SET_UP_SCRIPT, SET_UP_COMPLETE, SET_UP_PATH, SET_UP_SCRIPT
from launchplane.docker_answers import GENERATION_LABEL, PART_LABEL, CommandResult, ContainerHostError, ContainerHostRefused
from launchplane.instance import InstanceState, new_generation
from launchplane.product import Product
from launchplane.steps import Initialize
from launchplane.telling import NOBODY, Witness
from tests.bed_odoo import ADMIN_PASSWORD
from tests.odoo_product import ATTACHMENT, ATTACHMENT_BYTES, TK, first_start_product
from tests.pretend_host import D1, EARLIER, GENERATION, Given, lanes_on
from tests.recording_docker import RecordingContainer, RecordingDocker
from tests.test_container_host import read
from tests.test_odoo_kind import BUILD_A, D1_WITH_FILES, OLD_WITH_FILES, SERVING


def test_a_description_can_supply_the_bytes_its_unattended_first_start_checks() -> None:
    product = first_start_product()
    assert product.odoo is not None and product.odoo.first_start is not None
    assert product.odoo.first_start.attachment == ATTACHMENT_BYTES
    with pytest.raises(ValidationError, match="SHA-256"):
        first_start_product(b"other bytes")


@pytest.mark.parametrize("product", [first_start_product(), TK, Product()], ids=["opt-in", "legacy", "website"])
def test_only_an_opted_in_first_move_initializes_before_web_and_repeats_leave_it_alone(product: Product) -> None:
    proxy = Given().proxy()
    lanes = lanes_on(proxy, product)
    result = lanes.move(BUILD_A, GENERATION, 1)
    actions = proxy.host.actions
    starts = [action for action in actions if action.startswith("initialize ")]
    assert starts == ([f"initialize {result.data_set}"] if product.odoo and product.odoo.first_start else [])
    if starts:
        assert actions.index(starts[0]) < actions.index(f"start {result.container_receiving_visitors}")
    actions.clear()
    lanes.read_status()
    assert lanes.move(BUILD_A, EARLIER, 1).container_receiving_visitors == result.container_receiving_visitors
    assert not actions


def test_factory_password_is_gone_when_the_attachment_and_completion_row_commit() -> None:
    odoo = first_start_product().odoo
    assert odoo is not None
    transaction = odoo.initialize("one")[-1].split("<<'ODOO'\n")[1].removesuffix("ODOO\n")
    env = MagicMock()
    factory = SimpleNamespace(password=ADMIN_PASSWORD)
    attachment, parameters = Mock(), Mock()
    env.ref.return_value = factory
    env.__getitem__.side_effect = {"ir.attachment": attachment, "ir.config_parameter": parameters}.__getitem__

    def commit() -> None:
        assert factory.password != ADMIN_PASSWORD
        attachment.create.assert_called_once_with({"name": ATTACHMENT, "raw": ATTACHMENT_BYTES})
        parameters.set_str.assert_called_once_with("launchplane.first_start", "one")

    env.cr.commit.side_effect = commit
    exec(transaction, {"env": env})  # noqa: S102 run the transaction against the recording cursor
    env.cr.commit.assert_called_once()
    env.ref.assert_called_with("base.user_admin")


@pytest.mark.parametrize("state", ["running", "exited"])
@pytest.mark.parametrize("committed", [True, False])
@pytest.mark.parametrize("cancel", [True, False])
def test_an_interrupted_writer_never_rejoins_and_only_its_commit_keeps_the_pair(
    state: str, committed: bool, cancel: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "bed")
    writer = RecordingContainer("old", data_set_labels("site", "testing", "d1") | {PART_LABEL: "initializer"}, [], {}, status=state)
    monkeypatch.setattr(host, "find_container", Mock(return_value=writer))
    monkeypatch.setattr(host, "await_database", Mock())
    host.logins.read_logins = Mock(return_value=[])

    def read_commit(_database: str, _command: list[str]) -> CommandResult:
        assert writer.status == "exited"
        return CommandResult(0, "t" if committed else "f")

    monkeypatch.setattr(host, "run_in", read_commit)
    start, aside = Mock(), Mock()
    monkeypatch.setattr(host, "run_initializer", start)
    monkeypatch.setattr(host, "set_aside", aside)
    step = Initialize(BUILD_A, D1, () if cancel else ("install",))
    host.initialize(step, Witness(cancel_asked=lambda: cancel))
    start.assert_not_called()
    assert aside.call_args_list == ([] if committed else [call(step)])
    assert writer.removed


@pytest.mark.parametrize("committed", [True, False])
def test_a_known_initializer_error_is_reported_only_when_its_transaction_did_not_commit(
    committed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "bed")
    monkeypatch.setattr(host, "await_database", Mock())
    host.logins.read_logins = Mock(return_value=[])
    responses = iter([False, committed])
    monkeypatch.setattr(host, "first_start_committed", Mock(side_effect=responses))
    install, aside = Mock(return_value="initialization refused"), Mock()
    monkeypatch.setattr(host, "run_initializer", install)
    monkeypatch.setattr(host, "set_aside", aside)
    step = Initialize(BUILD_A, D1, ("install",))
    if committed:
        host.initialize(step, NOBODY)
        aside.assert_not_called()
    else:
        with pytest.raises(ContainerHostRefused, match="initialization refused"):
            host.initialize(step, NOBODY)
        aside.assert_called_once_with(step)
    install.assert_called_once()


def test_an_unreadable_completion_row_neither_starts_a_writer_nor_sets_the_pair_aside(monkeypatch: pytest.MonkeyPatch) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "bed")
    monkeypatch.setattr(host, "await_database", Mock())
    monkeypatch.setattr(host, "run_in", Mock(return_value=CommandResult(1, "connection lost")))
    install, aside = Mock(), Mock()
    monkeypatch.setattr(host, "run_initializer", install)
    monkeypatch.setattr(host, "set_aside", aside)
    with pytest.raises(ContainerHostError, match="connection lost"):
        host.initialize(Initialize(BUILD_A, D1, ("install",)), NOBODY)
    install.assert_not_called()
    aside.assert_not_called()


def test_a_refused_first_start_leaves_the_lane_without_web_or_a_route(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = Given().proxy()
    monkeypatch.setattr(proxy.host, "initialize", Mock(side_effect=ContainerHostRefused("module installation refused")))
    with pytest.raises(ContainerHostRefused, match="installation refused"):
        lanes_on(proxy, first_start_product()).move(BUILD_A, GENERATION, 1)
    assert proxy.host.instances == {} and proxy.written == {}


def test_conflicting_first_start_labels_cannot_turn_an_existing_volume_into_a_virgin_pair() -> None:
    pair = f"first-{GENERATION}-1"
    labels = data_set_labels("site", "testing", pair)
    database = {"Name": "database", "Labels": labels | {GENERATION_LABEL: GENERATION}}
    files = {"Name": "files", "Labels": labels | {PART_LABEL: "files"}}
    with pytest.raises(ContainerHostError, match="labels"):
        read([], volumes=[database, files])


def test_naming_a_set_aside_pair_for_deletion_keeps_the_serving_route_and_both_pairs() -> None:
    aside = D1.model_copy(update={"data_set": "old", "set_aside": "marker"})
    proxy = Given((OLD_WITH_FILES,), SERVING, data_sets=(D1_WITH_FILES, aside)).proxy()
    with pytest.raises(Stopped, match="set aside"):
        lanes_on(proxy).retire(aside.product, "testing", aside.data_set)
    assert proxy.host.actions == []
    assert proxy.host.data_sets == {D1_WITH_FILES.data_set: D1_WITH_FILES, aside.data_set: aside}
    assert list(proxy.host.instances) == [OLD_WITH_FILES.container]


def test_fresh_ask_after_volume_refusal_initializes_the_repaired_pair_before_web(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = Given().proxy()
    lanes = lanes_on(proxy, first_start_product())
    with monkeypatch.context() as patch:
        patch.setattr(proxy.host, "create_data_set_volume", Mock(side_effect=ContainerHostRefused("volume creation refused")))
        with pytest.raises(ContainerHostRefused, match="volume creation refused"):
            lanes.move(BUILD_A, EARLIER, 1)
    [partial] = proxy.host.data_sets
    result = lanes.move(BUILD_A, GENERATION, 1)
    assert result.data_set == partial
    assert proxy.host.actions.index(f"initialize {partial}") < proxy.host.actions.index(
        f"start {result.container_receiving_visitors}"
    )


def test_a_listening_postgres_that_confirms_app_is_missing_sets_the_pair_aside(monkeypatch: pytest.MonkeyPatch) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "bed")
    monkeypatch.setattr(host, "await_database", Mock())
    host.logins.read_logins = Mock(return_value=[])
    monkeypatch.setattr(host, "run_in", Mock(return_value=CommandResult(0, "missing")))
    install, aside = Mock(), Mock()
    monkeypatch.setattr(host, "run_initializer", install)
    monkeypatch.setattr(host, "set_aside", aside)
    step = Initialize(BUILD_A, D1, ("install",))
    host.initialize(step, NOBODY)
    aside.assert_called_once_with(step)
    install.assert_not_called()


@pytest.mark.parametrize("setup", ["before-version", "interrupted", "completed", "legacy"])
def test_only_a_proven_incomplete_postgres_setup_sets_aside_an_unreadable_pair(setup: str, monkeypatch: pytest.MonkeyPatch) -> None:
    docker = RecordingDocker()
    host = ContainerHost(docker.as_client(), "bed")
    database = D1.databases[0].model_copy(update={"state": InstanceState.RESTARTING, "accepts_connections": None})
    directory = "/var/lib/postgresql/18/docker"
    files = {} if setup == "before-version" else {f"{directory}/PG_VERSION": b"18\n"}
    files[str(SET_UP_PATH)] = (SET_UP_SCRIPT if setup == "legacy" else FIRST_SET_UP_SCRIPT).encode()
    if setup == "completed":
        files[f"{directory}/{SET_UP_COMPLETE}"] = b""
    server = RecordingContainer(database.container, {}, [f"PGDATA={directory}"], files, status="restarting")
    docker.containers.by_name[database.container] = server
    found = D1.model_copy(update={"databases": (database,), "first_start_generation": GENERATION})
    await_database = Mock(side_effect=ContainerHostError("no connection"))
    aside = Mock()
    monkeypatch.setattr(host, "await_database", await_database)
    monkeypatch.setattr(host, "set_aside", aside)
    step = Initialize(BUILD_A, found, ("install",), unopened=True)
    original = files.copy()
    if setup != "completed":
        host.initialize(step, NOBODY)
        assert server.status == "exited"
        aside.assert_called_once_with(step)
        await_database.assert_not_called()
    else:
        with pytest.raises(ContainerHostError, match="no connection"):
            host.initialize(step, NOBODY)
        assert server.status == "restarting"
        aside.assert_not_called()
    assert server.files == original and not server.removed


def test_a_routed_first_start_with_a_restarting_database_is_not_replaced() -> None:
    database = D1_WITH_FILES.databases[0].model_copy(update={"state": InstanceState.RESTARTING, "accepts_connections": None})
    found = D1_WITH_FILES.model_copy(update={"databases": (database,), "first_start_generation": EARLIER})
    proxy = Given((OLD_WITH_FILES,), SERVING, data_sets=(found,)).proxy()
    with pytest.raises(Stopped, match="is restarting"):
        lanes_on(proxy, first_start_product()).move(BUILD_A, GENERATION, 1)
    assert proxy.written and proxy.host.data_sets == {found.data_set: found}
    assert all("initialize" not in action for action in proxy.host.actions)


@pytest.mark.parametrize("history", ["record", "gate"])
def test_a_previously_served_first_start_is_not_replaced_after_retirement(history: str, monkeypatch: pytest.MonkeyPatch) -> None:
    database = D1_WITH_FILES.databases[0].model_copy(update={"state": InstanceState.RESTARTING, "accepts_connections": None})
    found = D1_WITH_FILES.model_copy(update={"databases": (database,), "first_start_generation": EARLIER})
    proxy = Given(data_sets=(found,)).proxy()
    lanes = lanes_on(proxy, first_start_product())
    if history == "record":
        monkeypatch.setattr(lanes, "first_start_recorded", Mock(return_value=True))
    else:
        proxy.gate.switch("testing.site.test", EARLIER, 1, OLD_WITH_FILES.container)
        proxy.written.clear()
        proxy.loaded.clear()
        proxy.host.actions.clear()
    with pytest.raises(Stopped, match="initialized or served before"):
        lanes.move(BUILD_A, GENERATION, 1)
    assert proxy.host.data_sets == {found.data_set: found}
    assert all("initialize" not in action for action in proxy.host.actions)


def test_a_later_move_removes_an_unheld_initializer_login_from_a_set_aside_pair() -> None:
    login = "i_interrupted"
    database = D1.databases[0].model_copy(update={"unheld_logins": (login,)})
    aside = D1.model_copy(update={"set_aside": "marker", "databases": (database,), "first_start_generation": EARLIER})
    proxy = Given(data_sets=(aside,)).proxy()
    lanes_on(proxy, first_start_product()).move(BUILD_A, GENERATION, 1)
    assert proxy.host.unheld_logins(database.container) == []


def test_lost_reply_to_setting_a_pair_aside_cannot_leave_its_initializer_login_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "bed")
    witness = Witness(cancel_asked=lambda: True)
    enabled = {"i_other"}

    def uncommitted(_database: str, _pair: str, login: str) -> bool:
        enabled.add(login)
        return False

    def read_logins(_database: str) -> list[str]:
        return list(enabled)

    def remove(_database: str, logins: list[str], _by: Witness) -> None:
        enabled.difference_update(logins)

    monkeypatch.setattr(host, "await_database", Mock())
    monkeypatch.setattr(host, "first_start_committed", uncommitted)
    host.logins.read_logins = Mock(side_effect=read_logins)
    host.logins.remove = Mock(side_effect=remove)
    monkeypatch.setattr(host, "set_aside", Mock(side_effect=ContainerHostError("reply lost")))
    with pytest.raises(ContainerHostError, match="reply lost"):
        host.initialize(Initialize(BUILD_A, D1, ()), witness)
    assert enabled == {"i_other"}


def test_cancelling_the_retry_sets_aside_the_pair_it_resumed(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = Given().proxy()
    lanes = lanes_on(proxy, first_start_product())
    with monkeypatch.context() as patch:
        patch.setattr(proxy.host, "create_data_set_volume", Mock(side_effect=ContainerHostRefused("volume refused")))
        with pytest.raises(ContainerHostRefused, match="volume refused"):
            lanes.move(BUILD_A, EARLIER, 1)
    [pair] = proxy.host.data_sets
    with pytest.raises(Cancelled):
        lanes.move(BUILD_A, GENERATION, 1, Witness(cancel_asked=lambda: bool(proxy.host.data_sets[pair].volumes)))
    kept = proxy.host.data_sets[pair]
    assert kept.set_aside and kept.volumes and not kept.databases
    assert lanes.move(BUILD_A, new_generation(), 1).data_set != pair


def test_retire_keeping_partial_volumes_never_initializes_them_on_a_later_move(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = Given().proxy()
    lanes = lanes_on(proxy, first_start_product())
    with monkeypatch.context() as patch:
        patch.setattr(proxy.host, "create_database", Mock(side_effect=ContainerHostRefused("database refused")))
        with pytest.raises(ContainerHostRefused, match="database refused"):
            lanes.move(BUILD_A, EARLIER, 1)
    [original] = proxy.host.data_sets.values()
    assert original.volumes and original.files and not original.databases
    lanes.retire(BUILD_A.product, BUILD_A.lane)
    moved = lanes.move(BUILD_A, GENERATION, 1)
    kept = proxy.host.data_sets[original.data_set]
    assert moved.data_set != original.data_set
    assert kept.set_aside and not kept.commit_seen
    assert f"initialize {original.data_set}" not in proxy.host.actions
    assert (kept.volumes, kept.files) == (original.volumes, original.files)


def test_existing_app_without_its_access_rules_sets_aside_the_uncommitted_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "bed")
    monkeypatch.setattr(host, "await_database", Mock())
    monkeypatch.setattr(host, "first_start_committed", Mock(return_value=False))
    monkeypatch.setattr(host, "run_in", Mock(return_value=CommandResult(0, "")))
    host.logins.read = Mock(return_value=[])
    host.logins.read_logins = Mock(return_value=[])
    aside = Mock()
    monkeypatch.setattr(host, "set_aside", aside)
    step = Initialize(BUILD_A, D1_WITH_FILES, ("install",))
    host.initialize(step, NOBODY)
    aside.assert_called_once_with(step)
