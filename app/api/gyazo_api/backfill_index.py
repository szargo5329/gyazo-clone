"""One-off repair of the history index (D-048), for uploads made before it existed or whose
index write failed. Dry run by default; running it again changes nothing.

    python -m gyazo_api.backfill_index            # only counts
    python -m gyazo_api.backfill_index --apply    # writes

It adds the missing index rows. It also records the cached-overview key on images described
before the worker stored it, matched by text, so deleting them removes the cached text too.
Uses the API's own settings and identity. Prints counts only, never IDs.
"""

from __future__ import annotations

import argparse
import logging
from collections import Counter, defaultdict
from typing import Any

from .config import Settings
from .images import is_valid_id
from .storage import (
    CACHE_PREFIX,
    INDEX_PARTITION,
    PARTITION_ROW,
    AzureStore,
    index_row_key,
)


def backfill(store: AzureStore, apply: bool = False) -> Counter[str]:
    counts: Counter[str] = Counter()
    indexed: set[str] = set()
    images: list[dict[str, Any]] = []
    digests: defaultdict[str, list[str]] = defaultdict(list)  # cached text -> cache keys
    for entity in store.scan():
        partition, row = entity["PartitionKey"], entity["RowKey"]
        if partition == INDEX_PARTITION:
            indexed.add(row)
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
            if apply:
                store.add_index(row_key)
        if entity.get("overview") and not entity.get("overview_key"):
            found = digests.get(entity["overview"], [])
            # Two cache rows with the same text: no way to tell which one is this image's.
            if len(found) == 1:
                counts["overview_key_missing"] += 1
                if apply:
                    store.link_overview(image_id, found[0])
            else:
                counts["overview_key_unknown"] += 1
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="Add missing history index rows (D-048).")
    parser.add_argument("--apply", action="store_true", help="write; without it, only count")
    apply = parser.parse_args().apply
    logging.getLogger("azure").setLevel(logging.WARNING)
    counts = backfill(AzureStore(Settings.from_env()), apply)
    print("applied" if apply else "dry run, nothing written")
    for name in (
        "images",
        "index_missing",
        "overview_key_missing",
        "overview_key_unknown",
        "unreadable",
    ):
        print(f"  {name}: {counts[name]}")


if __name__ == "__main__":
    main()
