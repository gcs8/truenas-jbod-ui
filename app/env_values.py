"""How a ``.env`` value is read, for the main UI, Admin, History and both backup jobs.

The rules a person sees are in wiki/Advanced-Configuration.md ("How .env values
are read"). Messages here name the setting and what it allows, never its value.
"""

from __future__ import annotations

import json
import logging
import os
import types
from typing import Any, Literal, Union, get_args, get_origin

from app.config_errors import ConfigurationError

logger = logging.getLogger(__name__)

# TRACE is uvicorn's name for level 5. Admin and History always took it, because
# uvicorn registers it before it loads them.
LOG_LEVELS = ("NOTSET", "TRACE", "DEBUG", "INFO", "WARN", "WARNING", "ERROR", "FATAL", "CRITICAL")
DEFAULT_APP_GID = 10001
_warned: set[str] = set()


def env_is_set(env_name: str) -> bool:
    """True when the variable exists and is not blank. ``KEY=`` counts as unset."""
    value = os.getenv(env_name)
    return value is not None and value.strip() != ""


def annotation_is_text(annotation: Any) -> bool:
    """True when a field accepts plain text, so its ``.env`` value must stay a string."""
    if annotation is str:
        return True
    origin = get_origin(annotation)
    if origin is Literal:
        return all(isinstance(choice, str) for choice in get_args(annotation))
    if origin is Union or origin is types.UnionType:
        return any(
            annotation_is_text(member) for member in get_args(annotation) if member is not type(None)
        )
    return False


def env_text(env_name: str, default: str) -> str:
    return (os.getenv(env_name) or "").strip() or default


def parse_env_scalar(raw: str) -> Any:
    """The value of a setting that isn't text: a switch, a number or JSON."""
    value = raw.strip()
    lowered = value.lower()
    if lowered in {"true", "false"}:
        return lowered == "true"
    if lowered in {"none", "null"}:
        return None
    for parse in (int, json.loads):
        try:
            return parse(value)
        except ValueError:
            continue
    return value


def warn_once(message: str) -> None:
    """For a value that has always been accepted, so it can't become an error."""
    if message not in _warned:
        _warned.add(message)
        logger.warning("%s", message)


def env_switch(env_name: str, *, default: bool) -> bool:
    """A switch that never stopped a service: another word counts as ``default``, with a warning."""
    word = env_text(env_name, "").lower()
    if word in {"1", "true", "yes", "on"}:
        return True
    if word in {"0", "false", "no", "off"}:
        return False
    if word:
        warn_once(f"{env_name} in .env must be true or false. It counts as {str(default).lower()} until you fix it.")
    return default


def env_whole_number(env_name: str, default: int | None = None) -> int | None:
    """A whole number, or ``default`` when the setting is absent or blank."""
    if not env_is_set(env_name):
        return default
    try:
        return int(os.environ[env_name])
    except ValueError:
        raise ConfigurationError([f"{env_name} in .env must be a whole number."]) from None


def env_log_level() -> str:
    """``APP_LOG_LEVEL`` for the services that don't read ``app.log_level`` from config.yaml."""
    level = env_text("APP_LOG_LEVEL", "INFO").upper()
    if level not in LOG_LEVELS:
        raise ConfigurationError([f"APP_LOG_LEVEL in .env must be one of {', '.join(LOG_LEVELS)}."])
    return level
