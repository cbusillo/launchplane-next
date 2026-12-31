import json
from dataclasses import dataclass, field
from threading import Barrier

import pytest
from docker.errors import APIError
from requests import ReadTimeout, Request, Response

from launchplane.container_host import ContainerHost
from launchplane.data_set import RULES_AS_READ
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused
from launchplane.instance import SITE_LANE_VARIABLE
from launchplane.record import Interrupted, RecordError, Sent
from launchplane.steps import Command
from launchplane.telling import Answered, Said, Witness
from tests.pretend_host import GENERATION
from tests.recording_docker import ExecResult, RecordingContainer, RecordingDocker
from tests.test_container_host import DATABASE, LINK, TARGET, WEB, database_made, given_to


# What a call is given in place of the record: each line as it was written and answered, beside what Docker was sent.
@dataclass
class Told:
    docker: RecordingDocker = field(default_factory=RecordingDocker)
    lines: list[tuple[str, Said | str | None]] = field(default_factory=list[tuple[str, Said | str | None]])
    credited: list[Command] = field(default_factory=list[Command])
    # What Docker had been sent for the container when its line was last written.
    sent_before: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    # The real error written to each line Docker did not answer as done.
    errors: dict[str, str | None] = field(default_factory=dict[str, str | None])

    def witness(self) -> Witness:
        def write(did: str, command: Sent | Command) -> Answered:
            assert isinstance(command, Command)
            place = len(self.lines)
            self.lines.append((did, "not answered"))
            made = self.docker.containers.by_name.get(command.container)
            self.sent_before[did] = ["not made"] if made is None else list(made.calls)

            def answered(said: Said | None, error: str | None) -> None:
                self.lines[place], self.errors[did] = (did, said), error

            return answered

        return Witness(write=write, credit=self.credited.append)


def a_part_running(told: Told) -> tuple[ContainerHost, RecordingContainer]:
    host = ContainerHost(told.docker.as_client(), "test")
    host.start_instance(TARGET, WEB, None)
    return host, told.docker.containers.by_name[WEB]


def test_a_retire_whose_stop_docker_answers_and_whose_removal_it_refuses_leaves_the_stop_done_and_the_removal_refused() -> None:
    told = Told()
    host, part = a_part_running(told)
    part.refuses = {"remove"}
    with pytest.raises(ContainerHostRefused):
        host.retire_instance(WEB, told.witness())
    assert told.lines == [(f"stop {WEB}", Said.CHANGED), (f"remove {WEB}", Said.REFUSED)]
    assert (told.credited, part.status, part.removed) == ([Command(verb="stop", container=WEB)], "exited", False)
    assert told.errors == {f"stop {WEB}": None, f"remove {WEB}": f"409 Conflict: cannot remove {WEB}"}


def test_a_command_docker_does_not_answer_keeps_the_real_error_on_its_line_and_is_not_called_refused() -> None:
    told = Told()
    host, part = a_part_running(told)

    def time_out(timeout: int) -> None:
        raise ReadTimeout(f"no answer within {timeout} s")

    part.stop = time_out
    with pytest.raises(ContainerHostError) as failed:
        host.stop_part(WEB, told.witness())
    assert not isinstance(failed.value, ContainerHostRefused)
    assert (told.lines, told.errors, told.credited) == ([(f"stop {WEB}", None)], {f"stop {WEB}": "no answer within 30 s"}, [])


def test_parts_stop_beside_each_other_with_a_line_of_their_own_written_before_any_is_sent() -> None:
    told = Told()
    host, web = a_part_running(told)
    host.start_instance(TARGET, "worker", None)
    worker = told.docker.containers.by_name["worker"]
    both_asked = Barrier(2, timeout=5)
    written: list[list[str]] = []

    # Stopped one after the other, the first would wait here for the second until the barrier breaks.
    def stop_with_the_other(timeout: int) -> None:
        assert timeout > 0
        written.append([did for did, _ in told.lines])
        both_asked.wait()

    def refuse(timeout: int) -> None:
        stop_with_the_other(timeout)
        raise APIError("409 Conflict: cannot stop worker")

    web.stop, worker.stop = stop_with_the_other, refuse
    with pytest.raises(ContainerHostRefused, match="cannot stop worker"):
        host.stop_parts((WEB, "worker"), told.witness())
    assert written == [[f"stop {WEB}", "stop worker"]] * 2
    assert told.lines == [(f"stop {WEB}", Said.CHANGED), ("stop worker", Said.REFUSED)]
    assert told.credited == [Command(verb="stop", container=WEB)]


@pytest.mark.parametrize("unanswered", [WEB, "worker"])
def test_a_stop_without_an_answer_beside_a_refused_one_is_read_again_instead_of_ending_the_request(unanswered: str) -> None:
    told = Told()
    host, web = a_part_running(told)
    host.start_instance(TARGET, "worker", None)
    parts = {WEB: web, "worker": told.docker.containers.by_name["worker"]}

    def refuse(timeout: int) -> None:
        raise APIError(f"409 Conflict: cannot stop within {timeout} s")

    def time_out(timeout: int) -> None:
        raise ReadTimeout(f"no answer within {timeout} s")

    for name, part in parts.items():
        part.stop = time_out if name == unanswered else refuse
    with pytest.raises(ContainerHostError) as failed:
        host.stop_parts((WEB, "worker"), told.witness())
    assert not isinstance(failed.value, ContainerHostRefused)
    assert dict(told.lines) == {f"stop {name}": None if name == unanswered else Said.REFUSED for name in parts}


# Docker's client makes a container and then reads it back, and gives its caller the error of whichever failed.
def refusal_of(method: str) -> APIError:
    response = Response()
    response.status_code, response.request = 500, Request(method, "http://test/containers").prepare()
    return APIError("500 Server Error", response=response)


@pytest.mark.parametrize(("refused", "said"), [("GET", None), ("POST", Said.REFUSED)], ids=["the read after it", "the make"])
def test_a_make_is_called_refused_only_where_docker_refused_the_make_and_not_the_read_of_what_it_made(
    refused: str, said: Said | None
) -> None:
    told = Told()
    create = told.docker.containers.create

    def create_and_fail(_image: str, _command: list[str] | None = None, **options: object) -> RecordingContainer:
        if refused == "GET":
            create(_image, _command, **options)
        raise refusal_of(refused)

    told.docker.containers.create = create_and_fail
    with pytest.raises(ContainerHostError) as failed:
        ContainerHost(told.docker.as_client(), "test").start_instance(TARGET, WEB, None, GENERATION, told.witness())
    assert (told.lines, isinstance(failed.value, ContainerHostRefused)) == ([(f"make {WEB}", said)], refused == "POST")
    assert (list(told.docker.containers.by_name), told.credited) == ([WEB] if refused == "GET" else [], [])


def test_a_stop_of_a_part_read_as_already_stopped_is_sent_all_the_same_and_is_recorded_as_found_so_with_no_credit() -> None:
    told = Told()
    host, part = a_part_running(told)
    host.stop_part(WEB)
    host.stop_part(WEB, told.witness())
    host.retire_instance(WEB, told.witness())
    assert told.lines == [(f"stop {WEB}", Said.ALREADY), (f"stop {WEB}", Said.ALREADY), (f"remove {WEB}", Said.CHANGED)]
    assert told.credited == [Command(verb="remove", container=WEB)]
    assert part.calls == ["start", "stop within 30 s", "stop within 30 s", "stop within 30 s", "remove"]


def test_a_removal_of_a_part_already_gone_sends_docker_nothing_and_is_recorded_as_found_so_with_no_credit() -> None:
    told = Told()
    ContainerHost(told.docker.as_client(), "test").retire_instance(WEB, told.witness())
    assert (told.lines, told.credited) == ([(f"remove {WEB}", Said.ALREADY)], [])


def test_a_start_of_a_part_read_as_already_running_earns_no_credit_and_one_of_a_stopped_part_does() -> None:
    told = Told()
    host, _ = a_part_running(told)
    host.start_part(WEB, told.witness())
    host.stop_part(WEB)
    host.start_part(WEB, told.witness())
    assert told.lines == [(f"start {WEB}", Said.ALREADY), (f"start {WEB}", Said.CHANGED)]
    assert told.credited == [Command(verb="start", container=WEB)]
    assert told.sent_before[f"start {WEB}"] == ["start", "start", "stop within 30 s"]


def test_a_make_docker_answers_and_a_start_it_then_refuses_leave_the_make_done() -> None:
    told = Told()
    create = told.docker.containers.create

    def create_one_that_will_not_start(_image: str, _command: list[str] | None = None, **options: object) -> RecordingContainer:
        made = create(_image, _command, **options)
        made.refuses = {"start"}
        return made

    told.docker.containers.create = create_one_that_will_not_start
    with pytest.raises(ContainerHostRefused):
        ContainerHost(told.docker.as_client(), "test").start_instance(TARGET, WEB, None, GENERATION, told.witness())
    assert told.lines == [(f"make {WEB}", Said.CHANGED), (f"start {WEB}", Said.REFUSED)]
    assert told.credited == [Command(verb="make", container=WEB)]
    assert told.errors == {f"make {WEB}": None, f"start {WEB}": f"409 Conflict: cannot start {WEB}"}


def test_a_start_is_not_sent_when_the_answer_to_its_make_could_not_be_written() -> None:
    told = Told()
    witness = told.witness()
    write = witness.write

    def written_and_never_answered(did: str, command: Sent | Command) -> Answered:
        write(did, command)

        def answer_lost(said: Said | None, _error: str | None) -> None:
            raise RecordError(f"Launchplane's record could not be reached while writing what came of a change: {did} {said}")

        return answer_lost

    witness.write = written_and_never_answered
    with pytest.raises(RecordError):
        ContainerHost(told.docker.as_client(), "test").start_instance(TARGET, WEB, None, GENERATION, witness)
    assert (told.lines, told.docker.containers.by_name[WEB].calls) == ([(f"make {WEB}", "not answered")], [])


def test_each_command_for_a_part_reaches_docker_only_once_its_line_is_written_and_the_line_before_it_is_answered() -> None:
    told = Told()
    host = database_made(told.docker)
    told.docker.containers.by_name[DATABASE].answers = [
        ExecResult(0, json.dumps(RULES_AS_READ).encode()),
        ExecResult(0, b"[]"),
        ExecResult(0),
    ]
    answered_when_written: list[list[tuple[str, Said | str | None]]] = []
    witness = told.witness()
    write = witness.write

    def written_after_the_last_was_answered(did: str, command: Sent | Command) -> Answered:
        answered_when_written.append(list(told.lines))
        return write(did, command)

    witness.write = written_after_the_last_was_answered
    host.start_instance(TARGET, WEB, LINK, GENERATION, witness)
    host.retire_instance(WEB, witness)
    dids = [f"make {WEB}", f"start {WEB}", f"stop {WEB}", f"remove {WEB}"]
    assert told.lines == [(did, Said.CHANGED) for did in (f"make the login i_aaaaaaaaaaaa on {DATABASE}", *dids)]
    assert [told.sent_before[did] for did in dids] == [["not made"], [], ["start"], ["start", "stop within 30 s"]]
    assert answered_when_written == [told.lines[:place] for place in range(len(told.lines))]
    given = given_to(told.docker, WEB)
    assert not [value for name, value in given.items() for did in dids if name != SITE_LANE_VARIABLE and value in did]


def not_written(did: str, _command: Sent | Command) -> Answered:
    raise Interrupted(f"The attempt has ended in the record, so it was not written and not done: {did}")


def test_a_command_whose_line_cannot_be_written_is_not_sent() -> None:
    told = Told()
    host, part = a_part_running(told)

    with pytest.raises(Interrupted):
        host.retire_instance(WEB, Witness(write=not_written))
    with pytest.raises(Interrupted):
        host.start_instance(TARGET, "shop-testing-bbbbbbbbbbbb", None, GENERATION, Witness(write=not_written))
    host.stop_part(WEB)
    with pytest.raises(Interrupted):
        host.start_part(WEB, Witness(write=not_written))
    assert (part.calls, list(told.docker.containers.by_name)) == (["start", "stop within 30 s"], [WEB])
