import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event
from typing import Any, Self, cast
from urllib.parse import urlencode

from markupsafe import Markup
from odoo import api, fields, models
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from psycopg2 import OperationalError
from pydantic import BaseModel, TypeAdapter, ValidationError

from launchplane.control_adopt import ODOO
from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.git_work import WorkCounts, read_work
from launchplane.instance import is_test_copy
from launchplane.product import ProductError

from .decisions import is_director_session
from .models import human_age
from .operations import SOCKET
from .reports import Product
from .requests import records
from .store import RequestStore

REFRESH = timedelta(minutes=5)
KEEP = timedelta(minutes=20)
CACHE = SOCKET.with_name("work-counts.json")
_logger = logging.getLogger(__name__)


class CachedWork(BaseModel):
    newest: WorkCounts
    last_issues: WorkCounts | None = None
    last_changes: WorkCounts | None = None

    def refreshed(self, answer: WorkCounts) -> Self:
        last_issues = self.issue_counts(answer.at) if answer.issues is None else None
        last_changes = self.pull_counts(answer.at) if answer.changes is None else None
        return type(self)(newest=answer, last_issues=last_issues, last_changes=last_changes)

    def issue_counts(self, now: datetime) -> WorkCounts | None:
        data = self.newest if self.newest.issues is not None else self.last_issues
        return data if data and now - data.at < KEEP else None

    def pull_counts(self, now: datetime) -> WorkCounts | None:
        data = self.newest if self.newest.changes is not None else self.last_changes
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
    with NamedTemporaryFile(dir=CACHE.parent, prefix=(".work-counts-"), delete=False) as staged:
        path = Path(staged.name)
        try:
            staged.write(cache_type.dump_json(cache))
            staged.close()
            path.replace(CACHE)
        finally:
            path.unlink(missing_ok=True)


def product_repository(product: Product) -> str:
    if product.name == CONTROL_PRODUCT:
        return ODOO.repository
    try:
        source = RequestStore.description(product).publishing_source
    except ProductError:
        return ""
    return source.repository if source else ""


def monitored_repositories(registry: Registry) -> set[str]:
    with registry.cursor() as cr:
        products = records(api.Environment(cr, SUPERUSER_ID, {}), Product).search([])
        return {repo for product in products if (repo := product_repository(product))}


def run_work_counts(registry: Registry, stopped: Event) -> None:
    if is_test_copy():
        return
    while not stopped.is_set():
        try:
            refresh_counts(monitored_repositories(registry), stopped)
        except (OSError, OperationalError) as error:
            _logger.warning("Could not refresh GitHub work counts (%s).", type(error).__name__)
        stopped.wait(REFRESH.total_seconds())


def refresh_counts(repositories: set[str], stopped: Event) -> None:
    cache = {repo: saved for repo, saved in load_counts().items() if repo in repositories}
    for repository in sorted(repositories):
        if stopped.is_set():
            break
        answer = read_work(repository, stopped)
        if stopped.is_set():
            return
        previous = cache.get(repository)
        cache[repository] = previous.refreshed(answer) if previous else CachedWork(newest=answer)
        save_counts(cache)
    if not repositories and CACHE.is_file():
        CACHE.unlink()


def render_count(_: Callable[..., str], count: int, *, issue: bool) -> str:
    if issue:
        return _("%(count)s issue", count=count) if count == 1 else _("%(count)s issues", count=count)
    return _("%(count)s change open", count=count) if count == 1 else _("%(count)s changes open", count=count)


def render_trend(_: Callable[..., str], change: int | None) -> str:
    if change is None:
        return _("Week unavailable")
    if change < 0:
        return _("%(count)s fewer this week", count=abs(change))
    if change > 0:
        return _("%(count)s more this week", count=change)
    return _("No change this week")


def shown_counts(env: api.Environment, repository: str, cached: CachedWork | None) -> dict[str, Any]:
    _ = cast(Callable[..., str], env._)  # pyright: ignore[reportUnknownMemberType]
    if not repository:
        return {"note": _("No source repository")}
    if cached is None:
        return {"note": _("GitHub counts unavailable")}
    now = datetime.now(UTC)
    issues, changes = cached.issue_counts(now), cached.pull_counts(now)
    issue_count = issues.issues if issues else None
    change_count = changes.changes if changes else None
    href = f"https://github.com/{repository}"
    issues_age = human_age(issues.at) if issues and (cached.newest.issues is None or now - issues.at >= REFRESH) else ""
    changes_age = human_age(changes.at) if changes and (cached.newest.changes is None or now - changes.at >= REFRESH) else ""
    return {
        "issues": render_count(_, issue_count, issue=True) if issue_count is not None else "",
        "issue_note": _("Issues unavailable") if issue_count is None else "",
        "trend": render_trend(_, issues.change) if issues else "",
        "issues_age": issues_age,
        "issue_url": href + "/issues?" + urlencode({"q": "is:issue is:open"}),
        "changes": render_count(_, change_count, issue=False) if change_count is not None else "",
        "change_note": _("Changes unavailable") if change_count is None else "",
        "changes_age": changes_age,
        "pull_url": href + "/pulls?" + urlencode({"q": "is:pr is:open"}),
        "groups": issues.groups if issues else None,
    }


def work_rows(products: Product) -> dict[int, dict[str, Any]]:
    if not is_director_session(products.env):
        return {}
    cache = load_counts()
    repositories = {product.ids[0]: product_repository(product) for product in products if product.ids}
    return {number: shown_counts(products.env, repository, cache.get(repository)) for number, repository in repositories.items()}


def work_link(url: str, label: str) -> Markup:
    return Markup('<a href="%s" target="_blank" rel="noopener noreferrer">%s</a>') % (url, label)


def issue_breakdown(env: api.Environment, shown: dict[str, Any]) -> Markup:
    _ = cast(Callable[..., str], env._)  # pyright: ignore[reportUnknownMemberType]
    if shown.get("note"):
        return Markup("%s") % shown["note"]
    groups = shown["groups"]
    if groups is None:
        return (
            Markup("%s") % _("Can't read what the issues are waiting for.")
            if shown["issues"]
            else Markup("%s") % shown["issue_note"]
        )
    links = [
        work_link(shown["issue_url"], label)
        for label in (
            _("%(count)s unclaimed", count=groups["nobody"]),
            _("%(count)s waiting for you", count=groups["you"]),
            _("%(count)s waiting for the Client", count=groups["client"]),
            _("%(count)s with an agent", count=groups["agent"]),
        )
    ]
    if shown["issues_age"]:
        links.append(Markup("%s") % _("Read %(age)s", age=shown["issues_age"]))
    return Markup(" · ").join(links)


class ProductWork(models.Model):
    _inherit = "launchplane.product"

    site_issue_waits = fields.Html(compute="_compute_site_issue_waits", groups="launchplane.group_director")

    @api.depends_context("uid")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_site_issue_waits(self) -> None:
        products = records(self.env, Product).browse(self.ids)
        shown = work_rows(products)
        for product in self:
            row = shown.get(product.ids[0]) if product.ids else None
            product.site_issue_waits = issue_breakdown(self.env, row) if row else False
