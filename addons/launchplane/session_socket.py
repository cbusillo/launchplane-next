import json
import logging
from collections.abc import Callable
from contextlib import suppress
from functools import partial
from http import HTTPStatus
from threading import Lock, Thread, Timer
from typing import Any
from uuid import uuid4

import requests
from odoo import api, http
from odoo.addons.bus.bus_dispatcher import dispatch
from odoo.addons.bus.models.bus import channel_with_db  # pyright: ignore[reportUnknownVariableType]
from odoo.addons.bus.tools.misc import acquire_cursor  # pyright: ignore[reportUnknownVariableType]
from odoo.addons.bus.websocket import Websocket, WebsocketConnectionHandler
from odoo.addons.bus.websocket_protocol import CloseCode, InvalidStateException
from odoo.http.retrying import retrying
from odoo.tools import config
from pydantic import ValidationError

from .controllers import bearer_get, bearer_post, current, json_response
from .in_between import IN_BETWEEN
from .people import has_only_a_key, is_for_own_sessions, is_seat, seat_scope
from .requests import records
from .seat_updates import ROUTINE
from .session_line import (
    ANSWERS,
    PICTURES,
    RECEIPTS,
    TRANSCRIPT,
    Event,
    SessionLine,
    needs_a_persons_label,
    was_started_by_an_agent,
)
from .session_prompts import RINGS_AFTER, prompts_shown_to

_logger = logging.getLogger(__name__)
COPY = "/agent-session/line"
NO_CONVERSATION = "This Seat has no conversation here."


class SessionSocket(Websocket):
    # A client that was cut off sends up to 256 waiting messages at once.
    RL_BURST = 1000
    _db: str

    def __init__(self, sock: object, session: object, prelude: bytes, seat: int, key: str) -> None:
        super().__init__(sock, session, dict[str, str](), prelude=prelude)  # pyright: ignore[reportUnknownMemberType]
        self.seat = seat
        self.key = key
        self.name = uuid4().hex
        self.on_its_way: object = None
        self.told: set[str] = set()
        self.one_at_a_time = Lock()
        self.is_called = False
        self.session_id = ""
        self.identity: dict[str, object] = {}

    # Odoo's bus calls this when the Director has written something. The same thread serves every open page.
    def send(self, payload: object, opcode: object = None) -> None:
        if not self.is_called:
            self.is_called = True
            with suppress(RuntimeError):
                Thread(target=self.hand_over, daemon=True).start()

    def say(self, message: dict[str, object]) -> None:
        with suppress(InvalidStateException):
            super().send(json.dumps(message))  # pyright: ignore[reportUnknownMemberType]

    def hang_up(self, code: CloseCode, why: str) -> None:
        self.close(code, why)  # pyright: ignore[reportUnknownMemberType]

    def with_line(self, act: Callable[[Any], Any], hello: Event | None = None) -> Any:  # noqa: ANN401
        with acquire_cursor(self._db) as cursor:
            env = api.Environment(cursor, self.seat, {})
            return retrying(partial(self._act_on_line, env, act, hello), env)

    def _act_on_line(self, env: api.Environment, act: Callable[[Any], Any], hello: Event | None = None) -> Any:  # noqa: ANN401
        keys: Any = env["res.users.apikeys"].sudo()
        # noinspection PyProtectedMember
        works = has_only_a_key(env) and keys._check_credentials(scope=seat_scope(), key=self.key) == self.seat
        if not works or not (line := line_of(env, self.session_id, hello)):
            self.hang_up(CloseCode.MESSAGE_VIOLATING_POLICY, "This key no longer opens a conversation.")
            return None
        return act(line)

    # What fails or stays unconfirmed is handed over again at the next heartbeat. The client knows a repeat by its ID.
    def hand_over(self) -> None:
        with self.one_at_a_time:
            self.is_called = False
            while decision := self.with_line(lambda line: line._next_decision(self.name)):
                self.say(decision)
            message = self.with_line(lambda line: line._next_message(self.name, self.told))
            if message and message["command_id"] != self.on_its_way:
                self.on_its_way = message["command_id"]
                self.say(message)

    def hung_up(self) -> None:
        if self.identity:
            # noinspection PyBroadException
            try:
                self.with_line(lambda line: line._hung_up(self.name))
            except Exception:
                _logger.exception("The end of a session's connection could not be kept")

    def ring_later(self, prompt: str | None) -> None:
        act: Callable[[Any], Any] = lambda line: line._ring_for_prompt(prompt, self.name)  # noqa: E731
        ring = Timer(RINGS_AFTER.total_seconds(), self.with_line, [act])
        ring.daemon = True
        ring.start()

    def begin(self, hello: Event) -> None:
        if needs_a_persons_label(hello):
            self.hang_up(CloseCode.TRY_LATER, "The launcher has to say that the Director started this session.")
            return
        self.session_id = hello.session_id
        chat = self.with_line(lambda line: line._begin(hello, self.name) and line.chat_id.id, hello)
        if not chat:
            self.hang_up(CloseCode.TRY_LATER, "Another session holds this conversation.")
            return
        self.identity = {"session_id": hello.session_id, "session_epoch": hello.session_epoch}
        features = [*([RECEIPTS] if hello.wants_receipts() else []), *prompts_shown_to(hello), ROUTINE, IN_BETWEEN]
        if not was_started_by_an_agent(hello):
            features.append(PICTURES)
        self.say({"type": "hello_ack", "thread_id": chat, "features": features})
        self.with_line(self.listen)
        self.hand_over()
        if hello.title:
            self.copy(hello.model_copy(update={"type": "title_changed", "event_seq": None}))

    # Checking a line for secrets starts a program, which this process can't do without disturbing the others it serves.
    def copy(self, event: Event) -> bool:
        port = str(config["http_port"])  # pyright: ignore[reportUnknownArgumentType]
        body = {"connection": self.name, "event": event.model_dump()}
        try:
            answer = requests.post(
                f"http://127.0.0.1:{port}{COPY}", json=body, headers={"Authorization": f"Bearer {self.key}"}, timeout=60
            )
            answer.raise_for_status()
            return bool(answer.json()["copied"])
        except requests.RequestException as problem:
            _logger.exception("A session's line could not be copied into its chat")
            if event.event_seq is not None and not isinstance(problem, requests.HTTPError):
                return False
            return bool(self.with_line(lambda line: line._say_it_was_not_copied(event)))

    def listen(self, line: SessionLine) -> None:
        bus: Any = line.env["bus.bus"].sudo()
        # noinspection PyProtectedMember
        dispatch.subscribe({channel_with_db(self._db, (line, "waiting"))}, bus._bus_last_id(), self)  # pyright: ignore[reportUnknownMemberType]

    def hear(self, text: str | bytes) -> None:
        event = Event.model_validate_json(text)
        if event.type == "hello":
            self.begin(event)
            return
        stored = self.copy(event) if event.type in TRANSCRIPT else self.with_line(lambda line: line._hear(event, self.name))
        if event.event_seq is not None:
            if not stored:
                # Confirming a later one would confirm this one too. On a new connection the client sends it again.
                self.hang_up(CloseCode.TRY_LATER, "Launchplane can't take a line right now.")
                return
            self.say({"type": "event_ack", **self.identity, "event_seq": event.event_seq})
        if event.type == "approval_request" and stored:
            self.ring_later(event.approval_id)
        if event.type == "heartbeat":
            self.on_its_way = None
        elif event.type in ANSWERS and stored and event.command_id:
            # A client answers a repeat as it did before, so what it refused would only hold up the next person.
            self.told.add(event.command_id)
        if event.type in ANSWERS or event.type == "heartbeat":
            self.hand_over()


def line_of(env: api.Environment, session: str, hello: Event | None = None) -> SessionLine | None:
    lines: Any = records(env, SessionLine)
    if is_for_own_sessions(env):
        # noinspection PyProtectedMember
        return lines._open_for_own_session(env.user, hello) if hello else lines._of_own_session(env.uid, session)
    # noinspection PyProtectedMember
    return lines._of_seat(env.uid) if is_seat(env) else None  # pyright: ignore[reportPrivateUsage]


class SessionHandler(WebsocketConnectionHandler):
    # The call carries its own key, so no other page can borrow a browser's sign-in.
    _REQUIRED_HANDSHAKE_HEADERS = WebsocketConnectionHandler._REQUIRED_HANDSHAKE_HEADERS - {"origin"}

    @classmethod
    def open(cls, request: Any, key: str) -> http.Response:  # noqa: ANN401
        incoming = request.httprequest
        response: Any = cls._get_handshake_response(incoming.headers)  # pyright: ignore[reportUnknownMemberType]
        environ = incoming._HTTPRequest__environ
        prelude = environ.get("odoo.trailing_data", lambda: (b"", False))
        sock, session, seat = environ["socket"], request.session, request.env.uid
        response.call_on_close(lambda: cls.serve(SessionSocket(sock, session, prelude()[0], seat, key)))
        return response

    @classmethod
    def serve(cls, line: SessionSocket) -> None:
        for text in line.get_messages():
            try:
                line.hear(text)
            except ValidationError:
                line.hang_up(CloseCode.INCONSISTENT_DATA, "That message is malformed.")
            except Exception:
                _logger.exception("A session's message could not be handled")
                line.hang_up(CloseCode.SERVER_ERROR, "That message could not be handled.")
        line.hung_up()


class SessionController(http.Controller):
    @bearer_get("/agent-session/connect", websocket=True)  # pyright: ignore[reportCallIssue, reportUntypedFunctionDecorator]
    def connect(self) -> http.Response:
        if not is_for_own_sessions(current.env) and not line_of(current.env, ""):
            return http.Response(NO_CONVERSATION, status=HTTPStatus.FORBIDDEN)
        return SessionHandler.open(http.request, current.httprequest.headers["Authorization"].split(None, 1)[1])

    @bearer_post(COPY)
    def copy(self, connection: str, event: dict[str, object]) -> http.Response:
        heard = Event.model_validate(event)
        if not (line := line_of(current.env, heard.session_id)):
            return json_response({"error": NO_CONVERSATION}, HTTPStatus.FORBIDDEN)
        # noinspection PyProtectedMember
        copied = line._hear(heard, connection)  # pyright: ignore[reportPrivateUsage]
        return json_response({"copied": copied})
