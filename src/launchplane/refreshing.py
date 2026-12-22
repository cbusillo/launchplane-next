from dataclasses import replace

from launchplane import plan, steps
from launchplane.backup import BackupFacts, Snapshot
from launchplane.instance import DataSet, DataSetUse, InstanceState, Verdict
from launchplane.legacy_import import LEGACY_SOURCE
from launchplane.odoo import Odoo
from launchplane.steps import Action, Stop, Update

type Decision = plan.Step[steps.MoveResult] | plan.StepBack | steps.CannotPutBack


def steps_on_copy(move: plan.Move, snapshot: Snapshot, use: DataSetUse, odoo: Odoo) -> tuple[Update, ...]:
    legacy = snapshot.facts.lane == LEGACY_SOURCE
    testing = odoo.without_anonymization() if legacy else odoo
    commands = [("scrub", testing.scrub)]
    if legacy:
        commands.append(("remove-private-records", odoo.legacy_records(check_pair=True)))
    commands.append(("restore-check", odoo.check_data([])))
    if move.product.update and snapshot.facts.build != move.target.build:
        commands.append(("update", move.product.update))
        if legacy:
            commands.append(("remove-updated-private-records", odoo.legacy_records()))
    if legacy:
        commands.append(("verify-private-records", odoo.legacy_records(check=True)))
    before = tuple(
        Update(move.target, f"{move.fresh.container}-{name}", use, command, move.generation) for name, command in commands
    )
    checks = before + testing.prepare_testing(
        move.target, f"{move.fresh.container}-preview-source", use, move.generation, {}, restored=True
    )
    if legacy:
        return tuple(replace(step, command=private_import_command(step.command)) for step in checks)
    return checks


def private_import_command(command: tuple[str, ...]) -> tuple[str, ...]:
    return (
        "sh",
        "-c",
        'if ! "$@" >/dev/null 2>&1; then '
        'echo "The isolated import step failed. Check its staged input and testing build."; exit 1; fi',
        "legacy-import",
        *command,
    )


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
