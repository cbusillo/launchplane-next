from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from typing import Final

from launchplane import copying, maintenance, plan, steps
from launchplane.backup import BackupFacts
from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.control_release import is_own_production
from launchplane.copying import Copying
from launchplane.instance import BACK_SOON, DataSet, DataSetUse, InstanceState, LaneReading, RunningInstance, Verdict, WrittenRoute
from launchplane.judge import Judgement, Kind, Work, bot_mount_of, is_loaded_as_written, judge, subjects_of
from launchplane.odoo import Odoo
from launchplane.plan import Move
from launchplane.product import Product
from launchplane.sizing import Limit
from launchplane.steps import Done, GiveUp, MoveResult, Outcome, Stop, Wait
from launchplane.telling import PREVIOUS_RESTART_FAILED

MOST_REFUSALS_OF_A_PART: Final = 3
NOT_SWITCHED: Final = "Nothing was switched, and the lane serves from its own data again. Asking again makes a new copy."
COPY_REFUSED: Final = "The server refused a part of the new copy."
NOT_FINISHED: Final = (
    "An earlier attempt of this request put the site in maintenance and did not finish, so whether its update "
    "ran is not known and its copy is not used."
)
# How often one release asks for one old copy to be deleted. One still refused then is left to the next.
MOST_DELETIONS: Final = 2
COPIED_FROM: Final = "Kept: the lane's data was copied from it by an earlier release."
MODULE_UPDATE_SUFFIX: Final = "-update"
FAILED_TO_REOPEN: Final = "The previous version couldn't run on today's data."
OLD_SITE_BACK: Final = "The public check failed. The old site never stopped, and its address leads to it again."
STAYS_CLOSED: Final = "The site stays closed on its current data. Start a hotfix from the production lane."
type Decided = plan.Step[MoveResult] | plan.StepBack | steps.CannotPutBack


def update_scope(move: Move, database: str, *, live: bool = False) -> tuple[str, ...] | steps.ReadOdooUpdate:
    rollback = ("live" if live else "copy") if move.target.lane == "production" and move.requested_rollback else None
    read = steps.ReadOdooUpdate(move.target, database, rollback=rollback)
    for event in move.done:
        if isinstance(event, steps.ReadOdooUpdate) and event == read:
            return updated_modules(move.target.product, event.modules or ())
    return read


# Launchplane's saved access rules name its own fields. This addon loads before Launchplane and Odoo reads those rules
# while it updates it, so on Launchplane's own site the update would stop there.
def updated_modules(product: str, installed: tuple[str, ...]) -> tuple[str, ...]:
    if product != CONTROL_PRODUCT:
        return installed
    return tuple(name for name in installed if name != "document_knowledge")


# The server is read again between two tries, so three in a row are three answers about how it was each time. Once they
# are there they stay, whatever the way back does after them.
def refused_thrice(move: Move) -> str | None:
    in_a_row = 0
    for event in move.done:
        if isinstance(event, steps.PartRefused):
            in_a_row += 1
            if in_a_row == MOST_REFUSALS_OF_A_PART:
                return event.report
        elif not isinstance(event, steps.Command):
            in_a_row = 0
    return None


def given_up(move: Move) -> str | None:
    whys = (
        each.why if isinstance(each, GiveUp) else each.report
        for each in move.done
        if isinstance(each, GiveUp | steps.CopyRefused | steps.UpdateRefused)
    )
    return move.destination_refusal or next(whys, None) or refused_thrice(move)


# The copy has a network and a server only from here, where something is to run on it. The update runs once and to its
# end before the candidate is started, so the new build never serves from data it has not updated. Nothing of the data
# set copied is within reach of either.
def candidate_step(move: Move, copy: DataSet) -> steps.Action | Stop:
    lane = move.lane
    source = lane.data_set(copy.copy_of)
    if source is None or (len(copy.volumes), len(copy.files)) != (len(source.volumes), len(source.files)):
        return Stop(
            f"The copy {copy.data_set} does not have one volume for each volume of {copy.copy_of}, so nothing is started on it."
        )
    judged = judge(lane, move.product, Work.END_MAINTENANCE, control_roles=move.judged.control_roles)
    if not copy.networks:
        return steps.CreateDataSetNetwork(lane.product, lane.lane, copy.data_set, move.generation)
    use = plan.prepared(judged, copy.data_set, None, move.product, move.done)
    if not isinstance(use, DataSetUse):
        return use or Stop(f"{lane.product} describes no database for the copy {copy.data_set} to be served by.")
    candidate = move.candidate
    if candidate is not None:
        step = plan.switch_or_check(replace(move, judged=judged), candidate)
        return replace(step, first_process=True) if isinstance(step, steps.Check) else step
    same_build = applying_testing_settings(move) and any(
        part.data_set == source.data_set and part.build == move.target.build for part in lane.instances
    )
    if (
        not (same_build or move.settings_only)
        and move.product.odoo is not None
        and not any(isinstance(each, steps.Update) and each.private_destination is None for each in move.done)
    ):
        scope = update_scope(move, use.database_container)
        if isinstance(scope, steps.ReadOdooUpdate):
            return scope
        if scope:
            container = f"{move.fresh.container}{MODULE_UPDATE_SUFFIX}"
            return steps.Update(
                move.target, container, use, Odoo.update_command(scope), move.generation, keep_fields=move.replacing_unhealthy
            )
    return plan.private_destination_step(move, use) or steps.StartInstance(move.target, move.fresh.container, use, move.generation)


# What the release started on the copy goes first, through the gate, and the copy's server stops. Then the lane comes
# back as it does after a copy, and what the candidate refused is not taken for a refusal of the instance that comes back.
def back_step(move: Move, of: Copying) -> Decided:
    copy = of.copy
    own = sorted((each for each in move.lane.instances if each.generation == move.generation), key=lambda each: each.container)
    if own:
        step = plan.discard(move, own[0])
        return Wait(step.reason) if isinstance(step, Stop | steps.CannotPutBack) else step
    servers = () if copy is None else copy.databases
    running = next((each.container for each in servers if each.state != InstanceState.STOPPED), None)
    if running is not None:
        return steps.StopDatabase(running)
    if copy is not None and copy.copy_of and copy.overlay_state == "mounted":
        return steps.OverlayStep("discard", copy.copy_of, copy.data_set)
    restore = replace(of, product=move.original or of.product, done=original_events(move))
    unchanged_data = (
        copy.copy_of
        if copy and copy.release_copy and copy.overlay_state == "absent" and not copy.storage_error and copy.writers_stopped
        else None
    )
    if move.source_stays_closed:
        return maintenance.next_to_stop(move.lane) or closed_answer(move)
    return bring_back_for_release(move, restore, unchanged_data=unchanged_data)


# The instance behind Back soon is the one this request replaces, so it is never opened again. A cancel ends as one.
def closed_answer(move: Move) -> Decided:
    if move.gate.verdict is Verdict.ABANDONED:
        return plan.put_back_or_what_is_left(move.judged, move.generation)
    refused = next((each for each in move.done if isinstance(each, steps.CheckRefused | steps.StartRefused)), None)
    why = given_up(move) or (refused.report if refused else None)
    switched = move.gate.verdict is Verdict.COMMITTED
    outcome = Outcome.PUBLIC_CHECK_FAILED if switched else Outcome.CHECK_FAILED if refused else Outcome.NOT_UPDATED
    return Done(move.answer(outcome=outcome, error=f"{why or 'The public check failed.'} {STAYS_CLOSED}"))


def bring_back_for_release(move: Move, of: Copying, *, unchanged_data: str | None = None) -> Decided:
    restore = copying.bring_back(of, unchanged_data=unchanged_data)
    if not isinstance(restore, Wait) or not any(
        isinstance(event, steps.CheckRefused | steps.StartRefused | steps.BackgroundServiceRefused) for event in of.done
    ):
        return restore
    merged = (copy := of.copy) is not None and copy.overlay_state == "merged"
    own = is_own_production(move.target.product, move.target.lane)
    if (
        merged
        and move.backup_registration
        and move.gate.verdict is Verdict.NONE
        and not (move.requested_rollback or move.settings_only or own)
    ):
        return closed_answer(move)
    if move.gate.verdict is Verdict.COMMITTED:
        return steps.OperatorWait(FAILED_TO_REOPEN) if move.replacing_unhealthy or own else restore
    return steps.OperatorWait(FAILED_TO_REOPEN) if move.target.lane == "production" or merged else restore


def update_outcome_is_unknown(move: Move, copy: DataSet) -> bool:
    if any(isinstance(step, steps.CreateDatabase) and step.data_set == copy.data_set for step in move.done):
        return False
    return bool(copy.databases) or any(part.data_set == copy.data_set for part in move.lane.instances)


def started_on(move: Move, data_set: str) -> set[str]:
    started: set[str] = set()
    for action in move.done:
        if isinstance(action, steps.StartInstance) and action.use is not None and action.use.data_set == data_set:
            started.add(action.container)
    return started


# An earlier attempt of the same request may have started a part. Only going back discards one of the release's own
# parts, so a refused part discarded since is still its own and not the original's.
def own_parts(move: Move) -> set[str]:
    started = {each.container for each in move.done if isinstance(each, steps.StartInstance)}
    if move.requested_rollback and move.original_instance is not None:
        started.update(
            event.container
            for event in move.done
            if isinstance(event, steps.StartRefused) and event.container != move.original_instance.container
        )
    discarded = {each.container for each in move.done if isinstance(each, steps.Discarded)}
    return started | discarded | {part.container for part in move.lane.instances if part.generation == move.generation}


def original_events(move: Move) -> tuple[steps.Event, ...]:
    started = own_parts(move)
    return tuple(event for event in move.done if not (isinstance(event, steps.Refused) and event.container in started))


def frozen_step(move: Move, of: Copying, cancel: steps.Cancel | None) -> Decided:
    copy = of.copy
    if copy is not None and copy.overlay_state in ("sealed", "merged"):
        return merge_step(move, of, copy, cancel)
    if plan.is_turned_back(cancel) and move.gate.verdict is Verdict.NONE:
        return steps.Abandon(move.lane.web_address, move.generation)
    refused = any(isinstance(each, steps.CheckRefused) for each in move.done)
    if move.gate.verdict is Verdict.ABANDONED or given_up(move) or refused:
        return back_step(move, of)
    if copy is None:
        return clone_step(move, on_original(of, move))
    if copy.overlay_state == "mounted" and any(
        steps.Retire(container) in move.done for container in started_on(move, copy.data_set)
    ):
        return seal_candidate(move, copy)
    if update_outcome_is_unknown(move, copy):
        refusal = next((event.report for event in reversed(move.done) if isinstance(event, steps.PartRefused)), None)
        return GiveUp(refusal or NOT_FINISHED)
    cloned = any(isinstance(step, steps.CloneDataSet) and step.destination == copy.data_set for step in move.done)
    if not cloned and not copy.databases:
        if not copy.networks:
            return clone_step(move, on_original(of, move))
        if maintenance.next_to_stop(move.lane) is not None:
            return GiveUp("The original is restarting, so its earlier copy is left offline.")
    return checked_candidate_step(move, of, copy)


def on_original(of: Copying, move: Move) -> Copying:
    product = move.original or of.product
    judged = judge(move.lane, product, Work.MOVE, control_roles=of.judged.control_roles) if move.original is not None else of.judged
    if judged.requires_production_services(product):
        health = {Kind.NO_BACKGROUND_SERVICE, Kind.STOPPED, Kind.NOT_RUNNING, Kind.UNSTEADY}
        replaceable = {finding for finding in judged.about_background_services() if finding.kind in health}
        judged = replace(judged, findings=tuple(finding for finding in judged.findings if finding not in replaceable))
    return replace(of, product=product, judged=judged)


def backup_facts(move: Move, data_set: str | None) -> BackupFacts | None:
    pair = move.lane.data_set(data_set)
    sources = [part for part in move.lane.instances if part.data_set == data_set and not part.is_update]
    if pair is None or len(sources) != 1:
        return None
    [source] = sources
    if not source.build or not source.settings_revision or not move.target.settings_revision:
        return None
    return BackupFacts(
        product=move.target.product,
        lane=move.target.lane,
        data_set=pair.data_set,
        generation=move.generation,
        build=source.build,
        settings_revision=source.settings_revision,
        files=bool(pair.files),
        registration=move.backup_registration,
        release_build=move.target.build,
        release_settings=move.target.settings_revision,
        capture=move.backup_capture,
    )


def clone_step(move: Move, of: Copying) -> steps.Action | Wait:
    step = copying.copy_step(of)
    if move.backup_registration is None or not isinstance(step, steps.CloneDataSet):
        return step
    facts = backup_facts(move, step.source)
    if facts is None:
        return GiveUp("Could not identify the build, data and settings that the release must back up.")
    return replace(step, backup=facts)


def checked_candidate_step(move: Move, of: Copying, copy: DataSet) -> Decided:
    step = candidate_step(move, copy)
    if move.backup_registration is not None:
        facts = backup_facts(move, copy.copy_of)
        if facts is None:
            return GiveUp("Could not confirm which original data the release must back up.")
        verify = steps.VerifyReleaseBackup(facts, copy.data_set, switching=isinstance(step, steps.Switch))
        if verify not in move.done:
            return verify
    if isinstance(step, steps.Switch) and copy.overlay_state == "mounted":
        return seal_candidate(move, copy)
    # Stops, waits and HTTP checks do not attach or route data. Read storage as each consumer is about to use it.
    if isinstance(
        step,
        steps.CreateDatabase | steps.StartDatabase | steps.Update | steps.StartInstance | steps.Switch,
    ):
        verified = of.inspect(copy)
        if verified.storage_error:
            # Until the server exists, a fresh attempt can establish the same facts. Later, keep the acknowledged update result.
            return steps.Reread(verified.storage_error) if copy.databases else Wait(verified.storage_error)
        if not of.has_expected_volumes(verified) or not verified.is_whole_copy:
            return GiveUp(f"The clone {copy.data_set} is not mounted with its expected origin and volumes.")
        if isinstance(step, steps.StartInstance) and move.target.lane != "production":
            if applying_testing_settings(move) and (not verified.testing_copy or verified.overlay_state != "mounted"):
                return GiveUp("Testing settings require a checked copy on a storage overlay that keeps its restore receipt.")
            return check_testing_update(move, step, checked_copy=verified.testing_copy)
    return GiveUp(step.reason) if type(step) is Stop else step


def seal_candidate(move: Move, copy: DataSet) -> Decided:
    if candidate := move.candidate:
        return steps.Retire(candidate.container)
    if running := next((part for part in copy.databases if part.state != InstanceState.STOPPED), None):
        return steps.StopDatabase(running.container)
    facts = backup_facts(move, copy.copy_of)
    if facts is None:
        return GiveUp("The checked candidate's base could not be identified for the release snapshot.")
    return steps.OverlayStep("seal", facts.data_set, copy.data_set, facts)


def merge_step(move: Move, of: Copying, copy: DataSet, cancel: steps.Cancel | None) -> Decided:
    abandoned = move.gate.verdict is Verdict.ABANDONED
    if abandoned and copy.overlay_state == "merged":
        return back_step(move, of)
    if not abandoned and plan.is_turned_back(cancel):
        return steps.TooLate("The candidate passed and the merge is underway. The release is still in maintenance.")
    if copy.copy_of is None or (source := move.lane.data_set(copy.copy_of)) is None:
        return steps.OperatorWait("The site is in maintenance. Its base data set could not be identified.")
    if copy.overlay_state == "sealed":
        return steps.OverlayStep("merge", source.data_set, copy.data_set)
    refused = any(
        isinstance(event, steps.CheckRefused | steps.StartRefused) and event.container in own_parts(move) for event in move.done
    )
    can_go_back = applying_testing_settings(move) or move.source_stays_closed
    if refused or move.destination_refusal or (can_go_back and given_up(move)):
        return back_step(move, of)
    step = on_plain_data(move, of, copy, source)
    return GiveUp(step.reason) if type(step) is Stop and move.source_stays_closed else step


def on_plain_data(move: Move, of: Copying, copy: DataSet, source: DataSet) -> Decided:
    prefix, separator, token = move.fresh.container.rpartition("-")
    plain = f"{prefix}{separator}plain{token}"
    candidate = next((part for part in move.lane.instances if part.generation == move.generation and not part.is_update), None)
    judged = judge(move.lane, move.product, Work.END_MAINTENANCE, control_roles=move.judged.control_roles)
    if candidate and not applying_testing_settings(move):
        return final_candidate(move, judged, candidate, source.data_set, copy.data_set)
    if outdated := outdated_server(move, judged, source):
        return outdated
    use = plan.prepared(judged, source.data_set, None, move.product, move.done)
    if not isinstance(use, DataSetUse):
        return use or steps.OperatorWait("The site is in maintenance. Its plain data is not ready.")
    start = steps.StartInstance(move.target, plain, use, move.generation)
    if applying_testing_settings(move):
        verified = of.inspect(source)
        if verified.storage_error:
            return steps.Reread(verified.storage_error)
        if not verified.testing_copy:
            return steps.OperatorWait("The merged testing data's restore receipt could not be verified.")
        step = check_testing_update(move, start, checked_copy=True, merged_from=copy.data_set)
        if step != start:
            return step
    return final_candidate(move, judged, candidate, source.data_set, copy.data_set) if candidate else start


# Only a release that has merged asks this: it made a server like the next one for its copy, and is about to start this one.
# A server without room for its open files goes, and the next step makes it again on its data.
def outdated_server(move: Move, judged: Judgement, source: DataSet) -> steps.Retire | None:
    if move.product.database is None or {finding.kind for finding in judged.about_data_set(source)} != {Kind.STOPPED}:
        return None
    [server] = source.databases
    if server.has_file_room or server.image != move.product.database.image or plan.removal_refused(move.done, server.container):
        return None
    size = move.product.database_limit or Limit(0, 0)
    resized = "" if size == server.limit else f", and {size.label} instead of {server.limit.label}"
    return steps.Retire(server.container, f". Its next server has room for more open files{resized}")


def final_candidate(move: Move, judged: Judgement, candidate: RunningInstance, source: str, merged_from: str) -> Decided:
    step = plan.switch_or_check(
        replace(move, judged=judged, replacement_data_set=source),
        candidate,
        merged_from=merged_from if candidate.data_set == source else None,
    )
    return replace(step, after_merge=True) if isinstance(step, steps.Switch) else step


def check_testing_update(
    move: Move, start: steps.StartInstance, *, checked_copy: bool, merged_from: str | None = None
) -> steps.Action:
    odoo = move.product.odoo
    if not checked_copy:
        if move.target.lane == "testing" and odoo and odoo.testing.enabled_services(move.product.testing_settings):
            return GiveUp("Refresh testing from a checked copy before enabling its test services.")
        return start
    if odoo is None or start.use is None:
        return GiveUp("This product does not declare a check for updated testing data.")
    checks = odoo.prepare_testing(
        move.target, start.container, start.use, move.generation, move.product.testing_settings, restored=False
    )
    ran = {
        (event.command, event.testing_endpoints)
        for event in steps.completed_updates(move.done)
        if event.use == start.use or event.data_set == merged_from
    }
    pending = checks[1:] if merged_from is not None else checks
    return next((step for step in pending if (step.command, step.testing_endpoints) not in ran), start)


# The one rule of what a lane keeps of its data: why this data set stays, or None for a copy that goes once a release
# has ended, or on a live site has switched. Nothing is known to go while no instance receives visitors on a data set of the lane.
def why_kept(lane: LaneReading, found: DataSet) -> str | None:
    if lane.keeps_data(found):
        return "Set aside. Its data is kept."
    active = lane.active
    serving = None if active is None else lane.data_set(active.data_set)
    if serving is None:
        return "Kept: no instance receives visitors on a data set of the lane."
    if found.data_set == serving.data_set:
        return "Kept: the lane serves from it."
    if found.data_set == serving.copy_of:
        # The release that copied it stamped the copy, and the release that switched last stamped the instance.
        replaced_last = isinstance(serving.generation, str) and active is not None and active.generation == serving.generation
        return "Kept: the last release replaced it." if replaced_last else COPIED_FROM
    if found.copy_of is None:
        return "Kept: it is no copy, and a release deletes only copies."
    if any(each.data_set == found.data_set for each in (*lane.instances, *lane.background_services)):
        return "Kept: a part of the lane runs against it."
    if not found.release_copy:
        return "Kept: retire this copy by name to delete it."
    return None


def old_copy_step(judged: Judgement, done: tuple[steps.Event, ...]) -> steps.DeleteDataSet | None:
    lane = judged.lane
    # What did not answer may be marked to keep, or be what a copy is kept for.
    if any(found.storage_error for found in lane.data_sets):
        return None
    refused = Counter(each.container for each in done if isinstance(each, steps.DeletionRefused))
    old = next(
        (
            each
            for each in lane.data_sets
            if why_kept(lane, each) is None
            and refused[each.data_set] < MOST_DELETIONS
            and not any(finding.kind == Kind.DOUBLED for finding in judged.about(subjects_of(each)))
        ),
        None,
    )
    return steps.DeleteDataSet(old, automatic=True) if old is not None else None


# The data the site serves from, and what this release made of it. A storage that did not answer looks like a copy with
# nothing to merge.
def is_rested_on(lane: LaneReading, found: DataSet, generation: str) -> bool:
    used = {part.data_set for part in lane.instances} | {each.copy_of for each in lane.data_sets if each.generation == generation}
    return found.generation == generation or found.data_set in used


def storage_problem(found: DataSet) -> str:
    return f"The storage of {found.data_set} could not be read: {found.storage_error}"


# Testing and previews serve from a copy. A live site only ever serves from its own data.
def unmerged_copy_in_use(move: Move) -> str | None:
    active = move.lane.active if move.target.lane == "production" else None
    serving = move.lane.data_set(active.data_set) if active else None
    return serving.data_set if serving and serving.overlay_state in ("mounted", "sealed") else None


# Old copies go last, once the release that switched has nothing else left to do, and never keep it from its answer.
def finish_step(move: Move, cancel: steps.Cancel | None) -> Decided:
    route = move.lane.route
    protected = move.target.lane == "production" and move.backup_registration is not None
    if move.first_production and route.file is None:
        if move.lane.is_unopened():
            return Done(
                move.answer(outcome=Outcome.PUBLIC_CHECK_FAILED, error="The first release did not pass. Production is closed.")
            )
        if route.sends_visitors_to == BACK_SOON and not move.lane.instances:
            return steps.AwaitRoute(move.lane.web_address, None)
    if protected and route.installed_by.partition(" ")[0] == move.generation and route.written != move.gate.candidate:
        return finish_release_rollback(move)
    step = plan.decide_move(move, cancel)
    if isinstance(step, Done) and isinstance(step.answer, MoveResult) and step.answer.outcome is Outcome.PUBLIC_CHECK_FAILED:
        serving = move.instance(move.gate.candidate)
        if protected and move.old_site:
            answers = steps.Check(move.old_site.container, move.product.health_path, port=move.old_site.port, quotes_log=False)
            if any(isinstance(event, steps.CheckRefused) and event.container == answers.container for event in move.done):
                return step
            if answers not in move.done:
                return answers
            return steps.EditRoute(
                move.lane.web_address,
                move.old_site.container,
                route.installed,
                was=route.written,
                port=move.old_site.port,
                public_host=move.previous_public_host,
            )
        if protected and not (serving and plan.jobs_require_service(move, serving)):
            return steps.EditRoute(
                move.lane.web_address,
                BACK_SOON,
                route.installed,
                was=route.written,
                private=move.product.single_instance,
                bridge=move.product.bridge_sources,
                public_host=move.public_host if move.placed_data else move.previous_public_host,
            )
        return step
    return (old_copy_step(move.judged, move.done) or step) if isinstance(step, Done) else step


def finish_release_rollback(move: Move) -> Decided:
    lane, route = move.lane, move.lane.route
    if not is_loaded_as_written(route):
        port = route.file.port if isinstance(route.file, WrittenRoute) else move.product.port
        return steps.AwaitRoute(
            lane.web_address,
            route.written,
            enabled=True,
            port=port,
            events=route.events,
            private=route.private,
            public_host=route.public_host,
        )
    if move.old_site and route.written == move.old_site.container:
        return leave_old_site_serving(move)
    if not move.first_production and move.product.guest_backup_only and (refusal := guest_recovery_refusal(move)):
        return refusal
    if not route.in_maintenance:
        original = lane.active
        if original is None or original.generation == move.generation:
            return Wait("The original instance is not confirmed on the public route.")
        if step := resume_original_jobs(move):
            return step
        preserved_data = "" if move.product.guest_backup_only else " No database writes were dropped."
        return Done(
            move.answer(
                outcome=Outcome.PUBLIC_CHECK_FAILED,
                error=f"The public check failed.{preserved_data} The original instance is back in service.",
            )
        )
    if move.placed_data:
        refused = any(
            isinstance(event, steps.CheckRefused | steps.StartRefused)
            or (isinstance(event, steps.EditRoute) and event.to == BACK_SOON)
            for event in move.done
        )
        return hold_winner(move) if refused else reopen_winner(move)
    if move.first_production:
        return undo_first_release(move)
    if not move.product.guest_backup_only and not move.rollback_verified:
        return verify_rollback(move)
    return reopen_original(move)


def leave_old_site_serving(move: Move) -> Decided:
    if own := next((part for part in move.lane.instances if part.generation == move.generation), None):
        return steps.Retire(own.container)
    failure = move.lane.web_address_failure
    still = f" It does not answer there yet: {failure.why}" if failure else ""
    return Done(move.answer(outcome=Outcome.PUBLIC_CHECK_FAILED, error=OLD_SITE_BACK + still))


def guest_recovery_refusal(move: Move) -> steps.OperatorWait | None:
    previous = move.original_instance
    original = move.instance(previous.container) if previous is not None else None
    if (
        move.original is None
        or not move.original.guest_backup_only
        or previous is None
        or original is None
        or not original.build
        or original.other_image
        or original.is_update
        or not isinstance(original.generation, str)
        or original.generation == move.generation
        or (original.build, original.generation, original.settings_revision)
        != (previous.build, previous.generation, previous.settings_revision)
        or (not move.lane.route.in_maintenance and move.lane.active != original)
    ):
        return steps.OperatorWait("The earlier instance could not be confirmed for recovery.")
    expected = (bot_mount_of(original),) if move.product.single_instance else ()
    if (
        move.lane.data_sets
        or move.original.single_instance != move.product.single_instance
        or any(part.data_set is not None or part.mounts != expected for part in move.lane.instances)
        or any(part.data_set is not None or part.mounts for part in move.lane.background_services)
    ):
        return steps.OperatorWait("The lane has unexpected storage. Verify production before reopening it.")
    return None


def reopen_original(move: Move) -> Decided:
    lane = move.lane
    if move.original is None:
        return steps.OperatorWait("Production is in maintenance. The original instance could not be identified.")
    own = [part for part in (*lane.background_services, *lane.instances) if part.generation == move.generation]
    if own:
        return steps.Retire(own[0].container)
    done = original_events(move) if move.replacing_unhealthy else move.done
    frozen = Copying(move.judged, move.original, move.generation, move.fresh.data_set, done)
    if (copy := frozen.copy) is not None:
        running = next((part for part in copy.databases if part.state is not InstanceState.STOPPED), None)
        if running is not None:
            return steps.StopDatabase(running.container)
    if move.source_stays_closed:
        return maintenance.next_to_stop(move.lane) or closed_answer(move)
    return bring_back_for_release(move, frozen)


def other_writers(move: Move, candidate: RunningInstance, data: DataSet) -> bool:
    old = move.original_instance
    lane = move.lane
    if old and old.data_set != data.data_set:
        return True
    if any(part != candidate and (part != old or part.state != InstanceState.STOPPED) for part in lane.instances):
        return True
    owners = {(candidate.container, candidate.generation)}
    if old is not None:
        owners.add((old.container, old.generation))
    if any(
        part.state != InstanceState.STOPPED or (part.instance, part.generation) not in owners for part in lane.background_services
    ):
        return True
    return any(
        other != data and not (other.is_offline_release_copy(data.data_set) or (lane.keeps_data(other) and other.writers_stopped))
        for other in lane.data_sets
    )


def reopen_winner(move: Move) -> Decided:
    lane = move.lane
    candidate = move.instance(move.gate.candidate)
    data = lane.data_set(move.placed_data)
    if (
        candidate is None
        or data is None
        or len(data.databases) != 1
        or data.copy_of
        or data.initializer
        or data.set_aside
        or other_writers(move, candidate, data)
        or move.judged.of_kind(Kind.NOT_QUIET)
        or not lane.route.back_soon_runs
        or lane.route.public_host not in (move.public_host, move.previous_public_host)
        or move.destination_refusal
        or any(problem.kind not in (Kind.STOPPED, Kind.NOT_RUNNING) for problem in move.judged.about_instance(candidate))
    ):
        return steps.OperatorWait("The new site and its data could not be verified. The route stays closed.")
    use = plan.prepared(move.judged, data.data_set, None, move.product, move.done)
    if not isinstance(use, DataSetUse):
        refused = steps.OperatorWait("The new site's database could not be verified. The route stays closed.")
        return (
            use
            if isinstance(use, steps.AwaitDatabase) or (move.first_production and isinstance(use, steps.StartDatabase))
            else refused
        )
    if candidate.state != InstanceState.RUNNING:
        start = steps.StartStopped(candidate.container)
        failed = steps.OperatorWait("The checked site could not stay running. The route stays closed.")
        restart = start if candidate.state == InstanceState.STOPPED else steps.StopPart(candidate.container)
        return failed if start in move.done else restart
    check = plan.move_check(move, candidate)
    if not plan.is_checked(candidate, check, move.done):
        return check
    if problems := plan.problems_switching_to(move.judged, candidate):
        return steps.OperatorWait(f"The new site could not reopen. {', '.join(problems)}.")
    return steps.EditRoute(
        lane.web_address,
        candidate.container,
        lane.route.installed,
        was=BACK_SOON,
        port=move.product.port,
        events=candidate.events,
        public_host=move.public_host,
    )


def hold_winner(move: Move) -> Decided:
    lane = move.lane
    own = [part for part in (*lane.background_services, *lane.instances) if part.generation == move.generation]
    if running := next((part for part in own if part.state is not InstanceState.STOPPED), None):
        return steps.StopPart(running.container)
    data = lane.data_set(move.placed_data) if move.first_production else None
    if data and (database := next((part for part in data.databases if part.state is not InstanceState.STOPPED), None)):
        return steps.StopDatabase(database.container)
    for event in reversed(move.done):
        if isinstance(event, steps.CheckRefused | steps.StartRefused):
            return steps.OperatorWait(event.report)
        if isinstance(event, steps.ReadPageAgain):
            return steps.OperatorWait(event.reason)
    return steps.OperatorWait("The new site did not pass its public check.")


def undo_first_release(move: Move) -> Decided:
    lane = move.lane
    own = [part for part in (*lane.background_services, *lane.instances) if part.generation == move.generation]
    if move.product.database is not None and not move.rollback_verified:
        return verify_rollback(move)
    if own:
        return steps.Retire(own[0].container)
    return plan.discard_first_data(move, after_switch=True) or steps.EditRoute(
        lane.web_address, None, lane.route.installed, was=BACK_SOON
    )


def verify_rollback(move: Move) -> Decided:
    lane = move.lane
    own = [part for part in (*lane.background_services, *lane.instances) if part.generation == move.generation]
    if running := next((part for part in own if part.state is not InstanceState.STOPPED), None):
        return steps.StopPart(running.container)
    if move.original is None and not move.first_production:
        return steps.OperatorWait("Production is in maintenance. The original instance could not be identified.")
    candidate = move.instance(move.gate.candidate)
    copy = lane.data_set(candidate.data_set) if candidate else None
    if copy is None or len(copy.databases) != 1:
        return steps.OperatorWait("Production is in maintenance. The candidate database could not be identified.")
    return steps.VerifyRollback(copy.databases[0].container)


def resume_original_jobs(move: Move) -> steps.Action | Stop | None:
    product = move.original or move.product
    if not move.judged.requires_production_services(product):
        return None
    judged = judge(move.lane, product, Work.END_MAINTENANCE, control_roles=move.judged.control_roles)
    return maintenance.resume_jobs(judged, product, original_events(move))


def not_updated(move: Move, why: str) -> Done[MoveResult]:
    what, line_end, log = why.partition("\n")
    return Done(move.answer(outcome=Outcome.NOT_UPDATED, error=f"{what} {NOT_SWITCHED}{line_end}{log}"))


def open_copy_result(move: Move, of: Copying) -> Done[MoveResult] | Wait | None:
    if why := given_up(move):
        return not_updated(move, why)
    if not move.resume_backup and move.lane.route.installed_by.split(" ")[0] == move.generation:
        return not_updated(move, NOT_FINISHED)
    if (copy := of.copy) is not None:
        verified = of.inspect(copy)
        if verified.storage_error:
            return Wait(verified.storage_error)
        if of.has_expected_volumes(verified) and verified.is_whole_copy:
            return not_updated(move, NOT_FINISHED)
    return None


def applying_testing_settings(move: Move) -> bool:
    return move.target.lane != "production" and move.testing_settings_change


def tests_services_on_copy(product: Product, lane: str) -> bool:
    return bool(lane == "testing" and product.odoo and product.odoo.testing.enabled_services(product.testing_settings))


def recover_guest_rollback(move: Move, *, cancelling: bool) -> Decided | None:
    lane, route = move.lane, move.lane.route
    recovering = route.installed_by.partition(" ")[0] == move.generation
    refused = any(
        isinstance(event, steps.CheckRefused | steps.StartRefused) and event.container in own_parts(move) for event in move.done
    )
    if not recovering and not refused:
        return None
    if (loading := plan.loading_step(move.judged)) is not None:
        return loading
    if (problem := guest_recovery_refusal(move)) is not None:
        return problem
    if route.in_maintenance:
        step = reopen_original(move)
        if move.product.single_instance and isinstance(step, steps.OperatorWait) and not cancelling:
            return steps.OperatorWait(PREVIOUS_RESTART_FAILED)
        return step
    active = lane.active
    if not recovering and active is not None and active.state is InstanceState.RUNNING:
        failure = lane.web_address_failure
        if failure is None or failure.unconfirmed:
            return None
    if recovering:
        return Done(
            move.answer(outcome=Outcome.CHECK_FAILED, error="The earlier version failed its check. The previous version reopened.")
        )
    return steps.EditRoute(
        lane.web_address,
        BACK_SOON,
        route.installed,
        was=route.written,
        private=move.product.single_instance,
        bridge=move.product.bridge_sources,
    )


def winner_refusal(move: Move, inspect: Callable[[DataSet], DataSet]) -> steps.OperatorWait | None:
    route = move.lane.route
    candidate = move.instance(move.gate.candidate)
    if (
        candidate is None
        or (candidate.generation, candidate.build, candidate.data_set, candidate.settings_revision)
        != (move.generation, move.target.build, move.placed_data, move.target.settings_revision)
        or candidate.other_image
        or candidate.is_update
    ):
        return steps.OperatorWait("Could not verify the switched site, its settings and its data.")
    if route.in_maintenance:
        data = move.lane.data_set(move.placed_data)
        if route.installed_by.partition(" ")[0] != move.generation or data is None or not inspect(data).storage_ready:
            return steps.OperatorWait("Could not verify the current production storage. The route stays closed.")
    return None


def decide(move: Move, cancel: steps.Cancel | None = None, inspect: Callable[[DataSet], DataSet] = lambda found: found) -> Decided:
    route = move.lane.route
    if move.gate.verdict is Verdict.COMMITTED:
        if move.placed_data and (refusal := winner_refusal(move, inspect)):
            return refusal
        return finish_step(move, cancel)
    if move.placed_data and not move.first_production:
        return steps.OperatorWait("The release gate could not confirm the new site. The route stays closed.")
    recovering = route.in_maintenance and route.installed_by.partition(" ")[0] == move.generation
    if (
        move.requested_rollback
        and move.product.guest_backup_only
        and (recovering or (move.gate.verdict is Verdict.NONE and not plan.is_turned_back(cancel)))
    ):
        cancelling = plan.is_turned_back(cancel) or move.gate.verdict is Verdict.ABANDONED
        if (recovery := recover_guest_rollback(move, cancelling=cancelling)) is not None:
            return recovery
    protected = move.backup_registration is not None and move.product.database is not None
    settings_move = applying_testing_settings(move)
    if move.first_production or (not protected and move.product.odoo is None and not settings_move):
        return plan.decide_move(move, cancel)
    if (step := plan.loading_step(move.judged)) is not None:
        return step
    of = Copying(move.judged, move.product, move.generation, move.fresh.data_set, move.done, inspect)
    if route.in_maintenance and route.installed_by.split(" ")[0] == move.generation:
        return frozen_step(move, of, cancel)
    return decide_open(move, of, cancel, protected=protected, settings_move=settings_move)


def decide_open(move: Move, of: Copying, cancel: steps.Cancel | None, *, protected: bool, settings_move: bool) -> Decided:
    if move.lane.route.installed_by.partition(" ")[0] == move.generation and (step := resume_original_jobs(move)):
        return step
    refused = any(isinstance(each, steps.CheckRefused) for each in move.done)
    if move.gate.verdict is Verdict.ABANDONED or plan.is_turned_back(cancel) or refused:
        return plan.decide_move(move, cancel)
    if (stopped := open_copy_result(move, of)) is not None:
        return stopped
    required = protected or settings_move or tests_services_on_copy(move.product, move.target.lane)
    if move.product.odoo is not None and (step := before_odoo_copy(move, cancel, required=required)) is not None:
        return step
    return begin_update(move, of, protected, settings_move, cancel)


def before_odoo_copy(move: Move, cancel: steps.Cancel | None, *, required: bool) -> Decided | None:
    active = move.instance(move.lane.route.written)
    if active is None or active.build == move.target.build:
        if not required:
            return plan.decide_move(move, cancel)
        return check_source_attachment(move, active) if applying_testing_settings(move) else None
    data = move.lane.data_set(active.data_set)
    if data is None or len(data.databases) != 1:
        if move.requested_rollback:
            return None
        return Stop("The database serving the lane could not be read for the addon update.")
    database = data.databases[0]
    if move.requested_rollback and not database.accepts_connections:
        return None
    scope = update_scope(move, database.container, live=True)
    if isinstance(scope, steps.ReadOdooUpdate):
        if not database.accepts_connections:
            problem = plan.prepared(move.judged, data.data_set, None, move.product, move.done)
            if isinstance(problem, Stop | steps.StartDatabase | steps.AwaitDatabase):
                return problem
            return Stop("The database serving the lane could not be read for the addon update.")
        return scope
    return check_source_attachment(move, active) if scope or required else plan.decide_move(move, cancel)


def check_source_attachment(move: Move, active: RunningInstance | None) -> steps.Check | None:
    source = move.original or move.product
    odoo = source.odoo
    if (
        odoo
        and active
        and move.target.lane != "production"
        and active.state == InstanceState.RUNNING
        and active.settings_revision == source.settings_revision_for(move.target.lane)
    ):
        check = steps.Check(active.container, command=odoo.check_data([]), source_attachment=True)
        if check not in move.done:
            return check
    return None


# A closed release can leave its stopped predecessor beside the instance that holds the data. Only that instance is copied.
def stale_sibling(lane: LaneReading, source: str) -> steps.Retire | None:
    siblings = [part.container for part in lane.instances if part.container != source]
    services = [part.container for part in lane.background_services if part.instance in siblings]
    stale = (services or siblings)[:1]
    return steps.Retire(stale[0]) if stale else None


def begin_update(move: Move, of: Copying, protected: bool, settings_move: bool, cancel: steps.Cancel | None) -> Decided:
    receiving = move.instance(move.lane.route.written)
    if move.closed_generation:
        if (
            not protected
            or move.original_instance is None
            or move.lane.route.installed_by.partition(" ")[0] != move.closed_generation
        ):
            return Stop("Production changed before the hotfix could take over. Check the lane and try again.")
        source = move.original_instance.container
        return (
            maintenance.next_to_stop(move.lane)
            or stale_sibling(move.lane, source)
            or copying.begin_closed(on_original(of, move), source)
        )
    if protected and receiving is None:
        return Stop("Production has no serving data to back up before this release.")
    if settings_move:
        source = move.lane.data_set(receiving.data_set) if receiving else None
        if source is None or not of.inspect(source).testing_copy:
            return Stop("Import or refresh testing from a checked copy before applying its settings.")
    if receiving is None or (
        receiving.build == move.target.build
        and not settings_move
        and not move.first_live_release
        and (not protected or (receiving.settings_revision == move.target.settings_revision and move.same_address))
    ):
        return plan.decide_move(move, cancel)
    if protected and backup_facts(move, receiving.data_set) is None:
        return Stop("Production does not report the build, data and settings needed for the release backup.")
    return plan.in_service(move) or begin_checked_copy(move, on_original(of, move))


def begin_checked_copy(move: Move, of: Copying) -> Decided:
    step = copying.begin_step(of, release_copy=True, replacing_unhealthy=move.replacing_unhealthy)
    lane, active = of.lane, of.lane.active
    if (
        isinstance(step, steps.EditRoute)
        and active
        and active.state == InstanceState.RUNNING
        and lane.web_address_failure is None
        and of.product.matches_revision(active.settings_revision, lane.lane)
        and copying.can_replace_unhealthy_web(lane)
    ):
        check = maintenance.earlier_check(of.product, active)
        if check.command and check not in move.done:
            return check
    return step
