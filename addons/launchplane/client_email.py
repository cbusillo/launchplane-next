import logging
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from os import environ
from pathlib import Path
from threading import Event
from typing import Any, Final, cast

from odoo import api, fields
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from odoo.tools import email_normalize, formataddr  # pyright: ignore[reportUnknownVariableType]

from .client import client_address
from .release_reviews import listed_changes, own_origin
from .release_start import is_unchanged
from .requests import records
from .reviews import ReleaseReview, uses_standing_acceptance, was_emailed

# This key sends the release email and nothing else. Launchplane has no mail server, so Odoo's other mail stays off. Each
# kind of email has its own key file beside this one, so putting one there never starts another kind.
MAIL_KEY_FILE: Final = Path("/run/secrets/launchplane-mail/resend-key")
RESEND: Final = {"smtp_server": "smtp.resend.com", "smtp_port": 587, "smtp_user": "resend", "smtp_encryption": "starttls_strict"}
_logger = logging.getLogger(__name__)


# An addon with a kind of its own adds its sender here.
OTHER_SENDERS: Final[list[Callable[[Registry, Event], None]]] = []


def read_mail_key(file: Path | None = None) -> str:
    try:
        return (file or MAIL_KEY_FILE).read_text().strip()
    except FileNotFoundError:
        return ""
    except OSError, UnicodeError:
        _logger.warning("Could not read a key for sending emails.")
        return ""


def is_due(review: ReleaseReview) -> bool:
    asked = not review.temporary_hotfix and not uses_standing_acceptance(review) and is_unchanged(review) and review._is_current()  # pyright: ignore[reportPrivateUsage]
    return asked and review["client_id"] == review["product_id"]["client_id"] and not was_emailed(review)


def is_private_check() -> bool:
    return environ.get("LAUNCHPLANE_PRIVATE_WORKER_CHECK") == "1"


# Launchplane writes from a mailbox of its own at the company's domain. Replies come in beside that domain's ordinary mail.
def own_addresses(env: api.Environment, mailbox: str) -> tuple[str, str]:
    company = env.company
    domain = str(cast(object, email_normalize(company["email"])) or "").rpartition("@")[2]
    if not domain:
        return "", ""
    return formataddr((company["name"], f"{mailbox}@{domain}")), f"{mailbox}@in.{domain}"


def hand_to_resend(env: api.Environment, mailbox: str, address: str, subject: str, body: str, key: str, **more: Any) -> None:  # noqa: ANN401 Odoo's own options
    sender, more["reply_to"] = own_addresses(env, mailbox)
    if not sender:
        problem = "Launchplane's company has no email address, so there is no domain to send from."
        raise ValueError(problem)
    server = cast(Any, env["ir.mail_server"])
    message = server._build_email__(sender, [address], subject, body, subtype="html", **more)
    server.send_email(message, smtp_password=key, **RESEND)


def send_release_email(review: ReleaseReview, address: str, key: str) -> None:
    env = review.env
    shown = {"changes": listed_changes(review), "link": f"{own_origin(env)}/release-reviews/{review.ids[0]}/testing"}
    body = env["ir.qweb"]._render("launchplane.release_email", shown)  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]
    subject = f"New version ready for {review['product_id'].display_name}"
    hand_to_resend(env, "launchplane", address, subject, str(body), key)  # pyright: ignore[reportUnknownArgumentType]


def send_waiting_emails(registry: Registry, stopped: Event) -> None:
    if is_private_check() or not (key := read_mail_key()):
        return
    with registry.cursor() as cursor:
        env = api.Environment(cursor, SUPERUSER_ID, {})
        asked = [("decision", "=", False), ("emailed_at", "=", False)]
        waiting = [review.ids[0] for review in records(env, ReleaseReview).search(fields.Domain(asked))]
    for number in waiting:
        if stopped.is_set():
            return
        with registry.cursor() as cursor:
            review = records(api.Environment(cursor, SUPERUSER_ID, {}), ReleaseReview).browse(number)
            if not is_due(review) or not (address := client_address(review["client_id"])):
                continue
            try:
                send_release_email(review, address, key)
            except Exception as error:  # noqa: BLE001
                _logger.warning(
                    "Could not email the Client about release review %s (%s). Trying again.", number, type(error).__name__
                )
                with suppress(Exception):
                    cursor.rollback()
                continue
            review["emailed_at"] = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
