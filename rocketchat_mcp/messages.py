"""Room history, bounded literal search and single-message context."""

import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import httpx

from .api import Problem, describe, identifier, items, positive
from .files import message_files, walk_attachments

DEFAULT_CHARS = 12000
MAX_CHARS = 24000


def budget(value):
    if value < 512:
        raise Problem("max_chars must be at least 512")
    return min(value, MAX_CHARS)


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else ""))
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (ValueError, TypeError, AttributeError, OverflowError):
        raise Problem("Use an ISO 8601 timestamp with Z or an explicit time zone offset.") from None


def window(since, until):
    params = {"inclusive": "true", "showThreadMessages": "true"}
    if since:
        params["oldest"] = timestamp(since)
    params["latest"] = timestamp(until or datetime.now(timezone.utc).isoformat())
    if params.get("oldest", "") > params["latest"]:
        raise Problem("since must not be later than until")
    return params


def message_id_from(value, server_url):
    if "://" not in value:
        return identifier(value, "message ID")
    try:
        url = urlsplit(value)
    except ValueError:
        raise Problem("Invalid message link") from None
    base = urlsplit(server_url)
    if (url.scheme, url.netloc) != (base.scheme, base.netloc) or not url.path.startswith(
        base.path.rstrip("/") + "/"
    ):
        raise Problem("Use a message link from this workspace")
    return identifier(parse_qs(url.query).get("msg", [""])[0], "message link (?msg=...)")


def _clip(line, limit, mid):
    if len(line) <= limit:
        return line
    hint = f"… [truncated; use get_message_context(message_id={mid})]"
    if len(hint) >= limit:
        hint = "… [truncated; use get_message_context]"
    return line[: max(0, limit - len(hint))] + hint[:limit]


def format_message_line(msg, indent="", server_url="", *, compact=False):
    mid = msg.get("_id", "N/A")
    user = (msg.get("u") or {}).get("username") or "Unknown"
    header = f"{indent}[{msg.get('ts', 'N/A')}] (id: {mid}) {user}: "
    if msg.get("t") == "rm":
        return header + "[message removed]"
    if msg.get("tmid"):
        header += f"[thread: {msg['tmid']}] "
    if msg.get("tcount"):
        header += f"[{msg['tcount']} replies] "
    if msg.get("editedAt"):
        header += "[edited] "
    text = str(msg.get("msg") or "")
    lines = [header + (_clip(text, 320, mid) if compact else text)]
    remaining = 320 if compact else 8000
    for att, _ in walk_attachments(msg.get("attachments")):
        if att.get("message_link") and remaining > 0:
            original = str(att.get("text") or "")
            excerpt = original[:remaining]
            remaining -= len(excerpt)
            if len(excerpt) < len(original):
                excerpt += " [quoted text truncated]"
            link = "" if compact else f" ({att['message_link']})"
            lines.append(f"{indent}  ↪ Quote from {att.get('author_name', 'Unknown')}{link}: {excerpt}")
        elif not att.get("message_link") and isinstance(att.get("text"), str) and att["text"].strip():
            body = att["text"].strip()
            lines.append(f"{indent}  Attachment: " + (_clip(body, 320, mid) if compact else body))
        desc = str(att.get("description") or "").strip()
        if desc:
            lines.append(f"{indent}  💬 " + (_clip(desc, 180, mid) if compact else desc))
    for file in message_files(msg, server_url):
        origin = "quoted attachment; " if file["quoted"] else ""
        lines.append(
            f"{indent}  📎 {file['name']} ({file['type']}) [{origin}use download_attachment "
            f"with message_id: {mid}, attachment_id: {file['id']}]"
        )
    return "\n".join(lines)


def render(messages, server_url, limit, compact=False):
    """Stop between records, keeping the first ID visible even for a huge body."""
    lines = []
    for message in messages:
        line = format_message_line(message, server_url=server_url, compact=compact)
        if lines and len(line) > limit:
            break
        lines.append(_clip(line, limit, message.get("_id", "N/A")))
        limit -= len(lines[-1]) + 1
        if limit <= 0:
            break
    return "\n".join(lines), len(lines)


async def history(api, room_id, count, offset, since, until, after_id, compact, max_chars):
    count = positive(count, 100)
    limit = budget(max_chars)
    if offset < 0:
        raise Problem("offset must be non-negative")
    if since and after_id:
        raise Problem("Use since or after_id, not both")
    params = {"count": count, "offset": offset}
    ranged = bool(since or until or after_id)
    if ranged:
        params.update(window(since, until))
    if after_id:
        identifier(after_id, "message ID")
    room = await api.resolve(room_id)
    if after_id:
        anchor = await api.get_message(after_id)
        if anchor.get("rid") != room.rid or not anchor.get("ts"):
            raise Problem("Anchor does not belong to this room")
        params.update(window(anchor["ts"], params["latest"]))
    rows, total = await api.history(room, params, window=ranged)
    # Keep other messages in the same millisecond. Offset always counts raw rows.
    visible = [(i, row) for i, row in enumerate(rows) if not after_id or row.get("_id") != after_id]
    body, shown = render((m for _, m in visible), api.server_url, limit, compact)
    summary = f"Messages from channel (last {shown}, offset {offset}, roomId: {room.rid})"
    if ranged:
        summary += f" [{params.get('oldest', 'start')} .. {params['latest']}]"
    if shown:
        summary += f" newestId={visible[0][1].get('_id', '?')}"
    more = offset + len(rows) < total if isinstance(total, int) else len(rows) >= count
    if shown < len(visible) or (rows and more):
        consumed = visible[shown][0] if shown < len(visible) else len(rows)
        summary += f" [page limit; continue offset={offset + consumed}]"
    return summary + ":\n" + (body or "No messages returned in this page")


def _match(message, terms, sender):
    if message.get("t") == "rm":
        return False
    author = (message.get("u") or {}).get("username") or ""
    if sender and sender != author.casefold():
        return False
    texts = [message.get("msg")]
    for att, _ in walk_attachments(message.get("attachments")):
        texts.extend((att.get("description"), att.get("title"), att.get("text")))
    return any(term in text.casefold() for text in texts if isinstance(text, str) for term in terms)


async def _scan_history(api, room, params, terms, sender, scan_limit, offset, count, indexed_ids):
    """Track positions in the raw history, independent of index ranking and output limits."""
    matches, seen = [], set()
    scanned = 0
    stop = "scan limit"
    for _ in range(10):
        size = min(100, scan_limit - scanned)
        if size <= 0:
            break
        try:
            page, total = await api.history(
                room, {**params, "count": size, "offset": offset + scanned}, window=True
            )
        except (Problem, httpx.HTTPError) as exc:
            return matches, seen, scanned, "scan interrupted", describe(exc)
        if not page:
            stop = "end of returned history"
            break
        progress = len(seen)
        for message in page[:size]:
            position = offset + scanned
            scanned += 1
            mid = message.get("_id")
            if mid and mid in seen:
                continue
            seen.add(mid or scanned)
            # The index can match tokenized text even if the literal substring differs.
            if (mid in indexed_ids and message.get("t") != "rm") or _match(message, terms, sender):
                matches.append((position, message))
                if len(matches) == count:
                    break
        if isinstance(total, int) and offset + scanned >= total:
            stop = "end of returned history"
            break
        if len(matches) == count:
            stop = "match limit"
            break
        if len(seen) == progress:
            return matches, seen, scanned, "scan interrupted", "History pagination did not advance."
    else:
        stop = "request limit"
    return matches, seen, scanned, stop, None


def _merge_index(matches, seen, hits):
    # The current history wins over an older indexed version, including a deleted message.
    merged = list(matches)
    for hit in hits:
        mid = hit.get("_id")
        if hit.get("t") == "rm" or (mid and mid in seen):
            continue
        if mid:
            seen.add(mid)
        merged.append((None, hit))
    # Rocket.Chat serializes ts in UTC. Preserve history order for equal timestamps.
    merged.sort(key=lambda entry: entry[1].get("ts") or "", reverse=True)
    return merged


async def search(
    api, room_id, query, count, mode, since, until, sender, scan_limit, offset, compact, max_chars
):
    count = positive(count, 100)
    limit = budget(max_chars)
    if mode not in ("auto", "literal", "server") or offset < 0:
        raise Problem("Use auto, literal or server search and a non-negative offset")
    if not 1 <= scan_limit <= 1000:
        raise Problem("scan_limit must be between 1 and 1000")
    queries = [query] if isinstance(query, str) else query
    if not queries or len(queries) > 10 or any(not q.strip() for q in queries):
        raise Problem("Provide 1 to 10 non-empty search terms")
    terms = [s.strip().casefold() for s in queries]
    sender = (sender or "").strip().removeprefix("@").casefold()
    filtered = bool(since or until or sender or offset or len(terms) > 1)
    if mode == "server" and filtered:
        raise Problem("Filters, multiple terms and history offsets require auto or literal mode")
    params = window(since, until)
    room = await api.resolve(room_id)
    hits = []
    reason = "literal search"
    if not filtered and mode != "literal":
        result = await api.async_request(
            "GET", "chat.search", params={"roomId": room.rid, "searchText": queries[0], "count": count}
        )
        hits = items(result, "messages")
        if any(m.get("rid") and m["rid"] != room.rid for m in hits):
            raise Problem("Search returned a different room")
        if mode == "server" or not re.search(r"[\u3400-\u9fff\uf900-\ufaff]", queries[0]):
            if not hits:
                return "No server search hits. History was not scanned. Use mode=literal for a bounded text search."
            body, shown = render(hits, api.server_url, limit, compact)
            return f"Server search: showing {shown}/{len(hits)} returned, roomId: {room.rid} (not exhaustive)\n{body}"
        reason = f"server hits={len(hits)} + literal history" if hits else "no server hits; literal fallback"

    indexed_ids = {m["_id"] for m in hits if m.get("_id") and m.get("t") != "rm"}
    matches, seen, scanned, stop, failure = await _scan_history(
        api, room, params, terms, sender, scan_limit, offset, count, indexed_ids
    )
    if failure and not matches and not hits:
        raise Problem(f"Incomplete history search: {failure}")
    if hits:
        matches = _merge_index(matches, seen, hits)
    body, shown = render((m for _, m in matches[:count]), api.server_url, limit, compact)
    # A server-only hit does not consume any rows in the history cursor.
    resume = min((pos for pos, _ in matches[shown:] if pos is not None), default=offset + scanned)
    more = stop != "end of returned history" or resume < offset + scanned
    if shown < min(count, len(matches)):
        stop = "character limit"
    elif shown < len(matches):
        stop = "match limit"
    scope = (
        f"{reason}, roomId: {room.rid}, since={params.get('oldest', 'start')}, until={params['latest']}, "
        f"offset={offset}, scanned={scanned}, shown={shown}/{len(matches)} ({stop})"
    )
    if more:
        scope += f" [continue mode=literal with same until and offset={resume}]"
    if any(pos is None for pos, _ in matches[shown:]):
        scope += " [additional index hits: use mode=server]"
    if failure:
        raise Problem(f"Incomplete history search: {failure}\n{scope}\n{body}")
    return scope + "\n" + (body or "No literal match in the scanned messages only.")


async def context(api, message_id, before, after, thread_count, thread_offset, max_chars, text_offset):
    if not (0 <= before <= 40 and 0 <= after <= 40 and 0 <= thread_count <= 100):
        raise Problem("before and after must be 0..40, thread_count must be 0..100")
    if thread_offset < 0 or text_offset < 0:
        raise Problem("Offsets must be non-negative")
    limit = budget(max_chars)
    mid = message_id_from(message_id, api.server_url)
    anchor = await api.get_message(mid)
    rid = identifier(anchor.get("rid"), "room ID")
    full = format_message_line(anchor, server_url=api.server_url)
    if text_offset >= len(full):
        raise Problem("text_offset is past the end of this message")
    part = full[text_offset : text_offset + limit]
    header = f"Target {mid}, roomId: {rid}"
    if text_offset + len(part) < len(full):
        return header + f" [truncated; continue text_offset={text_offset + len(part)}]\n" + part
    sections = [header, part]
    limit -= len(part)
    seen = {mid}
    omitted = []

    def add(section, rows, available):
        nonlocal limit
        if any(item.get("rid") != rid for item in rows):
            raise Problem("Context returned a different room")
        overlap = sum(m.get("_id") in seen for m in rows)
        rows = [m for m in rows if m.get("_id") not in seen]
        if rows and available < 200:
            omitted.append(section)
            return
        body, shown = render(rows, api.server_url, available)
        seen.update(m.get("_id") for m in rows[:shown])
        if shown < len(rows):
            omitted.append(section)
        note = f", {overlap} already shown" if overlap else ""
        sections.append(f"{section} ({shown} shown{note})")
        if body:
            sections.append(body)
        limit -= len(body)

    root = anchor.get("tmid") or (mid if anchor.get("tcount") else None)
    failures = []
    if root and thread_count:
        try:
            identifier(root, "thread ID")
            if root != mid:
                parent = await api.get_message(root)
                add("Thread root", [parent], limit)
            result = await api.async_request(
                "GET",
                "chat.getThreadMessages",
                params={
                    "tmid": root,
                    "offset": thread_offset,
                    "count": thread_count,
                },
            )
            rows = items(result, "messages")
            total = result.get("total", "?")
            add(
                f"Thread {root} offset={thread_offset}, returned={len(rows)}, total={total}",
                rows,
                limit // 2 if before or after else limit,
            )
        except Exception as exc:
            failures.append("Thread unavailable: " + describe(exc))
    if before or after:
        try:
            result = await api.async_request(
                "GET",
                "rooms.history",
                params={
                    "roomId": rid,
                    "aroundId": mid,
                    "count": 2 * max(before, after) + 1,
                    "showThreadMessages": "true",
                },
            )
            rows = sorted(items(result, "messages"), key=lambda m: m.get("ts") or "")
            pos = next((i for i, m in enumerate(rows) if m.get("_id") == mid), None)
            if pos is None:
                omitted.append("neighbors (anchor missing from history)")
            else:
                earlier = rows[max(0, pos - before) : pos]
                later = rows[pos + 1 : pos + after + 1]
                if before:
                    add("Before target", earlier, limit // 2 if later else limit)
                if after:
                    add("After target", later, limit)
        except Exception as exc:
            failures.append("Room context unavailable: " + describe(exc))
    if omitted:
        sections.append("[Partial: " + ", ".join(omitted) + "]")
    if failures:
        raise Problem("\n".join(sections + failures))
    return "\n".join(sections)
