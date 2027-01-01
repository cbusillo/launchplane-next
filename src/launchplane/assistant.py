import json
import re
from base64 import b64decode
from datetime import datetime
from enum import StrEnum
from typing import Final

from pydantic import BaseModel, TypeAdapter

from launchplane.container_host import ContainerHost
from launchplane.data_set import DATABASE_NAME, Ask, psql_command
from launchplane.docker_answers import ContainerHostError
from launchplane.instance import SITE_LANE_VARIABLE
from launchplane.odoo import FILES_PATH

ANSWER_SECONDS: Final = 50

WAITING: Final = """WITH assistant AS (
  SELECT res_id AS id FROM ir_model_data
   WHERE module = 'house_standard' AND name = 'partner_house_assistant' AND model = 'res.partner'
), said AS (
  SELECT m.id, m.res_id AS chat, m.author_id, m.create_date, m.author_id = a.id AS answers
    FROM assistant a
    JOIN discuss_channel_member member ON member.partner_id = a.id
    JOIN discuss_channel c ON c.id = member.channel_id AND c.channel_type = 'chat'
    JOIN mail_message m ON m.model = 'discuss.channel' AND m.res_id = c.id AND m.message_type = 'comment'
     AND m.create_date >= :'from'::timestamp
), waiting AS (
  SELECT s.chat, max(s.id) AS message, min(s.create_date) AS since,
         (array_agg(coalesce(p.name, 'Someone') ORDER BY s.id DESC))[1] AS who
    FROM said s JOIN res_partner p ON p.id = s.author_id
   WHERE NOT s.answers AND NOT EXISTS (SELECT FROM said later WHERE later.chat = s.chat AND later.id > s.id AND later.answers)
   GROUP BY s.chat
)
SELECT coalesce(json_agg(json_build_object('chat', chat, 'message', message, 'who', who,
         'since', to_char(since, 'YYYY-MM-DD"T"HH24:MI:SS"Z"')) ORDER BY chat), '[]') FROM waiting;"""
READ_WAITS: Final = Ask(f"BEGIN READ ONLY; SET LOCAL statement_timeout = '5s';\n{WAITING}\nROLLBACK;")


class WaitingChat(BaseModel, frozen=True):
    chat: int
    message: int
    who: str
    since: datetime


def read_waits(host: ContainerHost, database: str, written_from: datetime) -> list[WaitingChat]:
    result = host.run_in(database, psql_command(READ_WAITS, **{"from": f"{written_from:%Y-%m-%d %H:%M:%S}"}))
    if not result.succeeded:
        reason = "Launchplane could not read who is waiting for the House Assistant."
        raise ContainerHostError(reason)
    return TypeAdapter(list[WaitingChat]).validate_json(result.output)


CHAT: Final = """SELECT coalesce(json_agg(newest ORDER BY id), '[]')
  FROM (SELECT m.id, coalesce(p.name, 'Someone') AS who, m.author_id = a.res_id AS answers, coalesce(m.body, '') AS body,
               to_char(m.create_date, 'YYYY-MM-DD"T"HH24:MI:SS"Z"') AS at,
               (SELECT coalesce(json_agg(json_build_object('id', file.id, 'type', coalesce(file.mimetype, ''),
                                                           'size', coalesce(file.file_size, 0),
                                                           'stored', coalesce(file.store_fname, '')) ORDER BY file.id), '[]')
                  FROM message_attachment_rel sent JOIN ir_attachment file ON file.id = sent.attachment_id
                 WHERE sent.message_id = m.id) AS files
          FROM ir_model_data a
          JOIN discuss_channel_member member ON member.partner_id = a.res_id
          JOIN discuss_channel c ON c.id = member.channel_id AND c.channel_type = 'chat'
          JOIN mail_message m ON m.model = 'discuss.channel' AND m.res_id = c.id AND m.message_type = 'comment'
          JOIN res_partner p ON p.id = m.author_id
         WHERE a.module = 'house_standard' AND a.name = 'partner_house_assistant' AND a.model = 'res.partner'
           AND c.id = :'chat'::int
         ORDER BY m.id DESC LIMIT 30) newest;"""
READ_CHAT: Final = Ask(f"BEGIN READ ONLY; SET LOCAL statement_timeout = '5s';\n{CHAT}\nROLLBACK;")
# Odoo's own shell runs this in the test site. It answers only while the message the seat read is still the newest one.
ANSWER: Final = """\
import json, os
from odoo.tools import plaintext2html
if os.environ.get({lane_variable!r}) not in ("testing", "preview"):
    raise SystemExit("This is not a test site.")
chat, read, text = json.loads({given!r})
env.cr.execute("SELECT id FROM discuss_channel WHERE id = %s AND channel_type = 'chat' FOR UPDATE", [chat])
channel = env["discuss.channel"].browse(chat) if env.cr.fetchone() else env["discuss.channel"]
assistant = env.ref("house_standard.user_house_assistant")
said = [("model", "=", "discuss.channel"), ("res_id", "=", chat), ("message_type", "=", "comment")]
newest = env["mail.message"].search(said, order="id desc", limit=1)
if assistant.partner_id not in channel.with_context(active_test=False).channel_member_ids.partner_id:
    print("ANSWER gone")
elif newest.author_id == assistant.partner_id:
    print("ANSWER answered")
elif newest.id != read:
    print("ANSWER changed")
else:
    channel.with_user(assistant).sudo().message_post(
        author_id=assistant.partner_id.id, body=plaintext2html(text), message_type="comment", subtype_xmlid="mail.mt_comment")
    env.cr.commit()
    print("ANSWER posted")
"""


STORED_FILE: Final = re.compile(r"[0-9a-f]{2}/[0-9a-f]{40}")
FILE_SECONDS: Final = 50
FILE_START: Final = 'timeout "$1" head -c "$2" -- "$3" 2>/dev/null | base64'


class ChatFile(BaseModel, frozen=True):
    id: int
    type: str
    size: int
    stored: str


class ChatMessage(BaseModel, frozen=True):
    id: int
    who: str
    answers: bool
    at: datetime
    body: str
    files: list[ChatFile]


class Answered(StrEnum):
    POSTED = "posted"
    ALREADY = "answered"
    CHANGED = "changed"
    GONE = "gone"


def read_chat(host: ContainerHost, database: str, chat: int) -> list[ChatMessage]:
    result = host.run_in(database, psql_command(READ_CHAT, chat=str(chat)))
    if not result.succeeded:
        reason = "Launchplane could not read this chat."
        raise ContainerHostError(reason)
    return TypeAdapter(list[ChatMessage]).validate_json(result.output)


# The first `most` bytes of a file. What can't be read whole up to there is an error and never half a picture.
def read_chat_file(host: ContainerHost, web: str, file: ChatFile, most: int) -> bytes:
    path = f"{FILES_PATH}/filestore/{DATABASE_NAME}/{file.stored}"
    command = ["sh", "-c", FILE_START, "sh", str(FILE_SECONDS), str(most), path]
    start = b64decode(host.run_in(web, command).output) if STORED_FILE.fullmatch(file.stored) else b""
    if len(start) != min(file.size, most):
        reason = "Launchplane could not read this file."
        raise ContainerHostError(reason)
    return start


def answer_chat(host: ContainerHost, web: str, shell: str, chat: int, read: int, text: str) -> Answered:
    script = ANSWER.format(lane_variable=SITE_LANE_VARIABLE, given=json.dumps([chat, read, text]))
    result = host.run_in(web, ["timeout", str(ANSWER_SECONDS), "sh", "-c", f"exec {shell} <<'ANSWER'\n{script}ANSWER\n"])
    said = re.findall(r"^ANSWER (\w+)$", result.output, re.MULTILINE)
    if not result.succeeded or len(said) != 1:
        reason = "Launchplane could not confirm the answer was posted. Read the chat before trying again."
        raise ContainerHostError(reason)
    return Answered(said[0])
