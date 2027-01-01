"""Interpret Docker Compose selection as a hint, never as a reachability check."""
from __future__ import annotations

import os
import socket
import stat
from collections.abc import Mapping
from urllib.parse import urlsplit


HISTORY_OFF_DETAIL = "History is off (not listed in COMPOSE_PROFILES)."


def kubernetes_runtime(environ: Mapping[str, str] = os.environ) -> bool:
    override = environ.get("ADMIN_RUNTIME", "").strip().lower()
    in_cluster = bool(environ.get("KUBERNETES_SERVICE_HOST", "").strip())
    return override == "kubernetes" or (in_cluster and override != "docker")


def mode_without_fs_group(metadata: os.stat_result) -> int:
    """The permissions, less what Kubernetes adds for the pod's fsGroup each time a volume is mounted."""
    mode = stat.S_IMODE(metadata.st_mode)
    if kubernetes_runtime() and metadata.st_gid in {os.getegid(), *os.getgroups()}:
        mode &= ~(stat.S_ISGID | stat.S_IRWXG)
    return mode


def owner_for_new_file(metadata: os.stat_result) -> tuple[int, int]:
    """Who gets a file that replaces or joins this one.

    A Kubernetes volume belongs to root, and a pod without root can't give files away. The group is enough there.
    """
    if kubernetes_runtime() and os.geteuid() != 0:
        return os.geteuid(), metadata.st_gid
    return metadata.st_uid, metadata.st_gid


def profile_selected(name: str, service_url: str) -> bool | None:
    profiles = os.environ.get("COMPOSE_PROFILES")
    try:
        host = urlsplit(service_url).hostname
    except ValueError:
        return None
    if profiles is None or host != f"enclosure-{name}":
        return None  # Older Compose files, standalone services and external URLs.
    names = {value.strip() for value in profiles.split(",")}
    return name in names or "*" in names


def history_profile_off(service_url: str, reason: object) -> bool:
    return (isinstance(reason, socket.gaierror) and reason.errno == socket.EAI_NONAME
            and profile_selected("history", service_url) is False)
