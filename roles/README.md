# Role Management / Cross-Platform Synchronization

Groundwork stage. The architecture is complete and exercised; the **data** —
ranks, branches, server IDs, role IDs, Roblox mappings, credentials — is not
supplied yet and is represented by placeholders throughout.

Nothing in this package invents an ID, a rank name, a role mapping or a
permission rule. Where a value is missing, the dependent behavior is **disabled**
rather than guessed.

---

## Source of truth

The **PERSONNEL** sheet (5th tab of the existing inventory spreadsheet) is
authoritative. Discord and Roblox conform to it, never the reverse.

```
Discord command ─┐
                 ├─> RoleManagerService ─> Google Sheets ─> SyncQueue ─> Discord
Angela ──────────┘         (authoritative write)              │           Roblox
                                                              └─> retries, reports
Manual sheet edit ─> SheetPoller ─> (same SyncQueue)
```

A change detected in the sheet is authoritative regardless of where it came
from. A Discord or Roblox failure is retried and reported; it can never write
back to the sheet.

---

## Modules

| Module | Responsibility |
|---|---|
| `columns.py` | Physical sheet layout. The only place a column letter or row number is hardcoded. |
| `models.py` | `UserRecord`, enums, `ActionContext` / `ActionResult`. |
| `config.py` | Ranks, branches, servers, permissions, sync tuning. Loads `roles_config.json`. |
| `sheets_gateway.py` | Raw worksheet I/O. Wraps blocking gspread in `asyncio.to_thread` + a write lock. |
| `repository.py` | Row ↔ record translation, the authoritative snapshot, change detection. |
| `layout.py` | Dynamic row/category placement and sorting. Pure functions. |
| `permissions.py` | **Centralized authorization.** The only place an action is allowed or refused. |
| `service.py` | `RoleManagerService` — the single mutation path. |
| `sync_queue.py` | Retryable outbound sync with backoff and a persisted dead-letter list. |
| `discord_sync.py` | Rank → main role + auxiliary roles, rank+branches → branch roles, universal ranks, general roles, grantable roles. |
| `roblox_sync.py` | rank + primary line → ONE group role, via Open Cloud v2 multi-role. |
| `state.py` | Runtime switches that survive a restart (branch-line Roblox roles on/off). |
| `roblox_oauth.py` | Discord → Roblox account verification, **registration only**. |
| `oauth_routes.py` | The OAuth callback, mounted on the existing aiohttp server. |
| `rover.py` | Legacy verification fallback. |
| `poller.py` | Background change detection (30–60s, configurable). |
| `commands.py` | Slash commands. Thin — no permission logic, no sheet access. |
| `bot.py` | Discord client host (`ROLES_TOKEN`), or `attach_to()` an existing client. |
| `angela_bridge.py` | Angela's interface. Proposes actions; holds no authority. |
| `timezones.py` | Canonical timezone format. |
| `loa.py` | LOA storage — **format deliberately undefined**. |
| `audit.py` | Who-did-what entries posted to the audit channel. |
| `events.py` | Event announcements, the reminder loop and `events.json`. |
| `../storage.py` | Where persistent files live (one data directory), atomic JSON writes. |
| `../logutil.py` | Console verbosity: routine lines only with `VERBOSE_LOGS=1`. |

---

## Commands

Everything is under one root, `/aria <area> <action>`:

| Command | |
|---|---|
| `/aria register` | Register yourself (Roblox verification) |
| `/aria whois [user]` | Show a record |
| `/aria schedule` | Upcoming events and attendance — anyone |
| `/aria set rank \| branch \| primary \| status \| timezone \| loa` | Change a record |
| `/aria grant add \| remove` | Grantable roles |
| `/aria event create \| cancel \| list` | Events |
| `/aria admin sync \| restructure \| status \| reload \| branch-roles` | Administration |

Discord replaces the old `/register`, `/set …`, `/grant …` commands on the bot's
first sync after the update; a client may need a restart (Ctrl+R) to stop
offering them.

---

## Sheet contract

Managed area starts at **row 10**. Nothing at or above row 9 is ever written.

| Col | Content | System behavior |
|---|---|---|
| A, B, I, M | design | never written — not in `WRITABLE_COLUMNS` |
| C | CATEGORY | written; derived from the rank's configured category |
| D | IDENTIFICATION | written; `RobloxName (discordname)`, display only — the Discord half is re-checked every `sync.username_refresh_minutes` |
| E | TIMEZONE | written; canonical UTC offset (`UTC+1`) |
| F | RANK | written as the configured *display* string; dropdown managed |
| G | BRANCH | every branch the member is in, as configured *display* strings joined with `, ` (`ECHELON, INTELLIGENCE`), or `N/A`; multi-select dropdown — see below |
| H | NOTES | **never authored** — carried with the record when rows move |
| J | STATUS | written; ACTIVE / SEMI-ACTIVE / IN-ACTIVE / EMPTY |
| K | DATE OF ENTRY | `MM.DD.YYYY`, written once at registration, never again |
| L | VERIFICATION | `AUTOMATIC EXECUTIVE SYSTEM` on system changes |
| N, O | gap | never written |
| P–Z | technical | Discord ID, Roblox ID, record UID, sync hash, sync status, last sync, revision, LOA, source, grantable roles, Roblox primary line — hidden, 40px |

**Column G is a multi-select dropdown, and one setting of it is manual.** The
Sheets API has no field for "Allow multiple selections", so the bot cannot switch
it on. Do it once: select the managed rows of column G → *Data → Data validation*
→ the dropdown rule → *Advanced options* → tick **Allow multiple selections**.
The bot leaves an unchanged rule alone, so the setting survives restarts. When the
branch list in the configuration changes, the rule has to be rewritten, which can
switch it off again; the log then says `ACTION NEEDED` and the box has to be
ticked again. Values written by the bot are unaffected either way.

Column Y was added after the sheet was built. If the worksheet is narrower than
that, `sheets_gateway.ensure_grid_width()` appends the missing column at the far
right edge, hidden, before the first read — nothing in the designed area moves.

The visual footer row (initially 113) stays a design boundary. Inserting managed
rows above it pushes it down, so its position is read live rather than hardcoded.

**Row moves preserve formatting.** A re-layout writes managed *values* into
managed *rows* in the target order. It never sorts or moves the physical rows, so
every design cell, data validation rule and conditional format stays attached to
its row.

---

## Assumptions made (all configurable)

These were not specified. Each is a deliberate choice with a stated reason, and
each is a one-line change if you want it different.

1. **Column H travels with the record** (`columns.MOVE_NOTES_WITH_RECORD`).
   The system never authors note text, but when a person relocates their note
   moves with them — otherwise notes silently reattach to whoever lands on that
   row. Set `False` to pin notes to physical rows instead.

2. **Column L is provenance, not authority.**
   The system stamps `AUTOMATIC EXECUTIVE SYSTEM` when *it* changes a record.
   When the poller detects a **manual** edit, it does **not** overwrite L — that
   would erase the evidence a human made the change. The manual value is kept and
   technical column X records `MANUAL`. Manual edits remain fully authoritative;
   authority is never read from L.

3. **Timezone canonical format = UTC offset** (`UTC`, `UTC+1`, `UTC-5`,
   `UTC+5:30`). Chosen over place names: a member states how far they are from
   UTC, not where they live. `normalize()` accepts the common spellings (`+2`,
   `utc +02:00`, `GMT-5`) between UTC-12 and UTC+14. An offset does not follow
   daylight saving, so a member whose clock changes has to set it again.

4. **Permissions fail closed.** Any permission without a configured rule is
   denied, and the denial says which rule is missing.

   **`SET_RANK` has a ceiling.** The rule decides *whose* rank an actor may
   change; `permissions.check_assignable_rank()` separately decides *what* they
   may change it to: any rank up to and including their own, never a senior one.
   Compared by `order`, special ranks included. Bootstrap administrators are
   exempt, since they have to seed the first ranks.

   A `SET_RANK` grant can tighten that with `max_assignable_rank_order`: an
   actor authorized only through that grant manages ranks up to the cap — both
   the rank handed out and the target's current rank. When several grants
   match, the highest cap wins, and a grant without one means "own rank".

   **`GRANT_ROLE` is scoped by tag.** Grantable roles carry optional `tags`
   (e.g. `MEDAL`). A `GRANT_ROLE` grant with `grantable_tags` only covers roles
   carrying one of those tags; `permissions.check_grantable()` enforces it after
   the usual rule check. An untagged role is only covered by grants without
   `grantable_tags`, so a newly added role stays restricted until it is tagged.
   Any grant can also require the actor to hold a grantable role
   (`actor_holds_grantable`), which is how `ACCOLADE_OFFICER` holders get
   access to medals.

5. **Rank is authoritative over category.** Column C is a rendering of the rank's
   configured category, so a rank change relocates the person automatically.
   Whether someone is out of place is judged by their **row position**, never by
   reading column C back: that column is merged per section, so only the top row
   of each block holds a value. The poller plans the layout every cycle and
   restructures whenever anyone would move.

   **Column D is a rendering too**: `RobloxName (discordname)`, built from the
   two stored IDs. The halves are maintained differently because they change at
   very different rates. The Discord half is re-read from Discord once a day
   (`sync.username_refresh_minutes`, default 1440; `0` disables the pass), which
   costs almost nothing since the names are in the bot's member cache. The
   Roblox half is set at registration and then left alone; Roblox is only asked
   for rows that are not in the combined format yet, once, to convert them. The
   pass runs in the background and its result is written at the start of the
   following poll. A hand-typed name in column D is overwritten by it.

6. **`SLACK_ROWS = 0`** — exact fit, so no EMPTY rows accumulate. Raise it to
   trade a few EMPTY rows for fewer insert/delete API calls.

---

## Discord role model

What a member holds in one server is computed, never accumulated:

```
main server     rank's primary role
              + rank's auxiliary roles
              + the auxiliary roles of EVERY branch they are in

branch server   that branch's discord_roles_by_rank[rank]
                — only if the member belongs to that branch,
                  OR the rank is universal

any server      the general roles configured for it

then, per server:
desired = (the above − roles a held grantable role cancels)
          | roles a held grantable role adds
```

A member can belong to several branches. `/aria set branch` takes up to five and
**replaces** the member's branches with exactly those: someone in ECHELON who is
set to INTELLIGENCE ends up in INTELLIGENCE only. `N/A` on its own removes every
branch.

### Clean sync

`/aria admin sync user:@x clean:True` clears residue a normal sync leaves alone. In
the main server and every branch server the member is in, it removes **every**
role the bot is able to remove — managed or not, including hand-given roles and
other bots' roles — and gives back exactly what the record calls for. Each server
is rewritten in one API call, so nobody is left half-stripped. Roles Discord
does not let a bot remove (server booster, integration roles, anything at or
above the bot's highest role) are kept. It runs immediately and reports per
server; a normal sync is queued after it for Roblox and for any server that
failed. One member at a time only, under `FORCE_SYNC`, and refused when the
member's rank is not configured.

### General roles

`general_roles` gives every registered member a set of Discord roles whatever
their rank or branch, keyed by server: `{"MAIN": [...], "ECHELON": [...]}`. A
branch key means that branch's own server, for every registered member who is in
it. A grantable role cancels one for a particular member by listing it in
`remove_discord_role_ids`. They are managed, so they come off when the record is
removed. Existing members pick up newly added general roles on the next
`/aria admin sync`.

Reconciliation is `add = desired − current`, `remove = (managed ∩ current) −
desired`, where `managed` is every role ID the configuration owns in that server.
A role outside that set is never touched.

**Every sync visits the main server and every branch server**, not only the
member's own branch. Where a member holds roles depends on more than their
current branch, and a server that is skipped is a server where stale roles are
never removed — the old branch after a transfer, every branch server after a
demotion out of a universal rank, a revoked grantable role. A member who is not
in a server costs a cache lookup there, not an API call.

### Universal ranks

`"universal": true` on a rank marks it as not tied to one branch (Executive
Team, CEO). An Associate in INTELLIGENCE who also sits in the ECHELON server gets
nothing there: they are not part of ECHELON. A universal rank is recognized
everywhere, so its holder receives `discord_roles_by_rank[rank]` in every branch
server that maps the rank, whatever column G says — including N/A.

It affects branch **servers** only. The branch auxiliary roles in the main server
still follow the member's own branches, and a Roblox branch line can only be one
of them.

### Grantable roles

A grantable role is a modifier held *on top of* a rank. It is not a rank: it
never changes column F, the category, the member's row or their standing in the
permission system. It only adjusts Discord roles, in exactly one server.

```json
"grantable_roles": {
  "EVENT_HOST": {
    "display": "Event Host",
    "guild": "MAIN",
    "add_discord_role_ids": [111111111111111111],
    "remove_discord_role_ids": [222222222222222222]
  }
}
```

| Field | Meaning |
|---|---|
| `guild` | `"MAIN"`, a branch key for that branch's own server, or a list of them (`["MAIN", "ECHELON"]`). A branch scope does not require the member to belong to that branch. |
| `add_discord_role_ids` | Granted on top of the rank's roles. Managed, so they come off on revocation. |
| `remove_discord_role_ids` | Roles the rank, branch or general roles would otherwise give there, which this cancels. |

- **Several servers, one mixed list.** When `guild` is a list, both role lists
  may mix IDs from all of those servers. Discord role IDs are unique across
  Discord, so each server applies the IDs that exist in it and ignores the rest —
  there is nothing to label per server. `validate_configuration()` reports an ID
  that exists in none of the role's servers.
- **Commands:** `/aria grant add user role` and `/aria grant remove user role`. Angela
  takes the same requests (`grant_role` / `revoke_role`), through the same
  service methods and the same `SET_RANK` check.
- **Authority:** whoever may use `SET_RANK` on the member. There is no separate
  permission to configure.
- **Storage:** the keys a member holds live in technical column Y of their own
  row, comma-separated. They travel with the record through rank and branch
  changes and re-layouts, and go when the record does. Editing the cell by hand
  is detected by the poller and synchronized like any other manual edit.
- **A cancel only subtracts from managed roles.** `remove_discord_role_ids` is
  deliberately not added to the managed set — if it were, the role would be
  stripped from every member who merely held it. Listing a role no rank or branch
  grants therefore does nothing, and `validate_configuration()` says so.
- **Add wins.** If one held grantable role adds a role another one cancels, the
  member keeps it.
- **Deleted from the config while still held:** ignored by synchronization,
  listed by `/aria whois` as *not configured*, counted by `/aria admin status`, and
  still revocable with `/aria grant remove`.

---

## Removal = revocation

A record does not vanish from the sheet on its own. If it is deleted, the person
is no longer personnel, so their access goes with the record and re-entry
requires `/aria register` again.

**Discord** (`sync.on_removal_strip_discord`, default `true`): every managed role
is removed, in the main server **and every configured branch server** — not just
their current branch, since the record's last branch is not a reliable guide to
which servers still carry roles from an earlier one. Unmanaged roles are still
left alone; this revokes personnel access, it does not wipe the member.

**Roblox** works the same way, via `unassignRole`:

| `sync.on_removal_roblox` | Behavior |
|---|---|
| `UNASSIGN` (default) | Unassign every managed role, in every managed group |
| `SET_ROLE` | Unassign the managed roles, then leave `removal_roblox_role_id` in the main group as a "removed" marker |
| `IGNORE` | Leave Roblox roles alone |

Built-in roles (Owner / Member / Guest) are never touched, so a stripped member
falls back to plain Member rather than being removed from the group. Unmanaged
roles survive, exactly as on Discord.

**Durability.** The row is already gone when the revocation is detected, so a
restart mid-strip would lose it — the next poll has nothing left to diff against.
Removal jobs therefore carry their own record snapshot and are persisted to
`roles_pending_removals.json` in the data directory the moment they are created, replayed on
startup, and only cleared once the strip succeeds. A revocation that fails
permanently stays in that file *and* the dead-letter list, and `/aria admin status`
reports it as an incomplete revocation — an unfinished access revocation should
be loud, not filed away. If the record reappears on the sheet before the job
runs, the revocation is cancelled rather than applied to a current member.

---

## Account verification (registration)

`registration.verification_method` selects how `/aria register` proves that a Discord
user owns a Roblox account:

- **`OAUTH`** (default) — Roblox OAuth 2.0 / OIDC. Asks the user directly.
- **`ROVER`** — the legacy registry lookup, which additionally requires each user
  to opt in to Rover sharing their link with third parties.

Either way, verification happens **once**. The Discord ID and Roblox ID land in
the technical columns and are canonical from then on.

### Starting rank, and applicants who join later

The starting rank depends on Roblox group membership at the moment of
registration:

| Registrant is… | Rank |
|---|---|
| already in the group | `registration.in_group_rank` |
| not in the group | `default_registration_rank`, plus a prompt to join |
| unknown (API outage, no key) | `default_registration_rank` — an outage never hands out the higher rank |

So that the outcome does not depend on *when* someone joined, the poller
re-checks everyone still holding `default_registration_rank` every
`registration.applicant_check_minutes` (default 10; `0` disables it) and moves
those who are now members up to `in_group_rank`. The check runs in the
background, one Roblox call per applicant, and the promotion is written at the
start of the following poll, then synchronized like any rank change.

It is deliberately narrow: it only ever moves a record that *still* holds the
applicant rank, only to the one configured rank, and it never demotes — leaving
the group changes nothing. This is the one place besides `/aria register` where
something read from Roblox is written to the sheet. A consequence worth knowing:
setting someone who is in the group back to the applicant rank by hand does not
stick, because the next check promotes them again.

### The OAuth flow

```
/aria register ──> begin() ──> authorization URL  (delivered PRIVATELY)
                               │
                 user authorizes on roblox.com
                               │
                               v
        GET /roblox/callback?code=..&state=..  ──> complete()
                               │
                 token exchange (PKCE) + userinfo
                               │
                               v
              RoleManagerService.complete_registration()
```

Endpoints, per the OIDC discovery document:

| | |
|---|---|
| authorize | `GET https://apis.roblox.com/oauth/v1/authorize` |
| token | `POST https://apis.roblox.com/oauth/v1/token` |
| userinfo | `GET https://apis.roblox.com/oauth/v1/userinfo` |

Only `openid` and `profile` are requested — `sub` is the Roblox user ID and
`preferred_username` the username, which is everything needed. Asking for more
would mean a scarier consent screen for no gain. The access token is revoked
immediately after userinfo; nothing here needs standing account access.

### Why the link must stay private

**Whoever opens the authorization link binds *their* Roblox account to the
requesting Discord ID.** That is the entire point of the `state` binding, and
also its sharp edge. So the URL is returned in `ActionResult.detail`, never in
`message` — an interface has to deliberately reach for it:

- `/aria register` replies ephemerally.
- Angela **DMs** it, and refuses (telling the user to use `/aria register`) if their
  DMs are closed. She never posts it in a channel.

### Security properties

- `state` is 256 bits of CSPRNG entropy, single-use, expiring
  (`state_ttl_seconds`, default 600) and bound to one Discord ID. The callback
  never reads a Discord ID from the query string, so a crafted URL cannot target
  someone else's account.
- PKCE S256 always. The verifier stays server-side, so an intercepted code is
  useless.
- Re-running `/aria register` invalidates the previous link — one live link per user.
- A failed exchange consumes the state, closing the binding window rather than
  leaving it open for retry.
- **Every safeguard is re-run at completion**, not just at `/aria register`: the
  permission check, the main-guild check, the already-registered check and the
  duplicate-Roblox-account check. Time passes while the browser tab is open, and
  the tests cover both races (registered by another route in between; the Roblox
  account claimed in between).

Pending verifications live in memory. A restart drops them, costing the user one
re-run — not worth a persistence layer for a ten-minute window.

### Setup

1. Register an OAuth app on the Creator Dashboard; add
   `https://YOUR-HOST/roblox/callback` as a redirect URL (plain HTTPS, or
   `http://localhost` for local debugging; max 256 chars, up to 10 URLs).
2. Set `ROBLOX_OAUTH_CLIENT_ID` and `ROBLOX_OAUTH_CLIENT_SECRET` in the
   environment, and `roblox_oauth.redirect_uri` in the config to the same URL.
3. **Submit the app for review.** A new app runs in *private mode, limited to 10
   unique users*, and approval is one-way — it cannot be reverted to private.

The callback is mounted on the aiohttp server that already runs in
`assistant/web.py`, so there is one web server for the process. It is public by
necessity but carries no authority: without a valid `state` it can only render an
error page.

---

## Roblox role model

A member holds **exactly one** managed Roblox role: their **primary role**. Each
rank maps a *mainline* role (its `N/A` entry) and optionally one role per branch
(the *branch lines*). Everyone starts on the mainline.

- **`/aria set primary`** — anyone may switch their own primary role between the
  mainline and the line of any of their branches that maps a role at their rank.
  A member of both ECHELON and INTELLIGENCE at OPERATIONS COORDINATOR can choose
  between the mainline, ECHELON and INTELLIGENCE roles for that rank. Authority
  is the `SET_PRIMARY_ROLE` rule (configured: `SELF`). The choice is stored in
  technical column Z.
- **`/aria admin branch-roles disable`** — switches branch lines off for everyone:
  nobody can switch to one, and everyone currently on one is moved back to the
  mainline (on the sheet, so re-enabling does not restore old choices). `enable`
  allows switching again. Authority is `TOGGLE_BRANCH_ROLES` (configured: rank
  order 14 and up, i.e. Executive Team and CEO). The switch is kept in
  `roles_state.json` in the data directory; `roblox.branch_roles_enabled` in the config is the
  value used while that file does not exist.
- **Falling back is automatic.** A chosen branch line only applies while it is
  available — the member still belongs to the branch, the branch maps a role at
  their current rank, and branch lines are enabled. Otherwise the mainline role
  is used. Leaving the branch through `/aria set branch` also clears the choice.

Applied with the current Open Cloud multi-role endpoints — **not** the deprecated
`PATCH /memberships/{id}` (UpdateGroupMembership), which modelled membership as a
single rank:

```
POST {base}/groups/{gid}/memberships/{mid}:assignRole     {"role": "groups/{gid}/roles/{rid}"}
POST {base}/groups/{gid}/memberships/{mid}:unassignRole   {"role": "groups/{gid}/roles/{rid}"}
```

Both are idempotent and leave the member's other roles alone. There is no batch
variant, so N roles is N sequential calls — `roblox.request_delay` (default
0.25s) spaces them under the 300/min per-key limit.

Reconciliation per group is the same shape as the Discord side:

```
assign   = desired − current
unassign = (managed ∩ current) − desired
```

`managed` is every role ID the configuration owns in that group, so a role
granted for an unrelated reason is never removed. Every managed group is
visited, so a role from the previous line is removed even if it lived in another
group.

**Writes are verified.** A key lacking `group:write` can return 200 without
applying anything, so after mutating, the membership is re-read and compared. A
change that did not stick is reported as a failure naming the likely scope
problem — not as a success. Reads accept both the `roles` array and the legacy
singular `role` field.

Roles live in the main group by default. If a branch has its own Roblox group,
set `branches.<KEY>.roblox_group_id`, or give a single entry an explicit group:
`"ECHELON": {"role_id": 1, "group_id": 12345}`.

`roblox_sync.list_group_roles(group_id)` fetches a group's roles with their IDs
and display names, for filling in the mappings.

---

## Concurrency and race conditions

- One `asyncio.Lock` (`sheets_gateway.write_lock`) covers every read-modify-write
  cycle. Commands and the poller cannot interleave.
- Every record carries a monotonic `revision`, bumped on each system write.
- A sync job records the revision it was built from. Before running, it re-reads
  the record; if the snapshot has a **higher** revision, the job is dropped —
  a newer job already covers it. This is what stops a stale poll result from
  overwriting newer state.
- The poller skips a cycle entirely while a mutation holds the lock, so it never
  reads a half-written layout.
- `service._commit` re-reads under the lock and re-applies only the fields the
  command intended to change, so a concurrent edit to an unrelated field survives.
  "Intended" is measured against the snapshot the command started from — not
  against the fresh read, which would have copied every field edited on the sheet
  since then back to its old value.

---

## Angela is an interface, not an authority

Enforced structurally, not by prompt instruction:

- `execute()` takes `actor_discord_id` from `message.author.id`. The model never
  supplies it and there is no parameter through which it could.
- `ProposedAction` carries an action name and arguments — and nothing else. There
  is no field for a rank, a category, a permission or an override, so a model
  that concludes "this user is a high rank" has nowhere to put that conclusion.
- Execution calls the same `RoleManagerService` methods the slash commands call,
  which run the same `permissions.check()`. An Angela request and a typed command
  are indistinguishable to the authorization layer.
- `ACTION_SPECS` is a closed catalogue. An action outside it is rejected before
  anything runs.
- Angela's remaining job is conversational: work out intent, ask when unclear,
  and report the outcome in her own voice. She cannot soften a refusal into a
  success — she narrates the `ActionResult` she is given.

### What Angela is told about herself

`persona.MANAGEMENT_CAPABILITIES` is the model-facing description of this
capability, injected into her system prompt by `gemini.generate_response()` via
`angela_bridge.capability_briefing()`. It appends the **live** configured rank
and branch names, so the names she quotes are ones that actually exist.

It returns `""` while the system is unconfigured — she is not told she can do
this until she genuinely can, or she would promise members actions that cannot
run.

The rules it sets are the conversational half of the security model:

1. She does not decide authorization and must never call someone "authorized".
2. The sheet is the record; she submits requests against it.
3. **She must never claim an action was performed unless the system reported back
   that it succeeded.** This is the important one — see below.
4. A refusal is stated plainly, with its reason, no workarounds offered.
5. Acting on someone else requires a real `@mention`; no guessing at names.
6. Rank/branch names must match the configured lists; no closest-match guessing.

Rule 3 exists because of a specific failure mode. A regex gate
(`looks_like_management_request`) decides whether a message is routed to the
Role Manager at all. If it misses a genuine request, the message falls through to
normal conversation — where Angela knows she has these powers and could describe
an action that never ran. Rule 3 is the backstop for that.

The gate used to be very wide (any message mentioning "role", "status",
"record", "who is" ...), and the parser behind it would answer ordinary chat with
a clarification question, so people who had asked for nothing were told their
request was incomplete. Now:

- The gate wants a request shape: an action verb together with something it acts
  on (a generic word, or a configured rank/branch/grantable name), or one of the
  lookup/registration phrasings.
- The parser is told most messages are not requests, and may only ask for
  clarification when a specific action was clearly requested.
- Anything the parser does not return as a high-confidence, known action falls
  through to normal conversation **silently**.

---

## Audit log

`discord.audit_channel_id` receives one embed per important action: who did it,
to whom, and what changed (before → after). Covered: registrations; rank,
branch, primary-role, status and LOA changes; timezone changes made for someone
else; grantable roles given and revoked; events created and cancelled; re-syncs,
restructures, config reloads and the branch-roles switch; applicants promoted on
joining the Roblox group; and edits nobody typed a command for — values changed
or rows added on the sheet by hand, and rows deleted (whose access is revoked).
Refused attempts at rank, branch, grant, event and administrative actions are
logged too. The footer says how it arrived: via /aria, via Angela, or automatic.

Entries are queued and sent in the background, so a command never waits on the
log and a broken channel never fails a change; a channel the bot cannot reach is
reported on the console once, not per entry. Nobody is pinged by an entry. The
bot needs View Channel, Send Messages and Embed Links there.

---

## Events

`/aria event create` (permission `CREATE_EVENT`, rank order 7 and up) posts an
announcement in `events.channel_id`:

- **When** is rendered with Discord timestamp tags, so every reader sees their
  own local time. The creator types the date and time in *their* timezone — the
  one on their record, unless they pass `timezone:` (UTC if neither).
- **Date** accepts `2026-12-05`, `5 Dec`, `Dec 5 2026`, a weekday, `today` or
  `tomorrow`, and autocompletes the next two weeks. All-numeric day/month dates
  (05.12.2026) are refused: members read them in different orders.
- **Time** accepts `18:30` or `6:30pm`.
- **Pings** up to three roles of the main server, or `events.default_ping_role_ids`
  when none are picked. @everyone is refused.
- **Reminder** (default on) pings the same roles again `events.reminder_minutes`
  (15) before the start, as a reply to the announcement. An event starting
  sooner than that gets no reminder, and says so.

**Attendance** is the "✅ Attending (N)" button under each announcement: a
click toggles the member in the event's `attendees` list, privately confirms it,
and updates the count on the message. It is a persistent button (a discord.py
`DynamicItem` keyed by the event id), so buttons posted before a restart keep
working. It is disabled once the event starts or is cancelled.

**`/aria schedule`** is for everyone — no record or permission needed. It lists
upcoming events with their time, attendee count and a link to the
announcement; events that ping a role the member holds in the main server are
starred and bolded, and the ones they are attending say so.

`/aria event cancel` marks the announcement cancelled and drops the reminder —
by its creator, or by anyone with the permission whose rank is at least the
creator's. `/aria event list` shows what is coming up.

Events are stored in `events.json` in the data directory, and the reminder loop
reloads them at startup: a restart between announcement and reminder does not
lose the reminder, and one missed while the bot was down is still sent if the
event has not started yet. Finished events are forgotten after
`events.keep_days`.

The bot needs View Channel, Send Messages and Embed Links in the event channel,
and either **Mention @everyone, @here and All Roles** there or the pinged roles
set as mentionable — otherwise the ping notifies nobody, which the creator is
told.

---

## Persistent data

Everything that must survive a redeploy goes in one data directory
(`storage.py`): Angela's conversation history and profiles, pending
revocations, the dead-letter list, the branch-roles switch and events. It is
`DATA_DIR` if set, else `/data` if a volume is mounted there, else `data/` in
the project — which on Koyeb is rebuilt on every deploy. The choice is printed
at startup. Files are written atomically (temp file + rename), so a crash
mid-write leaves the previous version rather than a corrupt one.

## Console output

Only startup, warnings and failures are printed. Routine activity — every poll,
sync, permission decision and layout pass — is behind `VERBOSE_LOGS=1`, for
debugging. The audit channel is the place to see who did what.

---

## Setup

1. `cp roles_config.example.json roles_config.json` and fill in real values.
   The loader reads `roles_config.json`; `ROLES_CONFIG_PATH` overrides that
   location and is otherwise unnecessary.
2. Add secrets to `config.json` / environment:
   `ROLES_TOKEN`, `ROBLOX_API_KEY`, `ROBLOX_OAUTH_CLIENT_ID`,
   `ROBLOX_OAUTH_CLIENT_SECRET` (plus `ROVER_API_KEY` only if you switch
   `registration.verification_method` back to `ROVER`).
3. Start the process. Without `ROLES_TOKEN` the roles bot is skipped entirely and
   nothing else changes.
4. `/aria admin status` reports what is still missing. `/aria admin reload` re-reads the
   config without a restart.

Prefer not to run a separate bot? Call `roles.commands.register_commands(tree)`
against an existing `CommandTree` and `roles.bot.attach_to(client)` from that
bot's `on_ready`. Note the role manager must be a member of the main server *and*
every branch server.

---

## Still to be supplied

Everything below is a placeholder. `/aria admin status` prints the live version of
this list.

- 14 normal rank definitions + Owner/CEO + special ranks (names, order, categories)
- Special-rank group ordering (`special_group_order`)
- `default_registration_rank`
- Main Discord server ID and per-rank role IDs
- Branch names, branch server IDs, branch role IDs
- Roblox group ID and rank → mainline / branch-line group role mappings
- `general_roles` role IDs, if every registered member should carry some
- Ticking "Allow multiple selections" on column G's dropdown (one-time, by hand)
- `ROLES_TOKEN`, `ROBLOX_API_KEY`, and `ROBLOX_OAUTH_CLIENT_ID` / `ROBLOX_OAUTH_CLIENT_SECRET`
- Roblox OAuth app approval (private mode caps at 10 unique users)
- **Every permission rule** — the hierarchy is entirely undefined and all
  authorization is currently denied
- **The `#/#/#` LOA format** — see `loa.py`; only the shape is validated, no
  meaning is assigned to the three fields
- `on_removal_roblox` — decide whether removed users should be demoted in the
  Roblox group (`SET_ROLE` + `removal_roblox_role_id`) or left alone (`IGNORE`)
