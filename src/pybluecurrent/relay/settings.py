"""Everything the relay is configured with, in one place."""

from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    """The relay's configuration, as the command line and the environment supply it."""

    username: str | None = None
    password: str | None = field(default=None, repr=False)  # the secrets stay out of logs and tracebacks
    api_token: str | None = field(default=None, repr=False)
    mqtt_host: str = "localhost"
    mqtt_port: int = 1883
    mqtt_username: str | None = None
    mqtt_password: str | None = field(default=None, repr=False)
    mqtt_client_id: str = "pybluecurrent-relay"
    mqtt_qos: int = 1
    topic_prefix: str = "bluecurrent"
    poll_interval: float = 30.0
    settings_interval: float = 3600.0
    sync_transactions: bool = False
    transaction_lookback_days: int = 28
    transaction_rescan_days: int = 2
    transaction_state_file: Path | None = None
    allow_commands: str = ""  # comma-separated: the opt-in commands that may run

    # Not on the command line.
    heartbeat_interval: float = 60.0
    mqtt_reconnect_interval: float = 30.0

    def status_topic(self, evse_id: str, socket_id: int) -> str:
        return f"{self.topic_prefix}/{evse_id}/{socket_id}/status"

    def settings_topic(self, evse_id: str) -> str:
        return f"{self.topic_prefix}/{evse_id}/settings"

    def grid_topic(self, evse_id: str) -> str:
        return f"{self.topic_prefix}/{evse_id}/grid"

    def transactions_topic(self, evse_id: str) -> str:
        return f"{self.topic_prefix}/{evse_id}/transactions"

    @property
    def health_topic(self) -> str:
        return f"{self.topic_prefix}/backend_health"

    @property
    def command_topic(self) -> str:
        return f"{self.topic_prefix}/command"

    @property
    def ack_topic(self) -> str:
        return f"{self.topic_prefix}/command/ack"
