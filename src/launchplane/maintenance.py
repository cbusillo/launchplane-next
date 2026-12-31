from dataclasses import replace
from typing import Final

from launchplane.instance import BACK_SOON, DataSetUse, InstanceState, LaneBuild, LaneReading, RunningInstance
from launchplane.judge import Judgement, Kind
from launchplane.plan import (
    Step,
    StepBack,
    changes_so_far,
    failure_report,
    is_checked,
    is_turned_back,
    left_for_a_move,
    login_step,
    page_rereads,
    prepared,
    problems_switching_to,
    put_back_or_what_is_left,
    route_step,
    sentences,
    unread_route,
)
from launchplane.plan import (
    background_service_step as reconcile_background_service,
)
from launchplane.product import Product
from launchplane.steps import (
    Action,
    AwaitBackgroundService,
    BackgroundServiceRefused,
    Cancel,
    Check,
    CheckRefused,
    Done,
    EditRoute,
    Event,
    LoginsUnread,
    LogRead,
    MaintenanceOutcome,
    MaintenanceResult,
    ReadLog,
    ReadPageAgain,
    StartBackgroundService,
    StartRefused,
    StartStopped,
    Stop,
    StopDatabase,
    StopPart,
    StopParts,
    TooLate,
)

STARTED_AGAIN: Final = {Kind.STOPPED, Kind.NOT_RUNNING, Kind.UNSTEADY}


# What writes stops before the web part, which a job may still need to finish, and the database stops last. Background parts
# stop beside each other. Each next one is asked only once the lane is read with those before it stopped.
def next_to_stop(lane: LaneReading) -> Action | None:
    services = sorted(part.container for part in lane.background_services if part.state != InstanceState.STOPPED)
    if len(services) > 1:
        return StopParts(tuple(services))
    instances = sorted(part.container for part in lane.instances if part.state != InstanceState.STOPPED)
    if running := (*services, *instances):
        return StopPart(running[0])
    for database in sorted(lane.databases, key=lambda each: each.container):
        if database.state != InstanceState.STOPPED:
            return StopDatabase(database.container)
    return None


def has_nothing(lane: LaneReading) -> bool:
    return not (lane.instances or lane.background_services or lane.data_sets)


def answer_for(lane: LaneReading, outcome: MaintenanceOutcome) -> MaintenanceResult:
    return MaintenanceResult(
        product=lane.product,
        lane=lane.lane,
        web_address=lane.web_address,
        outcome=outcome,
        in_maintenance=lane.in_maintenance,
        since=lane.maintenance_since,
    )


def not_as_it_must_be(judged: Judgement, done: tuple[Event, ...]) -> Stop | None:
    holders_unread = {event.container for event in done if isinstance(event, LoginsUnread)}
    left = (finding for finding in judged.findings if finding.kind != Kind.LOGINS_UNREAD)
    found = [finding for finding in left if not (finding.kind == Kind.LOGIN_UNHELD and finding.subject in holders_unread)]
    if not found:
        return None
    return Stop(f"The lane cannot finish maintenance: {sentences(found)}. {changes_so_far(done)}")


def decide_begin(judged: Judgement, done: tuple[Event, ...], cancel: Cancel | None = None) -> Step[MaintenanceResult] | StepBack:
    lane = judged.lane
    route = lane.route
    step = unread_route(lane, "put in maintenance", done) or route_step(judged, done)
    if step is not None:
        return step
    if is_turned_back(cancel):
        return begin_step_back(judged)
    if not route.in_maintenance:
        if route.written is None and has_nothing(lane):
            return Stop(
                f"{lane.lane} of {lane.product} has no route, no instance, no background service and no data set on the host, "
                "so there is nothing to put in maintenance. Nothing was changed."
            )
        return EditRoute(lane.web_address, BACK_SOON, route.installed, private=route.private, bridge=route.bridge)
    if (stop := next_to_stop(lane)) is not None:
        return stop
    killed = judged.of_kind(Kind.KILLED)
    if killed:
        answer = answer_for(lane, MaintenanceOutcome.DATABASE_KILLED)
        return Done(answer.model_copy(update={"error": sentences(killed)}))
    if refused := not_as_it_must_be(judged, done):
        return refused
    if not lane.in_maintenance:
        return Stop("Maintenance is unconfirmed. Check the back soon page and the remaining data-set writers.")
    return Done(answer_for(lane, MaintenanceOutcome.IN_MAINTENANCE))


def the_instance(lane: LaneReading, done: tuple[Event, ...]) -> RunningInstance | Stop:
    if len(lane.instances) == 1:
        return lane.instances[0]
    names = ", ".join(sorted(instance.container for instance in lane.instances)) or "none"
    return Stop(
        f"{lane.lane} of {lane.product} has {len(lane.instances)} instances ({names}) where ending maintenance needs one, "
        "so Launchplane cannot tell which to start. Retiring the lane and moving it to a build again brings it back on its "
        f"data set. {changes_so_far(done)} The web address still shows the back soon page."
    )


type Refusal = CheckRefused | StartRefused | BackgroundServiceRefused


def refusal_report(refused: Refusal, log: LogRead) -> str:
    if log.unreadable is not None:
        return f"{refused.report} Its log could not be read: {log.unreadable}"
    return failure_report(refused.report, log.tail)


# Everything stops before the log is read, so a log that cannot be read leaves nothing running.
def stop_again(lane: LaneReading, refused: Refusal, answer: MaintenanceResult, done: tuple[Event, ...]) -> Step[MaintenanceResult]:
    if (stop := next_to_stop(lane)) is not None:
        return stop
    logs = [event for event in done if isinstance(event, LogRead)]
    log = next((each for each in logs if each.container == refused.container), None)
    if log is None:
        return ReadLog(refused.container)
    of_the_web_part = any(instance.container == refused.container for instance in lane.instances)
    outcome = MaintenanceOutcome.WEB_PART_FAILED if of_the_web_part else MaintenanceOutcome.BACKGROUND_SERVICE_FAILED
    return Done(answer.model_copy(update={"outcome": outcome, "error": refusal_report(refused, log)}))


STILL_BACK_SOON: Final = "The web address still shows the back soon page."


# Whether this call started a part that reads stopped again, the host cannot show, so it is asked of what the call has done.
def background_service_step(
    judged: Judgement, done: tuple[Event, ...], missing: StartBackgroundService | None = None
) -> Action | Stop | None:
    findings = judged.about_background_services()
    if not findings:
        return None
    first = findings[0]
    if first.kind == Kind.NO_BACKGROUND_SERVICE and missing is not None and missing not in done:
        return missing
    if first.kind not in STARTED_AGAIN:
        return Stop(
            f"The background service is not one ending maintenance can start: {first.sentence}. {changes_so_far(done)} "
            f"{STILL_BACK_SOON} Retiring the lane and moving it to a build again brings it back."
        )
    start = StartStopped(first.subject)
    if first.kind == Kind.STOPPED and start not in done:
        return start
    return AwaitBackgroundService(first.subject)


# A login nobody holds goes, and what else is found is said, while the back soon page still shows, so the lane never comes
# back with it unsaid. Like a move, ending maintenance answers for the instance and its data set, not for another data set.
def rest_step(judged: Judgement, instance: RunningInstance, done: tuple[Event, ...], *, deferred_jobs: bool) -> Action | Stop | None:
    if (step := login_step(judged, done)) is not None:
        return step
    # Switching back is what takes visitors off a back soon page that is not running.
    deferred = judged.about_background_services() if deferred_jobs else []
    left = [
        finding
        for finding in left_for_a_move(judged, instance)
        if finding.kind != Kind.BACK_SOON_STOPPED and finding not in deferred
    ]
    if not left:
        return None
    return Stop(
        f"The lane is not as it must be to switch back, so the web address still shows the back soon page: "
        f"{sentences(left)}. {changes_so_far(done)} Beginning maintenance again stops what was started."
    )


def earlier_check(product: Product, instance: RunningInstance, *, reopening: bool = False) -> Check:
    check = product.check(instance.container, events=instance.events)
    if product.odoo is None:
        return check
    phase = "reopening" if reopening else "before maintenance"
    return replace(
        check,
        command=product.odoo.check_data(product.odoo.modules, schema=True, stable=True),
        earlier=(instance.recovery_key, phase),
    )


def bring_back(
    judged: Judgement, product: Product, answer: MaintenanceResult, done: tuple[Event, ...], *, unchanged_data: str | None = None
) -> Step[MaintenanceResult]:
    lane = judged.lane
    refused = next((event for event in done if isinstance(event, CheckRefused | StartRefused | BackgroundServiceRefused)), None)
    if refused is not None:
        return stop_again(lane, refused, answer, done)
    instance = the_instance(lane, done)
    if isinstance(instance, Stop):
        return instance
    use = prepared(judged, instance.data_set, None, product, done)
    if not (use is None or isinstance(use, DataSetUse)):
        return use
    start = StartStopped(instance.container)
    if instance.state == InstanceState.STOPPED and start not in done:
        return start
    check = product.check(instance.container, events=instance.events)
    if unchanged_data and instance.data_set == unchanged_data and not instance.other_image:
        check = earlier_check(product, instance, reopening=True)
    if not is_checked(instance, check, done):
        return check
    problems = problems_switching_to(judged, instance)
    if problems:
        return Stop(
            f"The instance {instance.container} passed its check and the lane is not as it must be to switch back to it, so "
            f"the web address still shows the back soon page: {'; '.join(problems)}. {changes_so_far(done)} "
            "Beginning maintenance again stops what was started."
        )
    deferred_jobs = judged.requires_production_services(product)
    missing = own_background_service(lane, instance, product, use)
    background = None if deferred_jobs else background_service_step(judged, done, missing)
    return (
        background
        or rest_step(judged, instance, done, deferred_jobs=deferred_jobs)
        or EditRoute(
            answer.web_address,
            instance.container,
            lane.route.installed,
            port=product.port,
            events=check.events,
            private=product.single_instance,
            bridge=product.bridge_sources,
        )
    )


# Only the settings the instance was made with say how its background service starts.
def own_background_service(
    lane: LaneReading, instance: RunningInstance, product: Product, use: DataSetUse | None
) -> StartBackgroundService | None:
    if (
        not instance.build
        or not isinstance(instance.generation, str)
        or not product.matches_revision(instance.settings_revision, lane.lane)
    ):
        return None
    target = LaneBuild(
        product=lane.product,
        lane=lane.lane,
        build=instance.build,
        run=product.run_for(lane.lane),
        settings_revision=instance.settings_revision,
    )
    return StartBackgroundService(target, instance.container, use, product.background_command(lane.lane), instance.generation)


def resume_jobs(judged: Judgement, product: Product, done: tuple[Event, ...]) -> Action | Stop | None:
    lane = judged.lane
    serving = lane.active
    if serving is None or lane.route.in_maintenance:
        return Stop("The original production route is unconfirmed. Its scheduled jobs are stopped.")
    if failure := lane.web_address_failure:
        if not page_rereads(done):
            return ReadPageAgain(failure.why, once=True)
        return Stop(f"The original production route failed its public check. Its scheduled jobs are stopped. {failure.why}")
    start = own_background_service(lane, serving, product, None)
    if start is None:
        return Stop("Production must confirm the serving build and settings before it can resume scheduled jobs.")
    earlier = judged.control_roles.earlier if judged.control_roles is not None else None
    if earlier is not None and earlier.container == serving.container:
        return background_service_step(judged, done)
    use = prepared(judged, serving.data_set, None, product, done)
    if not isinstance(use, DataSetUse):
        return use or Stop("Production scheduled jobs need the serving instance's paired data.")
    return reconcile_background_service(judged, replace(start, use=use), done)


def decide_end(
    judged: Judgement, product: Product, done: tuple[Event, ...], cancel: Cancel | None = None
) -> Step[MaintenanceResult] | StepBack:
    lane = judged.lane
    step = unread_route(lane, "brought out of maintenance", done) or route_step(judged, done)
    if step is not None:
        return step
    if is_turned_back(cancel):
        return end_step_back(judged)
    answer = answer_for(lane, MaintenanceOutcome.ENDED)
    if lane.route.in_maintenance:
        return bring_back(judged, product, answer, done)
    return not_as_it_must_be(judged, done) or Done(answer)


# The first thing beginning maintenance changes is what visitors get, and bringing a lane back is ending maintenance.
def begin_step_back(judged: Judgement) -> StepBack:
    lane = judged.lane
    if not lane.route.in_maintenance:
        return put_back_or_what_is_left(judged, None)
    return TooLate(
        f"{lane.web_address} already shows the back soon page, so beginning maintenance could not be cancelled and is "
        f"finished as asked. POST /lanes/{lane.product}/{lane.lane}/maintenance/end brings the lane back."
    )


# Until the web address is switched back, what ending maintenance started is stopped again, as after a failed check.
# The lane is then judged as one in maintenance is, so a part that did not stop cleanly is found.
def end_step_back(judged: Judgement) -> StepBack:
    lane = judged.lane
    if lane.route.in_maintenance:
        # Every part of the lane is stopped again, so the cancel answers for each of them as the host shows it.
        parts = [*lane.instances, *lane.background_services, *lane.databases]
        return next_to_stop(lane) or put_back_or_what_is_left(judged, None, {part.container for part in parts})
    return TooLate(
        f"{lane.web_address} already sends its visitors to {lane.route.written}, so ending maintenance could not be cancelled "
        f"and is finished as asked. POST /lanes/{lane.product}/{lane.lane}/maintenance/begin puts the lane in maintenance again."
    )
