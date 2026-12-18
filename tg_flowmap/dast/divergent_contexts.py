"""Persistence helpers for divergent alternative-branch contexts in scan_progress."""

from __future__ import annotations

import base64
import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .crawler_context import CrawlerContext


def serialize_alt_route(alt: dict[str, Any]) -> dict[str, Any]:
    """Converts tuple-keyed byte callbacks into JSON-safe records."""
    copy_alt = dict(alt)
    cb_map = alt.get("callbacks_by_pos") or {}
    serialized_cbs: list[list[Any]] = []
    for pos, raw_cb in cb_map.items():
        if isinstance(pos, (tuple, list)) and len(pos) == 3:
            if isinstance(raw_cb, (bytes, bytearray)):
                serialized_cbs.append([pos[0], pos[1], pos[2], "b64", base64.b64encode(raw_cb).decode("ascii")])
            elif isinstance(raw_cb, str):
                serialized_cbs.append([pos[0], pos[1], pos[2], "str", raw_cb])
    copy_alt["callbacks_by_pos"] = serialized_cbs
    return copy_alt


def deserialize_alt_route(raw: Any) -> dict[str, Any] | None:
    """Restores a serialized alternative route entry, skipping invalid payloads."""
    if not isinstance(raw, dict) or not raw.get("original_screen_id") or not raw.get("entry_context"):
        return None
    copy_alt = dict(raw)
    cb_map: dict[tuple[Any, Any, Any], Any] = {}
    for item in raw.get("callbacks_by_pos") or []:
        if isinstance(item, list) and len(item) == 5:
            r, c, bt, kind, val = item
            if kind == "b64" and isinstance(val, str):
                try:
                    cb_map[(r, c, bt)] = base64.b64decode(val.encode("ascii"))
                except ValueError:
                    continue
            elif kind == "str":
                cb_map[(r, c, bt)] = val
    copy_alt["callbacks_by_pos"] = cb_map
    return copy_alt


def _merge_primary_and_probed(ctx: CrawlerContext, data: dict[str, Any]) -> None:
    fps = data.get("divergent_base_fps")
    if isinstance(fps, list):
        ctx.divergent_base_fps.update(str(fp) for fp in fps if fp)
    prim = data.get("primary_entry_context")
    if isinstance(prim, dict):
        for key, val in prim.items():
            if isinstance(key, str) and isinstance(val, str) and key and val:
                ctx.primary_entry_context.setdefault(key, val)
    probed = data.get("probed_alt_entries")
    if isinstance(probed, list):
        for item in probed:
            if isinstance(item, list) and len(item) == 2:
                ctx.probed_alt_entries.add((str(item[0]), str(item[1])))
    dl = data.get("depth_limited_alt_probes")
    if isinstance(dl, int) and not isinstance(dl, bool) and dl >= 0:
        ctx.depth_limited_alt_probes = dl


def _merge_alt_entry_routes(ctx: CrawlerContext, raw_alts: Any) -> None:
    if not isinstance(raw_alts, list):
        return
    existing = {
        (a.get("original_screen_id"), a.get("entry_context"))
        for a in ctx.alt_entry_routes
    }
    for raw_alt in raw_alts:
        parsed = deserialize_alt_route(raw_alt)
        if parsed is None:
            continue
        key = (parsed.get("original_screen_id"), parsed.get("entry_context"))
        if key not in existing and key not in ctx.probed_alt_entries:
            existing.add(key)
            ctx.alt_entry_routes.append(parsed)


def save_divergent_contexts(ctx: CrawlerContext) -> None:
    """Persists divergent branch state for resume support."""
    payload = {
        "divergent_base_fps": sorted(ctx.divergent_base_fps),
        "primary_entry_context": dict(ctx.primary_entry_context),
        "probed_alt_entries": sorted([sid, ck] for sid, ck in ctx.probed_alt_entries),
        "alt_entry_routes": [serialize_alt_route(a) for a in ctx.alt_entry_routes],
        "depth_limited_alt_probes": int(ctx.depth_limited_alt_probes),
    }
    ctx.state.progress_set(
        ctx.bot,
        "divergent_contexts",
        json.dumps(payload, ensure_ascii=False),
    )


def load_divergent_contexts(ctx: CrawlerContext) -> None:
    """Loads and merges persisted divergent branch state into `ctx`."""
    raw = ctx.state.progress_get(ctx.bot, "divergent_contexts", "")
    if not raw or raw == "0":
        return
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return
    if not isinstance(data, dict):
        return
    _merge_primary_and_probed(ctx, data)
    _merge_alt_entry_routes(ctx, data.get("alt_entry_routes"))
