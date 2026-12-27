from datetime import datetime
from typing import Final

from pydantic import BaseModel, TypeAdapter

from launchplane.container_host import ContainerHost
from launchplane.data_set import Ask, psql_command
from launchplane.docker_answers import ContainerHostError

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
