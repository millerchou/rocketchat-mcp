<!-- mcp-name: io.github.millerchou/rocketchat-mcp -->

# rocketchat-mcp

An [MCP](https://modelcontextprotocol.io) server for [Rocket.Chat](https://rocket.chat).
It lets MCP clients (Claude Desktop, Cursor, Claude Code, etc.) send and read
messages, send DMs, search history, upload/download files, and manage channels
on a Rocket.Chat workspace over stdio.

> Actively maintained fork of
> [elieworkspace/rocketchat-mcp](https://github.com/elieworkspace/rocketchat-mcp),
> adding Personal Access Token auth, more tools, and reliability/security
> improvements. See [NOTICE](NOTICE) for attribution.

## Tools

The following features describe the 0.2.1 source tree. Check the installed
version before using them with a package manager.

| Tool | Description |
| --- | --- |
| `send_message_in_channel` | Send a message to a channel |
| `send_direct_message` | Send a direct message to a user |
| `delete_message` | Delete a message (your own, unless the role has force-delete) |
| `get_channel_messages` | Read history of a channel/group/DM; supports `offset` paging and accepts a room ID or name |
| `search_messages` | Search the server index or scan a bounded history window for literal text |
| `get_message_context` | Read a message by ID or link with nearby messages and thread replies |
| `get_unread` | List counted unread, alerts, mentions and unread threads with optional recent previews |
| `send_file` | Upload a file to a channel or `@user` |
| `download_attachment` | Download a message's attachments to local files |
| `list_all_rooms` | List channels, groups and DMs &lowast; |
| `list_users` | List users &lowast; |
| `get_user_info` | Get a user's profile |
| `create_channel` | Create a channel |

### Reading and search

- Use a room ID or exact workspace slug. A leading `#` forces name lookup.
  Display names must resolve to one accessible room. Prefer IDs for writes.
  To read or search an existing direct message, pass `@username`. The read
  tools check existing subscriptions and never create a conversation.
- `get_channel_messages` keeps the original newest-first `count` and `offset`
  interface. Pass `since` and/or `until` as inclusive ISO timestamps with a
  time zone, e.g. `2026-01-01T08:00:00+08:00`. For an incremental read, use
  `after_id` with the last newest message ID. Other messages in the same
  millisecond are retained. Deduplicate by message ID when combining pages.
- For a single unfiltered Chinese query, `search_messages` checks both the
  server index and recent room history (up to 200 messages by default).
  Results are merged by message ID and sorted newest first. Other unfiltered
  queries use the server index. Choose `mode="literal"` for a substring scan
  or `mode="server"` to use only the index. Lists of up to ten terms (match
  any), time bounds, an exact `sender` username or a nonzero history offset
  select literal search. This covers visible text, attachment text and titles,
  captions and quoted text. File contents are never downloaded for search.
- Literal scans read at most `scan_limit` rows (1–1000) and ten pages per
  call. Use the same filters, the returned `until` and the next `offset` to
  continue. The offset counts history rows, including non-matches. A miss
  describes only the scope checked. History continuation uses literal mode.
  Older index hits may appear in a later history window, so deduplicate by
  ID across calls. Deletions and edits can affect paging.
- Message body output defaults to 12,000 characters (`max_chars`, 512–24,000).
  `compact=true` shortens each entry. Use `get_message_context` for an ID or
  a workspace permalink containing `?msg=`. Use `text_offset` to continue a
  long message. Neighbor lookup uses `rooms.history` on Rocket.Chat 8.9+.
  Set `before=0`, `after=0`, `thread_count=0` for just the target.
- `get_unread(summary_only=true)` skips previews. Otherwise the server
  previews up to 20 messages per counted room and 20 rooms per page.
  Adjust `per_room`, `max_rooms` and `offset`. Previews show recent messages
  and may include messages outside the unread boundary. Alerts can exist
  without a positive unread count. Both views provide up to five unread
  thread root IDs per room for `get_message_context`. No read receipts are sent.
- `list_all_rooms` supports `kind` values `all`, `channels`, `groups`, or `dm`.
  Directory pages use a stable server-side sort with a unique ID as the
  final key. Pagination is per category. New or removed rooms can still
  change offsets. Check partial results if a role lacks a listing permission.
- Use 1–100 for `count`, `max_rooms` and `per_room`. Out-of-range values
  return a tool error. Use the suggested offset to continue a page.

### Sending and uploads

Both text tools accept a `thread_id` for a thread reply and a `quote_id` for
a quote in the same room. An optional unique `client_message_id` sends via
`chat.sendMessage` and lets the caller look up that ID after a lost response.

`send_file` accepts an absolute path, a room ID, slug or `@username` as
the destination, and optional `message` and `thread_id`. With the default
`media` API it uploads to `rooms.media`, then sends the caption and thread
ID to `rooms.mediaConfirm`. The file is only reported sent after a matching
message receipt. If confirmation fails, check the room for the reported
file ID before taking further action. Unconfirmed uploads expire after
24 hours. Use `--upload-api legacy` only for older workspaces that require
`rooms.upload`, which was removed in Rocket.Chat 8.0.

### Quoted messages and attachments

Message listings include quoted text and uploaded files inside quotes. A quote is a
snapshot shared in the containing message; the original room may no longer be accessible.
Use the **containing message ID** when downloading a quoted attachment. You do not need
to read the original room first.

`download_attachment(message_id, attachment_id)` downloads the selected file ID shown
in the listing. Omitting `attachment_id` retains the existing behavior of downloading
all supported attachments, now including quoted files. The server still enforces file
access permissions. File references must originate from this Rocket.Chat server's
upload path; redirects to file storage do not receive Rocket.Chat authentication headers.
Removed messages no longer offer downloads. Downloads use unique temporary
filenames. Completed files remain available to the caller for inspection
in the OS temporary directory. Failed transfers remove their incomplete
file. The default total budget is 128 MiB per call, adjustable via
`max_bytes`. Partial errors identify the saved paths and failed IDs.

HTTP errors include the server's error type and message when available, so a missing
message, an access failure, and a network failure are not reduced to the same diagnosis.
Configured authentication secrets are excluded from these error summaries.
Tool failures set MCP `isError`, including partial failures that return
useful data. Writes are never automatically replayed. If a write times
out, check the room or the message ID before sending again.

&lowast; `list_all_rooms` and `list_users` call workspace-wide endpoints
(`channels.list` / `users.list`) that require admin or the corresponding
`view-*` permission. Other actions depend on room membership and role permissions.

## Authentication

A normal chat user is enough for the core tools. A **Personal Access Token** is
recommended — it keeps the token out of process arguments:

| Variable | Description |
| --- | --- |
| `ROCKETCHAT_SERVER_URL` | Workspace URL, e.g. `https://chat.example.com` |
| `ROCKETCHAT_USER_ID` | Your Rocket.Chat user ID |
| `ROCKETCHAT_AUTH_TOKEN` | Personal Access Token |
| `ROCKETCHAT_WATCHDOG_INTERVAL` | Parent check interval in seconds, default `60`, `0` disables it |
| `ROCKETCHAT_MODE` | `full` (default), `read-only` or `read-with-downloads`. Also available as `--mode` |
| `ROCKETCHAT_UPLOAD_API` | `media` (default) or `legacy` |

Username/password is also supported via `--username` / `--password`.
TLS certificate verification is enabled by default. For a private CA, set
`SSL_CERT_FILE` to a trusted CA bundle. The `--no-verify-ssl` flag disables
certificate verification.

In `read-only` mode the server registers only lookup tools.
`read-with-downloads` additionally permits saving attachments locally.
Both exclude chat writes and channel creation. These modes leave existing
workspace permissions unchanged.

## Usage

### Run with uvx

Version 0.2.1 uses the 1.x Python MCP SDK. The package declares this
compatibility range so a clean install resolves a compatible version.

```bash
uvx rocketchat-mcp --server-url https://chat.example.com
```

To run the code on the default GitHub branch:

```bash
uvx --from git+https://github.com/millerchou/rocketchat-mcp rocketchat-mcp --server-url https://chat.example.com
```

### Client configuration

```json
{
  "mcpServers": {
    "rocketchat": {
      "command": "uvx",
      "args": ["rocketchat-mcp"],
      "env": {
        "ROCKETCHAT_SERVER_URL": "https://chat.example.com",
        "ROCKETCHAT_USER_ID": "your_user_id",
        "ROCKETCHAT_AUTH_TOKEN": "your_personal_access_token"
      }
    }
  }
}
```

### Local development

```bash
git clone https://github.com/millerchou/rocketchat-mcp
cd rocketchat-mcp
uv run rocketchat.py --server-url https://chat.example.com
```

## Reliability

Run the offline protocol and REST tests with the following command.

```bash
uv run python -m unittest discover -s tests -v
```

The tests use synthetic messages and an HTTP mock transport; no chat account is needed.

HTTP connections are reused. A failed GET may be retried once for a
transport error. Permissions, rate limits and server errors are returned
without probing unrelated room types. Name resolution is cached for up to
60 seconds on reads. Writes resolve the destination again. Preview requests
are limited to four in flight and a 12-second batch deadline. The server
uses stderr for diagnostics and creates no log file in the installation
directory.

## License

Modifications in this fork are released under the [MIT License](LICENSE).
This is a fork of upstream code originally published without a license; see
[NOTICE](NOTICE) for details.
