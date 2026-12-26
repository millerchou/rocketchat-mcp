"""Offline protocol tests. All REST requests terminate in MockTransport."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from mcp import types
from mcp.shared.memory import create_connected_server_and_client_session

import rocketchat as rc
from rocketchat_mcp import files

SERVER = "https://chat.example.com"
START = "2026-01-01T00:00:00.000Z"


def ok(**fields):
    return httpx.Response(200, json={"success": True, **fields})


def error(status, reason):
    return httpx.Response(status, json={"success": False, "errorType": reason})


def room(rid="room", kind="p"):
    return ok(room={"_id": rid, "t": kind, "name": "team"})


def msg(mid, text="hello", **fields):
    return {"_id": mid, "rid": "room", "msg": text, "u": {"username": "alex"}, "ts": START, **fields}


def receipt(mid="sent", **fields):
    return ok(message=msg(mid, **fields))


class ToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.previous = rc.rocket_client
        self.api = rc.RocketChatAPI(SERVER, auth_token="test-secret", user_id="u")
        self.api._client = httpx.AsyncClient(transport=httpx.MockTransport(self.respond))
        rc.rocket_client = self.api
        self.queue = []
        self.requests = []
        self.server = rc.mcp._mcp_server

    async def asyncTearDown(self):
        await self.api.close()
        rc.rocket_client = self.previous

    async def respond(self, request):
        self.requests.append(request)
        if hasattr(self, "handler"):
            return await self.handler(request)
        result = self.queue.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    @property
    def paths(self):
        return [r.url.path.removeprefix("/api/v1/") for r in self.requests]

    async def call(self, tool, *, fail=False, **args):
        request = types.CallToolRequest(
            method="tools/call", params=types.CallToolRequestParams(name=tool, arguments=args)
        )
        response = (await self.server.request_handlers[types.CallToolRequest](request)).root
        text = response.content[0].text
        self.assertEqual(response.isError, fail, text)
        if not fail:
            self.assertEqual(response.structuredContent["result"], text)
        return text

    async def send(self, channel="room", fail=False, **kwargs):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "测试.txt"
            file.write_bytes(b"local test document")
            return await self.call("send_file", channel=channel, file_path=str(file), fail=fail, **kwargs)

    async def test_two_step_private_group_and_caption(self):
        self.queue = [room(), ok(file={"_id": "f1"}), receipt(file={"_id": "f1"})]
        result = await self.send("#team", message="caption")
        self.assertEqual(self.paths, ["rooms.info", "rooms.media/room", "rooms.mediaConfirm/room/f1"])
        self.assertEqual(self.requests[0].url.params["roomName"], "team")
        self.assertIn("multipart/form-data", self.requests[1].headers["content-type"])
        self.assertIn(b"local test document", self.requests[1].content)
        self.assertNotIn(b"caption", self.requests[1].content)
        self.assertEqual(json.loads(self.requests[-1].content), {"msg": "caption"})
        self.assertTrue(all(r.headers["X-Auth-Token"] == "test-secret" for r in self.requests))
        for expected in ("fileId: f1", "msgId: sent", "roomId: room"):
            self.assertIn(expected, result)

    async def test_dm_file_in_thread(self):
        self.queue = [
            room(kind="d"),
            receipt("thread"),
            ok(file={"_id": "f1"}),
            receipt(files=[{"_id": "f1"}]),
        ]
        await self.send("@alex", thread_id="thread")
        self.assertEqual(self.paths[:2], ["im.create", "chat.getMessage"])
        self.assertEqual(json.loads(self.requests[0].content), {"username": "alex"})
        self.assertEqual(json.loads(self.requests[-1].content), {"tmid": "thread"})

    async def test_legacy_upload_requires_explicit_mode(self):
        self.api.legacy_upload = True
        self.queue = [room(kind="c"), receipt()]
        await self.send(message="legacy")
        self.assertEqual(self.paths, ["rooms.info", "rooms.upload/room"])
        self.assertIn(b"legacy", self.requests[-1].content)

    async def test_upload_404_keeps_reason_and_never_falls_back(self):
        self.queue = [room(), error(404, "missing-upload-route test-secret")]
        text = await self.send(fail=True)
        self.assertIn("HTTP 404", text)
        self.assertIn("missing-upload-route", text)
        self.assertNotIn("test-secret", text)
        self.assertEqual(self.paths, ["rooms.info", "rooms.media/room"])

    async def test_no_confirm_without_file_id(self):
        self.queue = [room(), ok(file={})]
        self.assertIn("no file ID", await self.send(fail=True))
        self.assertEqual(len(self.requests), 2)

    async def test_confirm_timeout_or_invalid_receipt_preserves_upload_id(self):
        for result in [
            httpx.ReadTimeout(""),
            ok(message=None),
            receipt(rid="other"),
            receipt(),
            receipt(file={"_id": "other"}),
            error(400, "invalid-file"),
        ]:
            with self.subTest(response=type(result).__name__):
                self.requests.clear()
                self.queue = [room(), ok(file={"_id": "f1"}), result]
                text = await self.send(fail=True)
                self.assertIn("fileId: f1", text)
                self.assertIn("roomId: room", text)
                self.assertEqual(self.paths, ["rooms.info", "rooms.media/room", "rooms.mediaConfirm/room/f1"])

    async def test_write_timeout_unknown_and_no_replay(self):
        self.queue = [httpx.ReadTimeout("")]
        text = await self.call("send_direct_message", username="@alex", text="hello", fail=True)
        self.assertIn("outcome unknown", text)
        self.assertIn("ReadTimeout", text)
        self.assertEqual(self.paths, ["chat.postMessage"])
        self.assertEqual(json.loads(self.requests[0].content), {"channel": "@alex", "text": "hello"})

    async def test_thread_quote_and_custom_id(self):
        self.queue = [room(), receipt("parent"), receipt("original"), receipt("unique")]
        text = await self.call(
            "send_message_in_channel",
            channel="#team",
            text="reply",
            thread_id="parent",
            quote_id="original",
            client_message_id="unique",
        )
        self.assertEqual(self.paths[-1], "chat.sendMessage")
        body = json.loads(self.requests[-1].content)["message"]
        self.assertEqual(
            body,
            {
                "rid": "room",
                "tmid": "parent",
                "_id": "unique",
                "msg": f"[ ]({SERVER}/group/team?msg=original) reply",
            },
        )
        self.assertIn("msgId: unique", text)

    async def test_cross_room_quote_is_not_sent(self):
        self.queue = [room(), receipt("original", rid="other")]
        await self.call("send_message_in_channel", channel="room", text="no", quote_id="original", fail=True)
        self.assertTrue(all(r.method == "GET" for r in self.requests))

    async def test_read_retry_keeps_phase_no_blind_probing(self):
        self.queue = [httpx.ConnectTimeout(""), httpx.ConnectTimeout("")]
        text = await self.call("get_channel_messages", room_id="room", fail=True)
        self.assertEqual(self.paths, ["rooms.info", "rooms.info"])
        self.assertIn("ConnectTimeout", text)
        self.assertIn("rooms.info", text)

    async def test_rate_limit_and_permissions_are_final(self):
        for status in (401, 403, 429, 503):
            with self.subTest(status=status):
                self.requests.clear()
                self.api._rooms.clear()
                self.queue = [room(), error(status, "denied")]
                text = await self.call("get_channel_messages", room_id="room", fail=True)
                self.assertEqual(self.paths, ["rooms.info", "groups.messages"])
                self.assertIn(f"HTTP {status}", text)

    async def test_application_rejection_is_an_error(self):
        self.queue = [httpx.Response(200, json={"success": False, "error": "no permission"})]
        text = await self.call("create_channel", name="team", fail=True)
        self.assertIn("rejected", text)
        self.assertIn("no permission", text)

    async def test_read_cache_expires_and_writes_revalidate(self):
        self.queue = [room("old"), room("new"), room("third")]
        with patch("rocketchat_mcp.api.time", spec=["monotonic"]) as clock:
            clock.monotonic.return_value = 1
            self.assertEqual((await self.api.resolve("#team")).rid, "old")
            self.assertEqual((await self.api.resolve("#team")).rid, "old")
            clock.monotonic.return_value = 62
            self.assertEqual((await self.api.resolve("#team")).rid, "new")
            self.assertEqual((await self.api.destination("#team")).rid, "third")
        self.assertEqual(len(self.requests), 3)

    async def test_ambiguous_display_name_rejected(self):
        self.queue = [
            error(400, "error-room-not-found"),
            ok(update=[{"rid": rid, "fname": "团队", "t": "p"} for rid in ("a", "b")]),
        ]
        text = await self.send("#团队", fail=True)
        self.assertIn("ambiguous", text)
        self.assertTrue(all(r.method == "GET" for r in self.requests))

    async def test_read_modes_block_by_name_on_wire(self):
        for mode in ("full", "read-with-downloads", "read-only"):
            definitions = {d.name: d for d in await rc.build_server(mode).list_tools()}
            self.assertEqual("send_file" in definitions, mode == "full")
            self.assertEqual("download_attachment" in definitions, mode != "read-only")
            self.assertTrue(definitions["search_messages"].annotations.readOnlyHint)
        async with create_connected_server_and_client_session(
            rc.build_server("read-only")._mcp_server
        ) as client:
            result = await client.call_tool("send_direct_message", {"username": "alex", "text": "no"})
            self.assertTrue(result.isError)
            self.assertFalse(self.requests)

    async def test_dm_pagination_uses_a_unique_server_sort_before_slicing(self):
        dms = [{"_id": f"r{i}", "usernames": ["me", f"name{i}"]} for i in range(10)]

        async def handler(request):
            params = request.url.params
            endpoint = request.url.path.split("/")[-1]
            if endpoint == "channels.list":
                return ok(channels=[])
            if endpoint == "groups.list":
                return ok(groups=[])
            if endpoint == "users.list":
                return ok(users=[])
            start = int(params["offset"])
            # Without a unique order, four rooms drift from the first page to the second.
            rows = dms if not start else dms[4:9] + dms[:4] + dms[9:]
            if json.loads(params.get("sort", "{}")) == {"_id": 1}:
                rows = sorted(rows, key=lambda x: x["_id"])
            return ok(ims=rows[start : start + int(params["count"])], total=len(rows))

        self.handler = handler
        first = await self.call("list_all_rooms", count=5, kind="all")
        second = await self.call("list_all_rooms", count=5, offset=5, kind="dm")
        self.assertEqual([i for i in range(10) if f"ID: r{i})" in first], list(range(5)))
        self.assertEqual([i for i in range(10) if f"ID: r{i})" in second], list(range(5, 10)))
        await self.call("list_users", count=5)
        for request in self.requests:
            self.assertEqual(json.loads(request.url.params["sort"])["_id"], 1)

    async def test_chinese_partial_index_merges_recent_first_and_excludes_removed(self):
        old = [msg(f"old-{i}", "/garden/睡莲/") for i in range(10)]
        recent = [
            msg(f"latest-{i}", "池里的睡莲", ts=f"2026-01-02T00:00:0{i}.000Z") for i in reversed(range(5))
        ]
        self.queue = [
            room(),
            ok(messages=old + [recent[0], msg("gone", "睡莲")]),
            ok(messages=recent + [msg("gone", t="rm"), old[0]]),
            ok(messages=[]),
        ]
        text = await self.call("search_messages", room_id="room", query="睡莲")
        self.assertIn("scanned=7", text)
        self.assertIn("shown=15", text)
        self.assertNotIn("id: gone", text)
        self.assertEqual(text.count("id: latest-4)"), 1)
        self.assertEqual(text.count("id: old-0)"), 1)
        self.assertLess(text.index("id: latest-4"), text.index("id: latest-0"))
        self.assertLess(text.index("id: latest-0"), text.index("id: old-1"))
        self.assertEqual(self.paths.count("chat.search"), 1)

    async def test_merged_limit_prefers_latest_and_tracks_raw_history_offset(self):
        old = msg("old", "睡莲")
        self.queue = [
            room(),
            ok(messages=[old]),
            ok(messages=[msg("new", "睡莲", ts="2026-01-02T00:00:00.000Z"), old]),
        ]
        text = await self.call("search_messages", room_id="room", query="睡莲", count=1)
        self.assertIn("id: new", text)
        self.assertNotIn("id: old", text)
        self.assertIn("offset=1", text)

    async def test_partial_scan_preserves_index_hits_as_incomplete(self):
        self.queue = [room(), ok(messages=[msg("old", "睡莲")]), error(429, "rate-limited")]
        text = await self.call("search_messages", room_id="room", query="睡莲", fail=True)
        self.assertIn("HTTP 429", text)
        self.assertIn("id: old", text)
        self.assertIn("Incomplete", text)
        self.assertEqual(self.paths, ["rooms.info", "chat.search", "groups.history"])

    async def test_auto_retains_tokenized_index_hit_and_uses_current_record(self):
        self.queue = [
            room(),
            ok(messages=[msg("one", "earlier")]),
            ok(messages=[msg("one", "白色的花")]),
            ok(messages=[]),
        ]
        text = await self.call("search_messages", room_id="room", query="白花")
        self.assertIn("白色的花", text)
        self.assertNotIn("earlier", text)
        self.assertEqual(text.count("id: one"), 1)

    async def test_merged_page_skips_no_history_on_character_limit(self):
        self.queue = [
            room(),
            ok(messages=[msg("index", "百合" * 500, ts="2026-01-02T00:00:00.000Z")]),
            ok(messages=[msg("a"), msg("b", "百合")]),
            ok(messages=[]),
        ]
        text = await self.call("search_messages", room_id="room", query="百合", max_chars=512)
        self.assertIn("id: index", text)
        self.assertNotIn("id: b", text)
        self.assertIn("continue mode=literal with same until and offset=1", text)

    async def test_existing_dm_read_does_not_create_rooms(self):
        subs = [{"t": "d", "name": "alex", "rid": "room"}, {"t": "p", "name": "alex", "rid": "group"}]

        async def handler(request):
            if request.url.path.endswith("subscriptions.get"):
                return ok(update=subs)
            return ok(messages=[msg("d1")])

        self.handler = handler
        text = await self.call("get_channel_messages", room_id="@alex", count=2)
        self.assertIn("id: d1", text)
        text = await self.call("search_messages", room_id="@Alex", query="hello")
        self.assertIn("id: d1", text)
        self.assertIn("im.messages", self.paths)
        self.assertIn("chat.search", self.paths)
        self.assertTrue(all(r.method == "GET" for r in self.requests))
        self.assertTrue(
            all(
                r.url.params.get("roomId") == "room"
                for r in self.requests
                if not r.url.path.endswith("subscriptions.get")
            )
        )

    async def test_ambiguous_or_absent_dm_does_not_guess(self):
        for names in ([], ["alex", "Alex"], ["other"]):
            self.queue = [
                ok(
                    update=[
                        {"rid": f"id{i}", "t": "d", "name": n, "fname": "alex"} for i, n in enumerate(names)
                    ]
                )
            ]
            text = await self.call("get_channel_messages", room_id="@alex", fail=True)
            self.assertIn("room ID", text)
        self.assertEqual(self.paths, ["subscriptions.get"] * 3)

    async def test_context_splits_neighbors_and_shows_empty_side(self):
        self.queue = [
            receipt("middle"),
            ok(
                messages=[
                    msg("right", ts="2026-01-01T02:00:00.000Z"),
                    msg("middle"),
                    msg("left", ts="2025-12-31T23:59:59.000Z"),
                ]
            ),
            receipt("last"),
            ok(messages=[msg("last")]),
        ]
        text = await self.call("get_message_context", message_id="middle", before=2, after=2)
        self.assertEqual(text.count("id: middle"), 1)
        self.assertLess(text.index("Before target"), text.index("id: left"))
        self.assertLess(text.index("id: left"), text.index("After target"))
        self.assertLess(text.index("After target"), text.index("id: right"))
        empty = await self.call("get_message_context", message_id="last")
        self.assertIn("After target (0", empty)

    async def test_thread_ids_in_summary_and_preview(self):
        sub = {"rid": "room", "t": "p", "unread": 0, "tunread": [f"root{i}" for i in range(7)]}
        self.queue = [ok(update=[sub]), ok(update=[sub])]
        for summary in (True, False):
            text = await self.call("get_unread", summary_only=summary)
            self.assertIn("unread threads: 7", text)
            self.assertIn("root0", text)
            self.assertIn("root4", text)
            self.assertIn("2 more", text)
            self.assertNotIn("root6", text)
        self.assertEqual(self.paths, ["subscriptions.get", "subscriptions.get"])

    async def test_count_101_rejected_without_io(self):
        for tool, args in [
            ("get_channel_messages", {"room_id": "room"}),
            ("search_messages", {"room_id": "room", "query": "x"}),
            ("list_all_rooms", {}),
            ("list_users", {}),
        ]:
            text = await self.call(tool, count=101, fail=True, **args)
            self.assertIn("100", text)
        self.assertFalse(self.requests)

    async def test_long_message_has_usable_continuation(self):
        long = msg("long", "x" * 1000)
        self.queue = [room(), ok(messages=[long]), ok(message=long)]
        text = await self.call("get_channel_messages", room_id="room", max_chars=512)
        self.assertIn("get_message_context", text)
        self.assertIn("long", text)
        self.assertLessEqual(len(text.split("\n", 1)[1]), 512)
        full = await self.call("get_message_context", message_id="long", before=0, after=0)
        self.assertIn("x" * 1000, full)

    async def test_bot_text_is_searchable_and_visible(self):
        bot = msg("bot", "", attachments=[{"text": "春日花开"}])
        self.queue = [room(), ok(messages=[bot]), ok(messages=[])]
        text = await self.call("search_messages", room_id="room", mode="literal", query="花开")
        self.assertIn("id: bot", text)
        self.assertIn("春日花开", text)
        self.assertNotIn("Quote from", text)

    async def test_chinese_miss_scans_bounded_history_without_duplicate_rows(self):
        self.queue = [
            room(),
            ok(messages=[]),
            ok(messages=[msg("m1", "hello"), msg("m2", "明天去看流星雨")]),
            ok(messages=[msg("m2", "明天去看流星雨"), msg("m3", "hi")]),
        ]
        text = await self.call("search_messages", room_id="room", query="流星雨", scan_limit=4)
        self.assertEqual(self.paths, ["rooms.info", "chat.search", "groups.history", "groups.history"])
        self.assertEqual(text.count("id: m2"), 1)
        self.assertIn("scanned=4", text)
        self.assertIn("offset=4", text)
        first, last = (r.url.params for r in self.requests[-2:])
        self.assertEqual(first["latest"], last["latest"])
        self.assertEqual((last["count"], last["offset"]), ("2", "2"))

    async def test_explicit_server_only_hit_and_miss(self):
        self.queue = [room(), ok(messages=[msg("m1", "流星雨")]), ok(messages=[])]
        self.assertIn(
            "id: m1", await self.call("search_messages", room_id="room", query="流星", mode="server")
        )
        text = await self.call("search_messages", room_id="room", query="流星", mode="server")
        self.assertIn("not scanned", text)
        self.assertEqual(self.paths, ["rooms.info", "chat.search", "chat.search"])

    async def test_literal_search_filters_authors_and_removed_messages(self):
        self.queue = [
            room(kind="d"),
            ok(
                messages=[
                    msg("quoted", "", attachments=[{"message_link": "/quote", "text": "流星"}]),
                    msg("caption", "", attachments=[{"description": "A caption"}]),
                    msg("removed", "流星", t="rm"),
                    msg("unrelated", "流星", u={"username": "bob"}),
                ]
            ),
            ok(messages=[]),
        ]
        text = await self.call(
            "search_messages",
            room_id="room",
            query=["流星", "CAPTION"],
            sender="@Alex",
            since="2026-01-01T08:00:00+08:00",
        )
        self.assertEqual(self.paths, ["rooms.info", "im.history", "im.history"])
        self.assertEqual(self.requests[1].url.params["oldest"], START)
        self.assertIn("id: quoted", text)
        self.assertIn("id: caption", text)
        self.assertNotIn("id: removed", text)
        self.assertNotIn("id: unrelated", text)

    async def test_time_window_and_same_timestamp_resume(self):
        self.queue = [room(kind="c"), receipt("last"), ok(messages=[msg("last"), msg("same-ms")])]
        text = await self.call("get_channel_messages", room_id="room", after_id="last", count=2, until=START)
        self.assertIn("id: same-ms", text)
        self.assertNotIn("id: last", text)
        self.assertIn("offset=2", text)
        self.assertEqual(self.paths[-1], "channels.history")
        params = self.requests[-1].url.params
        self.assertEqual((params["oldest"], params["latest"], params["inclusive"]), (START, START, "true"))

    async def test_truncation_resumes_before_unrendered_row(self):
        self.queue = [room(), ok(messages=[msg("a", "a" * 900), msg("b")])]
        text = await self.call("get_channel_messages", room_id="room", offset=3, max_chars=512)
        self.assertIn("truncated", text)
        self.assertNotIn("id: b", text)
        self.assertIn("offset=4", text)

    async def test_literal_paging_carries_scan_position_not_match_index(self):
        self.queue = [room(), ok(messages=[msg("a", "123" * 200), msg("b", "ignored"), msg("c", "123")])]
        text = await self.call(
            "search_messages", room_id="room", mode="literal", query="123", max_chars=512, count=2, offset=15
        )
        self.assertIn("offset=17", text)
        self.assertIn("character limit", text)
        self.assertNotIn("id: c", text)

    async def test_bad_windows_and_pagination_do_not_fetch(self):
        for args in [
            {"count": 0},
            {"offset": -5},
            {"since": "2026-01-01"},
            {"since": "2026-02-01T00:00:00Z", "until": START},
        ]:
            with self.subTest(args=args):
                await self.call("get_channel_messages", room_id="room", fail=True, **args)
        self.assertFalse(self.requests)

    async def test_context_keeps_anchor_thread_and_neighbors(self):
        self.queue = [
            receipt("target", tmid="parent"),
            receipt("parent"),
            ok(messages=[msg("target"), msg("reply", tmid="parent")], total=2),
            ok(
                messages=[
                    msg("after", ts="2026-01-01T01:00:00.000Z"),
                    msg("target"),
                    msg("before", ts="2025-12-31T23:59:00.000Z"),
                ]
            ),
        ]
        text = await self.call("get_message_context", message_id=SERVER + "/group/team?msg=target")
        for mid in ("parent", "reply", "before", "target", "after"):
            self.assertEqual(text.count(f"(id: {mid})"), 1)
        self.assertEqual(self.requests[-1].url.params["aroundId"], "target")
        self.assertEqual(self.paths[2], "chat.getThreadMessages")

    async def test_reject_other_workspace_permalinks(self):
        await self.call(
            "get_message_context", message_id="https://other.example.com/channel/team?msg=m", fail=True
        )
        self.assertFalse(self.requests)

    async def test_unread_summary_keeps_alert_only_and_unread_threads(self):
        self.queue = [
            ok(
                update=[
                    {"rid": "a", "alert": True, "unread": 0, "t": "p"},
                    {"rid": "b", "unread": 0, "t": "d", "tunread": ["thread"]},
                    {"rid": "c", "unread": 1, "t": "c", "userMentions": 1},
                ]
            )
        ]
        text = await self.call("get_unread", summary_only=True)
        self.assertIn("0 unread, alert", text)
        self.assertIn("unread threads: 1", text)
        self.assertIn("userMentions: 1", text)
        self.assertEqual(self.paths, ["subscriptions.get"])

    async def test_unread_previews_interleave_with_limit_and_keep_partial_results(self):
        first_four = asyncio.Event()
        release = asyncio.Event()
        entered = []

        async def handler(request):
            if request.url.path.endswith("subscriptions.get"):
                return ok(update=[{"rid": str(i), "unread": 120, "t": "p"} for i in range(6)])
            rid = request.url.params["roomId"]
            entered.append(rid)
            if len(entered) == 4:
                first_four.set()
            await release.wait()
            if rid == "1":
                return error(403, "not-allowed")
            return ok(messages=[msg("from-" + rid, rid=rid)])

        self.handler = handler
        task = asyncio.create_task(self.call("get_unread", fail=True))
        try:
            await asyncio.wait_for(first_four.wait(), timeout=2)
            await asyncio.sleep(0)
            self.assertEqual(len(entered), 4)
        finally:
            release.set()
        result = await task
        self.assertEqual(len(entered), 6)
        self.assertIn("HTTP 403", result)
        self.assertIn("1/120", result)
        self.assertIn("from-5", result)
        self.assertEqual(self.requests[1].url.params["count"], "20")

    async def test_room_directory_keeps_dm_on_channel_denial(self):
        self.queue = [
            error(403, "denied"),
            ok(groups=[], total=0),
            ok(ims=[{"_id": "d1", "usernames": ["user"]}], total=5),
        ]
        result = await self.call("list_all_rooms", count=1, offset=2, fail=True)
        self.assertIn("HTTP 403", result)
        self.assertIn("[DM] user", result)
        self.assertIn("offset=3", result)
        self.assertEqual(self.requests[-1].url.params["offset"], "2")

    async def test_removed_attachment_does_not_get_a_url_or_trigger_download(self):
        message = msg("removed", "old text", t="rm", files=[{"_id": "f", "name": "gone.txt"}])
        self.queue = [ok(message=message)]
        line = rc.format_message_line(message, server_url=SERVER)
        self.assertNotIn("old text", line)
        self.assertNotIn("download_attachment", line)
        self.assertIn("removed", await self.call("download_attachment", message_id="removed", fail=True))
        self.assertEqual(self.paths, ["chat.getMessage"])

    async def test_partial_download_preserves_good_paths_and_cleans_bad_files(self):
        self.queue = [
            receipt("m", files=[{"_id": "a", "name": "ok.txt"}, {"_id": "b", "name": "large.txt"}]),
            httpx.Response(200, content=b"ok"),
            httpx.Response(200, content=b"large"),
        ]
        real_mkstemp = tempfile.mkstemp
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(files, "MAX_DOWNLOAD_BYTES", 5),
            patch.object(tempfile, "mkstemp", side_effect=lambda **kw: real_mkstemp(dir=tmp, **kw)),
        ):
            text = await self.call("download_attachment", message_id="m", fail=True)
            self.assertIn("Failed attachments", text)
            self.assertEqual(len(os.listdir(tmp)), 1)
            self.assertIn(str(next(Path(tmp).iterdir())), text)

    async def test_subpath_is_part_of_upload_origin(self):
        result = rc.message_files({"file": {"_id": "a", "name": "x.png"}}, SERVER + "/chat")
        self.assertEqual(result[0]["url"], SERVER + "/chat/file-upload/a/x.png")
        self.assertIsNone(rc.uploaded_file_url(SERVER + "/chat", SERVER + "/elsewhere/file-upload/a/x.png"))

    async def test_wire_reports_timeout_and_structured_success(self):
        self.queue = [httpx.ReadTimeout(""), ok(users=[{"username": "alex"}], total=3)]
        async with create_connected_server_and_client_session(self.server) as client:
            failure = await client.call_tool("send_direct_message", {"username": "alex", "text": "hello"})
            success = await client.call_tool("list_users", {"count": 1})
        self.assertTrue(failure.isError)
        self.assertIn("outcome unknown", failure.content[0].text)
        self.assertFalse(success.isError)
        self.assertIn("continue offset=1", success.structuredContent["result"])

    async def test_login_uses_same_connection_and_closes_on_shutdown(self):
        self.api.username = "user"
        self.api.auth_token = self.api.user_id = None
        self.api.password = "test-password"
        self.queue = [
            httpx.Response(200, json={"status": "success", "data": {"authToken": "t", "userId": "x"}}),
            ok(user={"username": "alex"}),
        ]
        async with create_connected_server_and_client_session(self.server) as client:
            result = await client.call_tool("get_user_info", {"username": "alex"})
        self.assertFalse(result.isError)
        self.assertEqual(self.paths, ["login", "users.info"])
        self.assertNotIn("X-Auth-Token", self.requests[0].headers)
        self.assertEqual(self.requests[-1].headers["X-Auth-Token"], "t")
        self.assertIsNone(self.api.password)
        self.assertTrue(self.api._client.is_closed)

    async def test_plain_channel_receipt_checks_room_id(self):
        self.queue = [room(), receipt(rid="different")]
        result = await self.call("send_message_in_channel", channel="room", text="test", fail=True)
        self.assertIn("outcome unknown", result)
        self.assertEqual(json.loads(self.requests[-1].content), {"text": "test", "roomId": "room"})

    async def test_history_metadata_advertises_a_server_capped_page(self):
        self.queue = [room(), ok(messages=[msg("one")], total=10)]
        result = await self.call("get_channel_messages", room_id="room", count=5)
        self.assertIn("offset=1", result)

    async def test_partial_context_still_delivers_target_and_neighbors(self):
        self.queue = [
            receipt("m", tcount=2),
            error(403, "threads-disabled"),
            ok(messages=[msg("m"), msg("adjacent")]),
        ]
        result = await self.call("get_message_context", message_id="m", fail=True)
        self.assertIn("id: m", result)
        self.assertIn("id: adjacent", result)
        self.assertIn("threads-disabled", result)

    async def test_incomplete_stream_is_removed(self):
        class Interrupted(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"x" * 65536
                raise httpx.ReadError("stream interrupted")

        self.queue = [
            receipt("m", files=[{"_id": "id", "name": "test.txt"}]),
            httpx.Response(200, stream=Interrupted()),
        ]
        original = tempfile.mkstemp
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(tempfile, "mkstemp", side_effect=lambda **kw: original(dir=tmp, **kw)),
        ):
            result = await self.call("download_attachment", message_id="m", fail=True)
            self.assertIn("ReadError", result)
            self.assertEqual(os.listdir(tmp), [])

    async def test_transient_read_recovers_but_does_not_repeat_a_success(self):
        self.queue = [httpx.ReadTimeout(""), ok(update=[])]
        result = await self.call("get_unread")
        self.assertIn("No unread", result)
        self.assertEqual(self.paths, ["subscriptions.get", "subscriptions.get"])


if __name__ == "__main__":
    unittest.main()
