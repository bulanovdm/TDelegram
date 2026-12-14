# Troubleshooting

Read the error envelope first — it names the TDLib code, the message, and the
method that failed:

```json
{"ok":false,"error":{"code":400,"message":"Chat not found","method":"getChat"}}
```

Exit 1 means a real failure. Exit 2 means nothing happened: either a preview
without `--yes`, or a malformed request.

## Contents

- [The session is not usable](#the-session-is-not-usable)
- [Nothing happens, or it hangs](#nothing-happens-or-it-hangs)
- [Results are out of date, or time out](#results-are-out-of-date-or-time-out)
- [Rate limits](#rate-limits)
- [Chat and message errors](#chat-and-message-errors)
- [Formatting comes out wrong](#formatting-comes-out-wrong)
- [Library and environment](#library-and-environment)

## The session is not usable

Always start here:

```bash
tdelegram auth status
```

| `needs` | What it means |
|---|---|
| `null`, `authorized: true` | good, everything below will work |
| `"api_id and api_hash"` | credentials are not in the environment or keychain |
| `"a phone number"` | no session yet; a fresh login is required |
| `"the login code"` | login started but never finished |
| `"the 2FA password"` | the account has 2-step verification |

**You cannot fix any of these yourself.** A login code arrives on the user's
phone and expires in minutes. Ask them to run `tdelegram auth login` in their own
terminal, then re-check `auth status`. Do not retry in a loop — the handshake
sits waiting on stdin you do not control.

When clearing the unattended steps fails at TDLib itself, `auth status` also
carries an `error` field naming the real reason (for example a rejected
database key or invalid API credentials) and `needs` repeats it — trust that
over guessing from the state name. The same failure during `auth login`
surfaces immediately rather than as a timeout.

Credentials resolve in order: explicit → environment → OS keychain → a `0600`
file → prompt. So exporting `TELEGRAM_API_ID` / `TELEGRAM_API_HASH` for a single
command is enough; you never need to write them anywhere.

### `Another tdelegram process holds ... .lock`

TDLib allows one client per database directory, so the profile takes an
exclusive lock. Something else is using the session — another `tdelegram`, a
`updates follow` you left streaming, or a crashed process. Find and stop it
rather than deleting the lock file; use `--profile other` if you genuinely need
a second session. The lock is a file in the profile directory, so it also holds
between Docker containers that mount the same one.

### `Initialization parameters are needed: call setTdlibParameters first`

TDLib parameters live on the client instance, not in the saved session, so every
process replays the handshake. The CLI does this automatically. If you see this,
you are using the library directly and skipped `run_auth` — see
`references/library.md`.

## Nothing happens, or it hangs

- **Exit 2 with a preview on stderr** — working as designed. The command is
  mutating and `--yes` was absent. Show the preview to the user and ask.
- **Exit 2 with no output at all** — the argument parser refused. Usually a
  missing required option, or a value the parser read as a flag.
- **`updates follow` never returns** — it streams until interrupted. Bound it:
  `tdelegram updates follow --types updateNewMessage 2>/dev/null | head -20`.
- **A destructive command sits there** — it wants the method name typed on a
  TTY. Non-interactively it cannot complete, deliberately. Hand the exact
  command to the user.

## Results are out of date, or time out

### Recent messages are missing, or *"TDLib had not caught up"*

Every command is a new TDLib process, and under Docker a new container. TDLib
answers reads from its local database at once, but fetches what it missed while
nothing was connected only after it connects. So each command first waits for
TDLib to say it has caught up; only `watch` and `updates follow` start at once,
taking what arrives as it comes. When that takes longer than `--timeout` (30s by
default), the command runs anyway and stderr says so, naming how far it got:

- `connectionStateWaitingForNetwork`, `connectionStateConnecting`: no route to
  Telegram. Check the network, or whether it needs a `proxy`.
- `connectionStateConnectingToProxy`: the proxy is not answering.
- `connectionStateUpdating`: connected and still fetching. A long time offline is
  a lot to fetch; retry with `--timeout 120`.

`--no-sync` skips the wait, so reads can be as old as the last run that stayed
connected long enough to catch up.

### `Timed out waiting for <method>`

TDLib did not answer within `--timeout` (30s by default). Searches, public chat
lookups and the session list go to the server; give them longer:
`tdelegram --timeout 90 account sessions`.

## Rate limits

`FloodWait` means Telegram is throttling the account.

- **Reads retry automatically**, sleeping Telegram's hinted delay in full
  (underscore forms like `FLOOD_WAIT_27` parse too) within a cumulative budget
  (`max_total_wait`, default 60s): a hint that does not fit what is left raises
  `FloodWait` instead of being slept through in slices. `--no-retry` disables it.
- **Writes always raise.** This is deliberate: re-sending a write after a flood
  wait is how people double-post, so the decision is handed back. Do not wrap a
  write in a retry loop — tell the user how long the wait is
  (`retry_after` seconds) and let them decide.

Reading a very large history in one pass is the usual cause. Narrow with
`--since` / `--until` and page in windows.

## Chat and message errors

| Message | Cause |
|---|---|
| `Can't parse as an integer string "..."` | a chat reference reached TDLib unresolved — report it, the CLI should resolve `@handle` everywhere |
| `Chat not found` | not a member, the username is wrong, or the chat is private |
| `Message not found` | wrong `--chat` for that `--id`; message ids are per chat |
| `Have no rights to send a message` | the account lacks permission in that chat |
| `USER_IS_BLOCKED` | the recipient blocked the account |
| `Can't get story archive in the chat` | that chat has no story archive you can read |
| `Messages are always deleted for everyone in a chatTypeSupergroup/…` | `msg delete --only-for-me` in a supergroup, channel or secret chat: TDLib always revokes there, so the local-only delete is refused before dispatch instead of deleting for everyone under a safer name |
| `forwardMessages returned no messages` / a `failures` list from `msg forward` (exit 1) | TDLib confirmed no copy, or only some: exit 1 with the undelivered copies under `failures` is a partial forward, not a success to retry blindly |

Message ids are unique **per chat**, so an id from one chat means nothing in
another. Always carry `chat_id` alongside `message_id`.

### A message stays unsent

TDLib answers a send at once and delivers it in the background, so a client that
closes before that finishes takes the send down with it. `msg send` and `media
upload` therefore wait for Telegram to confirm, and exit 1 if it refuses or says
nothing within `--timeout`. A send cut short by an older version, or by killing
the process, is left in TDLib's log.

`chat history` and `msg get` show it as `sending_state` on the outgoing message:
`{"state": "pending"}`, or `{"state": "failed", "error": ..., "can_retry": ...}`.
A delivered message has `null`. What TDLib does with one:

- **Under a day old:** it sends it again the next time it runs, by itself, in
  whatever command that is. A command that exits at once cuts it off again.
- **Older than that**, outside Saved Messages: it fails with *Message is too old
  to be re-sent automatically*, and stays as `failed`.

A message that is already `failed` is not sent again by itself. So sending the
same file or text again can leave two copies when the earlier one is still
pending. `media upload` says what the chat holds before it sends, and names the
file when a pending one is the same. To get rid of a leftover, remove it
with `msg delete --chat <chat> --id <message_id>`; to let it go out, run
something that stays up (`watch`) until `sending_state` is `null`.

Forum groups split into topics. Reading a forum without `--topic` mixes every
topic together; list them first with `tdelegram topic list <chat>`.

## Formatting comes out wrong

`--parse-mode markdown` is **MarkdownV2**:

| Want | Write | Not |
|---|---|---|
| bold | `*bold*` | `**bold**` — yields plain text, silently |
| italic | `_italic_` | |
| underline | `__underline__` | |
| strikethrough | `~struck~` | |
| code | `` `code` `` | |

If formatting vanished with no error, this is why. `--parse-mode html` accepts
`<b>`, `<i>`, `<u>`, `<s>`, `<code>`, `<pre>`, `<a href>` and is easier to get
right when generating markup programmatically.

Markup TDLib itself refuses is different: the parse now fails with an error
(exit 1) *before* anything is sent, rather than sending the markup source as a
literal plain-text message.

Reserved characters must be escaped in MarkdownV2. When the text is user-
supplied and you only want it sent verbatim, send it with no `--parse-mode` at
all.

## Library and environment

### `Could not find libtdjson`

TDLib is a separate native dependency. Point `TDELEGRAM_TDJSON` at the shared
library, or install it (`brew install tdlib` on macOS; build from source on
Linux). `--verbose` prints which library was loaded.

### `Receive must not be called simultaneously from two different threads`

Two reader threads on the global `td_receive`. Current versions key dispatch
loops on the transport's receive domain so this should not happen; if it does,
something is constructing loops directly. See `references/library.md`.

### `Refused: TDLib would run <method> with these silently ignored`

`call` checked the request against TDLib's schema and found a field the method
does not have, or a value of the wrong JSON type. TDLib would not have refused
it — it drops what it does not recognise and runs the call anyway — so this is
the only warning you get. `tdelegram describe <method>` lists the real
parameters; nested objects are named in the message (`sendMessage.input_message_content.photo`).

### `TDLib did not report the chat folders`

TDLib has no call that returns the folder list; it pushes it once after login.
A session that never finished logging in has none to push — check `auth status`.

### Unknown method / `no registry verdict`

The method is not in `methods.json`, so the gate refuses rather than running it
ungated. Either the name is a typo, or the installed TDLib is newer than the
registry and it needs regenerating — a maintainer task, documented in
`CONTRIBUTING.md`.

### The wheel is missing `methods.json`

Then every call fails closed. Verify with:

```bash
python -c "from tdelegram import safety; print(safety.verdict('getMe'))"
```

`read` means the registry loaded correctly.
