"""Bounded room previews and independently paged directory lookups."""

import asyncio
import json

from .api import ROOM_TYPES, Problem, Room, describe, identifier, items, positive
from .messages import budget, render

LABELS = {"d": "DM", "c": "Channel", "p": "Group"}
DIRECTORY_SORT = {
    "im.list": {"_id": 1},
    "channels.list": {"name": 1, "_id": 1},
    "groups.list": {"name": 1, "_id": 1},
    "users.list": {"username": 1, "_id": 1},
}


def _notices(sub):
    threads = sub.get("tunread") or []
    result = []
    if sub.get("alert"):
        result.append("alert")
    if isinstance(threads, list) and threads:
        visible = [item for item in threads[:5] if isinstance(item, str)]
        more = f", {len(threads) - 5} more" if len(threads) > 5 else ""
        result.append(f"unread threads: {len(threads)} (root IDs: {', '.join(visible)}{more})")
    for key in ("userMentions", "groupMentions"):
        if sub.get(key):
            result.append(f"{key}: {sub[key]}")
    return result


async def unread(api, summary_only, max_rooms, offset, per_room, max_chars):
    max_rooms = positive(max_rooms, 100, "max_rooms")
    per_room = positive(per_room, 100, "per_room")
    if offset < 0:
        raise Problem("offset must be non-negative")
    limit = budget(max_chars)
    subs = items(await api.async_request("GET", "subscriptions.get"), "update")
    pending = [s for s in subs if (s.get("unread") or 0) > 0 or _notices(s)]
    if not pending:
        return "No unread messages or subscription alerts reported."
    pending.sort(
        key=lambda s: (bool(s.get("userMentions")), bool(s.get("unread")), s.get("_updatedAt") or ""),
        reverse=True,
    )
    selected = pending[offset : offset + max_rooms]
    lines = [f"Unread or alerted rooms: {len(pending)}, offset {offset}, showing {len(selected)}."]
    if offset + len(selected) < len(pending):
        lines.append(f"[More rooms: continue offset={offset + len(selected)}]")
    semaphore = asyncio.Semaphore(4)
    details = [s for s in selected if s.get("unread") and not summary_only]
    share = limit // max(len(details), 1)

    async def preview(sub):
        async with semaphore:
            kind = sub.get("t")
            if kind not in ROOM_TYPES:
                raise Problem("Unsupported room type")
            room = Room(identifier(sub.get("rid"), "room ID"), kind)
            messages, _ = await api.history(room, {"count": min(per_room, sub["unread"])})
            return messages

    tasks = {id(s): asyncio.create_task(preview(s)) for s in details if share >= 150}
    if tasks:
        try:
            await asyncio.wait(tasks.values(), timeout=12)
        finally:
            for task in tasks.values():
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)

    failed = False
    for sub in selected:
        count = sub.get("unread") or 0
        notices = _notices(sub)
        label = LABELS.get(sub.get("t"), "Room")
        name = sub.get("fname") or sub.get("name") or "?"
        lines.append(
            f"[{label}] {name} (ID: {sub.get('rid')}, {count} unread"
            + (", " + ", ".join(notices) if notices else "")
            + ")"
        )
        task = tasks.get(id(sub))
        if task is None:
            if count and not summary_only:
                lines.append("  [Preview omitted for size. Request fewer rooms.]")
            continue
        if task.cancelled() or task.exception():
            reason = "preview deadline exceeded" if task.cancelled() else describe(task.exception())
            lines.append(f"  [Preview failed: {reason}]")
            failed = True
            continue
        body, shown = render(task.result(), api.server_url, share)
        lines.append(
            f"  Latest messages shown: {shown}/{count} counted unread"
            + (" [partial preview]" if shown < count else "")
        )
        if body:
            lines.append(body)
    if failed:
        raise Problem("Incomplete unread previews.\n" + "\n".join(lines))
    return "\n".join(lines)


async def directory_page(api, endpoint, key, count, offset):
    if offset < 0:
        raise Problem("offset must be non-negative")
    count = positive(count, 100)
    # Room names can be absent or tied. Apply the unique ordering before skip/limit.
    sort = json.dumps(DIRECTORY_SORT[endpoint], separators=(",", ":"))
    result = await api.async_request("GET", endpoint, params={"count": count, "offset": offset, "sort": sort})
    rows = items(result, key)
    total = result.get("total")
    more = offset + len(rows) < total if isinstance(total, int) else len(rows) == count
    info = f"{len(rows)} returned, offset={offset}, total={total if total is not None else '?'}"
    if more and rows:
        info += f", continue offset={offset + len(rows)}"
    return rows, info


async def list_rooms(api, count, offset, kind):
    types = {
        "channels": ("channels.list", "channels", "Channel"),
        "groups": ("groups.list", "groups", "Group"),
        "dm": ("im.list", "ims", "DM"),
    }
    if kind != "all" and kind not in types:
        raise Problem("Use all, channels, groups, or dm")
    positive(count, 100)
    lines = ["Available rooms:"]
    failed = False
    for group, (endpoint, key, label) in types.items():
        if kind not in (group, "all"):
            continue
        try:
            rows, info = await directory_page(api, endpoint, key, count, offset)
            lines.append(f"{group}: {info}")
            for row in rows:
                if group == "dm":
                    name = ", ".join(row.get("usernames") or [])
                else:
                    name = row.get("name") or "?"
                    if row.get("fname") and row["fname"] != name:
                        name += f" ({row['fname']})"
                lines.append(f"[{label}] {name} (ID: {row.get('_id')})")
        except Exception as exc:
            lines.append(f"{group} unavailable: {describe(exc)}")
            failed = True
    if failed:
        raise Problem("Incomplete directory.\n" + "\n".join(lines))
    return "\n".join(lines)
