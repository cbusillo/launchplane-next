from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

from launchplane.instance import PREVIEW
from launchplane.sizing import Limit, Size, WebSize

type Lane = tuple[str, str]
NOTHING = Limit(0, 0)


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

    @property
    def one_copy(self) -> Limit:
        return added(self.parts.values())


@dataclass(frozen=True)
class ServerUse:
    room: Limit
    sites: Mapping[Lane, SiteUse]

    @property
    def awake(self) -> dict[Lane, SiteUse]:
        return {lane: use for lane, use in self.sites.items() if is_preview(lane)}

    # A new version starts beside the one that serves, so the other sites need room for one more copy of the largest.
    # A copy that already runs has taken its share of it.
    @property
    def kept_for_sites(self) -> Limit:
        others = [use for lane, use in self.sites.items() if not is_preview(lane)]
        running = added(beyond(use.total, use.one_copy) for use in others)
        return beyond(largest(use.one_copy for use in others), running)

    # Launchplane has no size for an uncapped preview, so its product's Testing site says what one grows to.
    def size_of_preview(self, product: str, size: Size | WebSize | None = None, *, database: bool = False) -> Limit:
        if size is not None:
            return added(part for part in size.parts(database=database) if part is not None)
        if testing := self.sites.get((product, "testing")):
            return added(limit for part, limit in testing.parts.items() if part != "background-service")
        return largest(use.one_copy for lane, use in self.awake.items() if lane[0] == product)

    def held_by(self, lane: Lane) -> Limit:
        return largest((self.sites[lane].total, self.size_of_preview(lane[0])))

    # `starting` is what each preview now starting was given. What has not been taken up yet is not free.
    def free_for_previews(self, starting: Mapping[Lane, Limit]) -> Limit:
        wanted = {lane: self.held_by(lane) for lane in self.awake} | dict(starting)
        growing = added(beyond(limit, self.sites[lane].total if lane in self.sites else NOTHING) for lane, limit in wanted.items())
        taken = added((growing, self.kept_for_sites))
        return Limit(self.room.cpu_millis - taken.cpu_millis, self.room.memory - taken.memory)


def fits(need: Limit, free: Limit) -> bool:
    return need.memory <= free.memory and (not need.cpu_millis or need.cpu_millis <= free.cpu_millis)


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
