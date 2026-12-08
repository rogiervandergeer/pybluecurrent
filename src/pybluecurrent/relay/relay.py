"""The relay: publish what the BlueCurrent backend reports to an MQTT broker, and run its commands."""

from asyncio import FIRST_COMPLETED, CancelledError, Event, Task, create_task, get_running_loop, sleep, wait, wait_for
from asyncio import TimeoutError as AsyncTimeoutError
from contextlib import aclosing, suppress
from json import dumps
from logging import getLogger
from signal import SIGINT, SIGTERM, Signals, getsignal, signal
from time import monotonic
from typing import Any, Mapping

from aiomqtt import Client as MqttClient
from aiomqtt import MqttError, Will

from pybluecurrent.client import BlueCurrentClient
from pybluecurrent.exceptions import BlueCurrentException
from pybluecurrent.models import ChargePoint, ChargePointStatus
from pybluecurrent.relay.commands import allowed_commands, run_command
from pybluecurrent.relay.serialize import encode, to_utc
from pybluecurrent.relay.settings import Settings
from pybluecurrent.relay.state import TransactionStore

logger = getLogger(__name__)

# Message types the relay knows. Any other type is logged once: the backend may offer something new.
_EXPECTED_MESSAGES = (
    "GRID_CURRENT",
    "GRID_STATUS",
    "HELLO",
    "CHARGE_POINTS",
    "ERROR",
    "STATUS_SET_PLUG_AND_CHARGE_CHARGE_CARD",
)


async def run(settings: Settings) -> None:
    """Run the relay until it is asked to stop, or until the backend connection is given up.

    The BlueCurrent connection outlives the MQTT one: a broker that goes away is reconnected to
    without logging in to BlueCurrent again, which the backend would eventually refuse. The store of
    published transactions outlives it too, so a broker outage does not republish them.
    """
    stopping = Event()
    client = BlueCurrentClient(username=settings.username, password=settings.password, api_token=settings.api_token)
    store = TransactionStore(
        settings.transaction_state_file, settings.transaction_lookback_days, settings.transaction_rescan_days
    )
    relay = _Relay(client, settings, store)  # one for every connection: a reconnect asks the backend nothing new
    failures = 0  # unexpected ones in a row
    previous_handlers = _stop_on_signals(stopping)
    try:
        async with client:
            while not stopping.is_set():
                started, wait = monotonic(), settings.mqtt_reconnect_interval
                try:
                    await _serve(relay, stopping)
                except MqttError as error:
                    logger.error("MQTT error: %s", error)
                except BlueCurrentException:
                    raise  # the client gave up on the backend
                except Exception:
                    # Unexpected, e.g. a missing field. Start over: exiting would cost a login. Its
                    # state goes too, in case that is what failed. Each start reads the backend, so
                    # wait longer each time it fails again soon, up to the settings interval.
                    failures = failures + 1 if monotonic() - started < settings.settings_interval else 1
                    wait = min(wait * 2 ** (failures - 1), settings.settings_interval)
                    logger.exception("The relay failed; starting over in %.0f s", wait)
                    relay = _Relay(client, settings, store)
                await _wait_for(stopping, wait)
    except Exception as error:
        # Login failed or the client gave up. Wait out the relogin window first, so a restart does
        # not log in again at once.
        logger.error("Giving up on the backend: %r", error)
        await _wait_for(stopping, client.reconnect_relogin_window)
        if not stopping.is_set():
            raise
    finally:
        store.save()
        for number, handler in previous_handlers.items():  # give them back, for a program that runs the relay itself
            get_running_loop().remove_signal_handler(number)  # this alone sets the default
            if handler is not None:  # None: not set from Python, so it cannot be set back
                signal(number, handler)
    logger.info("Stopped")


async def _serve(relay: "_Relay", stopping: Event) -> None:
    """Hold one MQTT connection and publish on it until the relay stops or the connection fails."""
    settings = relay.settings
    async with MqttClient(
        hostname=settings.mqtt_host,
        port=settings.mqtt_port,
        username=settings.mqtt_username,
        password=settings.mqtt_password,
        identifier=settings.mqtt_client_id,
        # Sent by the broker if the relay dies without a goodbye, so a retained "up" does not outlive
        # it. No timestamp: it would be the connect time.
        will=Will(
            settings.health_topic,
            dumps({"status": "down", "error": "lost"}),
            qos=settings.mqtt_qos,
            retain=True,
        ),
    ) as mqtt:
        logger.info("Connected to the broker at %s:%s", settings.mqtt_host, settings.mqtt_port)
        relay.mqtt = mqtt
        tasks = relay.start()
        last_word = "shutdown"
        try:
            await _until_stopped(tasks, stopping)
        except BaseException as error:
            last_word = type(error).__name__
            raise
        finally:
            await _stop_tasks(tasks)
            # Replace the retained "up", even after an MqttError: a timed-out publish raises one on
            # a live connection, whose clean close then cancels the Will. A broker that is really
            # gone cannot take it, but its Will says "down" then. 5 s leaves the rest of the grace
            # period for closing the connections.
            with suppress(MqttError):
                await relay.publish_health("down", error=last_word, timeout=5)


async def _stop_tasks(tasks: list[Task]) -> None:
    """Cancel the tasks and wait, cancelling again while any still runs.

    On Python 3.10, wait_for can drop a cancellation that lands as its awaited call completes.
    """
    for _ in range(4):
        pending = [task for task in tasks if not task.done()]
        if not pending:
            return
        for task in pending:
            task.cancel()
        await wait(pending, timeout=0.5)
    running = [task.get_name() for task in tasks if not task.done()]
    if running:
        logger.warning("Leaving with tasks still running: %s", ", ".join(running))


async def _until_stopped(tasks: list[Task], stopping: Event) -> None:
    """Return when the relay is asked to stop, or raise when a task ends — which is always a failure."""
    waiter = create_task(stopping.wait())
    try:
        done, _ = await wait([waiter, *tasks], return_when=FIRST_COMPLETED)
    finally:
        waiter.cancel()
        with suppress(CancelledError):
            await waiter
    for task in done - {waiter}:
        task.result()  # re-raises what ended it, e.g. the broker going away mid-publish
        raise RuntimeError(f"The {task.get_name()} task ended on its own")


class _Relay:
    """The publishing tasks, and the state they share. It outlives a broker connection, so a
    reconnect republishes what it knows instead of asking the backend again."""

    def __init__(self, client: BlueCurrentClient, settings: Settings, store: TransactionStore) -> None:
        self.client = client
        self.mqtt: MqttClient  # the connection of the moment, set by _serve
        self.settings = settings
        self.store = store
        # The charge points, as the settings loop last read them. The other tasks use these ids
        # rather than asking the backend again: every ask is a websocket request.
        self.charge_points: list[ChargePoint] = []
        self.evse_ids: list[str] = []
        self.settings_due = self.transactions_due = 0.0  # monotonic times of the next reads
        self.charge_points_known = Event()
        self.activity: dict[tuple[str, int], str] = {}
        self.statuses: dict[tuple[str, int], dict[str, Any]] = {}  # as last published, for the pushes to update
        self.grid: dict[str, dict[str, Any]] = {}
        self.health: dict[str, Any] = {"status": "down", "error": "starting"}
        self.poll_statuses = Event()
        self.refresh_settings = Event()
        self.sync_transactions = Event()
        self.unknown_messages: set[str] = set()
        self.allowed = allowed_commands(settings.allow_commands)
        self.answers: dict[str, tuple[float, dict[str, Any], dict[str, Any]]] = {}  # by id, for one delivered twice

    def start(self) -> list[Task]:
        tasks = [
            create_task(self._poll_statuses(), name="status poller"),
            create_task(self._poll_settings(), name="settings poller"),
            create_task(self._follow_updates(), name="live updates"),
            create_task(self._heartbeat(), name="heartbeat"),
            create_task(self._follow_commands(), name="command listener"),
        ]
        if self.settings.sync_transactions:
            tasks.append(create_task(self._sync_transactions(), name="transaction syncer"))
        return tasks

    async def publish(
        self, topic: str, payload: Mapping[str, Any], retain: bool = True, timeout: float | None = None
    ) -> None:
        logger.debug("Publishing to %s", topic)
        await self.mqtt.publish(
            topic, payload=encode(payload), qos=self.settings.mqtt_qos, retain=retain, timeout=timeout
        )

    async def publish_health(self, status: str, error: str | None = None, timeout: float | None = None) -> None:
        """Publish, and remember, the verdict on the backend connection."""
        self.health = {"status": status, **({"error": error} if error is not None else {})}
        await self.publish(self.settings.health_topic, self.health, timeout=timeout)

    async def _poll_statuses(self) -> None:
        """Publish the live status of every socket, and notice when one changes."""
        logger.info("Polling charge point status every %ss", self.settings.poll_interval)
        while True:
            started = monotonic()
            self.poll_statuses.clear()  # before reading, so a wake-up during the read is not lost
            statuses, failure = await self._read_statuses()
            for evse_id, status in statuses:
                # Both before the publish, so a push during it has the last word.
                self.statuses[(evse_id, status["socket_id"])] = dict(status)
                self._note_activity(evse_id, status)
                await self.publish(self.settings.status_topic(evse_id, status["socket_id"]), status)
            await self.publish_health("up" if failure is None else "down", error=failure)
            await _wait_for(self.poll_statuses, max(1.0, self.settings.poll_interval - (monotonic() - started)))
            await sleep(max(0.0, 1.0 - (monotonic() - started)))  # a wake-up too: at most one read a second

    async def _read_statuses(self) -> tuple[list[tuple[str, ChargePointStatus]], str | None]:
        """Read every socket of every charge point. Any exception, even an unexpected one such as an
        HTML maintenance page, becomes a health verdict instead of a raise."""
        if not self.client.connected:
            return [], "disconnected"  # say so now, not after a read has waited out the reconnect
        await _wait_for(self.charge_points_known, self.settings.poll_interval)
        if not self.charge_points_known.is_set():
            return [], "no charge points yet"
        statuses = []
        try:
            for evse_id in self.evse_ids:
                statuses += [(evse_id, status) for status in await self.client.get_charge_point_statuses(evse_id)]
        except Exception as error:
            logger.error("Could not read the charge points: %r", error)
            return statuses, type(error).__name__
        return statuses, None

    def _note_activity(self, evse_id: str, status: Mapping[str, Any]) -> None:
        """A socket that changed what it is doing may have finished a session, and its settings may differ."""
        key = (evse_id, status["socket_id"])
        activity = status["activity"]
        if self.activity.get(key, activity) != activity:
            logger.info("Charge point %s socket %s is now %s", evse_id, status["socket_id"], activity)
            self.refresh_settings.set()
            self.sync_transactions.set()
        self.activity[key] = activity

    async def _poll_settings(self) -> None:
        """Publish each charge point's settings, refreshed on a change and on a slow interval, and
        keep the charge point ids the other tasks use."""
        # After a reconnect: the broker may have lost the retained messages, as a restart without
        # persistence does. The backend is asked again only when a read is due.
        await self._publish_settings()
        for evse_id in self.evse_ids:
            if evse_id in self.grid:
                await self.publish(self.settings.grid_topic(evse_id), self.grid[evse_id])
        while True:
            await _wait_for(self.refresh_settings, self.settings_due - monotonic())
            self.refresh_settings.clear()  # before reading, so a change during the read is not lost
            try:
                await self._read_settings()
            except BaseException:
                self.refresh_settings.set()  # cut short by the broker: finish on the next connection
                raise
            # Until the first read succeeds the other tasks wait for it, so try again soon.
            interval = self.settings.settings_interval
            if not self.charge_points_known.is_set():
                interval = self.settings.poll_interval
            self.settings_due = monotonic() + interval
            await sleep(self.settings.poll_interval)  # at most one read a poll interval, however often asked

    async def _read_settings(self) -> None:
        try:
            self.charge_points = await self.client.get_charge_points()
        except Exception as error:
            logger.error("Could not read the charge point settings: %r", error)
            return
        self.evse_ids = [charge_point["evse_id"] for charge_point in self.charge_points]
        self.charge_points_known.set()
        await self._publish_settings()
        for evse_id in self.evse_ids:
            await self._fetch_grid(evse_id)

    async def _publish_settings(self) -> None:
        for charge_point in self.charge_points:
            await self.publish(self.settings.settings_topic(charge_point["evse_id"]), charge_point)

    async def _follow_updates(self) -> None:
        """Keep the grid status and the socket statuses current from the backend's pushes, between
        the full reads. The pushes can stop for hours without notice, so nothing depends on them.

        Reads the messages from the start, without waiting for anything: this is where the client
        giving up on the backend comes out, and that must end the relay.
        """
        async with aclosing(self.client.live_updates()) as updates:
            async for message in updates:
                name = message.get("object")
                if name == "GRID_CURRENT":
                    grid = self.grid.get(message.get("evse_id"))
                    if grid is not None:  # before the full fetch, which includes these values, skip it
                        grid.update({key: value for key, value in message.items() if key.startswith("grid_")})
                        await self.publish(self.settings.grid_topic(grid["evse_id"]), grid)
                elif name == "CH_STATUS":
                    await self._update_status(message)
                elif name and name not in _EXPECTED_MESSAGES and name not in self.unknown_messages:
                    self.unknown_messages.add(name)
                    logger.info("Received a message type the relay does not publish: %s", name)

    async def _update_status(self, message: dict[str, Any]) -> None:
        """Apply a status push to the socket's last polled status. Only the fields the poll knows are
        taken, so the topic keeps the shape of the poll. An empty field is skipped: the push sends
        the session's start and stop times as "", even while charging."""
        data = message.get("data") or {}
        key = (data.get("evse_id", message.get("evse_id")), data.get("socket_id", message.get("socket_id")))
        status = self.statuses.get(key)
        if status is None:
            return  # before the first poll, which publishes the full status
        status.update({field: value for field, value in data.items() if field in status and value != ""})
        if self.activity.get(key) != status["activity"]:
            self.poll_statuses.set()  # the push lacks the session's times: read them now
        self._note_activity(key[0], status)  # before the publish, so a poll meanwhile has the last word
        await self.publish(self.settings.status_topic(*key), status)

    async def _fetch_grid(self, evse_id: str) -> None:
        """Fetch the full grid status, of which the messages only update the actual currents."""
        try:
            grid = dict(await self.client.get_grid_status(evse_id))
        except Exception as error:
            logger.error("Could not read the grid status of %s: %r", evse_id, error)
            return
        grid["evse_id"] = evse_id  # the grid status names its own connection, not the charge point
        self.grid[evse_id] = grid
        await self.publish(self.settings.grid_topic(evse_id), grid)

    async def _sync_transactions(self) -> None:
        """Publish transactions that were not published before: on start, after every change, and on
        the settings interval — which retries a failed sync, and catches a session the backend lists
        only some time after it ended."""
        await self.charge_points_known.wait()
        while True:
            await _wait_for(self.sync_transactions, self.transactions_due - monotonic())
            self.sync_transactions.clear()  # before reading, so a change during the read is not lost
            try:
                for evse_id in self.evse_ids:
                    await self._sync_charge_point(evse_id)  # reports a backend failure itself
            except BaseException:
                self.sync_transactions.set()  # cut short by the broker: finish on the next connection
                raise
            finally:
                self.store.save()  # also when stopped halfway, or a restart publishes those again
            self.transactions_due = monotonic() + self.settings.settings_interval
            await sleep(self.settings.poll_interval)  # at most one sync a poll interval, however often asked

    async def _sync_charge_point(self, evse_id: str) -> None:
        published = 0
        try:
            async for transaction in self.client.iterate_transactions(
                evse_id=evse_id, newest_first=True, start_date=self.store.start_date(evse_id)
            ):
                transaction_id, ended_at = transaction["transaction_id"], transaction.get("end_time")
                if self.store.seen(evse_id, transaction_id):
                    continue
                if ended_at is None:
                    # Still going: it is published once it has ended. Logged, in case one never does.
                    logger.debug("Transaction %s of %s has not ended yet", transaction_id, evse_id)
                    continue
                await self.publish(self.settings.transactions_topic(evse_id), _with_duration(transaction), retain=False)
                self.store.add(evse_id, transaction_id, ended_at)
                published += 1
        except MqttError:
            raise  # the broker, not the backend
        except Exception as error:
            # One charge point that cannot be read (a former one, say) must not stop the others.
            logger.error("Could not read the transactions of %s: %r", evse_id, error)
        if published:
            logger.info("Published %s new transactions for %s", published, evse_id)

    async def _follow_commands(self) -> None:
        """Run each command from the command topic and publish its answer.

        One at a time, so two quick commands take effect in the order they were sent.
        """
        granted = await self.mqtt.subscribe(self.settings.command_topic, qos=self.settings.mqtt_qos)
        if 128 in granted:  # MQTT 3.1.1's code for a refused subscription; aiomqtt does not raise
            logger.error("The broker refused the subscription to %s: no command arrives", self.settings.command_topic)
        async for message in self.mqtt.messages:
            if message.retain:
                continue  # stored on the broker: stale, and it would run again on every reconnect
            answer = await run_command(self.client, message.payload, self.allowed, self.answers)
            logger.info("Command %s for %s: %s", answer["command"], answer["evse_id"], answer["status"])
            await self.publish(self.settings.ack_topic, answer, retain=False)
            self.poll_statuses.set()  # so the status topic catches up now, not a poll later
            if answer["status"] == "ok":
                self.refresh_settings.set()

    async def _heartbeat(self) -> None:
        """Repeat the last verdict, so a consumer can tell a living relay from a retained message."""
        while True:
            await sleep(self.settings.heartbeat_interval)
            await self.publish(self.settings.health_topic, self.health, retain=False)


def _with_duration(transaction: Mapping[str, Any]) -> dict[str, Any]:
    """The finished transaction with how long the session lasted, in seconds, when its start is known."""
    started_at = transaction.get("started_at")
    if started_at is None:
        return dict(transaction)
    # In UTC: two Dutch times on either side of a daylight-saving change are an hour off.
    return {**transaction, "duration": (to_utc(transaction["end_time"]) - to_utc(started_at)).total_seconds()}


def _stop_on_signals(stopping: Event) -> dict[Signals, Any]:
    """Stop on SIGTERM and SIGINT, and return the handlers they had. SIGTERM needs a handler: as PID 1
    in a container, the kernel drops a signal without one, and the relay is killed with a stale "up"
    retained."""

    def stop() -> None:
        logger.info("Stopping")
        stopping.set()

    previous = {number: getsignal(number) for number in (SIGINT, SIGTERM)}
    loop = get_running_loop()
    for number in previous:
        loop.add_signal_handler(number, stop)
        if getsignal(number) is previous[number]:  # the loop's own: another loop handler, not ours to give back
            previous[number] = None
    return previous


async def _wait_for(event: Event, seconds: float) -> None:
    """Wait for an event, giving up after ``seconds``.

    Suppresses asyncio's own TimeoutError, which on Python 3.10 is still a class of its own rather
    than the builtin one.
    """
    with suppress(AsyncTimeoutError):
        await wait_for(event.wait(), timeout=seconds)
