from dataclasses import replace
from typing import Final

from launchplane import plan, steps, updating
from launchplane.backup import BackupFacts, Snapshot
from launchplane.instance import DataSet, DataSetUse, InstanceState, Verdict
from launchplane.legacy_import import LEGACY_SOURCE
from launchplane.odoo import Odoo
from launchplane.steps import Action, Stop, Update

type Decision = plan.Step[steps.MoveResult] | plan.StepBack | steps.CannotPutBack

PRIVATE_IMPORT: Final = r"""import subprocess
import sys

allowed = {
    b"AssertionError",
    b"AttributeError",
    b"ImportError",
    b"KeyError",
    b"ModuleNotFoundError",
    b"TypeError",
    b"ValueError",
    b"odoo.exceptions.AccessError",
    b"odoo.exceptions.UserError",
    b"odoo.exceptions.ValidationError",
    b"odoo.tools.convert.ParseError",
    b"psycopg2.OperationalError",
    b"psycopg2.errors.CheckViolation",
    b"psycopg2.errors.ForeignKeyViolation",
    b"psycopg2.errors.InsufficientPrivilege",
    b"psycopg2.errors.NotNullViolation",
    b"psycopg2.errors.UndefinedColumn",
    b"psycopg2.errors.UndefinedTable",
    b"psycopg2.errors.UniqueViolation",
}
observed = set()
line_start = True
try:
    with subprocess.Popen(sys.argv[2:], stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
        while line := process.stdout.readline(4096):
            name = line.partition(b":")[0].rstrip(b"\r\n")
            if line_start and name in allowed:
                observed.add(name)
            line_start = line.endswith(b"\n")
        status = process.wait()
except OSError:
    status = 127

if status:
    print(f"The isolated import step failed ({sys.argv[1]}).")
    if observed:
        print("Observed exception types: " + ", ".join(name.decode("ascii") for name in sorted(observed)))
    raise SystemExit(status if status > 0 else 128 - status)
"""


def steps_on_copy(move: plan.Move, snapshot: Snapshot, use: DataSetUse, odoo: Odoo) -> tuple[Update | steps.ReadOdooUpdate, ...]:
    legacy = snapshot.facts.lane == LEGACY_SOURCE
    testing = odoo.without_anonymization() if legacy else odoo

    def update(name: str, command: tuple[str, ...]) -> Update:
        call = private_import_command(name, command) if legacy else command
        return Update(move.target, f"{move.fresh.container}-{name}", use, call, move.generation)

    before = [update("scrub", testing.scrub)]
    if legacy:
        before.append(update("remove-private-records", odoo.legacy_records(check_pair=True)))
    before.append(update("restore-check", odoo.check_data([])))
    if snapshot.facts.build != move.target.build:
        scope = updating.update_scope(move, use.database_container)
        if isinstance(scope, steps.ReadOdooUpdate):
            return (*before, scope)
        if scope:
            before.append(update("update", odoo.update_command(scope)))
            if legacy:
                before.append(update("remove-updated-private-records", odoo.legacy_records()))
    if legacy:
        before.append(update("verify-private-records", odoo.legacy_records(check=True)))
    checks = testing.prepare_testing(move.target, f"{move.fresh.container}-preview-source", use, move.generation, {}, restored=True)
    if legacy:
        checks = tuple(replace(step, command=private_import_command("testing-check", step.command)) for step in checks)
    return (*before, *checks)


def private_import_command(stage: str, command: tuple[str, ...]) -> tuple[str, ...]:
    return "python3", "-c", PRIVATE_IMPORT, stage, *command


def prepare_copy(move: plan.Move, snapshot: Snapshot) -> Action | Stop:
    product = move.product
    if product.odoo is None or product.database is None:
        return Stop("This product does not declare how to scrub a restored data set.")
    data_set = move.fresh.data_set
    restore = steps.RestoreDataSet(snapshot, move.target.product, move.target.lane, data_set, move.generation, scrub_odoo_files=True)
    if restore not in move.done:
        return restore
    copy = move.lane.data_set(data_set)
    if copy is None or not copy.storage_ready or not copy.testing_copy or len(copy.files) != 1:
        return Stop("The restored database and files could not be verified. Testing still serves its previous data.")
    if (save := checked_preview_source(move, snapshot, copy, product.odoo)) is not None:
        return save
    use = plan.prepared(move.judged, data_set, None, product, move.done, move.generation)
    if not isinstance(use, DataSetUse):
        return use or Stop("The restored data set has no database server.")
    checks = steps_on_copy(move, snapshot, use, product.odoo)
    if product.testing_settings:
        testing = product.odoo.without_anonymization() if snapshot.facts.lane == LEGACY_SOURCE else product.odoo
        checks += testing.prepare_testing(
            move.target, move.fresh.container, use, move.generation, product.testing_settings, restored=True
        )
    for step in checks:
        if step not in move.done:
            return step
    return steps.StartInstance(move.target, move.fresh.container, use, move.generation)


def checked_preview_source(move: plan.Move, snapshot: Snapshot, copy: DataSet, odoo: Odoo) -> Action | Stop | None:
    kind = move.product.database
    if kind is None or move.target.lane != "testing" or len(copy.databases) != 1 or len(copy.networks) != 1:
        return None
    [database] = copy.databases
    use = DataSetUse(copy.data_set, copy.networks[0].name, database.container, copy.files[0], kind.address)
    if not all(step in move.done for step in steps_on_copy(move, snapshot, use, odoo)):
        return None
    if not move.target.settings_revision:
        return Stop("The checked copy has no settings revision for preview inheritance.")
    facts = BackupFacts(
        product=move.target.product,
        lane="testing",
        data_set=copy.data_set,
        generation=move.generation,
        build=move.target.build,
        settings_revision=move.target.settings_revision,
        files=True,
        registration=snapshot.facts.registration,
    )
    save = steps.SavePreviewSource(facts, (*copy.volumes, *copy.files))
    if save in move.done:
        if database.state == InstanceState.STOPPED:
            return steps.StartDatabase(database.container)
        return None if database.accepts_connections else steps.AwaitDatabase(database.container)
    return save if database.state == InstanceState.STOPPED else steps.StopDatabase(database.container)


def decide(move: plan.Move, cancel: steps.Cancel | None, snapshot: Snapshot | None) -> Decision:
    if move.gate.verdict is not Verdict.NONE or plan.is_turned_back(cancel):
        return plan.decide_move(move, cancel)
    if snapshot is None:
        return Stop("The verified backup could not be read.")
    if (step := plan.in_service(move)) is not None:
        return step
    for failure in move.done:
        if isinstance(failure, steps.UpdateRefused | steps.CheckRefused | steps.StartRefused):
            return Stop(failure.report)
    if (candidate := move.candidate) is not None:
        return plan.switch_or_check(
            replace(move, replacement_data_set=move.fresh.data_set), candidate, legacy=snapshot.facts.lane == LEGACY_SOURCE
        )
    if (left := plan.own_part_step(move, repairs=False)) is not None:
        return left
    if steps.PrepareBuild(move.target) not in move.done:
        return steps.PrepareBuild(move.target)
    return prepare_copy(move, snapshot)
