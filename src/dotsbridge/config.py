"""Configuration loaded from TOML. Secrets are never stored in the file: only the
names of environment variables (or files) that hold them."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(ValueError):
    pass


def secret(name: str | None) -> str | None:
    """Resolve a secret from $NAME, or from the file at $NAME_FILE (Docker secrets)."""
    if not name:
        return None
    if os.environ.get(name):
        return os.environ[name]
    path = os.environ.get(name + "_FILE")
    if path and Path(path).is_file():
        return Path(path).read_text().strip()
    return None


@dataclass
class BridgeConfig:
    database: str = "data/dotsbridge.sqlite3"
    backend: str = "mock"  # mock | gmail | slack
    job_timeout_seconds: int = 1800
    max_attempts: int = 5
    retry_base_seconds: float = 5.0
    retry_max_seconds: float = 600.0
    max_body_chars: int = 4000
    rate_limit_per_hour: int = 20
    max_open_jobs_per_sender: int = 3
    kill_switch_file: str = "data/KILL"
    retention_hours: int = 72
    poll_seconds: float = 15.0


@dataclass
class OwnerConfig:
    matrix_ids: list[str] = field(default_factory=list)
    notify_protocol: str = "matrix"
    notify_conversation: str = ""  # room for approval prompts; defaults to the owner's latest DM


@dataclass
class MatrixConfig:
    homeserver: str = ""
    user_id: str = ""
    device_id: str = "DOTSBRIDGE"
    access_token_env: str = "DOTSBRIDGE_MATRIX_TOKEN"
    e2ee: bool = False
    store_path: str = "data/matrix-store"
    store_key_env: str = "DOTSBRIDGE_MATRIX_STORE_KEY"


@dataclass
class GmailConfig:
    owner_address: str = ""
    dot_address: str = ""
    mode: str = "draft"  # draft (owner presses Send) | send
    client_id_env: str = "DOTSBRIDGE_GMAIL_CLIENT_ID"
    client_secret_env: str = "DOTSBRIDGE_GMAIL_CLIENT_SECRET"
    refresh_token_env: str = "DOTSBRIDGE_GMAIL_REFRESH_TOKEN"
    subject_prefix: str = "[DotsBridge]"
    dot_auth_domain: str = ""  # DKIM/DMARC domain of the Dot; defaults to the dot_address domain
    api_base: str = "https://gmail.googleapis.com"
    token_url: str = "https://oauth2.googleapis.com/token"


@dataclass
class SlackConfig:
    user_token_env: str = "DOTSBRIDGE_SLACK_USER_TOKEN"
    owner_user_id: str = ""
    dot_user_id: str = ""  # the Dot's Slack member ID (U...) or bot user
    dot_bot_id: str = ""  # optional B... ID
    api_base: str = "https://slack.com/api"


@dataclass
class ActivityPubConfig:
    enabled: bool = False
    domain: str = ""
    username: str = "dot"
    display_name: str = "DotsBridge (AI assistant)"
    listen_host: str = "127.0.0.1"
    listen_port: int = 8080
    private_key_env: str = "DOTSBRIDGE_AP_PRIVATE_KEY"
    private_key_file: str = "data/ap-key.pem"
    auto_accept_follows: bool = True
    allow_private_networks: bool = False  # tests only; never in production
    scheme: str = "https"
    signature_max_skew_seconds: int = 300
    max_body_bytes: int = 256_000


@dataclass
class Config:
    bridge: BridgeConfig = field(default_factory=BridgeConfig)
    owner: OwnerConfig = field(default_factory=OwnerConfig)
    matrix: MatrixConfig = field(default_factory=MatrixConfig)
    gmail: GmailConfig = field(default_factory=GmailConfig)
    slack: SlackConfig = field(default_factory=SlackConfig)
    activitypub: ActivityPubConfig = field(default_factory=ActivityPubConfig)

    @classmethod
    def load(cls, path: str | Path) -> "Config":
        with open(path, "rb") as f:
            raw = tomllib.load(f)
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, raw: dict) -> "Config":
        cfg = cls()
        for section, value in raw.items():
            target = getattr(cfg, section, None)
            if target is None or not isinstance(value, dict):
                raise ConfigError(f"unknown config section [{section}]")
            for k, v in value.items():
                if not hasattr(target, k):
                    raise ConfigError(f"unknown key {section}.{k}")
                if any(w in k for w in ("token", "secret", "password")) and not k.endswith("_env"):
                    raise ConfigError(f"{section}.{k}: put secrets in environment variables, not config")
                setattr(target, k, v)
        cfg.validate()
        return cfg

    def validate(self) -> None:
        for mxid in self.owner.matrix_ids:
            if not (mxid.startswith("@") and ":" in mxid):
                raise ConfigError(f"owner.matrix_ids: {mxid!r} is not a full Matrix user ID")
        if self.bridge.backend not in ("mock", "gmail", "slack"):
            raise ConfigError("bridge.backend must be mock, gmail or slack")
        if self.gmail.mode not in ("draft", "send"):
            raise ConfigError("gmail.mode must be draft or send")
