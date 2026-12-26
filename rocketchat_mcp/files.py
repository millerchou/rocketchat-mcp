"""File upload, attachment discovery, and bounded local downloads."""

import os
import re
import tempfile
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit

import httpx

from .api import Problem, describe, identifier

MAX_DOWNLOAD_BYTES = 128 * 1024 * 1024


def walk_attachments(attachments, depth=0, quoted=False):
    """A quoted message can contain a nested snapshot of other attachments."""
    if depth >= 5 or not isinstance(attachments, list):
        return
    for attachment in attachments[:100]:
        if isinstance(attachment, dict):
            is_quote = quoted or bool(attachment.get("message_link"))
            yield attachment, is_quote
            yield from walk_attachments(attachment.get("attachments"), depth + 1, is_quote)


def uploaded_file_url(server_url, reference):
    try:
        base = urlsplit(server_url)
        url = urlsplit(urljoin(server_url.rstrip("/") + "/", reference))
    except ValueError:
        return None
    if (url.scheme, url.netloc) != (base.scheme, base.netloc) or url.username or url.password:
        return None
    prefix = base.path.rstrip("/") + "/file-upload/"
    if not url.path.startswith(prefix):
        return None
    parts = unquote(url.path[len(prefix) :]).split("/")
    if (
        len(parts) < 2
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", parts[0])
        or any(p in (".", "..") or "\\" in p for p in parts)
    ):
        return None
    return url._replace(fragment="").geturl(), parts[0]


def message_files(msg, server_url):
    # Removed messages can still carry the original file and files arrays.
    if msg.get("t") == "rm":
        return []
    files = {}

    def add(reference, name, mime="", quoted=False):
        if not isinstance(reference, str):
            return
        resolved = uploaded_file_url(server_url, reference)
        if not resolved:
            return
        url, file_id = resolved
        files.setdefault(
            file_id,
            {
                "id": file_id,
                "url": url,
                "name": str(name or unquote(urlsplit(url).path.rsplit("/", 1)[-1]) or "attachment"),
                "type": str(mime or ""),
                "quoted": quoted,
            },
        )

    direct = msg.get("files") or ([msg["file"]] if msg.get("file") else [])
    for file in direct if isinstance(direct, list) else []:
        if not isinstance(file, dict) or not isinstance(file.get("_id"), str):
            continue
        name = str(file.get("name") or "attachment")
        add(f"file-upload/{quote(file['_id'], safe='')}/{quote(name, safe='')}", name, file.get("type"))
    for attachment, quoted in walk_attachments(msg.get("attachments")):
        add(
            attachment.get("title_link") or attachment.get("image_url"),
            attachment.get("title"),
            attachment.get("type") if attachment.get("type") != "file" else "",
            quoted,
        )
    return list(files.values())


def receipt(result, rid, action, *, file_id=None, message_id=None):
    msg = result.get("message") or {}
    if rid is None and isinstance(msg, dict):
        rid = msg.get("rid")
    if (
        not rid
        or not isinstance(msg, dict)
        or not msg.get("_id")
        or msg.get("rid") != rid
        or (message_id and msg["_id"] != message_id)
    ):
        raise Problem(
            f"{action} outcome unknown. Missing or inconsistent receipt in room {rid}. "
            "Check recent messages before retrying."
        )
    if file_id:
        attached = msg.get("files")
        candidates = list(attached) if isinstance(attached, list) else []
        candidates.append(msg.get("file"))
        if not any(isinstance(f, dict) and f.get("_id") == file_id for f in candidates):
            raise Problem(
                f"Attachment unverified in message {msg['_id']} of room {rid}. Check before retrying."
            )
    return f"msgId: {msg['_id']}, roomId: {rid}" + (f", ts: {msg['ts']}" if msg.get("ts") else "")


async def validate_thread(api, rid, thread_id):
    root = await api.get_message(thread_id)
    if root.get("rid") != rid or root.get("t") == "rm" or root.get("tmid"):
        raise Problem("Use an existing thread root in the destination room.")


async def upload(api, channel, file_path, message, thread_id):
    path = Path(file_path).expanduser()
    if not path.is_absolute() or not path.is_file():
        raise Problem("File not found. Supply an absolute path to a regular file.")
    if thread_id:
        identifier(thread_id, "thread ID")
    fields = {"msg": message} if message else {}
    with path.open("rb") as src:
        room = await api.destination(channel)
        if thread_id:
            await validate_thread(api, room.rid, thread_id)
            fields["tmid"] = thread_id
        endpoint = "rooms.upload" if api.legacy_upload else "rooms.media"
        result = await api.write(
            f"{endpoint}/{room.rid}",
            operation=f"{endpoint} in room {room.rid}",
            files={"file": (path.name, src)},
            data=fields if api.legacy_upload else None,
            timeout=60,
        )
    if api.legacy_upload:
        return f"File '{path.name}' sent to {channel} ({receipt(result, room.rid, 'Legacy upload')})"

    temporary = result.get("file") or {}
    if not isinstance(temporary, dict) or not temporary.get("_id"):
        raise Problem(f"Upload in room {room.rid} returned no file ID. Confirmation was not attempted.")
    file_id = identifier(temporary.get("_id"), "uploaded file ID")
    try:
        confirmed = await api.write(
            f"rooms.mediaConfirm/{room.rid}/{file_id}",
            operation="File confirmation",
            json_data=fields,
            timeout=60,
        )
        info = receipt(confirmed, room.rid, "File confirmation", file_id=file_id)
    except Problem as exc:
        raise Problem(
            f"Uploaded fileId: {file_id}, roomId: {room.rid}. {exc} "
            "Do not automatically repeat upload or confirmation."
        ) from None
    return f"File '{path.name}' sent to {channel} ({info}, fileId: {file_id})"


async def _save(response, file, budget):
    if response.status_code != 200:
        raise Problem(f"Attachment download failed (HTTP {response.status_code})")
    size = response.headers.get("content-length", "")
    if size.isdecimal() and int(size) > budget:
        raise Problem("Download exceeds the remaining byte limit")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", file["name"]).strip(" .") or "attachment"
    name = name.encode("utf-8")[:156].decode("utf-8", "ignore")
    fd, path = tempfile.mkstemp(prefix=f"rc_{file['id'][:64]}_", suffix=f"_{name}")
    complete = False
    try:
        written = 0
        with os.fdopen(fd, "wb") as target:
            async for chunk in response.aiter_bytes(chunk_size=65536):
                written += len(chunk)
                if written > budget:
                    raise Problem("Download exceeds the remaining byte limit")
                target.write(chunk)
        complete = True
        return path, written
    finally:
        if not complete:
            Path(path).unlink(missing_ok=True)


async def _download(api, file, budget):
    origin = urlsplit(api.server_url)
    url = file["url"]
    for redirect in range(6):
        target = urlsplit(url)
        local = (target.scheme, target.netloc) == (origin.scheme, origin.netloc)
        if (
            target.scheme not in ("http", "https")
            or target.username
            or target.password
            or (origin.scheme == "https" and target.scheme != "https")
            or (local and not uploaded_file_url(api.server_url, url))
        ):
            raise Problem("Unsupported attachment download destination")
        async with api._get_client().stream(
            "GET", url, headers=api._auth_headers() if local else {}, timeout=60, follow_redirects=False
        ) as response:
            if not response.is_redirect:
                return await _save(response, file, budget)
            if redirect == 5 or not response.headers.get("location"):
                raise Problem("Too many or invalid attachment redirects")
            url = urljoin(url, response.headers["location"])


async def download(api, message_id, attachment_id, max_bytes=None):
    remaining = MAX_DOWNLOAD_BYTES if max_bytes is None else max_bytes
    if remaining < 1:
        raise Problem("max_bytes must be positive")
    msg = await api.get_message(message_id)
    if msg.get("t") == "rm":
        raise Problem("Message removed. Its attachments are no longer available.")
    files = message_files(msg, api.server_url)
    if attachment_id is not None:
        files = [f for f in files if f["id"] == attachment_id]
        if not files:
            raise Problem("The selected attachment is no longer in this message; read the message again.")
    if not files:
        raise Problem(f"Message {message_id} has no supported uploaded attachments")

    paths, failures = [], []
    for file in files:
        try:
            path, written = await _download(api, file, remaining)
            paths.append(path)
            remaining -= written
        except (Problem, httpx.HTTPError, OSError, ValueError) as exc:
            failures.append(f"{file['id']}: {describe(exc)}")
    summary = f"Downloaded {len(paths)} attachment(s):\n" + "\n".join(paths)
    if failures:
        raise Problem(summary + "\nFailed attachments:\n" + "\n".join(failures))
    return summary
