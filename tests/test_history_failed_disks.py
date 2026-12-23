"""A failed disk that cannot be read stays failed, also after History restarts (#2063)."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

from prometheus_client import REGISTRY

from app.metrics import set_history_collection_status
from history_service import main as history_main
from history_service.collector import HistoryCollector
from history_service.config import HistorySettings
from history_service.diagnostics import HistorySourceError
from history_service.failed_disks import SMART_FAILURE_STATUSES, SMART_HEALTHY_STATUSES, FailedDiskMemory, old_failures_notice
from history_service.store import HistoryStore

PLATFORMS = ("core", "scale", "linux", "quantastor", "esxi", "ipmi")
START = datetime(2030, 1, 1, tzinfo=timezone.utc)
FIRST_READ = "2030-01-01 00:05:00 UTC"
OLD = f"1 failed disk has not been read again. This view keeps the result read at {FIRST_READ}."

A = {"serial": "SANITIZED-A", "model": "SYN-1", "gptid": "syn-a", "persistent_id_label": "GPTID", "logical_unit_id": "syn-lun-a"}
B = {"serial": "SANITIZED-B", "model": "SYN-1", "gptid": "syn-b", "persistent_id_label": "GPTID", "logical_unit_id": "syn-lun-b"}
C = {"serial": "SANITIZED-C", "model": "SYN-1", "gptid": "syn-c", "persistent_id_label": "GPTID", "logical_unit_id": "syn-lun-c"}
D = {"serial": "SANITIZED-D", "model": "SYN-1", "gptid": "syn-d", "persistent_id_label": "GPTID", "logical_unit_id": "syn-lun-d"}
UNREAD = {"present": False, "presence_known": False, "state": "unknown"}
EMPTY = {"present": False, "state": "empty"}
NO_NAME = {"present": True, "state": "unknown"}
Disk = dict[str, Any]
Shelves = dict[str, dict[int, Disk] | None]


def view(*disks: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """One storage view of the system ``s``, with a place for each disk."""
    slots = [{"slot_index": place, "occupied": disk.get("present", True), **disk} for place, disk in enumerate(disks)]
    return {"s": [{"id": "v", "label": "View", "source": "inventory_binding", "slots": slots}]}


# How a disk answers SMART: a health word and the predictive error count, or None for no answer.
def bad(disk: Disk) -> Disk:
    return {**disk, "smart": ("FAILED", 0)}


def good(disk: Disk) -> Disk:
    return {**disk, "smart": ("PASSED", 0)}


def mute(disk: Disk) -> Disk:
    return {**disk, "smart": None}


def says(disk: Disk, word: str | None, errors: int | None = None) -> Disk:
    return {**disk, "smart": (word, errors)}


def s1(*bays: Disk, **more: Any) -> dict[str, Any]:
    """The system ``s`` with the shelf ``s1``. A shelf called ``view`` is a storage view."""
    return {"s": {"s1": list(bays), **more}}


SERIAL_B = {"serial": "SANITIZED-B"}
WEAK = {"serial": "SANITIZED-B", "model": "SYN-1"}
ATA = {**WEAK, "gptid": "ata-SYN-1_SANITIZED-B", "persistent_id_label": "Disk ID"}
WWN = {**WEAK, "gptid": "0x50000000000000b1"}  # Linux, without a label.
SERIAL_LUN = {**WEAK, "gptid": "SANITIZED-B_syn", "persistent_id_label": "Serial/LUN ID"}
P1, P2 = {"serial": "SYNTH-BAD-01"}, {"serial": "SYNTH-GOOD-02"}
PORT_1, PORT_2 = {"serial": "SYN-P", "sas_address": "syn-port-1"}, {"serial": "SYN-P", "sas_address": "syn-port-2"}
DUP = {"serial": "DUP-0000", "model": "SYN-1"}
DUP_ATA = {**DUP, "gptid": "ata-SYN-1_DUP-0000", "persistent_id_label": "Disk ID"}
DUP_1 = {**DUP, "logical_unit_id": "syn-lun-1", "gptid": "syn-1", "persistent_id_label": "GPTID"}
DUP_2 = {**DUP, "logical_unit_id": "syn-lun-2", "gptid": "syn-2", "persistent_id_label": "GPTID"}
NONAME: Disk = {}
OFF = None
gA, bB, gC, gD = good(A), bad(B), good(C), good(D)

# Name, and each pass with the number of failed disks and how many of them are old. A third
# item is the answer of the last pass after a restart, if that is another one.
TABLE: tuple[tuple[str, list[tuple[dict[str, Any], tuple[int, int]]], *tuple[tuple[int, int], ...]], ...] = (
    ("dup, own LUNs", [
        (s1(bad(DUP_1), bad(DUP_2)), (2, 0)),
        (s1(UNREAD, good(DUP_2)), (1, 1)),
        (s1(EMPTY, good(DUP_2)), (0, 0)),
    ]),
    ("dup, serial+model", [
        (s1(bad(DUP), bad(DUP)), (2, 0)),
        (s1(UNREAD, good(DUP)), (1, 1)),
        (s1(EMPTY, good(DUP)), (0, 0)),
    ]),
    ("new shelf ID, serial only", [
        (s1(gA, bad(SERIAL_B), gC), (1, 0)),
        ({"s": {"s2": [gA, bad(SERIAL_B), gC]}}, (1, 0)),
        ({"s": {"s3": [gA, bad(SERIAL_B), gC]}}, (1, 0)),
    ]),
    ("new shelf ID, all IDs, often", [
        (s1(gA, bB, gC), (1, 0)),
        ({"s": {"s2": [gA, bB, gC]}}, (1, 0)),
        ({"s": {"s3": [gA, bB, gC]}}, (1, 0)),
        ({"s": {"s4": [gA, bB, gC]}}, (1, 0)),
        (s1(gA, bB, gC), (1, 0)),
    ]),
    ("two ports, serial+SAS", [
        (s1(bad(PORT_1), bad(PORT_2)), (2, 0)),
        (s1(UNREAD, good(PORT_2)), (1, 1)),
    ]),
    ("two bays, one empty", [
        (s1(gA, bB, s2=[gC, bB]), (1, 0)),
        (s1(gA, EMPTY, s2=[gC, UNREAD]), (1, 1)),
    ]),
    ("two bays, one replaced", [
        (s1(gA, bB, s2=[gC, bB]), (1, 0)),
        (s1(gA, gD, s2=[gC, UNREAD]), (1, 1)),
    ]),
    ("two systems, one empty", [
        ({**s1(gA, bB), "t": {"t1": [gC, bB]}}, (1, 0)),
        ({**s1(gA, EMPTY), "t": {"t1": [gC, UNREAD]}}, (1, 1)),
    ]),
    ("two systems, one replaced", [
        ({**s1(gA, bB), "t": {"t1": [gC, bB]}}, (1, 0)),
        ({**s1(gA, gD), "t": {"t1": [gC, UNREAD]}}, (1, 1)),
    ]),
    ("bay and view, bay empty, view unread", [
        (s1(gA, bB, view=[bB]), (1, 0)),
        (s1(gA, EMPTY, view=[UNREAD]), (0, 0)),
    ]),
    ("bay and view, bay replaced, view unread", [
        (s1(gA, bB, view=[bB]), (1, 0)),
        (s1(gA, gD, view=[UNREAD]), (0, 0)),
    ]),
    ("moved, then only predictive", [
        (s1(gA, bB, s2=[gC, EMPTY]), (1, 0)),
        (s1(gA, UNREAD, s2=[gC, says(B, None, 3)]), (1, 0)),
        (s1(gA, EMPTY, s2=[gC, UNREAD]), (1, 1)),
        (s1(gA, EMPTY, s2=[gC, says(B, None, 0)]), (1, 1)),
        (s1(gA, EMPTY, s2=[gC, good(B)]), (0, 0)),
    ]),
    ("count 0 here, FAILED there", [
        ({**s1(gA, says(B, None, 3)), "t": {"t1": [bB]}}, (1, 0)),
        ({**s1(gA, says(B, None, 0)), "t": OFF}, (1, 1)),
    ]),
    ("bay not listed here, other system silent", [
        ({**s1(gA, bB), "t": {"t1": [bB]}}, (1, 0)),
        ({**s1(gA), "t": OFF}, (1, 1)),
        ({**s1(gA), "t": {"t1": [EMPTY]}}, (0, 0)),
    ]),
    ("bay and view, ata link", [
        (s1(gA, bad(ATA), view=[bad(ATA)]), (1, 0)),
        (s1(gA, UNREAD, view=[bad(ATA)]), (1, 0)),
        (s1(gA, UNREAD, view=[UNREAD]), (1, 1)),
        (s1(gA, UNREAD, view=[good(ATA)]), (0, 0)),
    ]),
    ("bay and view, bare WWN", [
        (s1(gA, bad(WWN), view=[bad(WWN)]), (1, 0)),
        (s1(gA, UNREAD, view=[bad(WWN)]), (1, 0)),
        (s1(gA, UNREAD, view=[UNREAD]), (1, 1)),
        (s1(gA, UNREAD, view=[good(WWN)]), (0, 0)),
    ]),
    ("bay and view, serial+model", [
        (s1(gA, bad(WEAK), view=[bad(WEAK)]), (1, 0)),
        (s1(gA, UNREAD, view=[bad(WEAK)]), (1, 0)),
        (s1(gA, UNREAD, view=[UNREAD]), (1, 1)),
        (s1(gA, UNREAD, view=[good(WEAK)]), (0, 0)),
    ]),
    ("bay and view, Serial/LUN ID", [
        (s1(gA, bad(SERIAL_LUN), view=[bad(SERIAL_LUN)]), (1, 0)),
        (s1(gA, UNREAD, view=[bad(SERIAL_LUN)]), (1, 0)),
        (s1(gA, UNREAD, view=[UNREAD]), (1, 1)),
        (s1(gA, UNREAD, view=[good(SERIAL_LUN)]), (0, 0)),
    ]),
    ("bay and view, serial in LUN", [
        (s1(gA, bad({**WEAK, "logical_unit_id": "syn-SANITIZED-B"}), view=[bad({**WEAK, "logical_unit_id": "syn-SANITIZED-B"})]), (1, 0)),
        (s1(gA, UNREAD, view=[bad({**WEAK, "logical_unit_id": "syn-SANITIZED-B"})]), (1, 0)),
        (s1(gA, UNREAD, view=[UNREAD]), (1, 1)),
        (s1(gA, UNREAD, view=[good({**WEAK, "logical_unit_id": "syn-SANITIZED-B"})]), (0, 0)),
    ]),
    ("view, dup ata, one unread", [
        (s1(gC, view=[bad(DUP_ATA), good(DUP_ATA)]), (1, 0)),
        (s1(gC, view=[UNREAD, good(DUP_ATA)]), (1, 1)),
    ], (0, 0)),
    ("view, dup ata, one unnamed", [
        (s1(gC, view=[bad(DUP_ATA), good(DUP_ATA)]), (1, 0)),
        (s1(gC, view=[mute(NONAME), good(DUP_ATA)]), (1, 1)),
    ], (0, 0)),
    ("view, dup bare, one unread", [
        (s1(gC, view=[bad({"serial": "DUP-0000", "model": "SYN-1", "gptid": "DUP-0000"}), good({"serial": "DUP-0000", "model": "SYN-1", "gptid": "DUP-0000"})]), (1, 0)),
        (s1(gC, view=[UNREAD, good({"serial": "DUP-0000", "model": "SYN-1", "gptid": "DUP-0000"})]), (1, 1)),
    ], (0, 0)),
    ("view, dup bare, one unnamed", [
        (s1(gC, view=[bad({"serial": "DUP-0000", "model": "SYN-1", "gptid": "DUP-0000"}), good({"serial": "DUP-0000", "model": "SYN-1", "gptid": "DUP-0000"})]), (1, 0)),
        (s1(gC, view=[mute(NONAME), good({"serial": "DUP-0000", "model": "SYN-1", "gptid": "DUP-0000"})]), (1, 1)),
    ], (0, 0)),
    ("view, dup ata, swapped", [
        (s1(gC, view=[bad(DUP_ATA), good(DUP_ATA)]), (1, 0)),
        (s1(gC, view=[good(DUP_ATA), mute(DUP_ATA)]), (1, 1)),
    ], (0, 0)),
    ("view, dup serial+model, swapped", [
        (s1(gC, view=[bad(DUP), good(DUP)]), (1, 0)),
        (s1(gC, view=[good(DUP), mute(DUP)]), (1, 1)),
    ], (0, 0)),
    ("view, dup, both failed", [
        (s1(gC, view=[bad(DUP_ATA), bad(DUP_ATA)]), (1, 0)),
        (s1(gC, view=[UNREAD, bad(DUP_ATA)]), (1, 0)),
        (s1(gC, view=[UNREAD, good(DUP_ATA)]), (1, 1)),
    ], (0, 0)),
    ("view, serial+model up", [
        (s1(gC, view=[gA, bad(WEAK)]), (1, 0)),
        (s1(gC, view=[mute(WEAK), EMPTY]), (1, 1)),
        (s1(gC, view=[good(WEAK)]), (0, 0)),
    ]),
    ("view, serial+model down", [
        (s1(gC, view=[bad(WEAK), EMPTY]), (1, 0)),
        (s1(gC, view=[gA, mute(WEAK)]), (1, 1)),
        (s1(gC, view=[good(WEAK)]), (0, 0)),
    ]),
    ("view, serial+model swap", [
        (s1(gC, view=[gA, bad(WEAK)]), (1, 0)),
        (s1(gC, view=[mute(WEAK), gA]), (1, 1)),
        (s1(gC, view=[good(WEAK)]), (0, 0)),
    ]),
    ("view, serial+model new layout", [
        (s1(gC, view=[gA, bad(WEAK)]), (1, 0)),
        (s1(gC, view={1: gA, 2: mute(WEAK)}), (1, 1)),
        (s1(gC, view=[good(WEAK)]), (0, 0)),
    ]),
    ("view, no name, down", [
        (s1(gC, view=[bad(NONAME), EMPTY]), (1, 0)),
        (s1(gC, view=[gA, mute(NONAME)]), (1, 1)),
    ], (0, 0)),
    ("view, no name, moved and failed", [
        (s1(gC, view=[bad(NONAME), EMPTY]), (1, 0)),
        (s1(gC, view=[gA, bad(NONAME)]), (1, 0)),
        (s1(gC, view=[gA, good(NONAME)]), (0, 0)),
    ]),
    ("view, name lost, moved and failed", [
        (s1(gC, view=[gA, bB]), (1, 0)),
        (s1(gC, view=[bad(NONAME), EMPTY]), (1, 0)),
        (s1(gC, view=[mute(NONAME), EMPTY]), (1, 1)),
        (s1(gC, view=[good(B), EMPTY]), (0, 0)),
    ]),
    ("view, LUN, unread+empty", [
        (s1(gC, view=[gA, bB]), (1, 0)),
        (s1(gC, view=[UNREAD, EMPTY]), (1, 1)),
    ]),
    ("view, LUN, unnamed+other", [
        (s1(gC, view=[gA, bB]), (1, 0)),
        (s1(gC, view=[mute(NONAME), gD]), (1, 1)),
    ]),
    ("view, LUN, unnamed healthy+unread", [
        (s1(gC, view=[bB, EMPTY]), (1, 0)),
        (s1(gC, view=[good(NONAME), UNREAD]), (1, 1)),
    ]),
    ("view with a new ID", [
        (s1(gC, view=[bB]), (1, 0)),
        (s1(gC, view2=[mute(B)]), (1, 1)),
        (s1(gC, view2=[good(B)]), (0, 0)),
    ]),
    ("two hosts, one shelf, bare WWN", [
        ({**s1(bad(WWN)), "t": {"t1": [bad(WWN)]}}, (1, 0)),
        ({**s1(UNREAD), "t": {"t1": [good(WWN)]}}, (0, 0)),
    ]),
    ("swapped bays, LUN", [
        (s1(gA, bB), (1, 0)),
        (s1(mute(B), gA), (1, 1)),
        (s1(good(B), gA), (0, 0)),
    ]),
    ("swapped bays, serial+model", [
        (s1(gA, bad(WEAK)), (1, 0)),
        (s1(mute(WEAK), gA), (1, 1)),
        (s1(good(WEAK), gA), (0, 0)),
    ]),
    ("moved, LUN, old bay unread, healthy", [
        (s1(gA, bB, EMPTY), (1, 0)),
        (s1(gA, UNREAD, good(B)), (0, 0)),
    ]),
    ("moved, serial+model, old bay unread, healthy", [
        (s1(gA, bad(WEAK), EMPTY), (1, 0)),
        (s1(gA, UNREAD, good(WEAK)), (0, 0)),
    ]),
    ("moved, serial+model, no result, old bay unread", [
        (s1(gA, bad(WEAK), EMPTY), (1, 0)),
        (s1(gA, UNREAD, mute(WEAK)), (1, 1)),
        (s1(gA, UNREAD, EMPTY), (0, 0)),
    ]),
    ("moved to another system, LUN", [
        ({**s1(bB), "t": {"t1": [gC, EMPTY]}}, (1, 0)),
        ({**s1(UNREAD), "t": {"t1": [gC, good(B)]}}, (0, 0)),
    ]),
    ("moved to another system, serial+model", [
        ({**s1(bad(WEAK)), "t": {"t1": [gC, EMPTY]}}, (1, 0)),
        ({**s1(UNREAD), "t": {"t1": [gC, good(WEAK)]}}, (1, 1)),
        ({**s1(EMPTY), "t": {"t1": [gC, good(WEAK)]}}, (0, 0)),
    ]),
    ("moved to a system with only a view, then unread", [
        ({**s1(bB), "t": {"t1": [gC], "view": [EMPTY]}}, (1, 0)),
        ({**s1(UNREAD), "t": {"t1": [gC], "view": [mute(B)]}}, (1, 1)),
        ({**s1(EMPTY), "t": {"t1": [gC], "view": [UNREAD]}}, (1, 1)),
    ]),
    ("replaced, no result", [
        (s1(gA, bB), (1, 0)),
        (s1(gA, mute(D)), (0, 0)),
    ]),
    ("unnamed disk in the bay, no result", [
        (s1(gA, bB), (1, 0)),
        (s1(gA, mute(NONAME)), (1, 1)),
    ]),
    ("unnamed disk in the bay, healthy", [
        (s1(gA, bB), (1, 0)),
        (s1(gA, good(NONAME)), (0, 0)),
    ]),
    ("unnamed disk in the bay, failed", [
        (s1(gA, bB), (1, 0)),
        (s1(gA, bad(NONAME)), (1, 0)),
    ]),
    ("no name in a bay", [
        (s1(gA, bad(NONAME)), (1, 0)),
        (s1(gA, UNREAD), (1, 1)),
        (s1(gA, mute(NONAME)), (1, 1)),
        (s1(gA, bB), (1, 0)),
        (s1(gA, UNREAD, good(B)), (0, 0)),
    ]),
    ("pulled", [
        (s1(gA, bB), (1, 0)),
        (s1(gA, UNREAD), (1, 1)),
        (s1(gA, EMPTY), (0, 0)),
        (s1(gA, UNREAD), (0, 0)),
    ]),
    ("twin arrives", [
        (s1(bad(DUP), EMPTY), (1, 0)),
        (s1(mute(DUP), good(DUP)), (1, 1)),
        (s1(UNREAD, good(DUP)), (1, 1)),
        (s1(good(DUP), good(DUP)), (0, 0)),
    ]),
    ("twin unread when the disk fails", [
        (s1(good(DUP), good(DUP)), (0, 0)),
        (s1(bad(DUP), UNREAD), (1, 0)),
        (s1(UNREAD, good(DUP)), (1, 1)),
        (s1(EMPTY, good(DUP)), (0, 0)),
    ]),
    ("twin in a shelf that is silent when the disk fails", [
        (s1(good(DUP), s2=[good(DUP)]), (0, 0)),
        (s1(bad(DUP), s2=OFF), (1, 0)),
        (s1(UNREAD, s2=[good(DUP)]), (1, 1)),
    ]),
    ("dup in bays, listed in a view", [
        (s1(bad(DUP_ATA), good(DUP_ATA), view=[bad(DUP_ATA), good(DUP_ATA)]), (1, 0)),
        (s1(UNREAD, good(DUP_ATA), view=[good(DUP_ATA)]), (1, 1)),
    ]),
    ("shelf silent, back healthy", [
        (s1(gA, bB, s0=[gC]), (1, 0)),
        ({"s": {"s0": [gC], "s1": OFF}}, (1, 1)),
        (s1(gA, good(B), s0=[gC]), (0, 0)),
    ]),
    ("shelf not listed", [
        (s1(gA, bB, s0=[gC]), (1, 0)),
        ({"s": {"s0": [gC]}}, (1, 1)),
        ({"s": {"s0": [gC]}}, (1, 1)),
    ]),
    ("new shelf ID, unread, then failed", [
        (s1(gA, bB, gC), (1, 0)),
        ({"s": {"s2": [UNREAD, UNREAD, UNREAD]}}, (1, 1)),
        ({"s": {"s2": [gA, bB, gC]}}, (1, 0)),
    ]),
    ("new shelf ID, unread, then healthy", [
        (s1(gA, bB, gC), (1, 0)),
        ({"s": {"s2": [UNREAD, UNREAD, UNREAD]}}, (1, 1)),
        ({"s": {"s2": [gA, good(B), gC]}}, (0, 0)),
    ]),
    ("new shelf ID, unread, then pulled", [
        (s1(gA, bB, gC), (1, 0)),
        ({"s": {"s2": [UNREAD, UNREAD, UNREAD]}}, (1, 1)),
        ({"s": {"s2": [gA, EMPTY, gC]}}, (1, 1)),
    ]),
    ("new shelf ID, no name", [
        (s1(gA, bad(NONAME), gC), (1, 0)),
        ({"s": {"s2": [gA, bad(NONAME), gC]}}, (2, 1)),
    ]),
    ("shared shelf, other silent and pulled at once", [
        ({**s1(bB), "t": {"t1": [bB]}}, (1, 0)),
        ({**s1(EMPTY), "t": OFF}, (1, 1)),
        ({**s1(EMPTY), "t": {"t1": [EMPTY]}}, (0, 0)),
    ]),
    ("shared shelf, other silent, later pulled", [
        ({**s1(bB), "t": {"t1": [bB]}}, (1, 0)),
        ({**s1(bB), "t": OFF}, (1, 0)),
        ({**s1(EMPTY), "t": OFF}, (0, 0)),
    ]),
    ("shared shelf, healthy here, other silent", [
        ({**s1(bB), "t": {"t1": [bB]}}, (1, 0)),
        ({**s1(good(B)), "t": OFF}, (0, 0)),
    ]),
    ("system silent, then removed", [
        ({"o": {"o1": [gC]}, **s1(bB)}, (1, 0)),
        ({"o": {"o1": [gC]}, "s": OFF}, (1, 1)),
        ({"o": {"o1": [gC]}}, (0, 0)),
    ]),
    ("view only, pulled, all read", [
        (s1(gC, view=[gA, bB]), (1, 0)),
        (s1(gC, view=[gA, EMPTY]), (0, 0)),
    ]),
    ("view only, pulled, one shelf silent", [
        (s1(gC, s2=[gD], view=[gA, bB]), (1, 0)),
        (s1(gC, s2=OFF, view=[gA, EMPTY]), (1, 1)),
        (s1(gC, s2=[gD], view=[gA, EMPTY]), (0, 0)),
    ]),
    ("view only, replaced", [
        (s1(gC, view=[bB]), (1, 0)),
        (s1(gC, view=[UNREAD]), (1, 1)),
        (s1(gC, view=[gD]), (0, 0)),
    ]),
    ("view removed", [
        (s1(gC, view=[bB]), (1, 0)),
        (s1(gC), (0, 0)),
    ]),
    ("view place unnamed and failed", [
        (s1(gC, view=[bB]), (1, 0)),
        (s1(gC, view=[bad(NONAME)]), (1, 0)),
    ]),
    ("view of a disk whose bay is unread, then empty", [
        (s1(gA, bB), (1, 0)),
        (s1(gA, UNREAD, view=[mute(B)]), (1, 1)),
        (s1(gA, EMPTY, view=[UNREAD]), (0, 0)),
    ]),
    ("view still shows it, bay empty", [
        (s1(gA, bB, view=[bB]), (1, 0)),
        (s1(gA, EMPTY, view=[mute(B)]), (1, 1)),
        (s1(gA, EMPTY, view=[EMPTY]), (0, 0)),
    ]),
    ("failed, then STANDBY", [
        (s1(gA, bad(WEAK)), (1, 0)),
        (s1(gA, says(WEAK, "STANDBY")), (1, 1)),
        (s1(gA, says(WEAK, "STANDBY")), (1, 1)),
        (s1(gA, good(WEAK)), (0, 0)),
        (s1(gA, says(WEAK, "STANDBY")), (0, 0)),
    ]),
    ("failed, then SMART Disabled", [
        (s1(gA, bad(WEAK)), (1, 0)),
        (s1(gA, says(WEAK, "SMART Disabled")), (1, 1)),
        (s1(gA, says(WEAK, "SMART Disabled")), (1, 1)),
        (s1(gA, good(WEAK)), (0, 0)),
        (s1(gA, says(WEAK, "SMART Disabled")), (0, 0)),
    ]),
    ("failed, then N/A", [
        (s1(gA, bad(WEAK)), (1, 0)),
        (s1(gA, says(WEAK, "N/A")), (1, 1)),
        (s1(gA, says(WEAK, "N/A")), (1, 1)),
        (s1(gA, good(WEAK)), (0, 0)),
        (s1(gA, says(WEAK, "N/A")), (0, 0)),
    ]),
    ("failed, then UNKNOWN!", [
        (s1(gA, bad(WEAK)), (1, 0)),
        (s1(gA, says(WEAK, "UNKNOWN!")), (1, 1)),
        (s1(gA, says(WEAK, "UNKNOWN!")), (1, 1)),
        (s1(gA, good(WEAK)), (0, 0)),
        (s1(gA, says(WEAK, "UNKNOWN!")), (0, 0)),
    ]),
    ("failed, then Uncorrected read errors detected.", [
        (s1(gA, bad(WEAK)), (1, 0)),
        (s1(gA, says(WEAK, "Uncorrected read errors detected.")), (1, 1)),
        (s1(gA, says(WEAK, "Uncorrected read errors detected.")), (1, 1)),
        (s1(gA, good(WEAK)), (0, 0)),
        (s1(gA, says(WEAK, "Uncorrected read errors detected.")), (0, 0)),
    ]),
    ("failed, then UGood", [
        (s1(gA, bad(WEAK)), (1, 0)),
        (s1(gA, says(WEAK, "UGood")), (0, 0)),
    ]),
    ("failed, then GHS", [
        (s1(gA, bad(WEAK)), (1, 0)),
        (s1(gA, says(WEAK, "GHS")), (0, 0)),
    ]),
    ("failed, then DHS", [
        (s1(gA, bad(WEAK)), (1, 0)),
        (s1(gA, says(WEAK, "DHS")), (0, 0)),
    ]),
    ("failed, then PASSED", [
        (s1(gA, bad(WEAK)), (1, 0)),
        (s1(gA, says(WEAK, "PASSED")), (0, 0)),
    ]),
    ("always unclear", [
        (s1(says(WEAK, "STANDBY"), says(C, "N/A")), (0, 0)),
        (s1(says(WEAK, "STANDBY"), says(C, "N/A")), (0, 0)),
    ]),
    ("failed disk removed, the next one takes its number", [
        (s1(bad(P1), says(P2, "SMART Disabled")), (1, 0)),
        (s1(says(P2, "SMART Disabled")), (0, 0)),
        (s1(says(P2, "SMART Disabled")), (0, 0)),
    ]),
    ("disk before the failed one removed", [
        (s1(gA, bad(P1), says(P2, "STANDBY")), (1, 0)),
        (s1(says(P1, "STANDBY"), says(P2, "STANDBY")), (1, 1)),
        (s1(good(P1), says(P2, "STANDBY")), (0, 0)),
    ]),
    ("replaced, serial number only, unclear", [
        (s1(bad(P1)), (1, 0)),
        (s1(says(P2, "N/A")), (0, 0)),
    ]),
    ("replaced, serial number starts the same", [
        (s1(bad({"serial": "SN-1"})), (1, 0)),
        (s1(says({"serial": "SN-10"}, "N/A")), (0, 0)),
    ]),
    ("serial number cut, same LUN", [
        (s1(gA, bB), (1, 0)),
        (s1(gA, mute({**B, "serial": "SANITIZED-B00"})), (1, 1)),
    ]),
    ("failed while another bay is unread, then unclear", [
        (s1(good(P1), gC), (0, 0)),
        (s1(bad(P1), UNREAD), (1, 0)),
        (s1(says(P1, "STANDBY"), gC), (1, 1)),
    ]),
    ("failed while another shelf is silent, then unclear", [
        (s1(bad(P1), s2=OFF), (1, 0)),
        (s1(says(P1, "STANDBY"), s2=[gC]), (1, 1)),
    ]),
)


class Fleet:
    """A made-up fleet behind the real collector and database. ``restart`` is a new process."""

    def __init__(self, test: unittest.TestCase, platform: str = "linux") -> None:
        temp = tempfile.TemporaryDirectory()
        test.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = str(self.root / "history.db")
        self.platform = platform
        self.now = START
        # system -> shelf -> bay -> slot fields. A shelf that is None does not answer.
        self.systems: dict[str, Shelves] = {}
        self.views: dict[str, list[dict[str, Any]]] = {}
        self.failed = {"SANITIZED-B"}
        self.silent: set[str | None] = set()
        self.offline: set[str] = set()
        self.sources: dict[str, dict[str, Any]] = {}
        self.restart()

    def restart(self) -> None:
        self.store = HistoryStore(self.path)
        self.history = HistoryCollector(HistorySettings(
            sqlite_path=self.path, backup_dir=str(self.root / "backups"), long_term_backup_dir=None,
            startup_grace_seconds=0,
        ), self.store)
        self.history._fetch_json_sync = self.reply  # type: ignore[method-assign]

    def slots(self, system: str, shelf: str) -> list[dict[str, Any]]:
        return [{"slot": slot, "present": True, "state": "healthy", **bay}
                for slot, bay in (self.systems[system][shelf] or {}).items()]

    def reply(self, path: str, params: dict, method: str, body: bytes | None, headers: dict, timeout: int) -> dict:
        system = params.get("system_id") or next(iter(self.systems))
        if system in self.offline:
            raise HistorySourceError.unreachable("Synthetic host does not answer")
        shelves = self.systems[system]
        shelf = params.get("enclosure_id") or next(iter(shelves), None)
        if path == "/api/inventory":
            if shelf is not None and shelves[shelf] is None:
                raise HistorySourceError.unreachable("Synthetic shelf does not answer")
            over_ssh = self.platform in ("linux", "esxi")
            return {
                "systems": [{"id": name} for name in self.systems], "selected_system_id": system,
                "selected_system_platform": self.platform, "selected_enclosure_id": shelf,
                "enclosures": [{"id": name} for name in shelves],
                "sources": self.sources.get(system) or {
                    "api": {"enabled": not over_ssh and self.platform != "ipmi", "ok": True},
                    "ssh": {"enabled": over_ssh, "ok": True, "required_ok": True},
                    "bmc": {"enabled": self.platform == "ipmi", "ok": True},
                },
                "slots": self.slots(system, shelf) if shelf else [],
            }
        if path == "/api/storage-views":
            return {"views": self.views.get(system, [])}
        if path.endswith("smart-batch"):
            wanted = json.loads(body or b"{}")["slots"]
            if "storage-views" in path:
                rows = {row["slot_index"]: row for view in self.views[system] for row in view["slots"]}
            else:
                rows = {row["slot"]: row for row in self.slots(system, shelf or "")}
            return {"summaries": [{"slot": slot, "summary": self.answer(rows[slot])} for slot in wanted]}
        raise AssertionError(path)

    def answer(self, slot: Disk) -> dict[str, Any]:
        if "smart" not in slot:
            return self.smart(slot.get("serial"))
        if slot["smart"] is None:
            return self.smart(None)
        status, errors = slot["smart"]
        return {"available": True, "temperature_c": 30, "smart_health_status": status, "predictive_errors": errors}

    def show(self, systems: dict[str, Any]) -> None:
        """Lay the fleet out as one pass of ``TABLE`` says."""
        self.offline = {system for system, shelves in systems.items() if shelves is OFF}
        self.systems, self.views = {}, {}
        for system, shelves in systems.items():
            self.systems[system] = {}
            for name, disks in (shelves or {}).items():
                bays = disks if isinstance(disks, dict) or disks is OFF else dict(enumerate(disks))
                if not name.startswith("view"):
                    self.systems[system][name] = bays
                    continue
                self.views.setdefault(system, []).append({
                    "id": name, "label": name, "source": "inventory_binding",
                    "slots": [{"slot_index": place, "occupied": disk.get("present", True), **disk} for place, disk in bays.items()],
                })

    def smart(self, serial: str | None) -> dict[str, Any]:
        if serial in self.silent or serial is None:
            return {"available": False, "unavailable_reason": "unavailable"}
        return {"available": True, "temperature_c": 30,
                "smart_health_status": "FAILED" if serial in self.failed else "PASSED"}

    def step(self, *, restart: bool = False, startup: bool = False) -> tuple[int, str | None]:
        """One pass: the number of failed disks and what /healthz says, None for OK."""
        if restart:
            self.restart()
        self.now += timedelta(minutes=5)
        with patch("history_service.collector.utcnow", return_value=self.now):
            try:
                asyncio.run(self.history.run_once(force_fast=True, include_due_intervals=False,
                                                  cached_root_only=startup))
            except HistorySourceError:
                pass
        return self.said()

    def said(self) -> tuple[int, str | None]:
        with (patch.object(history_main, "collector", self.history), patch.object(history_main, "store", self.store),
              patch.object(history_main, "startup_failure_reason", None)):
            health = json.loads(asyncio.run(history_main.healthz()).body)
        if health["status"] == "ok":
            assert health["detail"] is None
        return health["collector"]["last_smart_failure_evidence_disks"], health["detail"]


class FailedDiskTests(unittest.TestCase):
    def assert_old(self, said: tuple[int, str | None]) -> None:
        self.assertEqual(said[0], 1)
        self.assertIn(OLD, said[1] or "OK")

    def fleet(self, shelves: Shelves | None = None, platform: str = "linux", **systems: Shelves) -> Fleet:
        """Bay 1 of ``s1`` holds the failed disk B, which the first pass reads."""
        fleet = Fleet(self, platform)
        fleet.systems = {"s": shelves or {"s1": {0: A, 1: B, 2: C}}, **systems}
        self.assertEqual(fleet.step(), (1, None))
        return fleet

    def test_every_sequence_of_the_table(self) -> None:
        for platform in PLATFORMS:
            for name, passes, *after_a_restart in TABLE:
                for restart in (True, False) if platform == "core" else (True,):
                    with self.subTest(name, platform=platform, restart=restart):
                        fleet = Fleet(self, platform)
                        for number, (systems, expected) in enumerate(passes, 1):
                            fleet.show(systems)
                            count, detail = fleet.step(restart=restart)
                            old = fleet.history.last_smart_failure_unread_disks
                            if restart and after_a_restart and number == len(passes):
                                expected = after_a_restart[0]
                            self.assertEqual((count, old), expected, f"pass {number}")
                            self.assertEqual("been read again" in (detail or ""), old > 0)

    def test_not_reading_a_failed_disk_changes_nothing_on_any_platform(self) -> None:
        def bay(fleet: Fleet) -> None:
            fleet.systems["s"]["s1"][1] = UNREAD

        def present_without_an_answer(fleet: Fleet) -> None:
            fleet.silent = {"SANITIZED-B"}

        def present_without_its_serial(fleet: Fleet) -> None:
            fleet.systems["s"]["s1"][1] = NO_NAME

        def shelf(fleet: Fleet) -> None:
            fleet.systems["s"] = {"s0": {0: C}, "s1": None}

        def shelf_not_listed(fleet: Fleet) -> None:
            fleet.systems["s"] = {"s0": {0: C}}

        def host(fleet: Fleet) -> None:
            fleet.systems = {"other": {"o1": {0: C}}, "s": {"s1": {}}}
            fleet.offline = {"s"}

        def default_host(fleet: Fleet) -> None:
            fleet.offline = {"s"}

        for platform in PLATFORMS:
            for change in (bay, present_without_an_answer, present_without_its_serial, shelf, shelf_not_listed,
                           host, default_host):
                for restart in (True, False) if platform == "core" else (True,):
                    with self.subTest(platform=platform, unread=change.__name__, restart=restart):
                        fleet = self.fleet(platform=platform)
                        change(fleet)
                        self.assert_old(fleet.step(restart=restart, startup=restart))
                        self.assert_old(fleet.step())
                        self.assert_old(fleet.step(restart=restart))

    def test_a_reading_of_the_disk_or_its_bay_ends_the_failure(self) -> None:
        shelf = "s1"

        def healthy(fleet: Fleet) -> None:
            fleet.systems["s"][shelf][1] = B
            fleet.failed = set()

        def pulled(fleet: Fleet) -> None:
            fleet.systems["s"][shelf][1] = EMPTY

        def replaced(fleet: Fleet) -> None:
            fleet.systems["s"][shelf][1] = D

        def healthy_in_another_bay(fleet: Fleet) -> None:
            fleet.systems["s"][shelf][3] = B
            fleet.failed = set()

        def healthy_in_another_shelf(fleet: Fleet) -> None:
            fleet.systems["s"] = {"s2": {5: B}}
            fleet.failed = set()

        def healthy_in_another_system(fleet: Fleet) -> None:
            fleet.systems["t"] = {"t1": {5: {**B, "gptid": "other", "persistent_id_label": "WWN"}}}
            fleet.failed = set()

        def system_removed(fleet: Fleet) -> None:
            fleet.systems = {"t": {"t1": {0: C}}}

        for platform in PLATFORMS:
            for end in (healthy, pulled, replaced, healthy_in_another_bay, healthy_in_another_shelf,
                        healthy_in_another_system, system_removed):
                for restart in (True, False) if platform == "core" else (True,):
                    with self.subTest(platform=platform, end=end.__name__, restart=restart):
                        fleet = self.fleet(platform=platform)
                        fleet.systems["s"][shelf][1] = UNREAD
                        self.assert_old(fleet.step(restart=restart))
                        end(fleet)
                        self.assertEqual(fleet.step(restart=restart), (0, None))
                        # Nothing brings it back: not the unread bay, not a restart.
                        if "s" in fleet.systems:
                            fleet.systems["s"] = {"s0": {0: C}, "s1": {0: A, 1: UNREAD}}
                        self.assertEqual(fleet.step(restart=True), (0, None))

    def test_the_failed_disk_moved_and_still_failing_counts_once_where_it_is(self) -> None:
        fleet = self.fleet()
        fleet.systems["s"]["s1"][1] = UNREAD
        fleet.systems["t"] = {"t1": {5: {**B, "gptid": "other", "persistent_id_label": "WWN"}}}
        self.assertEqual(fleet.step(restart=True), (1, None))
        fleet.systems["t"]["t1"][5] = EMPTY
        self.assert_old(fleet.step())  # Its old bay was not read yet.
        fleet.systems["s"]["s1"][1] = EMPTY
        self.assertEqual(fleet.step(), (0, None))

    def test_a_disk_that_two_systems_share_counts_once_until_both_answer(self) -> None:
        for now_in_the_bay in (EMPTY, D, None):
            for read_again in (False, True):
                with self.subTest(now_in_the_bay, read_again=read_again):
                    fleet = self.fleet(t={"t1": {1: B}})
                    fleet.offline = {"t"}
                    if read_again:  # Here only. That is no reading for the other system.
                        self.assertEqual(fleet.step()[0], 1)
                    if now_in_the_bay is None:
                        del fleet.systems["s"]["s1"][1]
                    else:
                        fleet.systems["s"]["s1"][1] = now_in_the_bay
                    self.assert_old(fleet.step(restart=True))
                    fleet.offline = set()
                    fleet.systems["t"]["t1"][1] = EMPTY
                    self.assertEqual(fleet.step(), (0, None))

    def test_a_bay_never_answers_for_the_same_disk_in_another_place(self) -> None:
        """Failed in two places in one pass; then one bay is empty or replaced and the other place is unread."""
        for place in ("shelf", "system", "view"):
            for now_in_the_bay in (EMPTY, D):
                with self.subTest(place, now_in_the_bay=now_in_the_bay):
                    fleet = Fleet(self)
                    fleet.systems = {"s": {"s1": {0: A, 1: B}, "s2": {0: C}}, "t": {"t1": {0: C}}}
                    other = fleet.systems["s"]["s2"] if place == "shelf" else fleet.systems["t"]["t1"]
                    if place == "view":
                        fleet.views = view(B)
                    else:
                        other[5] = B
                    self.assertEqual(fleet.step(), (1, None))
                    fleet.systems["s"]["s1"][1] = now_in_the_bay
                    if place == "view":
                        fleet.views = view(UNREAD)
                    else:
                        other[5] = UNREAD
                    self.assert_old(fleet.step(restart=True))

    def test_what_smart_said_stays_with_the_disk_when_only_predictive_errors_follow(self) -> None:
        def answers(status: str | None, errors: int) -> Any:
            return patch.object(fleet, "smart", side_effect=lambda serial: {
                "available": True, "smart_health_status": status if serial == "SANITIZED-B" else "PASSED",
                "predictive_errors": errors if serial == "SANITIZED-B" else 0})

        # In its own bay it needs no strong identifier.
        fleet = self.fleet({"s1": {1: {"serial": "SANITIZED-B"}}})
        with answers(None, 3):
            self.assertEqual(fleet.step(), (1, None))
        with answers(None, 0):
            self.assertEqual(fleet.step()[0], 1)
        fleet = self.fleet({"s1": {0: A, 1: B}, "s2": {0: C}})
        fleet.systems["s"]["s1"][1], fleet.systems["s"]["s2"][5] = UNREAD, B
        with answers(None, 3):
            self.assertEqual(fleet.step(), (1, None))
        fleet.systems["s"]["s1"][1], fleet.systems["s"]["s2"][5] = EMPTY, UNREAD
        self.assertEqual(fleet.step(restart=True)[0], 1)
        fleet.systems["s"]["s2"][5] = B
        with answers(None, 0):
            self.assertEqual(fleet.step()[0], 1)
        with answers("PASSED", 0):
            self.assertEqual(fleet.step(), (0, None))

    def test_a_predictive_count_of_0_ends_no_result_of_another_system(self) -> None:
        """One system read only the count and the other one FAILED, on one shelf."""
        fleet = Fleet(self)
        padded = {**B, "serial": "SANITIZED-B0"}
        fleet.systems = {"s": {"s1": {1: B}}, "t": {"t1": {1: padded}}}

        def smart(serial: str | None) -> dict[str, Any]:
            said = "FAILED" if serial == "SANITIZED-B0" else None
            return {"available": True, "smart_health_status": said, "predictive_errors": errors}

        with patch.object(fleet, "smart", side_effect=smart):
            errors = 3
            self.assertEqual(fleet.step(), (1, None))
            fleet.offline, errors = {"t"}, 0
            self.assertEqual(fleet.step(restart=True)[0], 1)

    def test_a_bay_and_a_storage_view_of_one_system_count_one_disk_once(self) -> None:
        for name, ids, two_bays in (
            ("ata link", {"gptid": "ata-SYN-1_SANITIZED-B", "persistent_id_label": "Disk ID"}, 2),
            ("WWN without a label", {"gptid": "wwn-syn"}, 2),
            ("serial number only", {"gptid": "SANITIZED-B"}, 2),
            ("Serial/LUN ID", {"gptid": "SANITIZED-B_syn", "persistent_id_label": "Serial/LUN ID"}, 1),
            ("LUN with the serial number in it", {"logical_unit_id": "syn-SANITIZED-B"}, 1),
        ):
            with self.subTest(name):
                disk = {"serial": "SANITIZED-B", "model": "SYN-1", **ids}
                fleet = Fleet(self)
                fleet.systems, fleet.views = {"s": {"s1": {0: A, 1: disk}}}, view(disk)
                self.assertEqual(fleet.step(), (1, None))
                # The newest reading of the two counts, whichever place it came from.
                fleet.systems["s"]["s1"][1] = UNREAD
                self.assertEqual(fleet.step(restart=True), (1, None))
                fleet.systems["s"]["s1"][1], fleet.views = disk, view(UNREAD)
                self.assertEqual(fleet.step(), (1, None))
                # Two bays are two disks unless a strong identifier says they are one.
                fleet = Fleet(self)
                fleet.systems, fleet.views = {"s": {"s1": {0: disk, 1: disk}}}, view(disk, disk)
                self.assertEqual(fleet.step(), (two_bays, None))
        # A view of another system is another disk without that proof.
        fleet = Fleet(self)
        disk = {"serial": "SANITIZED-B", "gptid": "wwn-syn"}
        fleet.systems, fleet.views = {"s": {"s1": {0: A}}, "t": {"t1": {1: disk}}}, view(disk)
        self.assertEqual(fleet.step(), (2, None))

    def test_a_disk_that_moves_up_in_a_storage_view_stays_failed(self) -> None:
        """The places of a view follow the list of disks. Only the list says that a disk is gone."""
        for disk in (B, {"serial": "SANITIZED-B", "gptid": "SANITIZED-B"}):
            for after in (view(disk, EMPTY), view(disk, C)):
                with self.subTest(disk=disk, after=after):
                    fleet = Fleet(self)
                    fleet.systems, fleet.views = {"s": {"s1": {0: C}}}, view(A, disk)
                    self.assertEqual(fleet.step(), (1, None))
                    fleet.views, fleet.silent = after, {"SANITIZED-B"}
                    self.assert_old(fleet.step(restart=True))
                    fleet.failed, fleet.silent = set(), set()
                    self.assertEqual(fleet.step(), (0, None))
        for answered in (True, False):
            with self.subTest("not in the list any more", answered=answered):
                fleet = Fleet(self, "core")
                fleet.systems, fleet.views = {"s": {"s1": {0: C}}}, view(A, B)
                self.assertEqual(fleet.step(), (1, None))
                fleet.sources = {"s": {"api": {"enabled": True, "ok": True}, "ssh": {"enabled": True, "ok": answered}}}
                fleet.views = view(A, EMPTY)
                self.assertEqual(fleet.step(restart=True)[0], 0 if answered else 1)

    def test_a_sas_address_of_the_bay_says_nothing_about_the_disk(self) -> None:
        """A SATA disk shows its bay's address, so the next disk there has the same one."""
        for serial, count in ((None, 1), ("SANITIZED-B0", 1), ("SANITIZED-B", 0)):
            with self.subTest(serial):
                fleet = Fleet(self)
                bay = {"serial": "SANITIZED-B", "sas_address": "syn-bay"}
                fleet.systems = {"t": {"t1": {1: bay}}, "s": {"s1": {1: bay}}}
                self.assertEqual(fleet.step(), (1, None))
                fleet.offline = {"s"}
                fleet.systems["t"]["t1"][1] = {**bay, "serial": serial}
                healthy = {"available": True, "smart_health_status": "PASSED"}
                with patch.object(fleet, "smart", return_value=healthy):
                    self.assertEqual(fleet.step(restart=True)[0], count)

    def test_a_changed_enclosure_id_loses_nothing_until_the_bays_are_read(self) -> None:
        for bays, count in (({0: A, 1: B, 2: C}, 1), ({0: A, 1: EMPTY, 2: C}, 0),
                            ({0: A, 1: D, 2: C}, 0)):
            for restart in (False, True):
                with self.subTest(bays=bays, restart=restart):
                    fleet = self.fleet()
                    fleet.systems["s"] = {"new-id": dict.fromkeys(range(3), UNREAD)}
                    self.assert_old(fleet.step(restart=restart))
                    self.assert_old(fleet.step())
                    fleet.systems["s"] = {"new-id": bays}
                    self.assertEqual(fleet.step(restart=restart), (count, None))

    def test_an_esxi_default_system_without_storcli_is_not_ok_after_a_restart(self) -> None:
        missing = {"ssh": {"enabled": True, "ok": False, "required_ok": False, "unavailable_reason": "storcli_missing"}}
        for shelf in ("s1", "new-id"):
            with self.subTest(shelf):
                fleet = self.fleet(platform="esxi")
                fleet.sources = {"s": missing}
                fleet.systems["s"] = {shelf: dict.fromkeys(range(3), UNREAD)}
                self.assert_old(fleet.step(restart=True, startup=True))
                self.assert_old(fleet.step())
        # No failure is recorded, but the disks were: the first pass says so, too.
        fleet = Fleet(self, "esxi")
        fleet.systems, fleet.failed = {"s": {"s1": {0: A}}}, set()
        self.assertEqual(fleet.step(), (0, None))
        fleet.sources = {"s": missing}
        self.assertRegex(fleet.step(restart=True, startup=True)[1] or "OK", "scopes were unavailable")

    def test_the_failure_is_known_before_the_first_pass(self) -> None:
        fleet = self.fleet()
        fleet.restart()

        async def start_and_stop() -> tuple[int, str | None]:
            with patch.object(fleet.history, "_run_loop", new=lambda: asyncio.sleep(0)):
                await fleet.history.start()
                await fleet.history.stop()
            return fleet.history.last_smart_failure_evidence_disks, fleet.history.degraded_reason()

        self.assertEqual(asyncio.run(start_and_stop()), (1, OLD))
        # A failed disk that can be read is an ordinary current result again.
        self.assertEqual(fleet.step(restart=True, startup=True), (1, None))

    def test_a_lookup_that_fails_never_reads_as_no_failed_disk(self) -> None:
        fleet = self.fleet()
        fleet.systems["s"]["s1"][1] = UNREAD
        with patch.object(fleet.store, "_read_connection", side_effect=sqlite3.OperationalError("synthetic")):
            with self.assertRaises(sqlite3.OperationalError):
                fleet.step()
        self.assertEqual(fleet.said()[0], 1)

    def test_a_disk_moved_out_of_a_shelf_that_is_off_does_not_rename_the_shelf(self) -> None:
        fleet = self.fleet({"s1": {0: A, 1: B}})
        fleet.systems["s"] = {"s0": {0: A, 1: C}}
        self.assert_old(fleet.step(restart=True))

    def test_a_padded_serial_number_is_not_another_disk(self) -> None:
        for lun, count in (("synthetic-lun-1", 1), ("synthetic-lun-2", 0)):
            with self.subTest(lun):
                fleet = self.fleet({"s1": {0: A, 1: {**B, "logical_unit_id": "synthetic-lun-1"}}})
                fleet.systems["s"]["s1"][1] = {"serial": "SANITIZED-B000", "logical_unit_id": lun}
                fleet.silent = {"SANITIZED-B000"}
                self.assertEqual(fleet.step(restart=True)[0], count)

    def test_a_storage_view_follows_the_configuration_and_never_ends_a_shelf_failure(self) -> None:
        view = {"id": "v", "label": "View", "source": "inventory_binding",
                "slots": [{"slot_index": 0, "occupied": True, **B}]}
        fleet = Fleet(self)
        fleet.systems, fleet.views = {"s": {"s1": {0: A, 1: B}}}, {"s": [view]}
        self.assertEqual(fleet.step(), (1, None))
        fleet.systems["s"]["s1"][1] = UNREAD
        fleet.views = {"s": [{**view, "slots": [{"slot_index": 0, "occupied": True, **C}]}]}
        self.assert_old(fleet.step(restart=True))
        # The view reads the disk while its bay can't be read: the newest reading
        # gives the date, and without the view the bay still has its failure.
        fleet = self.fleet()
        fleet.systems["s"]["s1"][1] = UNREAD
        fleet.views = {"s": [view]}
        self.assertEqual(fleet.step(), (1, None))
        fleet.silent = {"SANITIZED-B"}
        self.assertIn("read at 2030-01-01 00:10:00 UTC", fleet.step()[1] or "OK")
        fleet.views = {}
        self.assert_old(fleet.step(restart=True))
        # A disk that only the view shows is gone with the view.
        fleet = Fleet(self)
        fleet.systems, fleet.views = {"s": {"s1": {0: A}}}, {"s": [view]}
        self.assertEqual(fleet.step(), (1, None))
        fleet.views = {}
        self.assertEqual(fleet.step(restart=True), (0, None))

    def test_an_answer_without_a_result_does_not_end_the_failure(self) -> None:
        fleet = self.fleet()
        unknown = {"available": True, "smart_health_status": "UNKNOWN", "temperature_c": 30}
        with patch.object(fleet, "smart", return_value=unknown):
            self.assert_old(fleet.step(restart=True))

    def test_a_healthy_reading_in_the_bay_ends_it_without_a_serial_number(self) -> None:
        fleet = self.fleet()
        fleet.systems["s"]["s1"][1] = NO_NAME
        healthy = {"available": True, "smart_health_status": "PASSED", "temperature_c": 30}
        with patch.object(fleet, "smart", return_value=healthy):
            self.assertEqual(fleet.step(restart=True), (0, None))

    def test_a_bay_missing_from_the_list_ends_it_only_when_every_source_answered(self) -> None:
        for answered in (True, False):
            with self.subTest(answered=answered):
                fleet = self.fleet(platform="core")
                del fleet.systems["s"]["s1"][1]
                fleet.sources = {"s": {"api": {"enabled": True, "ok": True}, "ssh": {"enabled": True, "ok": answered}}}
                self.assertEqual(fleet.step(restart=True)[0], 0 if answered else 1)

    def test_fresh_and_older_databases_raise_no_alarm(self) -> None:
        fleet = Fleet(self)
        fleet.systems = {"s": {"s1": {0: A, 1: UNREAD}}}
        self.assertEqual(fleet.step(), (0, None))
        # A database from before this change has the bays and no recorded result.
        fleet = self.fleet()
        with closing(sqlite3.connect(fleet.path)) as connection, connection:
            connection.execute("DELETE FROM history_maintenance_state")
            connection.execute("INSERT INTO history_maintenance_state VALUES ('failed_disk:[', '', 'ready')")
        fleet.systems["s"]["s1"][1] = UNREAD
        self.assertEqual(fleet.step(restart=True), (0, None))

    def test_a_takeover_and_an_online_restore_read_the_database_again(self) -> None:
        """Both ways: what another copy or a backup wrote is known, what it ended stays ended (#2056)."""
        for recorded in (True, False):
            with self.subTest("takeover", failed_in_the_database=recorded):
                fleet = Fleet(self)
                fleet.systems = {"s": {"s1": {0: A, 1: B, 2: C}}}
                fleet.failed = set() if recorded else {"SANITIZED-B"}
                fleet.step()
                waited = fleet.history
                fleet.restart()  # The other copy. It stops before it can leave a note.
                fleet.failed = {"SANITIZED-B"} if recorded else set()
                fleet.step()
                fleet.systems["s"]["s1"][1] = UNREAD
                fleet.history = waited
                fleet.offline = {"s"}  # Also when its first pass fails.
                self.assertEqual(fleet.step()[0], int(recorded))
                fleet.offline = set()
                self.assertEqual(fleet.step()[0], int(recorded))
            with self.subTest("restore", failed_in_the_database=recorded):
                fleet = Fleet(self)
                fleet.systems = {"s": {"s1": {0: A, 1: B, 2: C}}}
                fleet.failed = {"SANITIZED-B"} if recorded else set()
                fleet.step()
                backup = fleet.store.create_backup(fleet.root / "backups")
                fleet.failed = set() if recorded else {"SANITIZED-B"}
                fleet.step()
                fleet.systems["s"]["s1"][1] = UNREAD
                fleet.store.restore_backup(backup)
                self.assertEqual(fleet.step()[0], int(recorded))

    def test_a_restore_during_a_pass_is_not_overwritten(self) -> None:
        fleet = self.fleet()
        backup = fleet.store.create_backup(fleet.root / "backups")
        fleet.failed = set()
        self.assertEqual(fleet.step(), (0, None))
        fleet.systems["s"]["s1"][1] = UNREAD
        read = fleet.history._enumerate_scopes

        async def restore_first(**kwargs: Any) -> Any:
            fleet.store.restore_backup(backup)
            return await read(**kwargs)

        with patch.object(fleet.history, "_enumerate_scopes", new=restore_first):
            self.assert_old(fleet.step())

    def test_disks_that_share_a_serial_number_never_answer_for_each_other(self) -> None:
        """Serial number and model prove nothing about another bay; a strong identifier does (#987)."""
        shared = {"serial": "DUP-0000", "model": "SYN-1"}
        ids = ("logical_unit_id", "sas_address", "gptid")
        kind = {"persistent_id_label": "GPTID"}
        for name, first, second, count, left in (
            ("nothing else", {}, {}, 2, 1),
            *((field, {field: "syn-1", **kind}, {field: "syn-2", **kind}, 2, 1) for field in ids),
            *((field, {field: "syn-1", **kind}, {field: "syn-1", **kind}, 1, 0) for field in ids),
            ("one contradicts", {"logical_unit_id": "syn-1", "gptid": "g1", **kind},
             {"logical_unit_id": "syn-1", "gptid": "g2", **kind}, 2, 1),
            ("other kind", {"gptid": "syn-1", **kind}, {"gptid": "syn-1", "persistent_id_label": "WWN"}, 2, 1),
            ("no kind", {"gptid": "/dev/sdb"}, {"gptid": "/dev/sdb"}, 2, 1),
            ("only the serial number again", {"gptid": "ata-SYN-1_DUP-0000", "persistent_id_label": "Disk ID"},
             {"gptid": "ata-SYN-1_DUP-0000", "persistent_id_label": "Disk ID"}, 2, 1),
        ):
            with self.subTest(name, count=count):
                fleet = Fleet(self)
                fleet.failed = {"DUP-0000"}
                fleet.systems = {"s": {"s1": {0: {**shared, **first}, 1: {**shared, **second}}}}
                self.assertEqual(fleet.step(), (count, None))
                fleet.failed = set()
                fleet.systems["s"]["s1"][0] = UNREAD
                self.assertEqual(fleet.step(restart=True)[0], left)
                # The bay itself, read healthy, always ends it.
                fleet.systems["s"]["s1"][0] = {**shared, **first}
                self.assertEqual(fleet.step(), (0, None))

    def test_a_disk_with_the_same_serial_number_and_another_lun_in_the_bay_ends_the_failure(self) -> None:
        for lun, count in (("syn-lun-b", 1), ("syn-lun-other", 0)):
            with self.subTest(lun):
                fleet = self.fleet()
                fleet.systems["s"]["s1"][1] = {"serial": "SANITIZED-B", "logical_unit_id": lun}
                fleet.silent = {"SANITIZED-B"}
                self.assertEqual(fleet.step(restart=True)[0], count)

    def test_the_other_port_of_a_sas_disk_is_not_another_disk(self) -> None:
        disk = {"serial": "SANITIZED-B", "model": "SYN-1"}
        fleet = self.fleet({"s1": {0: A, 1: {**disk, "sas_address": "syn-port-1"}}})
        fleet.systems["s"]["s1"][1] = {**disk, "sas_address": "syn-port-2"}
        fleet.silent = {"SANITIZED-B"}
        self.assert_old(fleet.step(restart=True))

    def test_a_moved_disk_with_only_serial_number_and_model_counts_until_its_old_bay_is_read(self) -> None:
        plain = {"serial": "SANITIZED-B", "model": "SYN-1"}
        fleet = self.fleet({"s1": {0: A, 1: plain}})
        fleet.systems["s"]["s1"] = {0: A, 1: UNREAD, 2: plain}
        fleet.failed = set()
        self.assert_old(fleet.step(restart=True))
        fleet.systems["s"]["s1"][1] = EMPTY
        self.assertEqual(fleet.step(), (0, None))

    def test_a_shelf_whose_id_changes_often_keeps_one_row_for_each_failed_disk(self) -> None:
        for failed in (B, {"serial": "SANITIZED-B"}, {}):
            with self.subTest(failed):
                fleet = Fleet(self)
                fleet.failed = {"SANITIZED-B", None}
                bays = {0: A, 1: failed, 2: C}
                for shelf in ("s1", "s2", "s3", "s1"):
                    fleet.systems = {"s": {shelf: bays}}
                    with patch.object(fleet, "smart", side_effect=lambda serial: {
                        "available": True, "smart_health_status": "FAILED" if serial in fleet.failed else "PASSED",
                    }):
                        self.assertEqual(fleet.step(), (1, None))
                    self.assertEqual(len(fleet.history._failed_disks.disks), 1)

    def test_a_small_shelf_with_a_new_id_keeps_one_row_for_its_failed_disk(self) -> None:
        """Too few other disks to recognize the shelf, but the disk itself was read in it."""
        fleet = self.fleet({"s1": {0: A, 1: B}})
        for shelf in ("s2", "s3", "s4"):
            fleet.systems = {"s": {shelf: {0: A, 1: B}}}
            self.assertEqual(fleet.step(), (1, None))
            self.assertEqual(len(fleet.history._failed_disks.disks), 1)
        fleet.systems["s"]["s4"][1] = D
        self.assertEqual(fleet.step(restart=True), (0, None))
        # The shelf of another system is another shelf.
        fleet = self.fleet({"s1": {0: A, 1: B}}, t={"t1": {1: B}})
        fleet.systems["s"] = {"s0": {0: C}}
        self.assertEqual(fleet.step(), (1, None))
        fleet.systems["t"]["t1"][1] = EMPTY
        self.assert_old(fleet.step())

    def test_only_a_healthy_result_ends_a_failure(self) -> None:
        def answer(status: str | None, errors: int | None) -> dict[str, Any]:
            return {"available": True, "temperature_c": 30, "smart_health_status": status, "predictive_errors": errors}

        no_result = (None, "UNKNOWN", "NOT SUPPORTED", "UNSUPPORTED", "STANDBY", "N/A (STANDBY)", "?", "-", "ERROR",
                     "DEGRADED", "PRE-FAIL", "WARNING", "FAILED!", "FAILURE PREDICTION THRESHOLD EXCEEDED", "UGOOD")
        failed, predicted = answer("FAILED", 0), answer(None, 3)
        for first, then, count in (
            *(([failed], answer(word, 0), 1) for word in no_result),
            *(([failed], answer(word, None), 0) for word in ("PASSED", "Pass", "ok", "Healthy")),
            *(([failed], answer(word, None), 1) for word in sorted(SMART_FAILURE_STATUSES)),
            ([predicted], answer(None, 0), 0),
            ([predicted], answer("UNKNOWN", 0), 0),
            ([predicted], answer(None, None), 1),
            ([predicted], answer("PASSED", 0), 0),
            # Predictive errors after a failed result don't make it a predictive one.
            ([failed, predicted], answer(None, 0), 1),
        ):
            with self.subTest(first=first, then=then):
                fleet = Fleet(self)
                fleet.systems = {"s": {"s1": {1: B}}}
                for reading in first:
                    with patch.object(fleet, "smart", return_value=reading):
                        self.assertEqual(fleet.step(), (1, None))
                with patch.object(fleet, "smart", return_value=then):
                    self.assertEqual(fleet.step(restart=True)[0], count)

    def test_the_healthy_words_are_the_ones_of_the_main_page(self) -> None:
        script = (Path(__file__).parents[1] / "app/static/app.js").read_text(encoding="utf-8")
        words = re.findall(r"if \(health && !\[(.*?)\]\.includes\(health\)\)", script)
        self.assertEqual(len(words), 1)
        self.assertEqual({word.upper() for word in re.findall(r'"(\w+)"', words[0])}, SMART_HEALTHY_STATUSES)

    def test_the_metric_has_the_number_right_after_the_start(self) -> None:
        def metric() -> float | None:
            return REGISTRY.get_sample_value(
                "truenas_jbod_ui_history_smart_failure_evidence_disks", {"service": "enclosure-history"})

        async def start_and_stop(fleet: Fleet) -> None:
            with patch.object(fleet.history, "_run_loop", new=lambda: asyncio.sleep(0)):
                await fleet.history.start()
                await fleet.history.stop()

        self.addCleanup(set_history_collection_status, "enclosure-history", {})
        fleet = self.fleet()
        set_history_collection_status("enclosure-history", {})
        fleet.restart()
        asyncio.run(start_and_stop(fleet))
        self.assertEqual(metric(), 1)
        # A lookup that fails is not a result of 0.
        fleet.restart()
        with patch.object(fleet.store, "_read_connection", side_effect=sqlite3.OperationalError("synthetic")):
            asyncio.run(start_and_stop(fleet))
        self.assertIsNone(metric())
        count, detail = fleet.said()
        self.assertIsNone(count)
        self.assertIn("not read", detail or "OK")
        self.assertEqual(history_main.failed_disks_label(fleet.history.status()), "not read")
        # A waiting copy takes the number of the collecting copy.
        note = json.dumps({"last_smart_failure_evidence_disks": 0})
        with patch.object(fleet.history._collector_lock, "read_note", return_value=note):
            fleet.history._follow_collecting_copy()
        self.assertEqual(fleet.said(), (0, None))
        self.assertEqual(fleet.step(restart=True), (1, None))

    def test_the_quick_refresh_keeps_the_storcli_reason(self) -> None:
        fleet = Fleet(self, "esxi")
        fleet.systems, fleet.failed = {"s": {"s1": {0: A}}}, set()
        self.assertEqual(fleet.step(), (0, None))
        fleet.sources = {"s": {"ssh": {"enabled": True, "ok": False, "required_ok": False,
                                       "unavailable_reason": "storcli_missing"}}}
        reason = fleet.step(restart=True)[1]
        self.assertIn("StorCLI is not installed", reason or "OK")
        self.assertEqual(fleet.step(startup=True)[1], reason)

    def test_the_newest_reading_of_a_disk_gives_the_date(self) -> None:
        for other in ("t", "a"):
            with self.subTest(other):
                fleet = self.fleet()
                fleet.systems["s"]["s1"][1] = UNREAD
                fleet.systems[other] = {"t1": {5: B}}
                self.assertEqual(fleet.step(), (1, None))
                fleet.systems[other]["t1"][5] = UNREAD
                self.assertIn("read at 2030-01-01 00:10:00 UTC", fleet.step(restart=True)[1] or "OK")

    def test_the_lookup_stays_small_with_a_thousand_failed_bays(self) -> None:
        fleet = Fleet(self)
        names = [f"SANITIZED-{number}" for number in range(1000)]
        fleet.failed = set(names)
        fleet.systems = {"s": {"s1": {slot: {"serial": name, "model": "SYN-1"} for slot, name in enumerate(names)}}}
        self.assertEqual(fleet.step(), (1000, None))
        started = time.perf_counter()
        memory = FailedDiskMemory(fleet.store)
        memory.load()
        self.assertLess(time.perf_counter() - started, 2.0)
        self.assertEqual(memory.summary()[:2], (1000, 1000))

    def test_the_page_says_how_many_disks_failed_and_how_old_that_is(self) -> None:
        old = {"last_smart_failure_unread_disks": 1, "last_smart_failure_unread_at": "2030-01-01T00:05:00+00:00"}
        for status, text in (
            ({}, "not recorded"),
            ({"last_smart_failure_evidence_disks": None}, "not read"),
            ({"last_smart_failure_evidence_disks": 0}, "not read"),
            ({"last_smart_failure_evidence_disks": 0, "last_smart_failure_evidence_at": "x"}, "none"),
            ({"last_smart_failure_evidence_disks": 2}, "2"),
            ({"last_smart_failure_evidence_disks": 1, **old}, OLD),
            ({"last_smart_failure_evidence_disks": 2, **old}, f"2 in total. {OLD}"),
        ):
            with self.subTest(text):
                self.assertEqual(history_main.failed_disks_label(status), text)
        self.assertEqual(old_failures_notice(3, "2030-01-01T00:05:00+00:00"),
                         "3 failed disks have not been read again. This view keeps the results, "
                         f"the oldest read at {FIRST_READ}.")


if __name__ == "__main__":
    unittest.main()
