# INQUIRY robot, slice 2: contract

**Status:** contract for implementation. Nothing here is implemented yet.

Slice 3 ([INQUIRY-ROBOT-SLICE3.md](INQUIRY-ROBOT-SLICE3.md)) adds the fetch
tables and the janitor, which also deletes the raw bytes of `QTH` mail 90
days after receipt (decision 2 below); where they differ, slice 3 wins.

This is the exact behaviour of slice 2 of the robot designed in
`docs/INQUIRY-ROBOT.md` (section 3, "`QTH`"; section 10, item 2): position
reports sent to `QTH` are read, the position is stored per account, an
invalid report gets one error reply, and positions are deleted after 90
days. Slice 2 builds on the slice 1 contract,
[INQUIRY-ROBOT-SLICE1.md](INQUIRY-ROBOT-SLICE1.md), which stays in force
except where this file changes it. Where this file and INQUIRY-ROBOT.md
differ, this file wins; each difference is listed under
[Decisions](#decisions).

The tests are the contract in executable form. Do not change them to make
an implementation pass.

| Test file | Covers |
| --- | --- |
| `tests/test_robot_qth.py` | schema and migration, dispatch of `QTH` mail, storage and ordering, error replies, `position_for`, pruning, limits, crash points, leases, idempotency, privacy of logs and replies, hostile input |
| `tests/fixtures/robot/slice1-database.sql` | a database written by the slice 1 code (`iterdump`), for the migration tests |
| `tests/test_robot.py` | slice 1 tests; two were narrowed so they hold in both slices (see [Changes to slice 1 tests](#changes-to-slice-1-tests)) |

Run, as CI does, with `unittest`:
`PYTHONPATH=src python -W error::ResourceWarning -m unittest -v tests.test_robot_qth tests.test_robot tests.test_robot_config tests.test_robot_b2f`
(or `python -m unittest discover -v` for the whole suite).

## Files

The implementation edits one source file and no others:

| File | Change |
| --- | --- |
| `src/federated_cms/robot.py` | edit: schema, `QTH` layer in dispatch, position storage, `Position`, `position_for`, `prune_positions`, pruning in `run_once`, log events |

`robot_config.py`, `lab_mailbox.py`, `inquiry.py` and `b2_message.py` stay
unchanged. `lab_mailbox.py` already calls `robot.initialize_schema`, so the
new table reaches every database through it. Standard library only; Python
3.11 or later (no PEP 701 f-strings).

## Schema

`SCHEMA` gains, after the slice 1 statements:

```sql
CREATE TABLE IF NOT EXISTS robot_positions (
    account TEXT PRIMARY KEY,
    reported_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    mid TEXT NOT NULL,
    latitude REAL NOT NULL,
    longitude REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS robot_positions_received ON robot_positions(received_at);
```

| Column | Value |
| --- | --- |
| `account` | the B2F account that sent the report |
| `reported_at` | the report's `DATE`, as a timestamp (below) |
| `received_at` | `robot_inbox.received_at` of the message that set the row, copied as text |
| `mid` | the inbound MID of that message |
| `latitude`, `longitude` | `PositionReport.latitude` and `.longitude` as returned by `parse_position_report` |

Speed, course, comment, subject and `X-Location` are not stored.

**Timestamps.** `reported_at` uses the slice 1 form
`%Y-%m-%dT%H:%M:%S.%fZ`, with the year always written as four digits:
`DATE: 0999/01/01 00:00` is `0999-01-01T00:00:00.000000Z`. `strftime('%Y')`
writes `999` for that year on glibc, which would sort after `2026`, so the
year is formatted explicitly (for example `f"{d.year:04d}"`).

### Migration from slice 1

Slice 1 databases have no `robot_positions`. `initialize_schema` runs the
whole script with `IF NOT EXISTS` (table and index alike), so the first
`LabMailboxService` or `Robot` opened on a slice 1 database adds the table
and index, a database that has the table but not the index gets the index,
and reopening a slice 2 database keeps its positions. No other
table changes, no row is written or changed, the `mid_salt` is kept, and
no schema version is recorded. Inbox rows keep their state: a `QTH`
message that slice 1 finished as `ignored`/`unsupported` stays that way
and is never answered; a `QTH` message still `queued`, or `processing`
with an expired lease, is taken and processed by slice 2 like any other.

## Positions API

```python
POSITION_RETENTION = timedelta(days=90)
POSITION_FUTURE_LIMIT = timedelta(minutes=60)
PRUNE_INTERVAL = timedelta(hours=1)
QTH_PER_HOUR = 60

@dataclass(frozen=True)
class Position:
    latitude: float
    longitude: float
    reported_at: datetime      # timezone-aware UTC
    received_at: datetime      # timezone-aware UTC

def position_for(con: sqlite3.Connection, account: str, now: datetime) -> Position | None: ...
def prune_positions(con: sqlite3.Connection, now: datetime) -> int: ...
```

All in `federated_cms.robot`.

**Expiry.** With `cutoff = stamp(now - POSITION_RETENTION)`, a row is
expired when `received_at <= cutoff`. A position received at `T` is live
until just before `T + 90 days` and expired from `T + 90 days` exactly.

**`position_for(con, account, now)`** is the only reader of positions, for
slice 5 (`WX` and `ALERTS` with no place given). It raises `ValueError`
when `now` is naive, before reading. It runs one `SELECT` for the row whose
`account` equals `account` exactly (no case folding, no SSID stripping) and
returns `None` when there is none or it is expired; otherwise a `Position`
with the stored floats and both timestamps parsed back to aware UTC
`datetime`s. It executes exactly one SQL statement, that `SELECT`: it
never writes, deletes, opens or commits a transaction.
A position is only ever read with the account of the B2F session that asks
for it; nothing in the robot returns one account's position to another.

**`prune_positions(con, now)`** raises `ValueError` when `now` is naive,
then runs `DELETE FROM robot_positions WHERE received_at <= ?` with the
cutoff and returns the number of rows deleted. That `DELETE` is the only
SQL statement it executes: it does not open, commit or roll back a
transaction.

## Worker changes

### Pruning in `run_once`

`Robot` keeps an in-memory time of the next prune, unset when the object
is created. `run_once` begins, before anything in slice 1:

1. Read the clock. A prune is due when no prune has committed on this
   object yet, when the clock is at or after the next prune time, or when
   the clock is more than `PRUNE_INTERVAL` before the next prune time
   (it has moved back past the last prune). When due, prune:
   1. `fault("prune.before")` (no transaction open);
   2. on a new connection from `store._connect()`: `BEGIN IMMEDIATE`, read
      the clock (`now`), `prune_positions(con, now)` (looked up as a module
      global at call time, so tests can patch
      `federated_cms.robot.prune_positions`), `fault("prune.inside")`,
      `COMMIT`;
   3. set the next prune time to `now + PRUNE_INTERVAL`;
   4. `fault("prune.after")`;
   5. when at least one row was deleted, log `event=prune`.
2. Then slice 1 steps 1 to 3 as before. Pruning never changes what
   `run_once` returns.

So a new `Robot` prunes on its first call, and a long-running one prunes
at most once an hour by its clock. `sqlite3.Error` is raised as
`StoreUnavailable`. A crash at `prune.before` or inside the prune
transaction leaves the next prune time as it was, so the next call on the
same object prunes again; a crash at `prune.after` comes after the next
prune time is set, so the same object does not prune again within the
interval.

| New fault point | When |
| --- | --- |
| `prune.before` | a prune is due, before its transaction opens |
| `prune.inside` | after the `DELETE`, before `COMMIT` |
| `prune.after` | after `COMMIT` and after the next prune time is set |

### Dispatch

Changes to the slice 1 dispatch, in [the slice 1 rule table](INQUIRY-ROBOT-SLICE1.md#dispatch):

| Order | Slice 1 | Slice 2 |
| --- | --- | --- |
| 5 | neither `INQUIRY` nor `node.service_address` is in `addresses` | none of `QTH`, `INQUIRY` and `node.service_address` is in `addresses` |
| 6 | more than `requests_per_hour` requests | for a message whose `addresses` is not exactly `QTH`: the same, counting only rows whose `addresses` is not exactly `QTH`. For a message whose `addresses` is exactly `QTH`: more than `QTH_PER_HOUR` rows of the account whose `addresses` is exactly `QTH`, in the slice 1 rolling window (this row included). Either way the result is `ignored`, `limited`: no reply, no position |
| 8 | a message-level error in either layer, invalid limit reached | a message-level error in any of the three layers, invalid limit reached |
| 9 | a message-level error in either layer | a message-level error in any of the three layers; the position of a valid `QTH` layer is written as in rule 10 |
| 10 | items, message-level replies | items, message-level replies, and the position write below |

Rules 0 to 4 and 7 apply to `QTH` mail unchanged, so a report that is
ignored (loop, block, `undelivered_max`) stores nothing and gets nothing.

**Limits for `QTH` mail.** A message whose `addresses` is exactly `QTH`
neither counts toward `requests_per_hour` nor is stopped by it, so
frequent position reports cannot use up the hourly limit for requests.
Such messages have their own fixed cap of `QTH_PER_HOUR` (60) per account
in a rolling hour, with no configuration key; the 61st is `ignored`,
`limited`. A
message to `QTH` and another robot address counts and is checked as in
slice 1. A valid report sends nothing, so it does not touch
`messages_per_day` or `bytes_per_day`. An invalid report makes the message
`parse_error`, so it counts toward `invalid_per_day` (rule 8), and its
error reply counts toward `messages_per_day` and `bytes_per_day` and is
dropped when it does not fit, like any message-level reply. Position
writes happen only in rules 9 and 10.

**The `QTH` layer**, read before the transaction when `QTH` is in
`addresses`, before the `INQUIRY` and native layers:

1. The body is the decoded `Body:` text of slice 1 (strict UTF-8, else
   `cp1252`). An undecodable body is the error `invalid body`. The subject
   is not read, and the quoted-original separator is not looked for.
2. `inquiry.parse_position_report(body)`. A `PositionReportError` is a
   message-level error whose reason is `str(exc)`: `body too large`,
   `invalid body`, `duplicate key`, `invalid date` (including a missing
   `DATE`), `coordinates must be paired`, `invalid coordinate`, `invalid
   speed`, `invalid course`, `comment too long`. A `PositionReportError`
   whose text is anything else is reported as `invalid body`, and its text
   is used nowhere (reply or log). The parser is called as
   `inquiry.parse_position_report`, looked up at call time, so tests can
   patch `federated_cms.inquiry.parse_position_report`.
3. A parsed report whose `date` is later than the message's `received_at`
   plus `POSITION_FUTURE_LIMIT` is the message-level error
   `date in the future`. Exactly 60 minutes later is accepted. This check
   uses `received_at`, not the worker clock, so a retried dispatch gives
   the same result.
4. Otherwise the report is valid. It has a position when `latitude` is not
   `None` (the parser pairs the two coordinates).

**Report lines in the other layers.** When `QTH` is in `addresses`, the
`INQUIRY` layer and the native layer each read the decoded body with
report lines blanked:

1. The body is split into lines only where `parse_position_report` splits
   it: at `\r\n`, `\r` and `\n` (the `_LINES` pattern of `inquiry.py`;
   `\r\n` is one line end). Other characters that `str.splitlines()`
   treats as line ends, such as U+0085, U+2028 and form feed, are part of
   the line. Line ends are kept.
2. A line is a report line when it contains `:` and the text before its
   first `:`, trimmed with `str.strip()` (any Unicode white space, as
   `parse_position_report` trims keys, so a leading U+00A0 goes) and with
   only the ASCII letters `a` to `z` upper-cased (so `ſ` and `ı` stay as
   they are), is `DATE`, `LATITUDE`, `LONGITUDE`, `SPEED`, `COURSE` or
   `COMMENT`. The value does not matter and may be empty. On the first
   line a leading U+FEFF is ignored for this check, as the parser removes
   it.
3. Each report line is replaced by the empty string (a leading U+FEFF with
   it) up to its line end, which stays. So `DATE: x\u0085HELP` is blanked
   whole, and every other line keeps its number in a rejected-lines reply.
4. The layer's parser reads the result as in slice 1: `parse_inquiry` with
   the message subject, or `parse_commands` (quoted-original separator,
   size limits, rejected lines).
5. When at least one line was blanked: a native result with no items and
   no rejected lines gives nothing (no `HELP` item, no reply), and an
   `INQUIRY` result of `InquiryError("empty request")` gives nothing (no
   reply, not a message-level error). With nothing blanked, slice 1
   applies: an empty native request gets `HELP`, and an empty `INQUIRY`
   request is an error.

Lines are blanked whether or not the report is valid. `DATE` with no
colon is not a report line; `DATE :x` is. The configuration may name a
service `DATE`, `SPEED`, `COURSE` or `COMMENT` (the verb rule allows
them): in a message also sent to `QTH`, `DATE` or `DATE 1` is still that
command, while `DATE: x` and `DATE :x` are report lines. `COMMENTS: x`,
`X-DATE: x`, `D ATE: 1`, `ſPEED: 1` and `LATıTUDE: x` are not report
lines; the last two are rejected by `parse_commands` as `invalid
characters`. An undecodable body is still the error `invalid body` in
each layer. Mail without `QTH` is read as in slice 1, so report lines
there are `unknown command` (native) or `invalid item` (`INQUIRY`). A
message to `QTH` and `INQUIRY` still needs the subject `REQUEST`; any
other subject is the `INQUIRY` error `invalid subject`.

**The position write**, inside the dispatch transaction in rules 9 and 10
when the `QTH` layer is valid and has a position. With `now` the clock read
when the transaction opened and `cutoff = stamp(now - POSITION_RETENTION)`:

- If the message's `received_at <= cutoff`, nothing is written (outcome
  `expired`): it would already be past retention.
- Otherwise:

```sql
INSERT INTO robot_positions (account, reported_at, received_at, mid, latitude, longitude)
VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT(account) DO UPDATE SET
    reported_at = excluded.reported_at, received_at = excluded.received_at,
    mid = excluded.mid, latitude = excluded.latitude, longitude = excluded.longitude
WHERE robot_positions.received_at <= ?           -- the cutoff
   OR (excluded.reported_at, excluded.received_at, excluded.mid)
      >= (robot_positions.reported_at, robot_positions.received_at, robot_positions.mid)
```

  One changed row is outcome `stored`; none is outcome `older`.
  The upsert needs SQLite 3.24 or later (row values need 3.15).

So the stored row is the report with the latest `DATE`; between equal
`DATE`s, the one received later; between those, the larger MID. The result
does not depend on the order in which messages are dispatched. An expired
row counts as no row. Writing the same message again (a replayed dispatch)
writes the same values. A valid report without a position writes nothing
(outcome `no_coordinates`); the stored position, if any, stays.

**Message-level reply.** An error in the `QTH` layer gives one reply, `seq`
0, **part 4**, `item_id` NULL, `robot_replies.kind` `error`. Message-level
replies are deposited in part order (1 `INQUIRY`, 2 pointer, 3 native,
4 `QTH`), each only if it fits, as in slice 1. A valid report gets no
reply.

## Replies

`QTH` error reply, `<A>` the service address and `<reason>` the reason
from the `QTH` layer:

| Field | Value |
| --- | --- |
| Subject | `make_subject("QTH", "position report", <reason>)`, for example `QTH - position report: invalid coordinate` |
| `content_lines` | see below |
| MID | `reply_mid(salt, account, inbound_mid, 0, 4)` |

```text
Your position report could not be read: <reason>.

QTH takes position reports with a DATE line in UTC and LATITUDE and LONGITUDE lines.
Send commands to <A>.
```

The body is built as in slice 1 (`content_lines`, an empty line,
`via <node.name>`), comes `From:` the service address like every reply, and
goes to the B2F account. It never holds any part of the inbound message:
no body text, coordinates, `DATE` or comment.

## Logging

Logger `federated_cms.robot`, the slice 1 format. New events:

| Event | Level | When | Keys |
| --- | --- | --- | --- |
| `position` | INFO | a dispatch committed under rule 9 or 10 for a message with `QTH` in `addresses` | `account`, `mid`, `outcome`: `stored`, `older`, `no_coordinates`, `expired` or `invalid`; with `invalid`, also `reason`, the reason with each space replaced by `_` (`reason=date_in_the_future`) |
| `prune` | INFO | a prune committed and deleted at least one row | `deleted` (the count) |

**Positions are personal data.** No log record, at any level and for any
event, holds a latitude, longitude, `DATE`, speed, course, comment or
`X-Location` value, in any format (report text, decimal degrees, `repr` of
a float), and no exception message is logged (the class name is, as in
slice 1). Only the outcome and reason words above describe a report.

## Changes to slice 1 tests

Two tests in `tests/test_robot.py` asserted slice 1 behaviour that slice 2
changes. They now assert only what holds in both slices; the `QTH`
behaviour is in `tests/test_robot_qth.py`:

- `test_mailbox_creates_slice1_tables_only` no longer asserts that
  `robot_positions` is absent.
- `test_unsupported_addresses` no longer sends `QTH` mail; it checks mail
  to `SERVICE` and a row queued under an earlier service address.

## Lab check

After the tests pass, from Winlink Express or Pat against the loopback B2F
lab server, never Winlink's own servers, with synthetic coordinates: send a
position report to `QTH` and check that the next session brings no reply
and that the row is stored; edit a report by hand into an invalid one (for
example `LATITUDE` without `LONGITUDE`) and check that the next session
brings `QTH - position report: coordinates must be paired` from the service
address. Record how Express shows that reply.

## Left for later slices

Reading positions for `WX` and `ALERTS` with no place given, and the use
of `X-Location` for the message that carries it (5); the general janitor,
its batching and the other retention rules, position counters and
`status` (7); the "could not process your message" reply after 3 failed
attempts.

## Decisions

Made for this contract on 2026-12-01, against INQUIRY-ROBOT.md:

1. **`QTH` is a message-level layer, not an item.** It is read and its
   position written in the dispatch transaction, so no `robot_items` kind
   or state changes and the schema change is one new table.
2. **Retention is fixed at 90 days after `received_at`**, with no
   configuration key; `robot.position_retention_days` is refused as an
   unknown key like any other. This applies to `robot_positions` only.
   The raw inbound `QTH` message, which holds the same coordinates, stays
   in `shared_lab_mailbox_messages` until the slice 7 janitor removes it
   (tracked in `STALE.md`). Rows are deleted only while a `Robot` runs:
   with the worker stopped, expired rows stay on disk, although
   `position_for` no longer returns them.
3. **Expiry is enforced on read and by deletion.** `position_for` returns
   `None` from exactly 90 days, whether or not the row has been pruned yet.
4. **Pruning runs from `run_once`**: on the first call of each `Robot`
   object, then at most once per `PRUNE_INTERVAL` (1 hour) of its clock, in
   its own short transaction with fault points. The hourly janitor of
   INQUIRY-ROBOT.md section 8 comes with slice 7; a position table has one
   row per account, so one `DELETE` is bounded.
5. **Order of reports**: latest `DATE`, then latest `received_at`, then
   largest MID. An equal `DATE` replaces (a resent report refreshes
   retention); the tiebreakers make the result independent of dispatch
   order after a crash or lease takeover.
6. **`DATE` in the future**: more than 60 minutes after `received_at` is
   the error `date in the future` (tolerance confirmed by the project
   lead). Without it, one report from a wrong
   clock would hold back every correct report for 90 days without a
   reply. Old dates are accepted; retention counts from `received_at`.
   Within the tolerance a clock-ahead report still wins: later reports
   with an earlier `DATE` are outcome `older` and get no reply, until a
   report with a later `DATE` arrives.
7. **Missing `DATE`** is the parser's `invalid date` and gets the error
   reply.
8. **A report already past retention when dispatched** (the worker was
   stopped for 90 days) is not stored.
9. **Duplicate delivery**: the same MID is stored once by the mailbox and
   queued once; a replayed dispatch writes identical values and its error
   reply keeps the first copy (same MID, `OR IGNORE`). A resent report
   under a new MID is a new request.
10. **A message to `QTH` and other robot addresses** is read by every layer
    it names. The native and `INQUIRY` layers skip report lines when `QTH`
    is also named, and give no reply when only report lines were there. An error in any layer makes
    the message `parse_error`, counted once; the other layers still run,
    and a valid position is still written.
11. **Limits** (decided by the project lead on 2026-12-01): mail to `QTH`
    alone does not count toward `requests_per_hour` and is not stopped by
    it, so frequent position reports cannot starve later requests. A fixed
    cap of 60 such messages per account per rolling hour bounds a flood. An
    invalid report counts toward `invalid_per_day`, and its error reply
    toward `messages_per_day` and `bytes_per_day`, like other error
    replies. `undelivered_max` (rule 7) still drops reports.
12. **The `QTH` error reply is part 4 of `seq` 0**, so the slice 1 reply
    MIDs (parts 1 to 3) do not change. Its last line points to the service
    address, like `INQUIRY_TAKES`.
13. **Identity is the B2F account**: a report is stored under the account
    whatever its `From:` says, and `From:` mismatches are counted as in
    slice 1.
14. **Stored fields are the minimum for slice 5**: latitude, longitude,
    `DATE`, `received_at` and the MID (for ordering and for a sysop
    tracing a row). Speed, course and comment are dropped.
15. **`X-Location` is never stored**, including in mail to `QTH`.
16. **Slice 1 `QTH` mail stays as it ended.** Rows `ignored` as
    `unsupported` are not reprocessed; this answers slice 1 open question 2.
17. **`robot_positions` has a `mid` column**, which INQUIRY-ROBOT.md
    section 8 does not show.
18. **`reported_at` is written with a four-digit year**, so text order
    stays time order for `DATE` years before 1000.
19. **An unexpected parser reason is reported as `invalid body`**, so text
    from a future parser change can never reach a reply or a log.

## Open questions

None.
