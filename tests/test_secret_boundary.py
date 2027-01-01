import io
import json
import logging
import threading

import pytest
from githubkit import GitHub

from launchplane.git_host import verify_run
from launchplane.secret_boundary import SECRET_REMOVED, CleanedStream, clean_logs, cleaned_body
from launchplane.workflow import Publisher
from tests.given_secrets import GivenSecrets
from tests.recorded_git_host import IMAGE, REPOSITORY, RUN, SIGNATURE, WORKFLOW, answers, build_of, serve

SECRET = "Zx3-secret_given-to-a-lane-0123456789abcdef"  # noqa: S105 a pretend one


def test_a_secret_that_json_writes_differently_is_still_removed() -> None:
    awkward = 'pass"word\\with ünicode\n'
    body = json.dumps({"error": f"Docker refused: {awkward}"}).encode()
    assert json.loads(cleaned_body(body, "application/json", {awkward})) == {"error": f"Docker refused: {SECRET_REMOVED}"}


def test_a_secret_in_the_name_of_a_json_value_is_removed_like_one_in_the_value() -> None:
    body = json.dumps({f"variable {SECRET}": {f"inner {SECRET}": [SECRET]}}).encode()
    assert json.loads(cleaned_body(body, "application/json", {SECRET})) == {
        f"variable {SECRET_REMOVED}": {f"inner {SECRET_REMOVED}": [SECRET_REMOVED]}
    }


def failure_carrying_the_secret() -> RuntimeError:
    try:
        raise RuntimeError(f"connecting with {SECRET}")
    except RuntimeError as error:
        return error


def test_a_log_line_has_no_secret_in_its_message_arguments_or_traceback() -> None:
    written = io.StringIO()
    log = logging.Logger("a log of its own")
    log.addHandler(CleanedStream(GivenSecrets(seen=frozenset({SECRET})), written))
    log.error("message %s with argument %s", SECRET, SECRET, exc_info=failure_carrying_the_secret())
    assert SECRET not in written.getvalue()
    assert written.getvalue().count(SECRET_REMOVED) == 3


def test_a_log_line_that_cannot_be_written_is_not_repeated_uncleaned_by_the_logging_library(
    capsys: pytest.CaptureFixture[str],
) -> None:
    closed = io.StringIO()
    closed.close()
    log = logging.Logger("a log of its own")
    log.addHandler(CleanedStream(GivenSecrets(), closed))
    log.error("connecting with %s", SECRET)
    complaint = str(capsys.readouterr().err)
    assert "could not be written" in complaint
    assert SECRET not in complaint


def test_the_process_installer_cleans_an_existing_handler_with_its_original_formatter(monkeypatch: pytest.MonkeyPatch) -> None:
    output = io.StringIO()
    logger = logging.Logger("web or worker")
    handler = logging.StreamHandler(output)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    logger.addHandler(handler)
    monkeypatch.setattr(logging, "getLogger", lambda: logger)
    monkeypatch.setattr(logging.Logger.manager, "loggerDict", {})
    clean_logs(GivenSecrets(seen=frozenset({SECRET})))
    logger.warning("Docker said %s", SECRET, exc_info=failure_carrying_the_secret())
    assert SECRET not in output.getvalue()
    assert f"WARNING Docker said {SECRET_REMOVED}" in output.getvalue()
    assert f"RuntimeError: connecting with {SECRET_REMOVED}" in output.getvalue()


def test_no_part_of_the_signed_link_a_manifest_is_downloaded_from_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    git_host = serve(answers(), 0)
    thread = threading.Thread(target=git_host.serve_forever)
    thread.start()
    try:
        with GitHub(base_url=f"http://127.0.0.1:{git_host.server_port}") as client:
            source = Publisher(REPOSITORY, WORKFLOW, IMAGE)
            assert verify_run(client, source, RUN).image == build_of(RUN)
    finally:
        git_host.shutdown()
        thread.join()
        git_host.server_close()
    assert SIGNATURE not in caplog.text and "/signed/" not in caplog.text
