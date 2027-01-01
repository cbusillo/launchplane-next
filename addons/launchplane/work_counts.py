import logging
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event
from typing import Any, Self, cast
from zoneinfo import ZoneInfo

from markupsafe import Markup
from odoo import api, fields, models
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from psycopg2 import Error as DatabaseError
from pydantic import BaseModel, TypeAdapter, ValidationError

from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.control_release import REPOSITORY
from launchplane.down_alert import EASTERN
from launchplane.git_host import MERGER_UNAVAILABLE
from launchplane.git_work import (
    MERGING_HELD,
    FinishedChanges,
    MergeReading,
    PersonWaiting,
    WaitingIssue,
    WorkCounts,
    issue_list,
    pull_request_list,
    read_work,
)
from launchplane.instance import is_test_copy
from launchplane.product import ProductError

from .decisions import is_director_session
from .merges import (
    BEHIND,
    CHECKS_PENDING,
    CHECKS_WAIT,
    CONFLICTS,
    NEWER_HEAD,
    REVIEW_WAIT,
    check_approval,
    merge_receipts,
    merges_without_client,
)
from .models import human_age
from .operations import SOCKET
from .pressed_merges import pressed_merges
from .reports import Product
from .requests import records
from .store import RequestStore

REFRESH = timedelta(minutes=5)
LONG_MERGE_WAIT = timedelta(days=1)
KEEP = timedelta(minutes=20)
MISSING_REFRESH_AGE = 2 * REFRESH
VISIBLE_WAIT_LINES = 5
CACHE = SOCKET.with_name("work-counts.json")
_logger = logging.getLogger(__name__)


class CachedWork(BaseModel):
    newest: WorkCounts
    last_issues: WorkCounts | None = None
    last_changes: WorkCounts | None = None

    def refreshed(self, answer: WorkCounts) -> Self:
        last_issues = self.issue_counts(answer.at) if answer.issues is None else None
        last_changes = self.finished_counts(answer.at) if answer.changes != 0 and answer.finished is None else None
        return type(self)(newest=answer, last_issues=last_issues, last_changes=last_changes)

    def issue_counts(self, now: datetime) -> WorkCounts | None:
        data = self.newest if self.newest.issues is not None else self.last_issues
        return data if data and now - data.at < KEEP else None

    def pull_counts(self, now: datetime) -> WorkCounts | None:
        data = self.newest if self.newest.changes is not None else self.last_changes
        return data if data and now - data.at < KEEP else None

    def finished_counts(self, now: datetime) -> WorkCounts | None:
        newest = self.newest
        data = newest if newest.finished is not None or newest.changes == 0 else self.last_changes
        return data if data and now - data.at < KEEP else None


cache_type = TypeAdapter(dict[str, CachedWork])


def load_counts() -> dict[str, CachedWork]:
    try:
        return cache_type.validate_json(CACHE.read_bytes())
    except FileNotFoundError:
        return {}
    except (OSError, ValidationError) as error:
        _logger.warning("Could not read GitHub work counts (%s).", type(error).__name__)
        return {}


def save_counts(cache: dict[str, CachedWork]) -> None:
    with NamedTemporaryFile(dir=CACHE.parent, prefix=".work-counts-", delete=False) as staged:
        path = Path(staged.name)
        try:
            staged.write(cache_type.dump_json(cache))
            staged.close()
            path.replace(CACHE)
        finally:
            path.unlink(missing_ok=True)


def product_repository(product: Product) -> str:
    if product.name == CONTROL_PRODUCT:
        return REPOSITORY
    try:
        source = RequestStore.description(product).publishing_source
    except ProductError:
        return ""
    return source.repository if source else ""


type ProductMerges = tuple[dict[int, MergeReading], bool]


def change_still_needs_work(reason: str, actor: str) -> bool:
    if reason == BEHIND:
        return False
    return actor in ("CI", "CI or change author", "Change author", "Change author or administrator", "Reviewer") or reason in (
        CHECKS_PENDING,
        CHECKS_WAIT,
        CONFLICTS,
        NEWER_HEAD,
        REVIEW_WAIT,
    )


def recorded_at(value: object) -> datetime | None:
    return value.replace(tzinfo=UTC) if isinstance(value, datetime) else None


def pending_merges(env: api.Environment, products: Product) -> dict[int, dict[int, MergeReading]]:
    waiting: dict[int, dict[int, MergeReading]] = {}
    scope = ("product_id", "in", products.ids)
    for press in pressed_merges(env).search([scope, ("ended", "=", False)]):
        reason = str(press.merge_wait or "")
        ready = not change_still_needs_work(reason, str(press.merge_next_actor or ""))
        waiting.setdefault(press["product_id"].ids[0], {})[int(press.change)] = MergeReading(
            str(press.head), ready, reason, recorded=recorded_at(press.ready_at or press["write_date"])
        )
    reviews = merge_receipts(env).search(
        [scope, ("tree", "=", False), ("client_id", "!=", False), ("preview_build", "!=", False)], order="id"
    )
    for review in reviews:
        product = cast(Product, review["product_id"])
        if merges_without_client(product) or review["client_id"] != product["client_id"]:
            continue
        reason = str(review.merge_wait or "")
        client_wait = bool(review.finished or check_approval(product, review))
        ready = not client_wait and not change_still_needs_work(reason, str(review.merge_next_actor or ""))
        waiting.setdefault(product.ids[0], {})[int(review.change)] = MergeReading(
            str(review.head), ready, reason, client_wait, recorded_at(review.approved_at or review["write_date"])
        )
    return waiting


def monitored_repositories(registry: Registry) -> dict[str, ProductMerges]:
    with registry.cursor() as cr:
        env = api.Environment(cr, SUPERUSER_ID, {})
        products = records(env, Product).search([])
        sources = {product.ids[0]: repo for product in products if (repo := product_repository(product))}
        counts = Counter(sources.values())
        waiting = pending_merges(env, products)
        repositories: dict[str, ProductMerges] = {}
        for product in products:
            number = product.ids[0]
            repository = sources.get(number)
            if not repository:
                continue
            director_client = product.name == CONTROL_PRODUCT or merges_without_client(product)
            repositories[repository] = (waiting.get(number, {}), director_client) if counts[repository] == 1 else ({}, False)
        return repositories


def run_work_counts(registry: Registry, stopped: Event) -> None:
    if is_test_copy():
        return
    while not stopped.is_set():
        delay = REFRESH.total_seconds()
        try:
            delay = max(delay, refresh_counts(monitored_repositories(registry), stopped))
        except (OSError, DatabaseError, ValueError) as error:
            _logger.warning("Could not refresh GitHub work counts (%s).", type(error).__name__)
        stopped.wait(delay)


def refresh_counts(repositories: dict[str, ProductMerges], stopped: Event) -> float:
    cache = {repo: saved for repo, saved in load_counts().items() if repo in repositories}
    for repository in sorted(repositories):
        if stopped.is_set():
            break
        merges, director_client = repositories[repository]
        answer = read_work(repository, stopped, merges, director_client=director_client)
        if stopped.is_set():
            return 0
        previous = cache.get(repository)
        cache[repository] = previous.refreshed(answer) if previous else CachedWork(newest=answer)
        save_counts(cache)
        if answer.retry_after is not None:
            return answer.retry_after
    if not repositories and CACHE.is_file():
        CACHE.unlink()
    return 0


def render_trend(_: Callable[..., str], change: int | None) -> str:
    if change is None:
        return _("Week unavailable")
    if change < 0:
        return _("%(count)s fewer this week", count=abs(change))
    return _("%(count)s more this week", count=change) if change else ""


def stale_age(_: Callable[..., str], *observations: WorkCounts | None) -> str:
    oldest = min((data.at for data in observations if data), default=None)
    return _("as of %(age)s", age=human_age(oldest)) if oldest else ""


def home_finished(_: Callable[..., str], finished: FinishedChanges | None, now: datetime) -> str:
    if not finished or not finished.waiting:
        return ""
    aged = finished.oldest is not None and now - finished.oldest > LONG_MERGE_WAIT
    if not aged and MERGING_HELD not in finished.reasons:
        return ""
    count = finished.waiting
    if finished.incomplete:
        return (
            _("At least 1 finished change waiting") if count == 1 else _("At least %(count)s finished changes waiting", count=count)
        )
    return _("1 finished change waiting") if count == 1 else _("%(count)s finished changes waiting", count=count)


def shown_counts(env: api.Environment, repository: str, cached: CachedWork | None, *, product_page: bool = False) -> dict[str, Any]:
    _ = cast(Callable[..., str], env._)  # pyright: ignore[reportUnknownMemberType]
    if not repository:
        return {"note": _("No source repository")}
    if cached is None:
        return {"note": _("GitHub counts unavailable")}
    now = datetime.now(UTC)
    issues, changes = cached.issue_counts(now), cached.pull_counts(now)
    if cached.newest.repository_denied and issues is None and changes is None:
        return {"note": _("Launchplane's App can't read this repository")}
    if cached.newest.issues_denied and not product_page:
        issues = None
    issue_count = issues.issues if issues else None
    finished_answer = cached.finished_counts(now)
    finished = finished_answer.finished if finished_answer else None
    issue_note = ""
    if issue_count is None:
        if not cached.newest.issues_denied:
            issue_note = _("Issues unavailable")
        elif product_page:
            issue_note = _("Launchplane's App can't read issues here")
    issue_label = ""
    if issue_count:
        issue_label = _("%(count)s issue", count=issue_count) if issue_count == 1 else _("%(count)s issues", count=issue_count)
    merge_label = home_finished(_, finished, now)
    missed_refresh = now - cached.newest.at >= MISSING_REFRESH_AGE
    stale_issues = issues if issue_label and (missed_refresh or cached.newest.issues is None) else None
    stale_changes = finished_answer if finished and finished.waiting and (missed_refresh or cached.newest.finished is None) else None
    result: dict[str, Any] = {
        "issues": issue_label,
        "issue_note": issue_note,
        "trend": render_trend(_, issues.change) if issues and issue_count else "",
        "issue_url": issue_list(repository),
        "changes_unknown": changes is None or bool(changes.changes and finished is None),
        "pull_url": pull_request_list(repository),
        "groups": issues.groups if issues else None,
        "finished": finished.model_dump(mode="json") if finished else None,
        "home_finished": merge_label,
        "home_age": stale_age(_, stale_issues if issue_label else None, stale_changes if merge_label else None),
        "site_issue_age": stale_age(_, stale_issues) if not stale_changes else "",
        "site_change_age": stale_age(_, stale_issues, stale_changes) if stale_changes else "",
    }
    if product_page:
        result.update(repository=repository, issue_count=issue_count, waiting_issues=issues.waiting_issues if issues else ())
    return result


def work_rows(products: Product, *, product_page: bool = False) -> dict[int, dict[str, Any]]:
    if not is_director_session(products.env):
        return {}
    cache = load_counts()
    repositories = {product.ids[0]: product_repository(product) for product in products if product.ids}
    return {
        number: shown_counts(products.env, repository, cache.get(repository), product_page=product_page)
        for number, repository in repositories.items()
        if repository or product_page
    }


def work_link(url: str, label: str) -> Markup:
    return Markup('<a href="%s" target="_blank" rel="noopener noreferrer">%s</a>') % (url, label)


def issue_rows(_: Callable[..., str], repository: str, issues: list[WaitingIssue], now: datetime) -> Markup:
    rows: list[Markup] = []
    for issue in issues:
        link = work_link(f"https://github.com/{repository}/issues/{issue.number}", issue.title)
        age = ""
        if issue.since is not None:
            days = max(0, (now - issue.since).days)
            if days:
                age = _("1 day") if days == 1 else _("%(days)s days", days=days)
            elif now.astimezone(ZoneInfo(EASTERN)).date() == issue.since.astimezone(ZoneInfo(EASTERN)).date():
                age = _("today")
            else:
                age = _("less than a day")
        label = Markup('<span class="lp_issue_age">%s</span>') % age if age else Markup()
        rows.append(Markup('<li class="lp_issue_wait">%s%s</li>') % (link, label))
    return Markup('<ul class="list-unstyled m-0">%s</ul>') % Markup().join(rows) if rows else Markup()


def issue_group(_: Callable[..., str], shown: dict[str, Any], person: PersonWaiting, count: int) -> Markup:
    if person == "you":
        heading = _("1 issue names you next") if count == 1 else _("%(count)s issues name you next", count=count)
        title = Markup("<strong>%s</strong>") % heading
    else:
        title = Markup("%s") % _("%(count)s for the Client", count=count)
    issues = [issue for issue in shown["waiting_issues"] if issue.person == person]
    limit = VISIBLE_WAIT_LINES - int(len(issues) > VISIBLE_WAIT_LINES)
    now = datetime.now(UTC)
    visible = issue_rows(_, shown["repository"], issues[:limit], now)
    if remaining := issues[limit:]:
        visible += Markup('<details class="lp_wait_%s"><summary>%s</summary>%s</details>') % (
            person,
            _("and %(count)s more", count=len(remaining)),
            issue_rows(_, shown["repository"], remaining, now),
        )
    return Markup('<div class="lp_issue_group"><div>%s</div>%s</div>') % (title, visible)


def issue_lines(_: Callable[..., str], shown: dict[str, Any]) -> Markup:
    groups = shown["groups"]
    if groups is None:
        note = shown["issue_note"] or (_("Issue breakdown unavailable") if shown["issues"] else "")
        return Markup("%s") % note
    lines: list[Markup] = []
    if count := groups.get("you"):
        lines.append(issue_group(_, shown, "you", count))
    if count := groups.get("client"):
        lines.append(issue_group(_, shown, "client", count))
    labels: list[str] = []
    if count := groups.get("agent"):
        labels.append(_("%(count)s being worked on", count=count))
    if count := groups.get("unknown"):
        labels.append(_("%(count)s with an unknown wait", count=count))
    if count := groups.get("nobody"):
        labels.append(_("%(count)s not started", count=count))
    if labels:
        lines.append(Markup("<div>%s</div>") % " · ".join(labels))
    if count := shown["issue_count"]:
        label = _("1 open issue on GitHub") if count == 1 else _("All %(count)s issues on GitHub", count=count)
        lines.append(Markup("<div>%s</div>") % work_link(shown["issue_url"], label))
    return Markup().join(lines)


def finished_line(_: Callable[..., str], shown: dict[str, Any]) -> Markup:
    finished = shown["finished"]
    if shown["changes_unknown"] or (finished and finished["incomplete"] and not finished["waiting"]):
        return Markup("%s") % _("Finished changes unavailable")
    if not finished or not (count := finished["waiting"]):
        return Markup()
    label = (
        _("At least %(count)s finished, waiting to merge", count=count)
        if finished["incomplete"]
        else _("%(count)s finished, waiting to merge", count=count)
    )
    parts = [work_link(shown["pull_url"], label)]
    if MERGING_HELD in finished["reasons"]:
        parts.append(Markup("%s") % _("Merging is on hold"))
    if MERGER_UNAVAILABLE in finished["reasons"]:
        parts.append(Markup("%s") % _("The server that merges doesn't answer"))
    return Markup(" · ").join(parts)


def issue_breakdown(env: api.Environment, shown: dict[str, Any]) -> Markup:
    _ = cast(Callable[..., str], env._)  # pyright: ignore[reportUnknownMemberType]
    if shown.get("note"):
        return Markup("%s") % shown["note"]
    lines: list[Markup] = []
    issues = issue_lines(_, shown)
    if issues:
        lines.append(Markup("<div>%s</div>") % issues)
        if age := shown["site_issue_age"]:
            lines.append(Markup("<div>(%s)</div>") % age)
    if finished := finished_line(_, shown):
        age = shown["site_change_age"]
        lines.append(Markup("<div>%s</div>") % (finished + (Markup(" (%s)") % age if age else Markup())))
    return Markup().join(lines)


class ProductWork(models.Model):
    _inherit = "launchplane.product"

    site_issue_waits = fields.Html(compute="_compute_site_issue_waits", groups="launchplane.group_director")

    @api.depends_context("uid")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_site_issue_waits(self) -> None:
        products = records(self.env, Product).browse(self.ids)
        shown = work_rows(products, product_page=True)
        for product in self:
            row = shown.get(product.ids[0]) if product.ids else None
            product.site_issue_waits = issue_breakdown(self.env, row) if row else False
