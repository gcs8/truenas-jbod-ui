"""What the Backups page and /healthz say about copies that stay or cannot be used (#1965, #2075).

Pure: no I/O, and nothing here decides what is deleted. Every sentence has to
be true for each state of a copy:

``good``     passed its last check, and a local file is still there in the right size
``unsure``   not checked, could not be read, or its place is out of sight
``damaged``  did not match when it was last read
``missing``  not there, although another copy in the same place is
``gone``     was damaged and has since been removed by a person; not mentioned any more
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from history_service.backup_archive.catalog import ArtifactRecord
from history_service.backup_archive.contents import GROUP_LABELS

KINDS = {"full": "full backup", "config": "settings backup"}


@dataclass(frozen=True)
class Copy:
    record: ArtifactRecord
    # None when it is not known what is in it.
    contents: frozenset[str] | None
    state: str
    # Over a limit, and stays only because of what it contains.
    irreplaceable: bool = False

    def holds(self, groups: Iterable[str]) -> bool:
        return self.contents is not None and not self.contents.isdisjoint(groups)


def _names(groups: Iterable[str]) -> str:
    return ", ".join(GROUP_LABELS.get(group, group) for group in sorted(groups))


def describe(
    copies: Iterable[Copy], labels: Mapping[str, str], places: Mapping[str, str]
) -> tuple[list[tuple[str, str]], list[str]]:
    """``(problems, notices)``. A problem is what is wrong and what to do; /healthz gets the first part.

    ``labels`` names the places in use. ``places`` also names switched-off targets.
    """
    copies = sorted((c for c in copies if c.state != "gone"), key=lambda c: (c.record.created_at, c.record.artifact_id))
    problems: list[tuple[str, str]] = []
    notices: list[str] = []
    explained: set[str] = set()
    for location, label in labels.items():
        for backup_class, kind in KINDS.items():
            here = [c for c in copies if (c.record.backup_class, c.record.location) == (backup_class, location)]
            if not here:
                continue
            newest = here[-1]
            missing = frozenset().union(*(c.contents or () for c in here)) - (newest.contents or frozenset())
            # Parts for which every copy here is known to be unusable, by the copies that had them.
            lost: dict[tuple[Copy, ...], set[str]] = {}
            for group in missing:
                holders = tuple(c for c in here if c.holds({group}))
                if all(c.state in ("damaged", "missing") for c in holders):
                    lost.setdefault(holders, set()).add(group)
            lacks = missing.difference(*lost.values())
            if lacks and newest.contents is not None:
                # A backup from before this was recorded can contain more than is known.
                verb = "does not contain" if newest.record.contents is not None else "is not known to contain"
                text = f"{label}: the newest {kind} {verb} {_names(lacks)}."
                kept = [c for c in here if c.irreplaceable and c.state in ("good", "unsure") and c.holds(lacks)]
                # A pinned or unverified newest copy replaces nothing, whatever it contains.
                counts = newest.record.verified and not newest.record.preserved
                if counts and lacks <= frozenset().union(*(c.contents or () for c in kept)):
                    text += " Older copies that do are kept for that reason"
                    sure = frozenset().union(*(c.contents or () for c in kept if c.state == "good"))
                    text += "." if lacks <= sure else ", but it is not known whether all of them can be used."
                notices.append(text)
            for holders, groups in sorted(lost.items(), key=lambda item: sorted(item[1])):
                explained.update(c.record.artifact_id for c in holders)
                by_answer: dict[tuple[str, ...], set[str]] = {}
                for group in groups:
                    others = [c for c in copies if c not in here and c.holds({group})]
                    good = [c for c in others if c.state == "good"]
                    known = good or [c for c in others if c.state == "unsure"]
                    where = dict.fromkeys(
                        f"{places.get(c.record.location, c.record.location)} ({KINDS[c.record.backup_class]})" for c in known
                    )
                    by_answer.setdefault(("good" if good else "unsure", *where), set()).add(group)
                for (certainty, *where), parts in sorted(by_answer.items(), key=lambda item: sorted(item[1])):
                    what = _unusable(label, kind, holders, parts, sure=all(c.contents is not None for c in here))
                    if where and certainty == "good":
                        notices.append(f"{what} A copy that passed its last check is in: {', '.join(where)}.")
                    elif where:
                        notices.append(f"{what} It is not known whether the copy in {', '.join(where)} can be used.")
                    elif newest.record.contents is None:
                        notices.append(f"{what} It is not known whether newer backups contain it.")
                    else:
                        problems.append((what, _advice(holders, parts)))
    stay = [c for c in copies if c.irreplaceable]
    kept = sum(c.state in ("good", "unsure") for c in stay)
    if kept:
        notices.append(
            f"{kept} older {'copy stays' if kept == 1 else 'copies stay'} because newer ones "
            f"are not known to contain everything in {'it' if kept == 1 else 'them'}."
        )
    unusable = sum(c.state in ("damaged", "missing") and c.record.artifact_id not in explained for c in stay)
    if unusable:
        notices.append(
            f"{unusable} damaged or missing {'copy is' if unusable == 1 else 'copies are'} still listed because newer ones "
            f"are not known to contain everything {'it' if unusable == 1 else 'they'} had."
        )
    return problems, notices


def _unusable(label: str, kind: str, holders: tuple[Copy, ...], parts: Iterable[str], *, sure: bool) -> str:
    having = f"{'with' if sure else 'known to contain'} {_names(parts)}"
    states = " or ".join(sorted({c.state for c in holders}))
    if len(holders) == 1:
        return f"{label}: the last {kind} {having} can't be used. It was {states} when last checked."
    return (
        f"{label}: the last {len(holders)} {kind}s {having} can't be used. "
        f"They were {states} when last checked."
    )


def _advice(holders: tuple[Copy, ...], parts: Iterable[str]) -> str:
    text = f"Find out why new backups lack {_names(parts)}, then make one that has it."
    names = ", ".join(c.record.name for c in holders)
    if any(c.state == "missing" for c in holders):
        return f"{text} If you moved a file, put it back and run Verify: {names}."
    pinned = "take off Preserve and " if any(c.record.preserved for c in holders) else ""
    return f"{text} If you left it out on purpose, {pinned}delete the damaged file yourself; a later clean-up ends this message: {names}."
