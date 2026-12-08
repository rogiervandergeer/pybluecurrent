"""The commands the relay runs when asked on its command topic.

A fixed registry: only a command listed in COMMANDS runs, and no method is looked up by name.
"""

from json import loads
from math import isfinite
from time import monotonic
from typing import Any, Awaitable, Callable

from pybluecurrent.client import BlueCurrentClient

# Commands that interrupt a session or cannot be undone: they run only when the relay is started
# with them allowed, and only with an "id", so a command delivered twice runs once.
OPT_IN = frozenset({"set_status", "boost", "reboot", "soft_reset", "unlock_connector"})

# How long an answer is kept, to answer a command delivered again without running it again.
ANSWER_TTL = 600.0

_ENVELOPE = {"command", "evse_id", "socket_id", "id"}  # in any request, used or not


def _flag(value: Any) -> bool:
    if not isinstance(value, bool):
        raise TypeError("true or false")
    return value


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        raise TypeError("a number")
    return value


def _text(value: Any) -> str:  # a time of day: the library reads "HH:MM"
    if not isinstance(value, str):
        raise TypeError("a string")
    return value


def _days(value: Any) -> list[int | str]:  # the library reads the numbers and names
    if not isinstance(value, list) or any(isinstance(day, bool) or not isinstance(day, (int, str)) for day in value):
        raise TypeError("a list of day numbers or names")
    return value


def _socket(value: Any) -> int | None:
    if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
        raise TypeError("a socket number, or null")
    return value


def _uid(value: Any) -> str | None:
    if value is not None and (not isinstance(value, str) or not value):
        raise TypeError("a card UID, or null for no card")
    return value


async def _set_card(client: BlueCurrentClient, evse_id: str, uid: str | None) -> None:
    """Set the plug-and-charge card, only while every socket is available. A missing or null uid
    means no card.

    The status is read fresh: the status topic can be a poll behind, as the pushes can stop.
    """
    try:
        statuses = await client.get_charge_point_statuses(evse_id)
    except Exception as error:  # short, for the answer: the full error names the URL
        raise ValueError(f"Could not read the status of {evse_id}: {type(error).__name__}") from error
    if not statuses:
        raise ValueError(f"{evse_id} reports no sockets")
    for status in statuses:
        if status["activity"] != "available":  # the card is for the whole charge point
            raise ValueError(f"{evse_id} socket {status['socket_id']} is {status['activity']}")
    await client.set_plug_and_charge_charge_card(evse_id, uid)


# Each command: what it calls with the evse_id, and how each argument is read. The arguments have
# the names of the library's parameters. A missing argument is read as None.
COMMANDS: dict[str, tuple[Callable[..., Awaitable[None]], dict[str, Callable[[Any], Any]]]] = {
    "set_card": (_set_card, {"uid": _uid}),
    "set_delayed_charging": (BlueCurrentClient.set_delayed_charging, {"enabled": _flag}),
    "set_delayed_charging_schedule": (
        BlueCurrentClient.set_delayed_charging_schedule,
        {"start_time": _text, "end_time": _text, "days": _days},
    ),
    "set_price_based_charging": (BlueCurrentClient.set_price_based_charging, {"enabled": _flag}),
    "set_price_based_charging_settings": (
        BlueCurrentClient.set_price_based_charging_settings,
        {"expected_departure_time": _text, "expected_kwh": _number, "minimum_kwh": _number},
    ),
    "set_capacity_tariff": (
        BlueCurrentClient.set_capacity_tariff,
        {"enabled": _flag, "max_kwh": lambda value: None if value is None else _number(value)},
    ),
    "set_status": (BlueCurrentClient.set_status, {"enabled": _flag, "socket_id": _socket}),
    "boost": (BlueCurrentClient.boost, {}),
    "reboot": (BlueCurrentClient.reboot, {}),
    "soft_reset": (BlueCurrentClient.soft_reset, {}),
    "unlock_connector": (BlueCurrentClient.unlock_connector, {"socket_id": _socket}),
}


def allowed_commands(text: str) -> frozenset[str]:
    """The opt-in commands named in a comma-separated list, such as "boost, reboot"."""
    allowed = frozenset(name.strip() for name in text.split(",") if name.strip())
    if allowed - OPT_IN:
        raise ValueError(f"Not an opt-in command: {', '.join(sorted(allowed - OPT_IN))}.")
    return allowed


async def run_command(
    client: BlueCurrentClient,
    payload: Any,
    allowed: frozenset[str] = frozenset(),
    answers: dict[str, tuple[float, dict[str, Any], dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Run one request from the command topic and return the answer to publish.

    ``allowed`` names the OPT_IN commands that may run. ``answers`` remembers each request with an
    "id", and its answer, for ANSWER_TTL seconds: the same request again is answered again without
    running, and another request with that id is refused. Anything that goes wrong, from bad JSON
    to a refusal by the backend, becomes an "error" answer.
    """
    # ponytail: in memory, so lost on a restart; the clean MQTT session redelivers nothing then.
    answers = {} if answers is None else answers
    now = monotonic()
    for old in [key for key, (stored_at, *_) in answers.items() if now - stored_at > ANSWER_TTL]:
        del answers[old]
    answer: dict[str, Any] = {"command": None, "id": None, "evse_id": None}
    request: Any = None
    try:
        request = loads(payload)
        if not isinstance(request, dict):
            raise ValueError("A command must be a JSON object.")
        answer.update({key: request.get(key) for key in answer})
        name, request_id = request.get("command"), request.get("id")
        if request_id is not None and not isinstance(request_id, str):
            raise ValueError("id must be a string.")
        if request_id in answers:
            _, first, first_answer = answers[request_id]
            if first == request:
                return first_answer  # delivered again: it ran already
            return {**answer, "status": "error", "error": f"id {request_id!r} is already used for another command."}
        if name not in COMMANDS:
            raise ValueError(f"Unknown command: {name!r}.")
        if name in OPT_IN and name not in allowed:
            raise ValueError(f"{name} is not allowed; start the relay with --allow-commands {name}.")
        if name in OPT_IN and request_id is None:
            raise ValueError(f"{name} needs an id, so that it runs once.")
        if not isinstance(request.get("evse_id"), str):
            raise ValueError("evse_id must be a string.")
        handler, parsers = COMMANDS[name]
        unknown = sorted(request.keys() - _ENVELOPE - parsers.keys())
        if unknown:
            raise ValueError(f"Unknown argument for {name}: {', '.join(unknown)}.")
        arguments = {}
        for argument, parse in parsers.items():
            try:
                arguments[argument] = parse(request.get(argument))
            except TypeError as error:
                raise ValueError(f"{argument} must be {error}.") from error
        await handler(client, request["evse_id"], **arguments)
        answer["status"] = "ok"
    except Exception as error:
        # A ValueError says what is wrong in words meant for the sender; anything else is named.
        named = isinstance(error, ValueError) and str(error)
        answer.update(status="error", error=named or f"{type(error).__name__}: {error}".removesuffix(": "))
    if isinstance(answer["id"], str):
        answers[answer["id"]] = (now, request, answer)
    return answer
