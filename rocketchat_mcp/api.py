"""Shared REST transport, error reporting and room resolution."""

import asyncio
import re
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx


class Problem(Exception):
    """A description safe to return to the calling tool."""


class Rejected(Problem):
    """The server explicitly rejected the request."""


def identifier(value, label="ID"):
    if not isinstance(value, str) or not re.fullmatch(r"[\w-]{1,256}", value, re.ASCII):
        raise Problem(f"Invalid {label}. Supply the actual ID.")
    return value


def positive(value, limit, label="count"):
    if not 1 <= value <= limit:
        raise Problem(f"{label} must be positive and at most {limit} (received {value})")
    return value


def items(response, key):
    rows = response.get(key)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise Problem(f"Invalid response: expected a list of {key}.")
    return rows


@dataclass(frozen=True)
class Room:
    rid: str
    kind: str
    name: str = ""


ROOM_TYPES = {"c": "channels", "p": "groups", "d": "im"}


def is_room_miss(error):
    if error.response.status_code not in (400, 404):
        return False
    try:
        code = error.response.json().get("errorType")
    except (ValueError, AttributeError):
        code = None
    return code in {
        None,
        "error-room-not-found",
        "error-invalid-room",
        "error-invalid-channel",
        "error-invalid-group",
        "error-invalid-room-id",
    }


class RocketChatAPI:
    def __init__(
        self,
        server_url,
        username=None,
        password=None,
        user_id=None,
        auth_token=None,
        verify_ssl=True,
        *,
        legacy_upload=False,
    ):
        self.server_url = server_url.rstrip("/")
        parsed = urlsplit(self.server_url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Use an HTTP(S) workspace URL without credentials, query or fragment")
        if not ((user_id and auth_token) or (username and password)):
            raise ValueError("Provide either username/password or user_id/auth_token")
        self.user_id = user_id if auth_token else None
        self.auth_token = auth_token if user_id else None
        self.username = username
        self.password = None if self.auth_token else password
        self.verify_ssl = verify_ssl
        self.legacy_upload = legacy_upload
        self._client = None
        self._rooms = {}

    def _get_client(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                verify=self.verify_ssl,
                timeout=httpx.Timeout(15, connect=5),
                follow_redirects=False,
            )
        return self._client

    async def close(self):
        if self._client:
            await self._client.aclose()

    async def login(self, username, password):
        result = await self.async_request("POST", "login", json_data={"user": username, "password": password})
        data = result.get("data") or {}
        if result.get("status") != "success" or not data.get("authToken") or not data.get("userId"):
            raise Problem("Login failed")
        self.auth_token, self.user_id = data["authToken"], data["userId"]
        self.password = None

    def _auth_headers(self):
        return {"X-Auth-Token": self.auth_token, "X-User-Id": self.user_id}

    def redact(self, text):
        for secret in (self.auth_token, self.password):
            if secret:
                text = text.replace(secret, "[redacted]")
        return re.sub(r"https?://\S+", "[url]", text)[:1200]

    def _decode(self, response, method, endpoint):
        try:
            data = response.json()
        except ValueError:
            data = None
        details = []
        if isinstance(data, dict):
            for key in ("errorType", "error", "message"):
                value = data.get(key)
                if isinstance(value, str) and value and value not in details:
                    details.append(value)
        why = self.redact(" | ".join(details) or response.reason_phrase)
        if not response.is_success:
            status = response.status_code
            if status == 429:
                retry = response.headers.get("Retry-After", "")
                why += f" (retry after {retry}s)" if retry.isdecimal() else " (rate limited, retry later)"
            raise httpx.HTTPStatusError(
                f"{method} {endpoint} failed (HTTP {status}): {why}",
                request=response.request,
                response=response,
            )
        if not isinstance(data, dict):
            raise Problem(f"{method} {endpoint} returned invalid JSON")
        if data.get("success") is False or data.get("status") == "error":
            raise Rejected(f"{method} {endpoint} failed: {why}")
        if endpoint != "login" and data.get("success") is not True:
            raise Problem(f"{method} {endpoint} did not confirm success")
        return data

    async def async_request(
        self, method: str, endpoint: str, json_data=None, params=None, *, files=None, data=None, timeout=None
    ):
        """Retry transport errors once on GET. A write may have reached the server."""
        headers = {} if endpoint == "login" else self._auth_headers()
        url = f"{self.server_url}/api/v1/{endpoint}"
        options = {}
        if timeout is not None:
            options["timeout"] = timeout
        elif method == "GET":
            options["timeout"] = httpx.Timeout(8, connect=4)
        name = endpoint.split("/")[0]
        for attempt in range(2):
            try:
                response = await self._get_client().request(
                    method,
                    url,
                    headers=headers,
                    json=json_data,
                    params=params,
                    files=files,
                    data=data,
                    **options,
                )
                return self._decode(response, method, name)
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                if method == "GET" and attempt == 0:
                    await asyncio.sleep(0.2)
                    continue
                attempts = " after two attempts" if attempt else ""
                raise Problem(f"{method} {name}: {type(exc).__name__}{attempts}") from None

    async def write(self, endpoint, *, operation, **options):
        """Explicitly distinguish rejection from an unconfirmed write."""
        try:
            return await self.async_request("POST", endpoint, **options)
        except Rejected as exc:
            raise Problem(f"{operation} rejected. {exc}") from None
        except (httpx.HTTPError, Problem) as exc:
            detail = describe(exc)
            if isinstance(exc, httpx.HTTPStatusError) and 400 <= exc.response.status_code < 500:
                if exc.response.status_code != 408:
                    raise Problem(f"{operation} rejected. {detail}") from None
            raise Problem(f"{operation} outcome unknown. Check the room before retrying. {detail}") from None

    async def get_message(self, message_id):
        result = await self.async_request(
            "GET", "chat.getMessage", params={"msgId": identifier(message_id, "message ID")}
        )
        message = result.get("message")
        if not isinstance(message, dict) or message.get("_id") != message_id:
            raise Problem("Message lookup returned no matching message")
        return message

    async def resolve(self, value, *, fresh=False):
        """Never use a cached name to select the destination of a write."""
        value = value.strip()
        if value.startswith("@"):
            # Read only existing DMs. Creating a missing room is a separate write.
            handle = username(value).casefold()
            subs = items(await self.async_request("GET", "subscriptions.get"), "update")
            matches = {
                sub.get("rid")
                for sub in subs
                if sub.get("t") == "d" and (sub.get("name") or "").casefold() == handle
            }
            if len(matches) != 1:
                raise Problem("No unique existing DM for this username. Use its room ID. No DM was created.")
            return Room(identifier(matches.pop(), "DM room ID"), "d")
        name_only = value.startswith("#")
        key = value.removeprefix("#")
        if not key:
            raise Problem("A room ID or name is required")
        cached = self._rooms.get(value)
        if not fresh and cached and cached[0] > time.monotonic():
            return cached[1]
        for param in ["roomName"] if name_only else ["roomId", "roomName"]:
            try:
                data = await self.async_request("GET", "rooms.info", params={param: key})
            except httpx.HTTPStatusError as exc:
                if not is_room_miss(exc):
                    raise
                continue
            raw = data.get("room") or {}
            rid = identifier(raw.get("_id"), "room ID")
            if param == "roomId" and rid != key:
                raise Problem("Room ID mismatch. Verify the destination.")
            room = Room(rid, raw.get("t", ""), raw.get("name") or "")
            if room.kind not in ROOM_TYPES:
                raise Problem("Unsupported room type")
            break
        else:
            # Some workspaces keep a separate display name for private groups.
            # Never guess by substring or pick the first ambiguous recipient.
            subs = items(await self.async_request("GET", "subscriptions.get"), "update")
            matches = {
                s.get("rid")
                for s in subs
                if s.get("t") in ("c", "p")
                and key.casefold() in {str(s.get(k) or "").casefold() for k in ("name", "fname")}
            }
            if len(matches) != 1:
                raise Problem("Room not found or ambiguous. Use its room ID or exact workspace slug.")
            rid = identifier(matches.pop(), "room ID")
            data = await self.async_request("GET", "rooms.info", params={"roomId": rid})
            raw = data.get("room") or {}
            if (
                raw.get("_id") != rid
                or raw.get("t") not in ("c", "p")
                or not any(key.casefold() == str(raw.get(k) or "").casefold() for k in ("name", "fname"))
            ):
                raise Problem("Room name changed. Use the current room ID.")
            room = Room(rid, raw["t"], raw.get("name") or "")
        if len(self._rooms) >= 256:
            self._rooms.clear()
        self._rooms[value] = (time.monotonic() + (300 if value == room.rid else 60), room)
        return room

    async def destination(self, channel):
        channel = channel.strip()
        if not channel.startswith("@"):
            return await self.resolve(channel, fresh=True)
        name = username(channel)
        result = await self.write("im.create", operation="Open DM", json_data={"username": name})
        raw = result.get("room") or {}
        return Room(identifier(raw.get("_id"), "DM room ID"), "d")

    async def history(self, room, params, *, window=False):
        endpoint = ROOM_TYPES[room.kind] + (".history" if window else ".messages")
        try:
            response = await self.async_request("GET", endpoint, params={"roomId": room.rid, **params})
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 403 or is_room_miss(exc):
                for key, (_, cached) in list(self._rooms.items()):
                    if cached == room:
                        self._rooms.pop(key)
            raise
        messages = items(response, "messages")
        if any(m.get("rid") and m["rid"] != room.rid for m in messages):
            raise Problem("History returned a different room")
        return messages, response.get("total")


def username(value):
    name = value.strip().removeprefix("@")
    if not name or re.search(r"[@#,/\s]", name):
        raise Problem("Specify one username")
    return name


def describe(exc):
    if isinstance(exc, (Problem, httpx.HTTPStatusError)):
        return str(exc) or type(exc).__name__
    return type(exc).__name__
