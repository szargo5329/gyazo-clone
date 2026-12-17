"""One-off repair of the history index (D-048), for uploads made before it existed or whose
index write failed. Dry run by default; running it again changes nothing.

    python -m gyazo_api.backfill_index            # only counts
    python -m gyazo_api.backfill_index --apply    # writes

It adds the missing index rows, and removes index rows whose image no longer exists (the
history skips those anyway). It also records the cached-overview key on images described
before the worker stored it, matched by text, so deleting them removes the cached text too.
Uses the API's own settings and identity. Prints counts only, never IDs. A failed write is
counted and skipped: run it again.
"""

from __future__ import annotations

import argparse
import logging
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from typing import Any

from .config import Settings
from .images import is_valid_id
from .storage import (
    CACHE_PREFIX,
    INDEX_PARTITION,
    MAX_MS,
    PARTITION_ROW,
    AzureStore,
    index_row_key,
)

ORPHAN_MIN_AGE_MS = 60 * 60 * 1000  # leave index rows of recent uploads alone
COUNTS = (
    "images",
    "index_missing",
    "index_orphaned",
    "overview_key_missing",
    "overview_key_unknown",
    "unreadable",
    "failed",
)


_ROW_KEY = re.compile(r"([0-9]{13})_([0-9A-Za-z]{22})")  # storage.index_row_key


def _orphans(indexed: set[str], image_ids: set[str]) -> list[tuple[str, str]]:
    """(row key, image ID) of index rows older than an hour whose image the scan didn't see."""
    newest = MAX_MS - (int(time.time() * 1000) - ORPHAN_MIN_AGE_MS)  # inverted: larger = older
    found = []
    for row_key in indexed:
        stamp, _, image_id = row_key.partition("_")
        if image_id not in image_ids and int(stamp) > newest:
            found.append((row_key, image_id))
    return found


def backfill(store: AzureStore, apply: bool = False) -> Counter[str]:
    counts: Counter[str] = Counter()

    def write(action: Callable[..., None], *args: str) -> None:
        if not apply:
            return
        try:
            action(*args)
        except Exception:  # the message would quote the image ID
            counts["failed"] += 1

    def remove_orphan(row_key: str, image_id: str) -> None:
        # Look again: an upload writes its record before its index row, so a record that is
        # still missing now is a deleted one.
        if store.get_record(image_id) is None:
            store.delete_index(row_key)

    indexed: set[str] = set()
    images: list[dict[str, Any]] = []
    digests: defaultdict[str, list[str]] = defaultdict(list)  # cached text -> cache keys
    for entity in store.scan():
        partition, row = entity["PartitionKey"], entity["RowKey"]
        if partition == INDEX_PARTITION:
            if _ROW_KEY.fullmatch(row):
                indexed.add(row)
            else:
                counts["unreadable"] += 1  # not written by this app: left alone
        elif partition.startswith(CACHE_PREFIX):
            digests[entity.get("text", "")].append(partition.removeprefix(CACHE_PREFIX))
        elif row == PARTITION_ROW and is_valid_id(partition):
            images.append(entity)
    counts["images"] = len(images)
    for entity in images:
        image_id = entity["PartitionKey"]
        try:
            row_key = index_row_key(image_id, entity["created_at"])
        except (KeyError, TypeError, ValueError):
            counts["unreadable"] += 1
            continue
        if row_key not in indexed:
            counts["index_missing"] += 1
            write(store.add_index, row_key)
        if entity.get("overview") and not entity.get("overview_key"):
            found = digests.get(entity["overview"], [])
            # Two cache rows with the same text: no way to tell which one is this image's.
            if len(found) == 1:
                counts["overview_key_missing"] += 1
                write(store.link_overview, image_id, found[0])
            else:
                counts["overview_key_unknown"] += 1
    for row_key, image_id in _orphans(indexed, {entity["PartitionKey"] for entity in images}):
        counts["index_orphaned"] += 1
        write(remove_orphan, row_key, image_id)
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="Repair the history index (D-048).")
    parser.add_argument("--apply", action="store_true", help="write; without it, only count")
    apply = parser.parse_args().apply
    logging.getLogger("azure").setLevel(logging.WARNING)
    counts = backfill(AzureStore(Settings.from_env()), apply)
    print("applied" if apply else "dry run, nothing written")
    for name in COUNTS:
        print(f"  {name}: {counts[name]}")


if __name__ == "__main__":
    main()
