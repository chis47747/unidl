"""Merge follow-up metadata without losing the original filter decision."""

from collections.abc import Mapping


def merge_filter_result(initial: Mapping, followup: Mapping) -> dict:
    merged = {**initial, **followup}
    if "track_ids" in followup and "keep_track_ids" not in followup:
        merged.pop("keep_track_ids", None)
    annotations = {}
    for response in (initial, followup):
        changes = response.get("track_annotations")
        if not isinstance(changes, Mapping):
            continue
        for key, patch in changes.items():
            if not isinstance(patch, Mapping):
                continue
            row = annotations.setdefault(str(key), {})
            extra = row.get("extra", {})
            row.update(patch)
            if isinstance(patch.get("extra"), Mapping):
                row["extra"] = {**extra, **patch["extra"]}
            else:
                row["extra"] = extra
    merged["track_annotations"] = annotations
    return merged


def apply_annotations(streams, rows, annotations):
    if not isinstance(annotations, Mapping):
        return
    by_id = {row["track_id"]: stream for stream, row in zip(streams, rows, strict=True)}
    for tid, patch in annotations.items():
        stream = by_id.get(str(tid))
        if stream is None or not isinstance(patch, Mapping):
            continue
        labels = dict(patch)
        if isinstance(patch.get("role"), str):
            role = patch["role"].strip()
            existing = str(stream.role or "").strip()
            labels["role"] = existing if role.casefold() in existing.casefold() else f"{existing} {role}".strip()
        stream.apply_labels(labels)
