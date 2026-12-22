"""Which earlier SMART failures a new pass keeps or ends (#2072)."""

from __future__ import annotations


def keep_unclear_failures(
    earlier: dict[str, tuple[bool, str]],
    read_at: dict[str, str],
    *,
    failed: set[str],
    ended: set[str],
    observed_at: str,
) -> None:
    """Keep a disk in ``failed`` that failed before and now gives no clear result.

    ``read_at`` holds every disk read in this pass. A kept disk gets the time of
    its failure there. A reading that ends a failure is noted in ``earlier`` even
    if another disk leaves the pass incomplete, so no later pass brings it back.
    """
    for key in earlier.keys() & (read_at.keys() - failed):
        if key in ended:
            earlier[key] = (False, observed_at)
        elif earlier[key][0]:
            failed.add(key)
            read_at[key] = earlier[key][1]
