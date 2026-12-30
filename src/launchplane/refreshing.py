from dataclasses import replace
from typing import Final

from launchplane import plan, steps, updating
from launchplane.backup import BackupFacts, Snapshot
from launchplane.instance import DataSet, DataSetUse, InstanceState, LaneBuild, Verdict
from launchplane.legacy_import import LEGACY_SOURCE
from launchplane.odoo import Odoo
from launchplane.steps import Action, Stop, Update

type Decision = plan.Step[steps.MoveResult] | plan.StepBack | steps.CannotPutBack

PRIVATE_IMPORT: Final = r"""import os
import re
import subprocess
import sys
from pathlib import Path

frame = re.compile(rb'  File "(/[A-Za-z0-9_/.-]+\.py)", line ([1-9][0-9]{0,8})(?:, in [^\r\n]+)?')

def addon_roots():
    found = set()
    for path in os.environ.get('ODOO_ADDONS_PATH', '').split(','):
        if not path:
            continue
        try:
            root = Path(path).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if root.is_dir() and root not in (Path('/odoo/addons'), Path('/odoo/odoo/addons'), Path('/opt/enterprise')):
            found.add(root)
    return sorted(found, key=lambda root: len(root.parts), reverse=True)

roots = addon_roots()

def addon_location(line):
    match = frame.fullmatch(line.rstrip(b'\r\n'))
    if match is None:
        return None
    try:
        path = Path(match[1].decode('ascii')).resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not path.is_file():
        return None
    for root in roots:
        if not path.is_relative_to(root):
            continue
        relative = path.relative_to(root)
        if len(relative.parts) < 2 or not re.fullmatch(r'[A-Za-z0-9_./-]+', relative.as_posix()):
            continue
        module = relative.parts[0]
        if module.isidentifier() and (root / module / '__manifest__.py').is_file():
            number = int(match[2])
            try:
                with path.open('rb') as source:
                    if any(index == number for index, _ in enumerate(source, 1)):
                        return f'First traceback: addon {module}, file {relative}, line {number}.'
            except OSError:
                return None
    return None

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
tracing = None
location = None
try:
    with subprocess.Popen(sys.argv[2:], stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
        while line := process.stdout.readline(4096):
            name = line.partition(b":")[0].rstrip(b"\r\n")
            if line_start and name == b"web.assets_frontend":
                print("Odoo could not build the website stylesheet (web.assets_frontend).")
            if line_start and name in allowed:
                observed.add(name)
            if line_start and tracing is None and line.rstrip(b'\r\n') == b'Traceback (most recent call last):':
                tracing = True
            elif line_start and tracing:
                if line.startswith(b' '):
                    location = addon_location(line) or location
                else:
                    tracing = False
            line_start = line.endswith(b"\n")
        status = process.wait()
except OSError:
    status = 127

if status:
    print(f"The isolated import step failed ({sys.argv[1]}).")
    if observed:
        print("Observed exception types: " + ", ".join(name.decode("ascii") for name in sorted(observed)))
    if location:
        print(location)
    raise SystemExit(status if status > 0 else 128 - status)
"""


# Odoo can't start on data that lacks a new build's columns, and no new code runs on data that still holds live keys. So the
# build that wrote the data cleans it first.
def build_of_data(move: plan.Move, snapshot: Snapshot) -> LaneBuild:
    if snapshot.facts.lane == LEGACY_SOURCE:
        return move.target
    return move.target.model_copy(update={"build": snapshot.facts.build})


def steps_on_copy(move: plan.Move, snapshot: Snapshot, use: DataSetUse, odoo: Odoo) -> tuple[Update | steps.ReadOdooUpdate, ...]:
    legacy = snapshot.facts.lane == LEGACY_SOURCE
    testing = odoo.without_anonymization() if legacy else odoo

    def update(name: str, command: tuple[str, ...], build: LaneBuild = move.target) -> Update:
        call = private_import_command(name, command) if legacy else command
        return Update(build, f"{move.fresh.container}-{name}", use, call, move.generation)

    wrote = build_of_data(move, snapshot)
    before = [update("scrub", (testing.without_declarations() if wrote != move.target else testing).scrub, wrote)]
    if legacy:
        before.append(update("remove-private-records", odoo.legacy_records(check_pair=True)))
    before.append(update("restore-check", odoo.check_data([]), wrote))
    if snapshot.facts.build != move.target.build:
        scope = updating.update_scope(move, use.database_container)
        if isinstance(scope, steps.ReadOdooUpdate):
            return (*before, scope)
        if scope:
            before.append(update("update", odoo.update_command(scope)))
            if legacy:
                before.append(update("remove-updated-private-records", odoo.legacy_records()))
        if wrote != move.target:
            before.append(update("scrub-updated", testing.scrub))
    if legacy:
        before.append(update("verify-private-records", odoo.legacy_records(check=True)))
    checks = testing.prepare_testing(move.target, f"{move.fresh.container}-preview-source", use, move.generation, {}, restored=True)
    if legacy:
        checks = tuple(replace(step, command=private_import_command("testing-check", step.command)) for step in checks)
    return (*before, *checks)


def private_import_command(stage: str, command: tuple[str, ...]) -> tuple[str, ...]:
    return "python3", "-c", PRIVATE_IMPORT, stage, *command


def prepare_copy(move: plan.Move, snapshot: Snapshot, *, private: bool) -> Action | Stop:
    product = move.product
    if not product.cleans_copies:
        return Stop("This product does not declare how to scrub a restored data set.")
    data_set = move.fresh.data_set
    restore = steps.RestoreDataSet(snapshot, move.target.product, move.target.lane, data_set, move.generation, scrub_odoo_files=True)
    if restore not in move.done:
        return restore
    copy = move.lane.data_set(data_set)
    if copy is None or not copy.storage_ready or not copy.testing_copy or len(copy.files) != (product.odoo is not None):
        return Stop("The restored database and files could not be verified. Testing still serves its previous data.")
    if product.odoo and not private and (save := checked_preview_source(move, snapshot, copy, product.odoo)) is not None:
        return save
    use = plan.prepared(move.judged, data_set, None, product, move.done, move.generation)
    if not isinstance(use, DataSetUse):
        return use or Stop("The restored data set has no database server.")
    if product.odoo is None:
        return website_step_on_copy(move, use)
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


# Until the copy is proven clean the site does not start on it, so no log of the site can hold a private detail.
def website_step_on_copy(move: plan.Move, use: DataSetUse) -> Action | Stop:
    container = move.fresh.container
    for stage in ("clean", "check"):
        step = plan.website_copy_step(move, f"{container}-{stage}", use, stage)
        if step not in move.done:
            return step
    return steps.StartInstance(move.target, container, use, move.generation)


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


# A private copy takes every step up to the switch. Nobody is sent to it and no preview starts from it.
def decide(move: plan.Move, cancel: steps.Cancel | None, snapshot: Snapshot | None, *, private: bool = False) -> Decision:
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
        step = plan.switch_or_check(
            replace(move, replacement_data_set=move.fresh.data_set), candidate, legacy=snapshot.facts.lane == LEGACY_SOURCE
        )
        return plan.Done(move.answer(outcome=steps.Outcome.CHECKED)) if private and isinstance(step, steps.Switch) else step
    if (left := plan.own_part_step(move, repairs=False)) is not None:
        return left
    needed = (move.target, build_of_data(move, snapshot)) if move.product.odoo else (move.target,)
    for build in needed:
        if steps.PrepareBuild(build) not in move.done:
            return steps.PrepareBuild(build)
    return prepare_copy(move, snapshot, private=private)
