from collections.abc import Callable
from dataclasses import dataclass

from launchplane import maintenance, plan, steps
from launchplane.instance import BACK_SOON, DataSet, InstanceState, LaneReading, PageState, RunningInstance, WrittenRoute
from launchplane.judge import LOGIN_KINDS, Judgement, Kind, Work, is_loaded_as_written, judge, subjects_of
from launchplane.product import Product
from launchplane.steps import CloneDataSet, CopyOutcome, CopyResult, Done, GiveUp, Stop, Wait


# What an attempt after a kill must know is on the host: the copy is stamped with the request, and names what it copies.
@dataclass(frozen=True)
class Copying:
    judged: Judgement
    product: Product
    generation: str
    fresh: str
    done: tuple[steps.Event, ...]
    inspect: Callable[[DataSet], DataSet] = lambda found: found

    @property
    def lane(self) -> LaneReading:
        return self.judged.lane

    @property
    def copy(self) -> DataSet | None:
        return next((each for each in self.lane.data_sets if each.generation == self.generation), None)

    @property
    def is_whole(self) -> bool:
        copy = self.copy
        return copy is not None and self.has_expected_volumes(copy) and self.inspect(copy).is_whole_copy

    def has_expected_volumes(self, data: DataSet) -> bool:
        expected_files = 1 if self.product.run.files else 0
        return len(data.volumes) == 1 and len(data.files) == expected_files

    @property
    def given_up(self) -> str | None:
        refused = (GiveUp, steps.CopyRefused)
        return next((each.why if isinstance(each, GiveUp) else each.report for each in self.done if isinstance(each, refused)), None)

    def answer(self) -> Done[CopyResult]:
        lane, copy, active = self.lane, self.copy, self.lane.active
        kept = "What was copied is kept, and no instance is started on it. Asking again makes a new copy."
        left = "The host could not confirm a mounted copy of the stopped data."
        whole = self.is_whole
        result = CopyResult(
            outcome=CopyOutcome.COPIED if whole else CopyOutcome.NOT_COPIED,
            container_receiving_visitors=lane.route.sends_visitors_to,
            data_set=None if active is None else active.data_set,
            copied_to=None if copy is None else copy.data_set,
            error=None if whole else f"{self.given_up or left} {kept}",
        )
        return Done(result)


def can_replace_unhealthy_web(lane: LaneReading) -> bool:
    route, active, failure = lane.route, lane.active, lane.web_address_failure
    return (
        active is not None
        and isinstance(active.generation, str)
        and bool(active.build)
        and not active.other_image
        and isinstance(route.file, WrittenRoute)
        and route.file.identified
        and is_loaded_as_written(route)
        and (
            failure is None
            or (failure.state is PageState.DOWN and failure.responding_container in (None, active.container))
            or (active.state in (InstanceState.STOPPED, InstanceState.RESTARTING) and failure.state is PageState.UNREAD)
        )
    )


# Only the database server of the earlier version may still run. Nothing writes to it, and the release that takes over stops it.
def stopped_release_source(lane: LaneReading, container: str) -> RunningInstance | Stop:
    route = lane.route
    if (
        not (route.in_maintenance and route.sends_visitors_to == BACK_SOON and route.back_soon_runs)
        or not is_loaded_as_written(route)
        or not route.installed_by
    ):
        return Stop("Check that visitors see the maintenance page before starting another hotfix.")
    active = next((part for part in lane.instances if part.container == container), None)
    source = lane.data_set(active.data_set) if active else None
    if (
        active is None
        or len(lane.instances) != 1
        or active.other_image
        or active.is_update
        or not active.build
        or not active.settings_revision
        or not isinstance(active.generation, str)
        or source is None
        or len(source.databases) != 1
    ):
        return Stop("Launchplane can't identify the earlier version and its production database.")
    if (
        any(part.state != InstanceState.STOPPED for part in (*lane.instances, *lane.background_services))
        or source.initializer
        or any(not data.writers_stopped for data in lane.data_sets if data != source)
        or any(not network.is_quiet for data in lane.data_sets for network in data.networks)
    ):
        return Stop("Launchplane could not confirm all production writers stopped. Check the request before trying again.")
    return active


def begin_closed(copying: Copying, original: str) -> steps.Action | Stop:
    active = stopped_release_source(copying.lane, original)
    if isinstance(active, Stop):
        return active
    source = copying.lane.data_set(active.data_set)
    found = plan.left_for_a_move(copying.judged, active)
    if source is None or found:
        return Stop(f"Production must stay closed. {plan.sentences(found) or 'Its data set could not be identified.'}")
    return prepare_copy(copying, source, release_copy=True)


def begin_step(copying: Copying, *, release_copy: bool = False, replacing_unhealthy: bool = False) -> steps.Action | Stop:
    lane, active = copying.lane, copying.lane.active
    source = None if active is None else lane.data_set(active.data_set)
    found = [] if active is None else plan.left_for_a_move(copying.judged, active)
    if replacing_unhealthy and active is not None and can_replace_unhealthy_web(lane):
        found = [
            finding
            for finding in found
            if finding.kind not in {Kind.PUBLIC_PAGE, Kind.PAGE_NOT_CHECKED, Kind.NOT_ANSWERING}
            and not (
                finding.subject == active.container
                and (finding.kind == Kind.STOPPED or (finding.kind == Kind.NOT_RUNNING and active.state is InstanceState.RESTARTING))
            )
        ]
    elif (failure := lane.web_address_failure) and failure.unconfirmed:
        if replacing_unhealthy:
            return Stop(f"Production routing could not be confirmed. {failure.why}")
        file = lane.route.file
        if (
            failure.state is PageState.NO_HEADER
            and isinstance(file, WrittenRoute)
            and not file.identified
            and is_loaded_as_written(lane.route)
        ):
            found = [finding for finding in found if finding.kind != Kind.PUBLIC_PAGE]
        else:
            return steps.ReadPageAgain(failure.why)
    if active is None or source is None or len(lane.instances) != 1 or found:
        why = (
            plan.sentences(found) or f"it has {len(lane.instances)} instances, and must have one, receiving visitors, on a data set"
        )
        return Stop(f"{lane.lane} of {lane.product} is not as it must be to be copied: {why}. {plan.changes_so_far(copying.done)}")
    return prepare_copy(copying, source, release_copy=release_copy)


def prepare_copy(copying: Copying, source: DataSet, *, release_copy: bool) -> steps.Action | Stop:
    lane, copy = copying.lane, copying.copy
    source = copying.inspect(source)
    if source.storage_error:
        return Stop(f"Storage could not be read before copying {source.data_set}: {source.storage_error}")
    if not source.storage_ready or not copying.has_expected_volumes(source):
        return Stop(f"The data set {source.data_set} is not mounted on storage that can take a snapshot. The route has not changed.")
    name = copying.fresh if copy is None else copy.data_set
    for files in (False, True) if source.files else (False,):
        if copy is None or not (copy.files if files else copy.volumes):
            return steps.CreateDataSetVolume(lane.product, lane.lane, name, files, source.data_set, copying.generation, release_copy)
    return steps.EditRoute(lane.web_address, BACK_SOON, lane.route.installed)


def copy_step(copying: Copying) -> steps.Action | Wait:
    lane, copy = copying.lane, copying.copy
    source = None if copy is None else lane.data_set(copy.copy_of)
    if copy is None or source is None or copying.product.database is None:
        return GiveUp("The copy this request began, or the data set it is a copy of, is not on the host.")
    if (stop := maintenance.next_to_stop(lane)) is not None:
        return stop
    # Another copy of the lane is not read or written here, and one left half deleted is never why this one is given up.
    others = (each for each in lane.data_sets if each.copy_of is not None and each.data_set not in (copy.data_set, source.data_set))
    apart = {subject for each in others for subject in subjects_of(each)}
    found = [each for each in copying.judged.findings if each.kind not in LOGIN_KINDS and each.subject not in apart]
    if found:
        return GiveUp(f"The lane is not stopped as it must be for its data to be copied: {plan.sentences(found)}.")
    source = copying.inspect(source)
    if source.storage_error or copy.storage_error:
        return Wait(f"Storage could not verify the copy of {source.data_set}: {source.storage_error or copy.storage_error}")
    if any(isinstance(step, CloneDataSet) for step in copying.done):
        return GiveUp(f"The host could not verify the mounted copy {copy.data_set} after making it.")
    sources, destinations = (*source.volumes, *source.files), (*copy.volumes, *copy.files)
    if (
        not source.storage_ready
        or not all(copying.has_expected_volumes(pair) for pair in (source, copy))
        or set(sources) & set(destinations)
    ):
        return GiveUp(f"The source and copy of {source.data_set} do not have distinct matching volumes on the host.")
    return CloneDataSet(
        lane.product,
        lane.lane,
        source.data_set,
        copy.data_set,
        copying.generation,
        sources,
        release_copy=copy.release_copy if copy.overlay_state is not None else False,
    )


def bring_back(copying: Copying, *, unchanged_data: str | None = None) -> steps.Action | Wait:
    lane = copying.lane
    judged = judge(lane, copying.product, Work.END_MAINTENANCE, control_roles=copying.judged.control_roles)
    answer = maintenance.answer_for(lane, steps.MaintenanceOutcome.ENDED)
    step = maintenance.bring_back(judged, copying.product, answer, copying.done, unchanged_data=unchanged_data)
    if isinstance(step, Done):
        return Wait(f"The lane could not be brought back yet, and it is tried again: {step.answer.error}")
    return Wait(step.reason) if isinstance(step, Stop) else step


def open_step(copying: Copying, cancel: steps.Cancel | None) -> plan.Step[CopyResult] | plan.StepBack:
    lane, copy = copying.lane, copying.copy
    if plan.is_turned_back(cancel) and copy is not None and copying.is_whole and not copying.given_up:
        return steps.TooLate(
            f"The copy {copy.data_set} of {copy.copy_of} is whole and {lane.web_address} is out of maintenance again, so "
            "copying could not be cancelled and is finished as asked. The copy is kept."
        )
    if plan.is_turned_back(cancel):
        return plan.put_back_or_what_is_left(copying.judged, copying.generation)
    returned = copying.lane.route.installed_by.split(" ")[0] == copying.generation
    return copying.answer() if returned or copying.is_whole or copying.given_up else begin_step(copying)


def decide(copying: Copying, cancel: steps.Cancel | None = None) -> plan.Step[CopyResult] | plan.StepBack:
    lane, route = copying.lane, copying.lane.route
    step = plan.unread_route(lane, "copied", copying.done) or plan.route_step(copying.judged, copying.done)
    if step is not None:
        return step
    if (copy := copying.copy) is not None and copy.storage_error:
        return Wait(f"Reading the clone {copy.data_set} is still pending: {copy.storage_error}")
    if not route.in_maintenance:
        return open_step(copying, cancel)
    if route.installed_by.split(" ")[0] != copying.generation:
        return Stop(
            f"{lane.lane} of {lane.product} has a maintenance route, and this request did not put it there, so it is left as "
            f"it is and its data was not copied. {plan.changes_so_far(copying.done)}"
        )
    if plan.is_turned_back(cancel) and copying.is_whole and not copying.given_up:
        return GiveUp("Cancellation was requested while the original was still in maintenance.")
    if plan.is_turned_back(cancel) or copying.given_up or copying.is_whole:
        return bring_back(copying)
    return copy_step(copying)
