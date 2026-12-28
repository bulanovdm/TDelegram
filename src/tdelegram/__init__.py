"""TDelegram: a full-featured Telegram client library + CLI backed by TDLib."""

from tdelegram.client import TelegramClient
from tdelegram.config import ClientConfig
from tdelegram.errors import (
    AuthError,
    FloodWait,
    InvalidRequest,
    NotFoundError,
    TelegramError,
    TelegramPermissionError,
    TransportError,
)

__all__ = [
    "TelegramClient",
    "ClientConfig",
    "TelegramError",
    "AuthError",
    "TelegramPermissionError",
    "NotFoundError",
    "InvalidRequest",
    "FloodWait",
    "TransportError",
]


def _installed_version() -> str:
    # pyproject.toml is the only place the version is written. A second copy
    # here had to be bumped by hand and nothing checked that it was, so a
    # release that bumped only pyproject.toml would have reported the version
    # before it. Reinstall after a bump for a dev checkout to see it.
    from importlib import metadata as _metadata

    try:
        return _metadata.version("tdelegram")
    except _metadata.PackageNotFoundError:
        # Imported from a source tree that was never installed.
        return "0+unknown"


def __getattr__(name: str) -> str:
    if name == "__version__":
        value = _installed_version()
        globals()["__version__"] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
