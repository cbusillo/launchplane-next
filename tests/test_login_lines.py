import json

import pytest
from requests import ReadTimeout

from launchplane.container_host import ContainerHost
from launchplane.data_set import RULES_AS_READ
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused, LoginRemovalRefused
from launchplane.instance import Unread
from launchplane.record import Interrupted, Sent
from launchplane.steps import Command
from launchplane.telling import Answered, Said, Witness
from tests.recording_docker import ExecResult, RecordingContainer, RecordingDocker
from tests.test_command_lines import Told, not_written
from tests.test_container_host import DATABASE, DROP_REFUSED, LINK, ROLES, TARGET, WEB, database_made, given_to, holding_a_login

RULES = ExecResult(0, json.dumps(RULES_AS_READ).encode())
LEFT, LEFT_TOO = f"remove the login i_left from {DATABASE}", f"remove the login i_left_too from {DATABASE}"
MADE = f"make the login i_aaaaaaaaaaaa on {DATABASE}"


# A server with the login an instance holds and two no container holds, and what it answers from here on.
def server_with_two_logins_left(told: Told, *answers: ExecResult) -> RecordingContainer:
    database_made(told.docker)
    holding_a_login(told.docker, "shop-testing-holder")
    server = told.docker.containers.by_name[DATABASE]
    server.answers = list(answers)
    return server


def statements(server: RecordingContainer, since: int = 0) -> list[str]:
    said = {"pg_hba_file_rules": "read rules", "pg_auth_members": "read logins", "DROP ROLE": "remove", "CREATE ROLE": "make"}
    sent = [(call, next(word for mark, word in said.items() if mark in call)) for call in server.calls[since:] if "psql" in call]
    return [word if word.startswith("read") else f"{word} {call.split('--set=login=')[1].split()[0]}" for call, word in sent]


def test_starting_an_instance_asks_the_server_its_rules_and_logins_and_removes_what_none_holds_before_it_makes_its_own() -> None:
    docker = RecordingDocker()
    host = database_made(docker)
    holding_a_login(docker, "shop-testing-holder")
    server = docker.containers.by_name[DATABASE]
    server.answers, asked_before = [RULES, ROLES, ExecResult(0), ExecResult(0), ExecResult(0)], len(server.calls)
    host.start_instance(TARGET, WEB, LINK)
    assert statements(server, asked_before) == [
        "read rules",
        "read logins",
        "remove i_left",
        "remove i_left_too",
        "make i_aaaaaaaaaaaa",
    ]
    assert docker.containers.by_name[WEB].calls == ["start"]


def test_two_logins_no_container_holds_are_removed_and_the_second_is_refused_so_the_first_is_done_and_the_second_refused() -> None:
    told = Told()
    server = server_with_two_logins_left(told, ROLES, ExecResult(0), DROP_REFUSED, ExecResult(0))
    host, asked_before = database_host(told), len(server.calls)
    with pytest.raises(LoginRemovalRefused):
        host.remove_unheld_logins(DATABASE, told.witness())
    assert told.lines == [(LEFT, Said.CHANGED), (LEFT_TOO, Said.REFUSED)]
    assert told.credited == [Command(verb="remove", container=DATABASE, login="i_left")]
    assert told.errors == {LEFT: None, LEFT_TOO: 'ERROR:  role "i_left_too" cannot be dropped because some objects depend on it'}
    assert statements(server, asked_before) == ["read logins", "remove i_left", "remove i_left_too"]


def database_host(told: Told) -> ContainerHost:
    return ContainerHost(told.docker.as_client(), "test")


def test_a_removal_the_server_does_not_answer_is_neither_done_nor_refused_and_earns_no_credit() -> None:
    told = Told()
    server_with_two_logins_left(told, ROLES, ExecResult(2, b"psql: connection to server was lost"))
    with pytest.raises(ContainerHostError) as failed:
        database_host(told).remove_unheld_logins(DATABASE, told.witness())
    assert not isinstance(failed.value, ContainerHostRefused)
    assert (told.lines, told.credited) == ([(LEFT, None)], [])
    assert told.errors == {LEFT: "psql: connection to server was lost"}


def test_a_statement_docker_never_answers_for_leaves_its_line_with_no_answer_and_the_real_error() -> None:
    told = Told()
    server = server_with_two_logins_left(told, ROLES)
    run = server.exec_run

    def time_out_on_a_removal(command: list[str]) -> ExecResult:
        if "DROP ROLE" in " ".join(command):
            raise ReadTimeout("no answer within 5 s")
        return run(command)

    server.exec_run = time_out_on_a_removal
    with pytest.raises(ContainerHostError):
        database_host(told).remove_unheld_logins(DATABASE, told.witness())
    assert (told.lines, told.errors, told.credited) == ([(LEFT, None)], {LEFT: "no answer within 5 s"}, [])


def test_a_removal_of_a_login_the_server_no_longer_has_when_it_is_asked_sends_nothing_and_earns_no_credit() -> None:
    told = Told()
    server = server_with_two_logins_left(told, ExecResult(0, b'["i_aaaaaaaaaaaa"]'))
    asked_before = len(server.calls)
    assert database_host(told).remove_unheld_logins(DATABASE, told.witness()) is None
    assert (told.lines, told.credited, statements(server, asked_before)) == ([], [], ["read logins"])


def test_logins_that_could_not_be_read_have_no_line_since_nothing_was_chosen_to_be_removed() -> None:
    told = Told()
    server_with_two_logins_left(told, ExecResult(2, b"psql: could not connect"))
    assert isinstance(database_host(told).remove_unheld_logins(DATABASE, told.witness()), Unread)
    assert told.lines == []


def test_each_login_is_sent_to_the_server_only_once_its_line_is_written_and_the_line_before_it_is_answered() -> None:
    told = Told()
    server = server_with_two_logins_left(told, RULES, ROLES, ExecResult(0), ExecResult(0), ExecResult(0))
    asked_before, sent_when_written = len(server.calls), list[tuple[list[str], list[tuple[str, Said | str | None]]]]()
    witness = told.witness()
    write = witness.write

    def written_and_looked(did: str, command: Sent | Command) -> Answered:
        sent_when_written.append((statements(server, asked_before), list(told.lines)))
        return write(did, command)

    witness.write = written_and_looked
    database_host(told).start_instance(TARGET, WEB, LINK, None, witness)
    assert [did for did, _ in told.lines] == [LEFT, LEFT_TOO, MADE, f"make {WEB}", f"start {WEB}"]
    assert sent_when_written[:3] == [
        (["read rules", "read logins"], []),
        (["read rules", "read logins", "remove i_left"], [(LEFT, Said.CHANGED)]),
        (["read rules", "read logins", "remove i_left", "remove i_left_too"], [(LEFT, Said.CHANGED), (LEFT_TOO, Said.CHANGED)]),
    ]
    assert told.credited[:3] == [
        Command(verb="remove", container=DATABASE, login="i_left"),
        Command(verb="remove", container=DATABASE, login="i_left_too"),
        Command(verb="make", container=DATABASE, login="i_aaaaaaaaaaaa"),
    ]


def test_a_login_whose_line_cannot_be_written_is_neither_made_nor_removed() -> None:
    told = Told()
    server = server_with_two_logins_left(told, ROLES, RULES, ExecResult(0, b'["i_aaaaaaaaaaaa"]'))
    asked_before = len(server.calls)
    with pytest.raises(Interrupted):
        database_host(told).remove_unheld_logins(DATABASE, Witness(write=not_written))
    with pytest.raises(Interrupted):
        database_host(told).start_instance(TARGET, WEB, LINK, None, Witness(write=not_written))
    assert statements(server, asked_before) == ["read logins", "read rules", "read logins"]
    assert WEB not in told.docker.containers.by_name


def test_a_making_the_server_refuses_is_refused_on_its_line_in_the_servers_words_and_the_instance_is_not_made() -> None:
    told = Told()
    exists = 'ERROR:  role "i_aaaaaaaaaaaa" already exists'
    server_with_two_logins_left(told, RULES, ExecResult(0, b'["i_aaaaaaaaaaaa"]'), ExecResult(3, exists.encode()))
    with pytest.raises(ContainerHostError, match="Making the login i_aaaaaaaaaaaa in the database"):
        database_host(told).start_instance(TARGET, WEB, LINK, None, told.witness())
    assert (told.lines, told.errors, told.credited) == ([(MADE, Said.REFUSED)], {MADE: exists}, [])
    assert WEB not in told.docker.containers.by_name


def test_no_line_of_a_login_holds_a_statement_a_verifier_a_password_or_anything_else_the_instance_is_given() -> None:
    told = Told()
    server = server_with_two_logins_left(told, RULES, ROLES, ExecResult(0), ExecResult(0), ExecResult(0))
    database_host(told).start_instance(TARGET, WEB, LINK, None, told.witness())
    given, run_in_the_server = given_to(told.docker, WEB), " ".join(server.calls)
    verifier = run_in_the_server.split("--set=verifier=")[1].split()[0]
    written = " ".join(f"{did} {told.errors[did]}" for did, _ in told.lines)
    kept_out = [verifier, given["PGPASSWORD"], "ROLE", "SELECT", "psql"]
    assert verifier.startswith("SCRAM-SHA-256$") and [each for each in kept_out if each in written] == []
