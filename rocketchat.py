"""Rocket.Chat MCP server for stdio clients."""

import argparse
import logging
import math
import os
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from functools import wraps
from urllib.parse import quote

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from rocketchat_mcp import files, messages, rooms
from rocketchat_mcp.api import Problem, RocketChatAPI, describe, identifier
from rocketchat_mcp.api import username as normalize_username
from rocketchat_mcp.messages import DEFAULT_CHARS

# Keep the original module's formatting and attachment helpers importable.
format_message_line = messages.format_message_line
message_files = files.message_files
uploaded_file_url = files.uploaded_file_url
walk_attachments = files.walk_attachments

rocket_client = None
_tools = []
MODES = ("full", "read-only", "read-with-downloads")


def tool(access="read"):
    """Let FastMCP signal execution failures. Keep legacy direct Python calls textual."""

    def register(fn):
        @wraps(fn)
        async def invoke(*args, **kwargs):
            if not rocket_client:
                raise Problem("RocketChat client not initialized")
            try:
                return await fn(*args, **kwargs)
            except Exception as exc:
                # Prevent transport URLs and credential echoes from reaching the host.
                detail = describe(exc)
                if isinstance(exc, httpx.HTTPStatusError):
                    detail = rocket_client.redact(detail)
                raise Problem(detail) from None

        _tools.append((invoke, access))

        @wraps(fn)
        async def direct(*args, **kwargs):
            try:
                return await invoke(*args, **kwargs)
            except Problem as exc:
                return str(exc)

        return direct

    return register


@tool()
async def get_channel_messages(
    room_id: str,
    count: int = 20,
    offset: int = 0,
    since: str | None = None,
    until: str | None = None,
    after_id: str | None = None,
    compact: bool = False,
    max_chars: int = DEFAULT_CHARS,
) -> str:
    """Read room messages newest first by ID, slug or @username for an existing DM.

    count 1..100. For incremental reads use after_id (newest ID from the last read)
    or since. Time bounds are inclusive ISO 8601 with Z or UTC offset. Keep until
    fixed when paging with offset. Use compact for long histories.
    """
    return await messages.history(
        rocket_client, room_id, count, offset, since, until, after_id, compact, max_chars
    )


@tool()
async def search_messages(
    room_id: str,
    query: str | list[str],
    count: int = 20,
    mode: str = "auto",
    since: str | None = None,
    until: str | None = None,
    sender: str | None = None,
    scan_limit: int = 200,
    offset: int = 0,
    compact: bool = False,
    max_chars: int = DEFAULT_CHARS,
) -> str:
    """Search by room ID, slug or @username for an existing DM. Auto combines Chinese
    index hits with recent literal matches, newest first, removing duplicate IDs.

    Use mode=literal to check exact substrings in text, captions and quotes, or
    mode=server for indexed search only. A list of terms matches ANY. Filters
    (sender username, inclusive ISO timestamps with zone), lists and offset use
    literal mode. count 1..100. scan_limit caps history rows (1..1000).
    """
    return await messages.search(
        rocket_client,
        room_id,
        query,
        count,
        mode,
        since,
        until,
        sender,
        scan_limit,
        offset,
        compact,
        max_chars,
    )


@tool()
async def get_message_context(
    message_id: str,
    before: int = 5,
    after: int = 5,
    thread_count: int = 10,
    thread_offset: int = 0,
    max_chars: int = DEFAULT_CHARS,
    text_offset: int = 0,
) -> str:
    """Read a message by ID or workspace link (?msg=), with separate before/after sections and thread.

    Set before=after=thread_count=0 for just the message or to verify a sent ID.
    Use text_offset for a long target. Thread pages use thread_offset.
    """
    return await messages.context(
        rocket_client, message_id, before, after, thread_count, thread_offset, max_chars, text_offset
    )


@tool()
async def get_unread(
    summary_only: bool = False,
    max_rooms: int = 20,
    offset: int = 0,
    per_room: int = 20,
    max_chars: int = DEFAULT_CHARS,
) -> str:
    """List counted unread, alerts, mentions and threads without marking anything read.

    summary_only includes up to five unread thread root IDs per room and skips
    message requests. Otherwise show recent previews of counted
    rooms, not an exact unread boundary. Page the list with max_rooms and offset.
    """
    return await rooms.unread(rocket_client, summary_only, max_rooms, offset, per_room, max_chars)


@tool()
async def list_all_rooms(count: int = 100, offset: int = 0, kind: str = "all") -> str:
    """List rooms by kind (all, channels, groups or dm). Pagination (count 1..100) applies per kind."""
    return await rooms.list_rooms(rocket_client, count, offset, kind)


def user_info(user):
    emails = user.get("emails") or []
    address = emails[0].get("address") if emails and isinstance(emails[0], dict) else None
    return (
        f"Username: {user.get('username') or 'N/A'}\nEmail: {address or 'N/A'}"
        f"\nName: {user.get('name') or 'N/A'}"
    )


@tool()
async def list_users(count: int = 100, offset: int = 0) -> str:
    """List one page of users (count 1..100). Availability depends on workspace permissions."""
    users, info = await rooms.directory_page(rocket_client, "users.list", "users", count, offset)
    return f"Available users ({info}):\n" + "\n".join(user_info(u) for u in users)


@tool()
async def get_user_info(username: str) -> str:
    """Get a user's profile by username."""
    result = await rocket_client.async_request(
        "GET", "users.info", params={"username": username.removeprefix("@")}
    )
    user = result.get("user")
    if not user:
        raise Problem("User not found")
    return (
        f"User Information:\n{user_info(user)}\nStatus: {user.get('status', 'N/A')}"
        f"\nActive: {user.get('active', 'N/A')}\nRoles: {', '.join(user.get('roles') or [])}"
    )


@tool("download")
async def download_attachment(
    message_id: str, attachment_id: str | None = None, max_bytes: int | None = None
) -> str:
    """Download attachments to unique temporary files. Use the containing message ID
    for a quote. Supply attachment_id to select one file, otherwise download all.
    max_bytes limits the total size of saved files (default 128 MiB).
    On partial failure keep the paths of successful files and retry only failed IDs.
    """
    return await files.download(rocket_client, message_id, attachment_id, max_bytes)


@tool("write")
async def send_file(channel: str, file_path: str, message: str = "", thread_id: str | None = None) -> str:
    """Send a local file to a room ID, exact slug, #channel or @username.
    Use an absolute path and optional caption and thread root ID. Check the room
    before retrying if any upload or confirmation stage is uncertain.
    """
    return await files.upload(rocket_client, channel, file_path, message, thread_id)


async def _send(channel, text, thread_id, quote_id, client_message_id):
    if not text.strip():
        raise Problem("Message text is required")
    if thread_id:
        identifier(thread_id, "thread ID")
    if quote_id:
        identifier(quote_id, "quoted message ID")
    if client_message_id:
        identifier(client_message_id, "client message ID")
    if channel.startswith("@") and not (thread_id or quote_id or client_message_id):
        # Preserve the single-call DM path; im.create is only needed for an explicit room ID.
        name = normalize_username(channel)
        result = await rocket_client.write(
            "chat.postMessage", operation=f"DM to @{name}", json_data={"channel": f"@{name}", "text": text}
        )
        return files.receipt(result, None, "Direct message")
    room = await rocket_client.destination(channel)
    if thread_id:
        await files.validate_thread(rocket_client, room.rid, thread_id)
    if quote_id:
        original = await rocket_client.get_message(quote_id)
        if original.get("rid") != room.rid or original.get("t") == "rm":
            raise Problem("Quote an existing message from the same room")
        kind = {"c": "channel", "p": "group", "d": "direct"}[room.kind]
        name = room.rid if room.kind == "d" else room.name or room.rid
        link = f"{rocket_client.server_url}/{kind}/{quote(name, safe='')}?msg={quote_id}"
        text = f"[ ]({link}) {text}"
    thread = {"tmid": thread_id} if thread_id else {}
    if client_message_id:
        result = await rocket_client.write(
            "chat.sendMessage",
            operation=f"Send {client_message_id} to room {room.rid}",
            json_data={"message": {"_id": client_message_id, "rid": room.rid, "msg": text, **thread}},
        )
    else:
        result = await rocket_client.write(
            "chat.postMessage",
            operation=f"Send to room {room.rid}",
            json_data={"roomId": room.rid, "text": text, **thread},
        )
    return files.receipt(result, room.rid, "Message send", message_id=client_message_id)


@tool("write")
async def send_message_in_channel(
    channel: str,
    text: str,
    thread_id: str | None = None,
    quote_id: str | None = None,
    client_message_id: str | None = None,
) -> str:
    """Send to a channel or group by exact name or ID. Optional thread root and
    same-room quoted message ID. Supply a unique client_message_id to verify an
    uncertain send with get_message_context. Never blindly retry a write.
    """
    info = await _send(channel, text, thread_id, quote_id, client_message_id)
    return f"Message sent to {channel} ({info})"


@tool("write")
async def send_direct_message(
    username: str,
    text: str,
    thread_id: str | None = None,
    quote_id: str | None = None,
    client_message_id: str | None = None,
) -> str:
    """Send one DM by username. Optional thread root, same-room quote and unique
    client message ID. If uncertain, check the room or message ID before retrying.
    """
    name = normalize_username(username)
    info = await _send(f"@{name}", text, thread_id, quote_id, client_message_id)
    return f"Direct message sent to {name} ({info})"


@tool("delete")
async def delete_message(room_id: str, msg_id: str) -> str:
    """Delete a message by room ID and message ID."""
    await rocket_client.write(
        "chat.delete",
        operation=f"Delete {msg_id}",
        json_data={"roomId": identifier(room_id), "msgId": identifier(msg_id)},
    )
    return f"Message {msg_id} deleted successfully"


@tool("write")
async def create_channel(name: str) -> str:
    """Create a new channel."""
    result = await rocket_client.write(
        "channels.create", operation="Create channel", json_data={"name": name}
    )
    channel_id = (result.get("channel") or {}).get("_id")
    if not channel_id:
        raise Problem("Channel creation outcome unknown. Check the directory before retrying.")
    return f"Channel '{name}' created successfully with ID: {channel_id}"


@asynccontextmanager
async def lifespan(_server):
    try:
        if not rocket_client.auth_token:
            await rocket_client.login(rocket_client.username, rocket_client.password)
        yield {}
    finally:
        await rocket_client.close()


def build_server(mode="full"):
    if mode not in MODES:
        raise ValueError("Invalid ROCKETCHAT_MODE")
    server = FastMCP("rocketchat", log_level="ERROR", lifespan=lifespan)
    for fn, access in _tools:
        if (
            mode != "full"
            and access != "read"
            and not (access == "download" and mode == "read-with-downloads")
        ):
            continue
        server.add_tool(
            fn,
            annotations=ToolAnnotations(
                readOnlyHint=access == "read",
                destructiveHint=access == "delete",
                idempotentHint=access == "read",
                openWorldHint=True,
            ),
        )
    return server


mcp = build_server()


def start_orphan_watchdog(interval):
    """Avoid killing a healthy desktop client already launched by the OS."""
    if os.name != "posix" or interval == 0:
        return
    parent = os.getppid()

    def grandparent():
        try:
            return subprocess.run(
                ["ps", "-o", "ppid=", "-p", str(parent)], capture_output=True, text=True, timeout=5
            ).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            return ""

    def check():
        initial = grandparent()
        while True:
            time.sleep(interval)
            if os.getppid() != parent or (initial not in ("", "1") and grandparent() == "1"):
                os._exit(0)

    threading.Thread(target=check, daemon=True, name="orphan-watchdog").start()


def main():
    global rocket_client
    parser = argparse.ArgumentParser(description="RocketChat MCP Server")
    parser.add_argument("--server-url", default=os.getenv("ROCKETCHAT_SERVER_URL"))
    parser.add_argument("--username")
    parser.add_argument("--password")
    parser.add_argument("--auth-token", default=os.getenv("ROCKETCHAT_AUTH_TOKEN"))
    parser.add_argument("--user-id", default=os.getenv("ROCKETCHAT_USER_ID"))
    parser.add_argument("--no-verify-ssl", action="store_true")
    parser.add_argument("--mode", choices=MODES, default=os.getenv("ROCKETCHAT_MODE", "full"))
    parser.add_argument(
        "--upload-api", choices=("media", "legacy"), default=os.getenv("ROCKETCHAT_UPLOAD_API", "media")
    )
    args = parser.parse_args()
    if not args.server_url:
        parser.error("--server-url or ROCKETCHAT_SERVER_URL is required")
    if args.mode not in MODES or args.upload_api not in ("media", "legacy"):
        parser.error("Invalid mode or upload API")
    if not ((args.auth_token and args.user_id) or (args.username and args.password)):
        parser.error("Provide either --auth-token/--user-id or --username/--password")
    try:
        interval = float(os.getenv("ROCKETCHAT_WATCHDOG_INTERVAL", "60"))
        if not math.isfinite(interval) or interval < 0:
            raise ValueError
    except ValueError:
        parser.error("ROCKETCHAT_WATCHDOG_INTERVAL must be finite and non-negative")

    # Stdio reserves stdout. Do not create logs inside site-packages or log URLs.
    logging.getLogger().setLevel(logging.ERROR)
    logging.getLogger("httpx").setLevel(logging.ERROR)
    logging.getLogger("httpcore").setLevel(logging.ERROR)
    rocket_client = RocketChatAPI(
        args.server_url,
        args.username,
        args.password,
        args.user_id,
        args.auth_token,
        verify_ssl=not args.no_verify_ssl,
        legacy_upload=args.upload_api == "legacy",
    )
    start_orphan_watchdog(interval)
    server = mcp if args.mode == "full" else build_server(args.mode)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
