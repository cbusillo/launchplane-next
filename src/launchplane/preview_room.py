from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from launchplane.instance import PREVIEW
from launchplane.sizing import Limit

type Lane = tuple[str, str]
NOTHING: Final = Limit(0, 0)


def added(limits: Iterable[Limit]) -> Limit:
    found = list(limits)
    return Limit(sum(each.cpu_millis for each in found), sum(each.memory for each in found))


def largest(limits: Iterable[Limit]) -> Limit:
    found = [NOTHING, *limits]
    return Limit(max(each.cpu_millis for each in found), max(each.memory for each in found))


def beyond(wanted: Limit, held: Limit) -> Limit:
    return Limit(max(0, wanted.cpu_millis - held.cpu_millis), max(0, wanted.memory - held.memory))


def is_preview(lane: Lane) -> bool:
    return PREVIEW.fullmatch(lane[1]) is not None


@dataclass(frozen=True)
class SiteUse:
    # Everything of the lane that runs, a second copy or an update included.
    total: Limit
    # The most any one container of each part holds, so a lane running two copies still shows the size of one.
    parts: Mapping[str, Limit]
    web: str
    started: datetime
    capped: bool = False
    # The releases whose web part runs, so a preview still at work shows whether its own part has started.
    releases: frozenset[str] = frozenset()

    @property
    def one_copy(self) -> Limit:
        return added(self.parts.values())


@dataclass(frozen=True)
class ServerUse:
    room: Limit
    sites: Mapping[Lane, SiteUse]
    # Sites that are no previews and stand still, such as Testing in maintenance. What they need shows only once they run.
    stopped: frozenset[Lane] = frozenset()

    @property
    def awake(self) -> dict[Lane, SiteUse]:
        return {lane: use for lane, use in self.sites.items() if is_preview(lane)}

    # A new version starts beside the one that serves, so each other site keeps room for two copies of itself.
    @property
    def kept_for_sites(self) -> Limit:
        others = [use for lane, use in self.sites.items() if not is_preview(lane)]
        return added(beyond(added((use.one_copy, use.one_copy)), use.total) for use in others)

    # Launchplane has no size for an uncapped preview, so its product's Testing site says what one grows to.
    def size_of_preview(self, product: str, *, background: bool = False) -> Limit:
        if testing := self.sites.get((product, "testing")):
            return added(limit for part, limit in testing.parts.items() if background or part != "background-service")
        return largest(use.one_copy for lane, use in self.awake.items() if lane[0] == product)

    def held_by(self, lane: Lane) -> Limit:
        use = self.sites[lane]
        return use.total if use.capped else largest((use.total, self.size_of_preview(lane[0])))

    # `starting` is what each other preview now at work still brings. An awake one may not have grown to its size yet.
    def free_for_previews(self, starting: Iterable[Limit] = ()) -> Limit:
        growing = added(beyond(self.held_by(lane), use.total) for lane, use in self.awake.items())
        taken = added((growing, self.kept_for_sites, *starting))
        return Limit(self.room.cpu_millis - taken.cpu_millis, self.room.memory - taken.memory)


def fits(need: Limit, free: Limit) -> bool:
    return (need.memory <= 0 or need.memory <= free.memory) and (not need.cpu_millis or need.cpu_millis <= free.cpu_millis)


# The previews to put to sleep, the one used longest ago first. Every one of them where even that is not enough.
def longest_unused(
    need: Limit, free: Limit, held: Mapping[Lane, Limit], last_used: Mapping[Lane, datetime]
) -> tuple[list[Lane], bool]:
    chosen: list[Lane] = []
    for lane in sorted(last_used, key=lambda each: (last_used[each], each)):
        if fits(need, free):
            break
        chosen.append(lane)
        free = added((free, held[lane]))
    return chosen, fits(need, free)


# A product's Client can read this, so another product's previews are only counted.
def named_previews(product: str, lanes: Collection[Lane]) -> str:
    own = sorted(int(number[1]) for owner, lane in lanes if owner == product and (number := PREVIEW.fullmatch(lane)))
    names = [f"preview {number}" for number in own]
    if others := len(lanes) - len(own):
        names.append("1 preview of another site" if others == 1 else f"{others} previews of other sites")
    return " and ".join(filter(None, (", ".join(names[:-1]), *names[-1:])))
