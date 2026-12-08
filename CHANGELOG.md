# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
This project is pre-1.0: breaking changes may land in minor releases.

## [0.6.0] - 2026-12-08

### Added

- More relay commands. The smart-charging setters run by default: `set_delayed_charging`, `set_delayed_charging_schedule`, `set_price_based_charging`, `set_price_based_charging_settings` and `set_capacity_tariff`. `set_status`, `boost`, `reboot`, `soft_reset` and `unlock_connector` run only when you allow them with `--allow-commands` (`BLUECURRENT_ALLOW_COMMANDS`), and only with an `id`. Every argument is checked before anything is sent.
- The relay runs a command delivered twice only once: it remembers each `id` for ten minutes and sends the first answer again. A different command with a used `id` is refused.

### Changed

- A relay command now refuses an argument it does not know, and an `id` that is not a string. An error from the backend is named in the answer, such as `BlueCurrentException: …`.

## [0.5.0] - 2026-11-29

### Added

- An MQTT relay, `pybluecurrent relay`, behind the new `mqtt` extra (`pip install pybluecurrent[mqtt]`). It publishes the live status of every socket, each charge point's settings (smart-charging profiles included), the grid current and a health topic to an MQTT broker, and optionally every charging transaction. It also takes commands on a command topic, starting with `set_card` to set the plug-and-charge card, and answers each one on an ack topic. Configure it with options or environment variables (`BLUECURRENT_MQTT_HOST`, `BLUECURRENT_POLL_INTERVAL`, `BLUECURRENT_SYNC_TRANSACTIONS`, …). The client library keeps its own dependencies: the extra is only needed to run the relay.

- `live_updates()` yields the messages the backend sends by itself, such as the grid current and a charge point's live status, as an async generator that survives reconnects. Name the message types you want (`live_updates("GRID_CURRENT")`) or take everything. The login messages are never yielded, since they carry the session token.
- `connected`, telling you whether the websocket is up right now.
- `smart_current_heartbeat_timeout` on `ChargePointStatus` and on the `delayed_charging` setting. It is positive while a smart-charging profile is holding a session back — with `vehicle_status` `"C"` the state the BlueCurrent app shows as "Scheduled", and the one `boost()` overrides.
- `GridCurrent`, the response model for a pushed grid-current message.

## [0.4.1] - 2026-09-12

### Fixed

- Automatic reconnection no longer stops for good after an abnormal disconnect. A connection that dropped without a proper close, or a reconnect attempt whose handshake was refused (for example during backend maintenance) or timed out, used to end the reconnect loop and leave the client disconnected; it now retries with backoff as intended.
- A reconnect attempt whose login or handshake goes unanswered now waits the maximum backoff before logging in again, as intended, instead of retrying on the normal schedule.
- When the client stops reconnecting for any reason, it is now marked as closed, so calls fail with `ConnectionLost` rather than running into a dead connection, and closing the client always releases its HTTP client.
- A received frame that is valid JSON but not an object is now skipped, instead of failing the calls awaiting a reply.

## [0.4.0] - 2026-09-11

### Added

- `get_charge_point_statuses()` returns the live status of every socket of a charge point, each a `ChargePointStatus` tagged with its `socket_id`. Single-socket charge points return a one-element list; dual-socket models (such as the NanoXL) return one entry per socket.
- `get_charge_point_status()` gains a `socket_id` argument to select a socket. It may be omitted for a single-socket charge point, which returns that socket whatever its number; for a multi-socket charge point it is required, as there is no sensible default between the sockets. `ChargePointStatus` now carries a `socket_id`, `ChargePoint` a `socket_ids` list, and `Transaction` a `socket_id`. The transactions CSV export gains a `socket_id` column.
- `reboot()` fully reboots a charge point, alongside the existing software reset of `soft_reset()`.
- `set_capacity_tariff()` enables, updates or disables a charge point's capacity-tariff setting: on with a maximum energy value in kWh (0.01 to 80 inclusive), or off. The setting is read back from the new `capacity_tariff` field of the charge-point settings (`CapacityTariff` model), where the backend's kWh read key is normalized to `max_kwh` to match the setter argument.

### Changed

- `get_charge_point_status()` now reads the multi-socket-aware v2.1 status endpoint. The returned status describes a single socket (selected with `socket_id`), so it now also carries that `socket_id`; single-socket callers are otherwise unaffected.
- `set_status()` now sends the change over the REST endpoint the BlueCurrent apps use and awaits the backend's confirmation push; the websocket command it used to send is no longer completed by the backend (the acknowledgement arrived, but the verdict never did). It addresses a single socket and gains an optional `socket_id` argument, which may be omitted for a single-socket charge point.

### Removed

- `get_sessions()`, which never worked. The backend no longer implements the websocket command it sent, and the BlueCurrent apps do not use it either. Session history is available through `get_transactions()` and `iterate_transactions()`.

### Fixed

- `get_transactions()` and `iterate_transactions()` return numbers again. The API now sends `socket_id` and the cost fields (`total_costs`, `total_costs_ex_vat`, `reimbursement_tariff_ex_vat`) as strings, which are now parsed back to an `int` and `float`s; numbers sent as numbers still work. `evse_name` and `card_name` may be `None`, as the API now returns for some transactions.
- `unlock_connector()` now works: it posts to the REST endpoint the BlueCurrent apps use, where the websocket command it used to send is only implemented for portable (UMOVE) charge points — for which it now raises `NotImplementedError` instead. It gains an optional `socket_id` argument, and raises `ValueError` for an unknown charge point (previously the backend rejected it as forbidden).

## [0.3.0] - 2026-07-25

### Added

- A `pybluecurrent` command-line interface. `pybluecurrent transactions` exports your charging transactions to CSV, JSON or JSON Lines, to stdout or to `--output`, optionally limited to the last `--days` or to specific `--evse-id` charge points. Credentials come from `BLUECURRENT_USERNAME`/`BLUECURRENT_PASSWORD` (or `BLUECURRENT_API_TOKEN`) or the matching options.
- `start_date` and `end_date` arguments on `get_transactions()` and `iterate_transactions()`, so the backend filters by date instead of you fetching everything and discarding the old ones.
- Typed response models in `pybluecurrent.models`. Each getter now declares a `TypedDict` return type (`Account`, `ChargePoint`, `ChargePointSettings`, `Transaction`, …) instead of a loose `dict`. Responses stay plain dictionaries, so existing `response["key"]` access is unchanged; you now get autocomplete and type checking, and `get_transactions` is fully typed rather than `dict[str, Any]`.
- Automatic reconnection. A long-lived client now keeps itself connected: when the websocket drops it reconnects in the background with exponential backoff, reusing the cached session token. Calls made while reconnecting block until the connection is restored (bounded by `reconnect_wait_timeout`) rather than failing; calls already in flight when the drop happens still raise `ConnectionLost`. Tunable via the `auto_reconnect` (default on) and `reconnect_*` class attributes. Reconnection gives up after too many attempts, or immediately on rejected credentials, rather than retrying forever.
- Delayed (time-window) smart charging: `set_delayed_charging()` to switch the profile on or off, and `set_delayed_charging_schedule()` to set the window and the days it applies to.
- Price-based (dynamic-tariff) smart charging: `set_price_based_charging()` to switch the profile on or off, and `set_price_based_charging_settings()` to set the expected departure time and energy.
- `boost()` to charge now, overriding whichever smart charging profile (delayed or price-based) is currently active.
- `Weekday`, an `IntEnum` numbered like `date.isoweekday()`. Days can also be given as plain numbers or as names (`"monday"`, `"mo"`), so importing it is optional.
- `ConnectionLost` and `RequestTimeout` exceptions. Both derive from `BlueCurrentException`; `RequestTimeout` also subclasses the builtin `TimeoutError` (so existing `except TimeoutError` keeps working), and `AuthenticationFailed` now derives from `BlueCurrentException` as well as `ValueError`.

### Changed

- `get_charge_points` and `get_charge_point_settings` now report the delayed- and price-based-charging schedules under the same names used to set them: `days` (previously `selected_days`) and `expected_departure_time` (previously `expected_leave_time`). This is a breaking change for code that read the old keys.
- The delayed- and price-based-charging schedule times (`start_time`, `end_time`, `expected_departure_time`) are now returned as `datetime.time` objects instead of `"HH:MM"` strings.
- Websocket connection failures are now surfaced instead of hanging. When the handler stops (the connection drops, or an unexpected error), pending and subsequent calls raise `ConnectionLost` immediately rather than blocking until they time out. A single malformed (non-JSON) frame is now logged and skipped instead of silently killing the connection.
- `_receive` now enforces a single per-call deadline (a stream of unrelated frames can no longer postpone it indefinitely) and raises `RequestTimeout` rather than a bare `TimeoutError`.
- `set_status()`, `unlock_connector()` and `soft_reset()` now raise `BlueCurrentException` when the command fails (a `STATUS_` frame with `success: false`), instead of `set_status()` returning silently or the others handing back the failed frame. On success all three now return `None` (previously `unlock_connector()` and `soft_reset()` returned the raw status frame), so the command methods are consistent. Their wait for that verdict is also longer (a new `command_timeout`, default 60s), so the backend's own ~30s answer is no longer cut off just before it arrives.
- Logging now uses a module logger (`pybluecurrent.client`) instead of a fixed `BlueCurrentClient` name, and the reconnect failure paths (attempts, back-off, wait-timeouts, and permanent give-up) are logged.

### Fixed

- The session token is no longer written to debug logs. Received frames were logged verbatim at debug level, which included the token carried by the login-response frames; those fields are now masked.
- The client no longer leaks the websocket, handler task, or HTTP client when connecting fails partway (for example on a rejected login), and teardown now awaits the handler and closes the HTTP client even if closing the websocket errors.

## [0.2.0] - 2026-07-11

### Added

- API-token authentication: construct the client with `BlueCurrentClient(api_token=...)` instead of a username and password.
- `get_api_token()` and `generate_api_token()` to fetch or rotate your account's API token (home automation key).

### Changed

- REST calls now use `api.bluecurrent.nl` instead of the legacy `bo.bluecurrent.nl` backoffice host (same `bc_api` v2.0 API and response shapes).
- REST requests now use a 30-second timeout instead of httpx's 5-second default, so occasional slow backend responses no longer raise `httpx.ReadTimeout`; override with the `http_timeout` attribute.
- Internal: added an offline websocket test harness (fake socket + recorded fixtures) so the auth/`_send`/`_receive`/`_handler` logic runs in CI without live credentials.

### Fixed

- Concurrent websocket calls are now safe: calls awaiting the same response type are serialized so overlapping same-type calls can no longer receive each other's replies (different-type calls still run concurrently). Errors the backend tags with a request id are routed to the originating call rather than failing every in-flight call.

## [0.1.1] - 2026-07-04

### Fixed

- `get_account` no longer raises a `ValueError` on BlueCurrent's current date format; `first_login_app` now parses both the legacy (`01-JAN-20`) and ISO (`2020-01-15T13:33:52`) formats.

### Changed

- `get_account` returns `first_login_app` as a `datetime` (previously a `date`).
- Internal: switched tooling to Ruff and ty, added a Python 3.10–3.13 CI matrix, and moved to PyPI trusted publishing (OIDC).

[0.6.0]: https://github.com/rogiervandergeer/pybluecurrent/compare/0.5.0...0.6.0
[0.5.0]: https://github.com/rogiervandergeer/pybluecurrent/compare/0.4.1...0.5.0
[0.4.1]: https://github.com/rogiervandergeer/pybluecurrent/compare/0.4.0...0.4.1
[0.4.0]: https://github.com/rogiervandergeer/pybluecurrent/compare/0.3.0...0.4.0
[0.3.0]: https://github.com/rogiervandergeer/pybluecurrent/compare/0.2.0...0.3.0
[0.2.0]: https://github.com/rogiervandergeer/pybluecurrent/compare/0.1.1...0.2.0
[0.1.1]: https://github.com/rogiervandergeer/pybluecurrent/compare/0.1.0...0.1.1
