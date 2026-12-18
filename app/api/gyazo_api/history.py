"""The owner's history: list uploads newest first, and delete one (D-048).

Listing reads the index rows (storage.index_row_key), then each image's own record, so the
status and description are always current. An index row without a record is skipped.

Deleting is two-phase, and every step can be repeated:

1. The record becomes a tombstone: status "deleting", description removed. From here on the
   public routes answer 404, and the worker drops any job for the image.
2. Image blob, thumbnail, cached overview and index row are deleted, and the record last.

If a step fails, the tombstone remains and the next delete of that image starts over,
skipping what is already gone. The history keeps showing it as "deleting" until the index
row is gone.

The cached overview is keyed by content, so an identical image may share it. It is deleted
anyway: the other image has its own copy of the text, and the cache only saves one model
call if the same bytes are uploaded again.
"""

from __future__ import annotations

from dataclasses import dataclass

from .images import blob_name, is_valid_id, thumb_blob_name
from .storage import ImageRecord, Store, index_row_key

DEFAULT_PAGE = 20
MAX_PAGE = 50
# The timestamp part of an index row key. No image ID, because the cursor is sent in the URL
# and URLs end up in access logs.
CURSOR_PATTERN = r"^[0-9]{13}$"


@dataclass
class Page:
    records: list[ImageRecord]
    next_cursor: str | None


def list_page(s: Store, limit: int, cursor: str | None = None) -> Page:
    """Up to ``limit`` uploads older than the cursor.

    A page can be shorter (index rows without a record) or slightly longer: uploads from the
    same millisecond stay together, because the cursor can't point between them.
    """
    records: list[ImageRecord] = []
    stamp, seen = None, 0
    # "~" sorts after "_": the first row past everything with the cursor's timestamp.
    for row_key in s.list_index(f"{cursor}~" if cursor else None, limit + 1):
        row_stamp, _, image_id = row_key.partition("_")
        if seen >= limit and row_stamp != stamp:
            return Page(records, stamp)
        stamp, seen = row_stamp, seen + 1
        record = s.get_record(image_id) if is_valid_id(image_id) else None
        if record is not None:
            records.append(record)
    return Page(records, None)


def delete_image(s: Store, image_id: str) -> bool:
    """Delete an image, or finish an earlier attempt. False if there is nothing to delete."""
    record = s.mark_deleting(image_id)
    if record is None:
        return False
    s.delete_blob(blob_name(image_id))
    s.delete_blob(thumb_blob_name(image_id))
    if record.overview_key:
        s.delete_cached_overview(record.overview_key)
    s.delete_index(index_row_key(image_id, record.created_at))
    s.delete_record(image_id)
    return True
