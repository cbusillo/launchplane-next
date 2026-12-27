import logging
from contextlib import suppress
from datetime import UTC, datetime
from os import environ
from pathlib import Path
from threading import Event
from typing import Any, Final, cast

from odoo import api, fields
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from odoo.tools import email_normalize  # pyright: ignore[reportUnknownVariableType]

from .client import is_client
from .release_reviews import listed_changes, own_origin
from .release_start import can_still_answer
from .requests import records
from .reviews import ReleaseReview, uses_standing_acceptance

# This key sends the release email and nothing else. Launchplane has no mail server, so Odoo's other mail stays off.
MAIL_KEY_FILE: Final = Path("/run/secrets/launchplane-mail/resend-key")
RESEND: Final = {"smtp_server": "smtp.resend.com", "smtp_port": 587, "smtp_user": "resend", "smtp_encryption": "starttls_strict"}
_logger = logging.getLogger(__name__)


def read_mail_key() -> str:
    try:
        return MAIL_KEY_FILE.read_text().strip()
    except FileNotFoundError:
        return ""
    except OSError, UnicodeError:
        _logger.warning("Could not read the key for release emails.")
        return ""


def client_address(review: ReleaseReview) -> str:
    client = review["client_id"]
    can_sign_in = any(user["active"] and is_client(review.env(user=user.id, su=False)) for user in client["user_ids"])
    address = cast(object, email_normalize(client["email"]))
    return address if can_sign_in and isinstance(address, str) else ""


# A refresh of Testing opens a new review of the same build. The Client already has the email about it.
def was_emailed(review: ReleaseReview) -> bool:
    same = fields.Domain([("product_id", "=", review["product_id"].id), ("client_id", "=", review["client_id"].id)])
    return bool(review.search_count(same & fields.Domain([("build", "=", review.build), ("emailed_at", "!=", False)]), limit=1))


def is_due(review: ReleaseReview) -> bool:
    asked = not review.temporary_hotfix and not uses_standing_acceptance(review) and can_still_answer(review)
    return asked and review["client_id"] == review["product_id"]["client_id"] and not was_emailed(review)


def send_release_email(review: ReleaseReview, address: str, key: str) -> None:
    env = review.env
    shown = {"changes": listed_changes(review), "link": f"{own_origin(env)}/release-reviews/{review.ids[0]}/testing"}
    body = env["ir.qweb"]._render("launchplane.release_email", shown)  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]
    sender = env.company["email_formatted"]
    if not sender:
        problem = "Launchplane's company has no email address to send from."
        raise ValueError(problem)
    server = cast(Any, env["ir.mail_server"])
    subject = f"New version ready for {review['product_id'].display_name}"
    message = server._build_email__(sender, [address], subject, body, subtype="html")
    server.send_email(message, smtp_password=key, **RESEND)


def send_waiting_emails(registry: Registry, stopped: Event) -> None:
    if environ.get("LAUNCHPLANE_PRIVATE_WORKER_CHECK") == "1" or not (key := read_mail_key()):
        return
    with registry.cursor() as cursor:
        env = api.Environment(cursor, SUPERUSER_ID, {})
        asked = [("notice_id", "!=", False), ("decision", "=", False), ("emailed_at", "=", False)]
        waiting = [review.ids[0] for review in records(env, ReleaseReview).search(fields.Domain(asked))]
    for number in waiting:
        if stopped.is_set():
            return
        with registry.cursor() as cursor:
            review = records(api.Environment(cursor, SUPERUSER_ID, {}), ReleaseReview).browse(number)
            if not is_due(review) or not (address := client_address(review)):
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
