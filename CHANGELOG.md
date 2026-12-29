# Changelog

## 0.4.1 — 2026-12-29

A hardening and bug-fix release tightening the safety gate and profile
permissions, fixing concurrency and pipelining edge cases introduced in 0.4.0,
and addressing schema, entity, MCP, and input-validation issues.

### Security
- Promoted `getManagedBotToken` (which accepts `revoke=true` and exposes secret
  bot credentials), `upgradeBasicGroupChatToSupergroupChat`, and
  `setBusinessAccountUsername` to `destructive` in the shared method registry
  (`scripts/generate_method_registry.py` and `src/tdelegram/methods.json`).
- `safety._spend_trigger()` now raises its inspection depth cap to `32` and
  fails closed when exceeded instead of skipping nested payloads.
- `_URL_USERINFO_RE` in `safety.py` now redacts passwords containing colons
  (for example `socks5://user:a:b@host:1080`).
- Profile directories (`session_dir`, profile root, `tdlib/`, and `files/`) are
  now created and tightened to owner-only `0o700` permissions via
  `config.ensure_private_dir()`, and `credentials.file_set()` writes through
  `os.fdopen()` while keeping `0o600` permissions.
- Keychain subprocess lookups and writes on macOS and Linux now enforce a
  `10s` timeout and fall back cleanly on `subprocess.TimeoutExpired`.

### Changed
- MCP `download_media` now returns the normalized `normalize.file_record(...)`
  shape, matching its documentation and `tdelegram media download`.
- Removed the unused direct `rich>=13` runtime dependency from `pyproject.toml`.
- Added `/usr/lib/aarch64-linux-gnu/libtdjson.so` to Linux library discovery in
  `config.discover_library()`, and added a `td_execute` fallback in `tdjson.py`
  to silence TDLib logs when `td_set_log_verbosity_level` is unavailable.
- CLI `handle_errors()` now renders full confirmation previews via
  `show_preview()` on uncaught `ConfirmationRequired`, and `cli.output` expands
  `~` paths via `data_file()`.

### Fixed
- **Batch pipelining & dispatch loop:** `TelegramClient._run_batch()` now
  always re-raises `AuthError` even in `call_batch_tolerant()` (restoring MCP
  `ClientSession` invalidation on 401), enforces one shared chunk deadline
  instead of an `N × timeout` cascade, deduplicates simultaneous `FloodWait`
  sleeps within a chunk, and abandons all unfinished futures reliably in
  `finally`. `DispatchLoop.remove_client()` now immediately fails in-flight
  futures for closed clients, `abandon()` skips already-dispatched requests,
  `_Subscriber` locks handler registration, `TelegramClient.latest_update()`
  reads under `_latest_cond`, and `_snapshot()` guards recursion depth at `64`.
- **Downloads, watches & read receipts:** `files.download()` now starts its
  deadline before `downloadFile`, suppresses redundant `getFile` polls while
  `updateFile` progress events arrive (falling back to exponential backoff),
  and validates `timeout > 0`; `files.wait_for_send()` handles missing
  `message_ids`; `files.unsent_in_chat()` validates `scan >= 1` and caps page
  limit to `100`. `MessageWatch` now locks `_seen` and uses a bounded update
  queue, `follow()` / `watch_messages()` clamp wait steps to remaining deadline
  and convert invalid regexes to `ValueError`, and `chats.mark_read_ids()`
  always closes chats opened with `openChat` in a `finally` block.
- **Chat resolution & export:** `chats.resolve(client, int)` now fetches the
  full chat object via `getChat` (fixing `has_protected_content` checks in
  `export_chat()` and metadata lookups in `chats.info()` / `members()` /
  `set_notification_mute()`), while `chats.resolve_id(client, int)` remains
  zero-RPC. `export._Writer._save_media()` catches `OSError` on evicted cached
  media and records `media_error` instead of aborting the export.
- **Schema, errors, entities, auth & validation:** `schema.validate()` rejects
  non-finite `double` values (`NaN`/`Inf`) and non-string `@type` values
  instead of raising `TypeError`; `errors.from_td_error()` matches
  `retry_after` with an underscore; `entities.render_entities()` validates
  `mode` and renders `textEntityTypePreCode` and `textEntityTypeSpoiler` in
  both MarkdownV2 and HTML; `auth.current_state()` and `auth.run_auth()`
  surface `getAuthorizationState` errors immediately; `SenderNames.prefetch()`
  preserves LRU order and skips non-integer IDs; `resolve_user_id()` rejects
  malformed strings like `"--123"`; `normalize` guards non-dict formatted text
  and handles `reactionTypePaid`; `dates` converts huge relative-date overflows
  to `ValueError`; `media.transcribe()` maps speech errors through
  `from_td_error()`; and chat scopes and positive count/limit/timeout bounds
  are validated across domain APIs and CLI options.

## 0.4.0 — 2026-12-28

A performance-focused release adding concurrent read-only request pipelining,
event-driven waits, faster entity and record normalization, and bounded export
media prefetching without relaxing any safety gate.

### Added
- `TelegramClient.call_batch()` and `TelegramClient.call_batch_tolerant()` for
  concurrent read-only TDLib batches, bounded by
  `TelegramClient(..., read_concurrency=16)` (validated `>= 1`). Every item is
  authorized through the write gate before any request is sent, `FloodWait`
  retries per item, and unfinished in-flight requests are abandoned cleanly on
  error.
- `export.export_chat(..., media_prefetch=4)` for bounded sliding-window media
  prefetching (`downloadFile(..., synchronous=False)`), scoped strictly to
  eligible, in-range messages in the current page (skipping protected chats,
  unsavable messages, and out-of-range `--limit`/`--since` messages) while
  keeping per-message writes and checkpoints sequential.
- `TelegramClient.wait_for_latest_update()` for event-driven waiting on
  remembered TDLib push updates, and `paging.paginate_pages()` for page-level
  iteration.

### Changed
- Read pipelining across domain APIs: `chats.iter_list`,
  `contacts.iter_contacts` (which also gains `maximum`), `inbox.unread_chats`,
  `messages.check_delete_only_for_self`, and per-page sender prefetching
  (`SenderNames.prefetch`) in `messages.iter_history`, `inbox`, `search`, and
  `export`. Filtered unread scans (`chat list --unread`, `inbox`) use an
  adaptive `4 → 8 → min(16, read_concurrency)` window.
- Event-driven waits replacing polling loops: `files.download()` subscribes to
  `updateFile` before `downloadFile` instead of polling `getFile`;
  `folders.list_folders()` waits via
  `wait_for_latest_update("updateChatFolders", ...)`; `media.transcribe()`
  subscribes to `updateMessageContent` for the target message before
  `recognizeSpeech`; `TelegramClient.close()` waits on an authorization-closed
  event instead of draining the update queue; text sends (`msg send`,
  `msg forward`) skip file-update tracking in `SendWatch`.
- Faster normalization, entity rendering, and dispatch:
  `entities.Utf16Mapper` replaces quadratic UTF-16 offset recomputation with
  `O(log k)` lookup and an ASCII fast path; `render_entities()` runs in a
  single pass with `str.translate` Markdown escaping;
  `normalize.message_record()` reuses already-extracted text/caption/entities
  and caches `_button_kind()`; `TelegramClient` uses a recursive `_snapshot()`
  instead of `copy.deepcopy()` for JSON-like payloads; `DispatchLoop` uses
  monotonic integer request IDs, a deque-backed `_BoundedUpdateQueue`, and
  reduced lock contention.
- Faster startup and lower I/O overhead: lazy `__version__`
  (`importlib.metadata`), lazy `ctypes.util` and `difflib`, precompiled
  regexes, `frozenset` schema class checks, single file open per
  `cli.output.emit_many()` call, compact JSONL in `export` and compact JSON in
  MCP tool results, and single chat resolution in CLI `msg delete-mine`,
  `media upload`, and `admin promote` (plus removing redundant
  `getChat`/`getUser` calls in `media.download_message_file` and
  `media.transcribe`).
- MCP: `get_unread` scans unread chats in a single pass instead of running a
  second probe walk when truncated, `list_contacts` bounds its fetch to
  `limit + 1`, and `ClientSession` guards `call_batch` / `call_batch_tolerant`
  for 401 invalidation.
- Bounded long-running caches: global search dedup (`10,000` entries),
  `MessageWatch` dedup (`4,096` entries), and `watch_messages` chat title cache
  (`512` entries) are bounded LRU caches.
- CI, Docker, and release GitHub Actions workflows updated to Node.js 24 action
  releases.

### Fixed
- `chat list --unread` with a small `--limit` now requests an initial
  `getChats` batch of `1000` (instead of clamping to `--limit`), finding sparse
  unread chats deeper in the list without extra short pages.

## 0.3.0 — 2026-12-14

The review fixes: the write gate now authorizes the exact request sent, confirmation
cannot be retargeted at a different chat, spending is held to the destructive tier,
and credentials are isolated per profile. Several behaviors below are stricter than
0.2.x, which is why this is a minor bump.

### Changed
- The gate is request-aware, in one place. `TelegramClient.call` rejects a params
  `@type` that disagrees with the named method (it used to overwrite it, passing a
  destructive call off as a read), strips envelope keys, and judges the final request:
  a send with `paid_message_star_count > 0`, `allow_paid_broadcast`, a nested
  paid-media object or a refund flag is destructive however ordinary its method is;
  an unpaid send stays a write. `send_request` is restricted to the auth handshake.
- Visible reads are writes in the shared registry — `viewMessages`,
  `openMessageContent`, `openStory`, `openSponsoredChat`, `viewSponsoredChat`,
  `viewVideoMessageAdvertisement` — so CLI, library and MCP all require approval;
  silent inbox/history/export/watch reads are unchanged. Irreversible spending
  (gift consumption and upgrades, Premium with Stars, prepaid giveaways,
  `refundStarPayment`, pending-paid-reaction adds and commits, gift purchase
  offers, selling or crafting gifts and redeeming Premium gift codes) is
  destructive. Numeric strings and integer flags get the same protection.
- Confirmation targets are frozen before the gate: CLI `perform` and MCP's
  `destructive` resolve chats once (MCP remembers the previewed chat across the
  confirmation call), so a `@username` re-registered between preview and
  confirmation cannot retarget the call. `admin promote`'s preview now includes
  the follow-up title call.
- Saved phone numbers, login emails and database keys are namespaced by canonical
  profile directory (application credentials stay shared); a legacy shared
  database key is read only for a profile whose database already exists and is
  migrated after a successful authorization. Explicit environment values still win.
- `--limit 0` and negative limits are rejected (CLI usage error, library
  `ValueError`) instead of selecting one message.

### Fixed
- `msg delete --only-for-me` in a supergroup, channel or secret chat no longer
  deletes for everyone: those chat types always revoke in TDLib, so the library
  now refuses before dispatch, and checks the chat's and each message's
  delete-only-for-self permission.
- Authentication surfaces initialization failures (a rejected database key) at
  once instead of as missing-credential advice or a timeout; recoverable input
  errors retry immediately, bounded per state, so a rejected stored code is not
  resubmitted forever.
- One dispatch-loop identity per loaded libtdjson (path spelling no longer
  matters), closed clients unregister, late-response tracking is bounded,
  session locks release on every construction failure, secret files are created
  owner-only, and credentials never appear in confirmation previews or proxy
  errors.
- `messages.forward()` waits for delivery by default (`wait=True, timeout=30`),
  correlates each copy, treats permanent deletion as failure, and reports
  partial failures by source message ID, including missing copies. The CLI
  exits nonzero when a copy is not delivered.
  Downloads return only on confirmed completion.
- Flood control honours the server's hinted delay in full (including
  `FLOOD_WAIT_27`-style messages), enforces the cumulative wait budget, and
  never retries writes. Error 406 messages are suppressed, not displayed.
- Resumable exports track the newer and older directions independently, so an
  interrupted catch-up no longer reports `complete=true` over a saved gap, and
  a stalled walk preserves the gap. A resumed export checks for newer arrivals
  before reporting completion.
- MCP: a 401 invalidates the cached client (so `auth_status` stops lying),
  `wait_for_messages` subscribes before resolving its filters,
  `get_unread` reports truncation at both the chat and message level, and
  `mark_chat_read` previews the actual message ids (and says when there was
  nothing to mark).
- Pagination: forum topics use the server's offset triple, a zero search cursor
  ends the walk, chat lists are no longer capped at 1000, in-page duplicates are
  deduplicated, topic history uses `getForumTopicHistory`, and walk memory is
  page-bounded. Entity rendering handles UTF-16 offsets, nesting and escaping;
  parsing failures raise instead of sending markup as plain text.
- Profile edits preserve omitted name parts, mute changes preserve existing
  notification settings, administrator titles are validated before promotion
  (and a failed title after a successful promotion is reported as partial),
  reaction/poll/member/topic/secret/search endpoints validate limits, and
  `--format json` streams one valid array to stdout or file.
- Docker: manually built branch images are tagged `branch-<name>` so they cannot
  collide with releases or `latest`, and the image smoke test loads libtdjson.

## 0.2.3 — 2026-10-27

### Fixed
- `msg send` had the flaw `media upload` had in 0.2.2: it returned on TDLib's first
  answer, a message still pending, and closing TDLib could take the send with it. It now
  waits for Telegram to confirm and prints the message as sent, under its final id rather
  than the local pending one. It exits 1 if the message was refused or not confirmed within
  `--timeout` (default 30). The MCP server's `send_message` is unchanged: its client stays
  open. In the library, `messages.send()` waits by default; `wait=False` does not.
- Two sends waiting on one client could take each other's updates, so one reported
  "pending" for a message that had gone out. Each send now listens on a watch of its own
  (`files.SendWatch`), opened before the message is sent.
- `media upload` waited a fixed minute for TDLib's first answer to `sendMessage`, whatever
  the caller had asked for. That answer comes at once, so it now follows the global
  `--timeout`, the client's own. `media upload --timeout` stays the time without upload
  progress; the two are kept apart because a write that times out may still have been made.

### Added
- Message records carry `sending_state`: `{"state": "pending"}`, or `{"state": "failed",
  "error": ..., "can_retry": ...}` for an outgoing message TDLib has not delivered, and
  `null` once it is. A send cut off before 0.2.2 sat in the chat looking like any other.
- `media upload` warns, before its preview or its send, about earlier messages in the chat
  that never went out, among the newest 50 it has locally. A pending one is sent again by
  TDLib itself the next time it runs, if it is under a day old; if it is the same file, the
  warning says it may arrive as well as this one. A failed one stays failed, and the warning
  says that instead. The troubleshooting guide covers what TDLib does with each and how to
  remove it.

## 0.2.2 — 2026-10-27

### Fixed
- `media upload` left the file unsent. TDLib answers `sendMessage` at once with a pending
  message and uploads in the background, and the command returned on that answer: closing
  TDLib then cut the upload off, so a PDF sat unsent. It now waits for Telegram to confirm
  the message and exits 1 if it was refused or the upload stalled. `--timeout SECONDS`
  (default 60) is how long the upload may go without advancing, not a cap on the whole
  send, so a large file on a slow link is not given up on while it is still going up.
- `files.wait_for_send` reported a send as done when any message left the same chat; it now
  matches the message it was asked about. `media.upload()` waits by default (`wait=True`).

## 0.2.1 — 2026-10-19

### Fixed
- Reads came back days out of date. Every command is a new TDLib process, and under
  Docker a new container. TDLib answers reads from its local database at once, but
  fetches what it missed while nothing was connected only after it connects, and a
  command used to exit before then. History, `inbox` and `getChatHistory` (even with
  `only_local: false`) stayed behind the phone however often they ran. Every logged-in
  command now waits, between the login handshake and its own work, until TDLib reports
  `connectionStateReady`: connected, with missed updates fetched. If that has not
  happened within `--timeout`, the command still runs, and stderr says its results may
  be stale and how far TDLib got. `--no-sync` skips the wait. `watch` and
  `updates follow` start at once, since what TDLib fetches arrives as updates for them
  to consume, and waiting would let the bounded update queue drop the oldest. The MCP
  server waits once, when it opens the profile; its client stays open, so later tool
  calls stay current. Library code can do the same with
  `TelegramClient.wait_until_synced()`.

### Added
- `--timeout SECONDS` (global, default 30): how long to wait for each TDLib reply, and
  for TDLib to catch up. Server round-trips such as `searchPublicChat` or
  `getActiveSessions` used to fail at a fixed 30s.
- `--no-sync` (global): skip the wait for TDLib to catch up.

### Docs
- The Docker examples run the container as the host user
  (`--user "$(id -u):$(id -g)"`). Without it, the session and downloaded media belong
  to root, and a Linux host user cannot read them. A session created that way needs
  `sudo chown -R "$(id -u):$(id -g)" ~/.tdelegram` once.
- The session lock already refuses a second client on a profile, including one in
  another container that mounts the same directory. The troubleshooting guide now
  says so.

## 0.2.0 — 2026-10-06

### Added
- MCP server: `tdelegram mcp` serves the account over stdio as typed tools, for MCP
  clients. Install with `pip install 'tdelegram[mcp]'`; the Docker image includes it.
  Read-only by default; `--allow-write` and `--allow-destructive` are the user's grant,
  given at launch where the agent cannot change them. Every write still previews until
  the call passes `confirm=true`, and a destructive one also needs `confirm_method`. The
  gate is the one in `TelegramClient.call()`, and a raw `tdelegram_call` / `tdelegram_describe`
  pair reaches all 1022 methods through it. Read receipts, story views and ad impressions
  count as writes here even though the registry calls them reads.

### Changed
- `describe` and the confirmation preview now share their body with the MCP server
  (`schema.explain`, `safety.confirmation_body`); their output is unchanged.
- The GitHub release is published once the Docker image is out, without waiting for
  PyPI, and is built as a draft and published last. A tag whose PyPI upload failed (the
  publisher not set up yet, an approval pending) used to leave a tag under Tags and no
  release under Releases, as `v0.1.0` did; PyPI and the release no longer wait on each
  other.

## 0.1.0 — 2026-09-24

Initial release-quality cut: library + CLI over the TDLib modern C API.

### Core
- 1022-function registry with read/write/destructive verdicts and a recorded
  reason per method. The write gate lives at `TelegramClient.call()` and fails
  closed on unknown methods, including through the raw `call` escape hatch.
- 11-state auth machine with an injectable `CredentialProvider`.
- Single global reader thread, `@extra` response routing, bounded per-client
  update queues, abandoned-`@extra` set for timed-out requests.
- Structured errors including `FloodWait` (auto-retries reads only; writes
  always raise so the caller decides).
- Normalization with `include_raw`, entity and link preservation, outbound
  formatting via `td_execute`.
- Pagination discipline (dedup, stop-after-page, cursor guards) with generator
  streaming end to end.

### Fixed before first release
- `auth login` hung until its timeout. `run_auth()` waited for updates without
  sending anything, but `td_create_client_id` leaves the TDLib instance dormant
  until it receives a request, so no update could ever arrive. It now opens with
  a `getAuthorizationState` probe.
- No command set TDLib parameters, so every data command failed with
  `400 Initialization parameters are needed`. TDLib parameters live on the
  client instance rather than in the session database, so `make_client()` now
  replays the handshake per process.
- `run_auth()` raised the builtin `TimeoutError`, which
  `tdelegram.errors.TimeoutError` did not catch.

### Security

- Audited the registry's `read` verdicts. Only 3.1% of the 1022 classifications
  had ever been reviewed by a human; the rest came from prefix heuristics, and a
  wrong `read` means the gate silently does not apply. 28 methods moved from
  `read` to `write`: bot interactions the bot acts on (`getCallbackQueryAnswer`,
  `getInlineQueryResults`, `openWebApp`), identity handoffs to third parties
  (`getLoginUrl`, `getExternalLink`, `getPassportAuthorizationForm`, the
  `*WebApp*Url` family), money operations (`getPaymentForm`, the `*WithdrawalUrl`
  family), auth flows that complete rather than validate (`checkPhoneNumberCode`
  and friends), and `cancel*` aborts. No verdict was loosened.
- Fixed a classifier defect: the `can` read-prefix matched every `cancel*`
  method, so `cancelPasswordReset` and `cancelRecoveryEmailAddressVerification`
  were classified as capability probes. Read prefixes now require a word
  boundary.
- **The CLI gate no longer depends on per-command annotations.** `run_call()`
  computed `allow_write = ctx.yes or not (is_write or is_destructive)`, so any
  command whose call site omitted the hint was granted write permission
  regardless of the registry. `tdelegram bot inline` reached a third-party bot
  unconfirmed because of it. The hints are gone; only `--yes` grants permission
  and the registry alone decides.
- Audited the `write` verdicts too. A `write` needs `--yes`; a `destructive`
  also needs a typed confirmation on a TTY, so an irreversible method sitting
  in `write` had lost a layer. 29 methods moved from `write` to `destructive`:
  ownership and public-identity surrender (`transferChatOwnership`,
  `setUsername`, `setSupergroupUsername`, `disableAllSupergroupUsernames`),
  access revocation (`disconnectWebsite`, `disconnectAllWebsites`), credentials
  (`setPassword`, `recoverPassword`), settings whose effect is bulk deletion
  (`setAccountTtl`, `setChatMessageAutoDeleteTime`), one-way conversions
  (`toggleSupergroupIsBroadcastGroup`, `toggleSupergroupIsAllHistoryAvailable`),
  bulk content loss (`clearAllDraftMessages`, `unpinAll*`), irreversible money
  and asset movement (`sendPaymentForm`, `sendGift`, `transferGift`,
  `placeGiftAuctionBid`), and `leaveChat`. Nothing was demoted.
- Closed a gate bypass: `setChatMemberStatus` can ban, which is exactly what
  `banChatMember` does, but it was only a `write`. `--yes` alone would ban
  someone while the dedicated method still demanded a typed confirmation. The
  gate is per method, not per payload, so the general setter now takes the
  verdict of the worst thing it can express. The cost is a typed confirmation
  for an ordinary promotion, which is the right side to err on.
- The 2FA password is no longer saved. It is needed once per login and never
  after, yet every login stored it — in the keychain, or wherever there is none,
  such as in a container, in a plain file beside the session it protects. It is
  still read from `TELEGRAM_PASSWORD` or an earlier copy; a saved copy is left
  for the user to delete, not removed behind their back.
- **Destructive calls need `--yes` and the typed method name, not either one.**
  Every document described the typed confirmation as a second layer, but
  `run_call()` treated it as an alternative: `--yes` alone performed any
  destructive call from a script, a pipe or an agent's shell, and at a terminal
  typing the name performed one without `--yes`. Now `--yes` gets a destructive
  call as far as the prompt, the prompt goes to stderr instead of the JSONL
  stream on stdout, and with no terminal to type at the command exits 2.
- `searchPublicPosts` moved from `read` to `destructive`. The `search*` prefix
  made it a read, but its `star_count` parameter pays Telegram Stars for the
  query, and money that leaves is destructive everywhere else in the registry.
- Closed a gate bypass: `media upload` sent the file without `--yes`.
  `files.send_file()` passed `allow_write=True` itself instead of threading the
  caller's permission down, so the one mutating command missing from the
  every-command gate test was the one the gate did not cover.
- Contract tests pin every reviewed verdict, assert that side-effecting methods
  are never `read`, that irreversible ones are never merely `write`, and that a
  general setter never undercuts the specific method it can stand in for.

### Fixed (found by the new tests)

- One-time login codes were written to the OS keystore and then read back on
  every later login, so the second login submitted an expired code, never
  prompted, and the handshake retried it until timing out. `resolve_secret`
  now takes `ephemeral`, and login/email codes are never persisted or read
  from storage. They still honour their env var for automation.
- `render_entities` emitted `**bold**` while `parse_entities` asks TDLib for
  MarkdownV2, where bold is `*bold*` and `**bold**` yields plain text with no
  entity at all. Rendered markup could not be read back, and the README
  documented the syntax that silently drops formatting. Both corrected, and
  the renderer now covers underline and strikethrough.

### Fixed

- **Requests are checked against TDLib's schema.** TDLib ignores a field it does
  not recognise and defaults a missing one, so a request built with the wrong
  parameter names runs with its arguments silently unset, and `FakeTransport`
  answered anything. The generator now also emits `schema.json` (every
  function's parameters, every object's fields) from the pinned `td_api.tl`;
  the fake refuses a request that does not match, the test suite fails on one,
  and `tdelegram call` refuses one before sending. It found these, each broken
  against the TDLib the Docker image runs:
  - Every media send: TDLib now wraps the file in `inputPhoto`,
    `inputDocument` and friends, so `media upload`, `send_photo`,
    `send_video`, `send_voice` and `send_sticker` were all refused.
  - `msg edit`, `msg react`, `draft set`, `admin ban` and `admin promote` built
    their own requests with field names TDLib does not have (`text`, `emoji`,
    `user_id`), so each ran with its main argument unset. They now go through
    the `api/` functions, which were right — except `promote`, which granted
    no rights at all and now takes `--right` and `--title`.
  - `msg search` sent `offset: 0` where TDLib wants a string cursor and was
    refused outright; it pages by `next_offset` now and takes `--since` and
    `--until`.
  - `chat members` passed the chat reference where TDLib wants the supergroup
    id; it now reads the id from the chat's type, and lists basic groups too.
  - `folder list` asked for `getChatFolders`, which TDLib does not have, and
    failed closed on every run. The folder list only arrives as an update, so
    the client now remembers the latest `updateChatFolders`.
  - Scheduling sat outside `messageSendOptions`, so a message meant for later
    went out at once. `msg send` takes `--schedule`, `--silent` and `--topic`.
  - Forum topics sent `topic_id` for `forum_topic_id`, so editing, closing or
    deleting a topic addressed topic 0; drafts used a field TDLib removed; the
    proxy calls, `addContact`, `importContacts`, `deleteStory`,
    `sendInlineQueryResultMessage` and `unpinChatMessage` all sent shapes
    TDLib does not take.
- `chat info` and `chat list` reported `username`, `member_count` and
  `is_forum` as null for every chat: TDLib keeps them on the user, supergroup
  or basic group, and the record read them from the chat. Records now come
  with the detail object they belong to.
- Message records carried no file id, so the documented way to download a
  message's file had nothing to pass to `media download`, and a voice note's
  file was not found at all. Records now carry `media` (kind, `file_id`, name,
  MIME type, size, and the transcript of a voice or video note already
  transcribed), `sender_name`, `edit_date`, `views`, `forwards`, `replies`,
  `reactions`, `forwarded_from`, `album_id`, `author_signature` and inline
  `buttons` — what research on a public channel needs, without `--raw`.
- `media download` emitted TDLib's raw file object, which keeps the path at
  `.local.path`, so the documented `jq -r '.path'` printed null. It emits a
  file record with `path` and `completed`.
- The README's and the skill's examples of a performing send put `--yes` after
  the command, where the parser does not look for it, so the one line meant to
  show a send going through exited 2 with "No such option". The examples put
  it first now, and a global flag given too late gets an error saying where it
  goes. The parser stays strict on purpose: reading `--yes` anywhere would let
  a message text of "--yes" grant permission. The quickstart also ran
  `updates follow &` and then a send, which the profile lock refuses.
- `msg delete` deleted only for the account itself: TDLib revokes nothing
  unless told to, and the command never said, so in a private chat the other
  side kept every "deleted" message. It deletes for everyone now, takes
  several `--id`s, and `--only-for-me` keeps the old behaviour.
- `chat search` emitted raw TDLib messages while `chat history` emitted
  records, the same two-shapes bug `msg get` had. It emits records, and takes
  `--sender`.
- Removed the handling for `authorizationStateWaitEncryptionKey`, a state
  TDLib no longer has, and two registry overrides for functions it no longer
  has. A contract test now fails on an override naming a missing function.
- A second `TelegramClient` aborted the process. `td_receive` is global to the
  loaded library, but dispatch loops were keyed on `id(transport)`, so a second
  `TdJsonTransport` started a second reader thread and libtdjson killed the
  process with "Receive must not be called simultaneously from two different
  threads". Loops are now keyed on the transport's receive domain, which is what
  the module docstring already claimed.
- Negative chat ids could not be passed as positional arguments. Supergroup and
  channel ids look like `-1001246902558`, which the parser read as a cluster of
  short options, so `tdelegram chat info -100...` exited 2 with no output and the
  ordinary identifier for a group was unusable without the `--` escape.
- `--session-dir` no longer sniffs the path. It climbed two directory levels when
  a component was named `profiles` and when the string merely contained
  "profile", so the same flag meant different things for `/opt/tg/profiles/work`
  and `/opt/tg/session`, and where a secret was read from depended on how the
  user had named their directories. The flag now names the profile directory,
  always.

- Thirteen CLI commands passed `--chat` straight into `chat_id`, so a username
  produced `Can't parse as an integer string` and only numeric ids worked.
  `msg link`, `msg edit`, `msg delete`, `msg forward`, `msg react`, `msg poll`,
  `chat join`, `chat leave`, `admin ban`, `admin promote`, `draft set` and
  `story list` now resolve the reference first, like `msg send` always did.

- `me`, `self` and `saved` resolve to Saved Messages. The README's quickstart
  has used `--chat me` since the first commit; it was looked up as a username
  and came back `USERNAME_INVALID`.

- `messageRichMessage` normalized to an empty `text`, so instant-view style
  posts vanished from any sweep that filters on text — two of thirty-eight
  messages in a single real window, with nothing to indicate they were skipped.
  Rich page blocks are now flattened, and contents that carry their own `text`
  (gifts, premium codes, poll option changes) are read instead of falling
  straight through to the caption.

- `iter_topics` deduped on `info.topic_id`, but the field is
  `forum_topic_id`, so the set never filled and every page was yielded twice —
  a caller counting a four-topic forum got eight. The fallback key was
  `id(topic)`, a fresh address per page, so a missing id meant no dedup at all
  rather than a weaker one; it is now stable.
- `msg get` returned the raw TDLib message while `chat history` returned
  normalized records, so the same message had two shapes and `.text` was null
  on one of them. It now returns a record, with `include_raw=True` for the
  original.

- An optional secret with no terminal to ask at now resolves to blank instead
  of prompting. The TDLib database key is blank for an unencrypted database, but
  every containerised, cron-driven or piped invocation prompted for it and died
  on EOF, so `docker run ... chat list` failed on each data command.
- `auth status` names the credential that actually failed to resolve. It
  inferred `needs` from the authorization state, so a session missing only the
  database key was reported as missing `api_id and api_hash`, which had resolved
  perfectly well.
- The Docker image ships `libtdjson` once rather than twice: the `libtdjson.so*`
  glob also matched the unversioned development symlink, and COPY dereferences
  symlinks, duplicating 34MB. The image no longer carries TDLib's C++ headers
  either, and pins TDLib to the registry's commit so the gate's verdicts match
  the library actually loaded. 235MB to 201MB.

- A multi-architecture image is published to `ghcr.io/bulanovdm/tdelegram` for
  `linux/amd64` and `linux/arm64`, built on native runners because TDLib under
  QEMU takes hours.

### Changed
- `--until` with a bare date (`--until 2026-09-01`) now means through the end
  of that day rather than its first second, in `chat history`, `msg search`
  and `msg delete-mine`. `parse_date` always had an `end_of_day` switch for
  this; nothing used it.
- `tdelegram describe <name>` shows what the schema says about a function (its
  parameters and the gate's verdict), an object or an abstract type, for
  building `call` requests from the schema instead of from memory.
- `errors.PermissionError` and `errors.TimeoutError` are now
  `TelegramPermissionError` and `TelegramTimeoutError`; the old names shadowed
  builtins for anyone importing them.
- Domain modules hold their own implementations. `stories`, `secret`, `proxies`,
  `polls`, `drafts`, `folders`, `contacts` and `search` were re-export shims over
  unrelated modules (stories lived in `bots`, drafts in `reactions`).
- The registry generator accepts `td_api.tl` as well as `td_api.h`, and finds
  the schema via `--schema`, `$TDELEGRAM_TD_API`, or unpinned install paths.
  CI fetches the `.tl` at a pinned TDLib commit instead of building TDLib.
- Coverage measures the CLI. Previously `cli/main.py` and `cli/commands/*` were
  excluded, which is where both launch bugs lived; only the ctypes binding is
  exempt now.
- `auth status` answers "am I logged in?" rather than reporting the raw
  pre-handshake state. TDLib parameters are per-process, so a saved session
  always starts at `authorizationStateWaitTdlibParameters`; status now clears
  the steps stored secrets can clear via `NonInteractiveCredentialProvider`,
  then reports `authorized` plus what a human would still need to supply. It
  never prompts.
- `concurrent.futures.TimeoutError` is caught under its own name. It only
  became an alias of the builtin in 3.11, so on 3.10 a request timeout escaped
  as a bare futures error instead of `TelegramTimeoutError`.
- Removed the unreachable `cli/commands/` package.
- Ship `py.typed`.
- Added `CODE_OF_CONDUCT.md`, issue and pull request templates.
- `latest` on `ghcr.io/bulanovdm/tdelegram` means the newest release. It
  followed every push to `main`, so it could never be pinned to anything a
  release had tested; `main` and `sha-<commit>` are the unreleased builds now.
- `tdelegram.__version__` reads the installed package's version, so
  `pyproject.toml` is the only place it is written. The second copy in
  `__init__.py` had to be bumped by hand and nothing checked that it was.

### Added
- Proxy commands that work before login: `proxy add <link>` takes a proxy in
  any form one is shared in (`tg://proxy`, `t.me/proxy`, `tg://socks`,
  `socks5://`, `http://`) and switches to it, then `proxy ping`, `proxy check`,
  `proxy enable`, `proxy disable`, `proxy remove`. Where Telegram is blocked a
  login cannot get through without one, and until now only `proxy list`
  existed — behind a full login. `proxy list` leaves secrets and passwords out.
- `inbox`: unread incoming messages across chats, oldest first within each,
  capped per chat with the newest kept. It only reads history — no `openChat`,
  no `viewMessages` — so triaging an inbox sends no read receipts. Muted chats
  are left out unless they mention the account. `chat list --unread` lists the
  chats themselves.
- `chat export`: a resumable export of one chat to a directory of JSON Lines,
  with a checkpoint, so a re-run fetches only what is missing — new messages,
  then whatever an interrupted run had not reached — in constant memory.
  `--media` saves files alongside, except where the chat or message forbids
  saving, which is recorded instead.
- `msg delete-mine`: delete the account's own messages in a chat, for
  everyone, within an optional window. It counts them first and, without
  `--yes`, stops at the count; with `--yes` it takes one typed confirmation
  for the whole batch, deletes a hundred at a time, and steps around a message
  Telegram will not delete (a 400 or a 403) rather than stalling on it — or,
  when the chat refuses every deletion, stops after one batch and says why. The official apps have
  no way to do this, and the scripts that do have neither a preview nor a
  confirmation.
- `watch`: new messages as records, filtered by chat, any of several words,
  a regular expression or a sender, bounded by `--for` or `--count`. The chats
  it watches are opened for the duration, because TDLib receives every update
  of a supergroup or channel only while it is open; that marks nothing read.
  Each is closed again afterwards, even when a later one fails to open. `updates
  follow` only ever offered the raw stream filtered by update type.
- `--format text`: one plain line per message, in reading order — time,
  sender, chat, text, and media described in words, transcripts included — for
  a person or a screen reader, which would otherwise read JSON punctuation
  aloud. Chats render as a title and an unread count.
- `msg transcribe`: the words of a voice or video message. A transcript anyone
  already asked for is kept on the message and returned free, without `--yes`;
  otherwise it is a write, because Telegram counts it against the account's
  quota, and the record says how many free ones are left.
- `bot press --chat --id --button LABEL` presses an inline button under a bot's
  message, by the label its record lists in `buttons`, and returns the bot's
  answer; a link button comes back unpressed. It replaces `bot callback`, which
  called `answerCallbackQuery` — a method only a bot account can use, so the
  command could never work from the user account TDelegram drives.
- `user info` and `secret create` take `@username` and `me` as well as an id,
  and `contact list` emits a user record per contact instead of TDLib's bare
  list of ids.
- `FakeTransport` answers `close` with `authorizationStateClosed` as TDLib does,
  so `close()` no longer waits out a second per client and the suite runs in
  a quarter of the time.
- Releases. A `v` tag runs the suite, is refused unless it names the version
  in `pyproject.toml` and this file has a dated section for it, and then
  publishes that version as a Docker image, to PyPI, and as a GitHub release
  whose notes are that section. The image takes the version (`0.1.0`) and
  whichever floating tags it is the newest release for: `0.1`, `1` from 1.0.0
  on, and `latest`. A floating tag only moves forward, so a fix to an older
  line cannot take `latest` back, and a pre-release takes none. Each
  architecture is run before anything is tagged, so a broken image never
  becomes `latest`; before, only amd64 was tried, after it was published.
  `RELEASING.md` has the scheme.
