# INQUIRY robot, slice 3: contract

**Status:** contract for implementation. Nothing here is implemented yet.

This is the exact behaviour of slice 3 of the robot designed in
`docs/INQUIRY-ROBOT.md` (section 5, "Fetching and caching"; section 10,
item 3): the shared cache, the fetch worker, URL items in `INQUIRY` mail,
`url:` catalog targets, stale answers with their age (in the body and as
a subject marker), `max_wait`, scheduled fetches and catalog prefetch, and
the janitor for the cache and for raw `QTH` mail.
Slices 1 and 2 ([INQUIRY-ROBOT-SLICE1.md](INQUIRY-ROBOT-SLICE1.md),
[INQUIRY-ROBOT-SLICE2.md](INQUIRY-ROBOT-SLICE2.md)) stay in force except
where this file changes them. Where this file and INQUIRY-ROBOT.md differ,
this file wins; each difference is listed under [Decisions](#decisions).

The tests are the contract in executable form. Do not change them to make
an implementation pass.

| Test file | Covers |
| --- | --- |
| `tests/test_robot_url.py` | configuration (including `catalog.prefetch_minutes`), schema and migration from slice 2, URL items and `url:` targets, every reply, stale answers and their subject marker, `max_wait`, the messages limit before fetching, crash points on the item side, the real fetcher through its `network=` seam, `main run`, logging, hostile input |
| `tests/test_robot_fetch.py` | `FetchWorker`: one task per key, claims, per-host serialisation, the overall cap, the node cap, backoff, `Retry-After`, hosts down, leases, crash points, scheduled fetches, catalog prefetch; `normalize_url`, `url_spec`, `backoff`, `retry_after`, `stale_marker`, `make_subject` with a marker; the janitor |
| `tests/robot_fetch_helpers.py` | fake `fetch` with saved responses, fixture loading (test code, not contract) |
| `tests/fixtures/robot/http/` | saved HTTP responses: synthetic pages and one NWS product; provenance in its `README.md` |
| `tests/fixtures/robot/slice2-database.sql` | a database written by the slice 2 code (`iterdump`), for the migration tests |

Run, as CI does:
`PYTHONPATH=src python -W error::ResourceWarning -m unittest -v tests.test_robot_url tests.test_robot_fetch tests.test_robot tests.test_robot_qth tests.test_robot_config tests.test_robot_b2f`
(or `python -m unittest discover -v` for the whole suite). No test opens a
connection to the Internet, sleeps, or depends on thread timing: time
comes from a fake clock, `fetch` is a fake or the real fetcher with a
fake `Network`, and concurrency is tested by running a second worker from
inside a fetch.

## Files

The implementation edits these three source files and no others:

| File | Change |
| --- | --- |
| `src/federated_cms/robot.py` | edit: schema, URL items and `url:` targets, `FetchSpec`, `url_spec`, `user_agent`, `backoff`, `retry_after`, `stale_marker`, the `marker` argument of `make_subject`, `prefetch_schedule`, `FetchWorker`, `prune_fetch`, `prune_qth_mail`, item deadlines, the janitor in the prune step, `main run` |
| `src/federated_cms/robot_config.py` | edit: `url:` catalog targets, `robot.cache_max_bytes`, `catalog.prefetch_minutes`, `node.contact` rule |
| `src/federated_cms/fetch.py` | edit: add the public `normalize_url` (a wrapper of the existing private `_url`); nothing else changes |

`lab_mailbox.py`, `inquiry.py`, `plaintext.py`, `b2f.py` and
`b2_message.py` stay unchanged. Standard library only; Python 3.11 or
later (no PEP 701 f-strings). `robot.py` imports `federated_cms.fetch` as a
module and calls `fetch.fetch` through it (see [The fetch
call](#the-fetch-call)); `robot.py` never passes `network=`
(`tests/test_fetch.py::test_only_fetch_module_passes_network` checks every
module in `src/`).

## Time

All times are the slice 1 forms: timezone-aware UTC `datetime`s from the
`clock` callable, stored as text `%Y-%m-%dT%H:%M:%S.%fZ` with a four-digit
year (`stamp` in slice 2). "Now" for a transaction is the clock read when
it opens. Comparisons are on stored text, which sorts as time.

## Schema

`SCHEMA` gains, after the slice 2 statements:

```sql
CREATE TABLE IF NOT EXISTS fetch_cache (
    key TEXT PRIMARY KEY, service TEXT NOT NULL, url TEXT NOT NULL,
    status INTEGER NOT NULL, content_type TEXT,
    content BLOB NOT NULL, bytes INTEGER NOT NULL,
    fetched_at TEXT NOT NULL, fresh_until TEXT NOT NULL, stale_until TEXT NOT NULL,
    last_used_at TEXT NOT NULL,
    last_error TEXT, last_error_at TEXT
);
CREATE INDEX IF NOT EXISTS fetch_cache_lru ON fetch_cache(last_used_at);
CREATE INDEX IF NOT EXISTS fetch_cache_stale ON fetch_cache(stale_until);
CREATE TABLE IF NOT EXISTS fetch_tasks (
    key TEXT PRIMARY KEY, service TEXT NOT NULL, url TEXT NOT NULL,
    accept TEXT NOT NULL, max_bytes INTEGER NOT NULL, host TEXT NOT NULL,
    freshness INTEGER NOT NULL, max_stale INTEGER NOT NULL,
    reason TEXT NOT NULL CHECK (reason IN ('demand','schedule')),
    attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT NOT NULL,
    lease_token TEXT, lease_until TEXT, last_error TEXT, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS fetch_tasks_ready ON fetch_tasks(next_attempt_at);
CREATE INDEX IF NOT EXISTS fetch_tasks_host ON fetch_tasks(host);
CREATE TABLE IF NOT EXISTS fetch_hosts (
    host TEXT PRIMARY KEY, consecutive_failures INTEGER NOT NULL DEFAULT 0,
    down_until TEXT, last_success_at TEXT, last_error TEXT,
    last_attempt_at TEXT NOT NULL,
    failure_key TEXT, failure_keys INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS fetch_log (started_at TEXT NOT NULL, host TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS fetch_log_started ON fetch_log(started_at);
CREATE TABLE IF NOT EXISTS robot_item_waits (
    item_id INTEGER NOT NULL REFERENCES robot_items(id) ON DELETE CASCADE,
    cache_key TEXT NOT NULL,
    error TEXT,
    PRIMARY KEY (item_id, cache_key)
);
CREATE INDEX IF NOT EXISTS robot_item_waits_key ON robot_item_waits(cache_key);
```

| Table | Column | Value |
| --- | --- | --- |
| `fetch_cache` | `key` | the cache key (below) |
| | `service` | the key's text before its first `\|` (`url`) |
| | `url` | the normalised URL that was requested |
| | `status`, `content_type` | `FetchResult.status`, `.content_type` (may be NULL) |
| | `content` | `FetchResult.content` when the status is 200 to 299 and the media type is text ([Fetch items](#fetch-items)); otherwise empty (`b""`), since no reply reads it |
| | `bytes` | `len(content)` |
| | `fetched_at` | the worker's clock when the result transaction opened, not `FetchResult.fetched_at` |
| | `fresh_until`, `stale_until` | `fetched_at` plus the task's `freshness`, plus its `max_stale` |
| | `last_used_at` | `fetched_at` when written; then the time of each item answered from it |
| | `last_error`, `last_error_at` | the error code and time of the latest failed refresh; NULL after a success |
| `fetch_tasks` | `freshness`, `max_stale` | whole seconds from the `FetchSpec` |
| | `host` | `urllib.parse.urlsplit(url).hostname` of the normalised URL (lower case; an IPv6 literal without brackets) |
| | `attempts` | claims so far; drives the backoff |
| | `last_error` | the error code of the latest failed attempt |
| `fetch_hosts` | `last_attempt_at` | the time of the latest result transaction for that host |
| | `consecutive_failures` | host failures (below) since the host's last cached result |
| | `failure_key`, `failure_keys` | the key of the first host failure in that run, and how many distinct keys the run holds, counted up to 2; NULL and 0 after a cached result |
| `fetch_log` | one row per claim | `started_at` the claim time, `host` the task's host |
| `robot_item_waits` | one row per item and key it waits for | `error`: NULL, or the error code of a failed attempt for that key while the item waited |

An **error code** is the class name of the exception `fetch` raised
(`FetchTimeoutError`, `FetchAddressError`, `OSError` ...) or
`http_<status>` for a status result that is retried (`http_503`,
`http_403`; see [3. Result](#3-result)). Codes never hold exception
messages, URLs or content.

A **host failure** is a retry whose code is `FetchConnectError`,
`FetchTimeoutError`, `FetchTLSError`, `http_502`, `http_503` or
`http_504` (`HOST_FAILURES`). Other retries (429, 500, 501, 505 to 599, a
kept copy's 4xx, protocol errors, `OSError` ...) say something about one
address, not the host, and leave the host's failure count alone.

### Migration from slice 2

`initialize_schema` still runs the whole script with `IF NOT EXISTS`, so
the first `LabMailboxService` or `Robot` opened on a slice 1 or slice 2
database adds the five tables and their indexes and changes nothing else.

`Robot.__init__`, after the slice 1 and 2 steps, gives items left open by
earlier slices a real deadline. Slices 1 and 2 stored `deadline =
created_at`; this slice stores `created_at + max_wait_minutes` (see
[Dispatch](#dispatch)). In the same connection:

```sql
UPDATE robot_items SET deadline = <created_at + config.max_wait_minutes>
WHERE deadline = created_at AND state IN ('ready', 'processing')
```

The new value is the stored `created_at` plus `max_wait_minutes`, in the
stamp form. No other row changes. A URL item that slice 1 or 2 already
answered `not available` stays `done` and is never answered again.

## Configuration

Changes to the slice 1 configuration table:

| Key | Type | Default | Rule |
| --- | --- | --- | --- |
| `node.contact` | string | none | required when `robot.url_items` is true **or the loaded catalog holds at least one `url:` entry**; same pattern as slice 1 |
| `robot.cache_max_bytes` | integer | 200,000,000 | 2,000,000 to 100,000,000,000 |
| `catalog.prefetch_minutes` | integer | 0 | 0 (no prefetch), or 15 to 10,080 (one week) |

`RobotConfig` gains `cache_max_bytes: int = 200_000_000` after
`services`, then `prefetch_minutes: int = 0`. Both keys are checked like
the slice 1 integers: a value that is not an `int` (a boolean, a string,
a float) gives `<key>: must be an integer`, and one outside its range
gives `<key>: out of range`, the key then taking its default.
`prefetch_minutes` values 1 to 14 are out of range. `prefetch_minutes`
belongs to the `[catalog]` table, which still requires `file`. `node.contact: required` is reported once, whichever rule asks
for it.

### `url:` catalog targets

A catalog row whose `TARGET` starts with `url:` (lower case) is a URL
entry. The text after `url:` is the URL. In the slice 1 row checks,
`unsupported target` now applies only to `cmd:`, and the row check list
gains, in the place of the `text:` file checks:

| Reason | When |
| --- | --- |
| `invalid URL` | `fetch.normalize_url(<the URL>)` raises `FetchURLError` (this includes an empty URL, a port other than 80 or 443, `localhost`, userinfo) |

**Never put credentials in a `url:` target** (an access token in the
query, a key in the path): the URL is a reply subject for every user who
asks, appears on the `Source:` line, and is sent to the remote server.
Userinfo (`user:password@`) is refused as `invalid URL`; other secrets
cannot be detected. `deploy/lab/examples/robot.toml` repeats this
warning.

A URL entry loads as `CatalogEntry(id, category, target, description,
text="")`, `target` being the row's field unchanged (`url:` included).
`TARGET` values starting with `URL:` or any other prefix stay `invalid
target`.

## Fetcher change

```python
# federated_cms.fetch
def normalize_url(url: str, *, ports: Iterable[int] = (80, 443)) -> str
```

Returns the normalised URL of `docs/FETCHER.md`, "URLs" (the first value
`_url` returns), or raises `FetchURLError` (with `url=None`) for anything
the fetcher's URL rules refuse, including a non-`str` argument. It does
no address check and no network call. `ports` is converted with
`tuple()`. `fetch` keeps its behaviour.

## Robot API

All in `federated_cms.robot`.

```python
URL_ACCEPT = "text/html,application/xhtml+xml,text/plain;q=0.9,text/*;q=0.8"
URL_MAX_BYTES = 500_000
URL_FRESHNESS = timedelta(hours=1)
URL_MAX_STALE = timedelta(hours=24)
FETCH_CONCURRENCY = 4
FETCH_LEASE_SECONDS = 120
BACKOFF_MAX = timedelta(minutes=30)
RETRY_AFTER_MAX = timedelta(minutes=60)
HOST_DOWN_AFTER = 3
MAX_STEPS = 8
TITLE_MAX = 200
FETCH_LOG_RETENTION = timedelta(hours=24)
HOST_RETENTION = timedelta(days=7)
PERMANENT_ERRORS = frozenset({"FetchURLError", "FetchAddressError", "FetchRedirectError",
                              "FetchTooLargeError", "FetchEncodingError", "FetchConfigError"})
HOST_FAILURES = frozenset({"FetchConnectError", "FetchTimeoutError", "FetchTLSError",
                           "http_502", "http_503", "http_504"})
EXTRACT_MEMO = 32
FETCH_THREAD_STEPS = 1

@dataclass(frozen=True)
class FetchSpec:
    key: str
    url: str                 # normalised
    accept: str
    max_bytes: int
    freshness: timedelta
    max_stale: timedelta

def url_spec(url: str) -> FetchSpec
def user_agent(config: RobotConfig) -> str
def backoff(attempts: int) -> timedelta
def retry_after(value: str | None, now: datetime) -> timedelta | None
def prune_fetch(con: sqlite3.Connection, now: datetime, *, cache_max_bytes: int) -> dict[str, int]
def prune_qth_mail(con: sqlite3.Connection, now: datetime) -> int
def stale_marker(age_minutes: int) -> str
def make_subject(prefix: str, label: str, suffix: str = "", marker: str = "") -> str   # changed
def prefetch_schedule(config: RobotConfig) -> tuple[tuple[FetchSpec, timedelta], ...]

class FetchWorker:
    def __init__(self, store: SQLiteStore, config: RobotConfig, *,
                 clock: Callable[[], datetime], fetch: Callable[..., FetchResult] | None = None,
                 lease_seconds: int = FETCH_LEASE_SECONDS,
                 fault: Callable[[str], None] | None = None,
                 scheduled: Sequence[tuple[FetchSpec, timedelta]] = ()) -> None: ...
    def run_once(self) -> bool: ...
    def run_until_idle(self, max_steps: int = 100_000) -> int: ...
```

**`url_spec(url)`** returns `FetchSpec(key="url|" + URL_ACCEPT + "|" + n,
url=n, accept=URL_ACCEPT, max_bytes=URL_MAX_BYTES,
freshness=URL_FRESHNESS, max_stale=URL_MAX_STALE)` with `n =
fetch.normalize_url(url)`, and lets `FetchURLError` out. So
`https://WWW.Example.org:443/a#top` and `https://www.example.org/a` share
one key, and a `url:` catalog entry shares the key of the same URL sent
as a URL item.

**`user_agent(config)`** is `f"federated-cms/{version} ({config.node_name};
{config.contact})"`, where `version` is
`importlib.metadata.version("federated-cms")` (looked up through the
`importlib.metadata` module at each call, so tests can patch it), or
`unknown` when that raises `PackageNotFoundError`. It raises `ValueError` when
`config.contact` is `None`.

**`backoff(attempts)`** is `min(2 ** (attempts - 1) minutes, BACKOFF_MAX)`
for `attempts >= 1`: 1, 2, 4, 8, 16, 30, 30 ... minutes. `attempts < 1`
raises `ValueError`.

**`retry_after(value, now)`** reads a `Retry-After` value
(RFC 9110 section 10.2.3): `None` gives `None`. The value with spaces and
tabs removed from both ends is either 1 to 10 ASCII digits, giving that
many seconds, or an HTTP date read by `email.utils.parsedate_to_datetime`
(a result without a time zone is UTC), giving the date minus `now`, or
`timedelta(0)` when that is negative. Anything else, including any
exception from the date parser, gives `None`. No cap is applied here.

**`stale_marker(age_minutes)`** gives the subject marker of a stale
reply, `N` being `age_minutes`:

| `N` | Marker |
| --- | --- |
| 0 to 119 | `" (cached <N>m)"` |
| 120 to 2,879 | `" (cached <N // 60>h)"` |
| 2,880 or more | `" (cached <N // 1440>d)"` |

Each starts with one space; the number is decimal without leading zeros,
rounded down. So 60 gives ` (cached 60m)`, 119 ` (cached 119m)`, 120
` (cached 2h)`, 179 ` (cached 2h)`, 1,439 ` (cached 23h)`, 2,879
` (cached 47h)`, 2,880 ` (cached 2d)`, 4,320 ` (cached 3d)`. A negative
`N` raises `ValueError`.

**`make_subject(prefix, label, suffix="", marker="")`** is slice 1's
function with one more argument. `label` is made printable as before;
`end = (": " + suffix if suffix else "") + marker`; the subject is
`prefix + " - " + label + end`. When that is longer than 80 characters,
the label alone is shortened: `n = 80 - len(prefix) - 3 - len(end) - 3`,
`ValueError` when `n < 1`, else the subject is `prefix + " - " +
label[:n] + "..." + end`. The marker is never cut or dropped. Calls
without `marker` give exactly the slice 1 subjects.

**`prefetch_schedule(config)`** is `()` when `config.prefetch_minutes` is
0. Otherwise it has one pair `(url_spec(<URL>), timedelta(minutes=
config.prefetch_minutes))` for each catalog entry whose target starts with
`url:`, in catalog order, `<URL>` being the target without `url:`; a pair
whose key an earlier pair has is left out, so two entries for one URL are
fetched once.

## Items

### Dispatch

Dispatch is unchanged except that each new item gets `deadline =
created_at + max_wait_minutes` (`created_at` is the dispatch time, as in
slice 1).

### Claiming

An item is claimable when `state='ready'`, or `state='processing' AND
lease_until <= now`, **or `state='waiting' AND deadline <= now`**; lowest
`id` first. The slice 1 `attempts` rule is unchanged.

### Fetch items

An item is a **fetch item** when it is of kind `url`, or of kind
`catalog` whose ID is a loaded `url:` entry. Its **label** `<L>` is the
item's `value` for `url` items (case kept, as slice 1) and the entry's URL
(the target without `url:`) for catalog entries. Its **host** `<H>` is
`urlsplit(spec.url).hostname`, the value stored in `fetch_tasks.host`.
Every other item is built as in slices 1 and 2.

Processing, after `fault("item.build")` and with `now` the clock read just
after it:

1. A `url` item when `config.url_items` is false: the slice 1 `not
   available` reply. No cache read.
2. `spec = url_spec(url)`. `FetchURLError`: the `refused` reply. No task.
3. Read the cache row for `spec.key` (the **entry**) and the item's
   `robot_item_waits` row for that key, if any (its `error`).
4. Decide, first match:

   | | Condition | Result |
   | --- | --- | --- |
   | a | an entry exists with `fetched_at <= now`, and `now < fresh_until` or `fetched_at >= ` the item's `created_at` | answer from the entry, **fresh** |
   | b | `error` is in `PERMANENT_ERRORS` | entry usable: answer, **stale**; else the reply for that error |
   | c | `error` is another code and the entry is usable | answer, **stale** |
   | d | `now >= deadline` | entry usable: answer, **stale**; else the `try later` reply |
   | e | otherwise | **need** the fetch |

   An entry is **usable** when it exists and `fetched_at <= now <
   stale_until`. An entry stamped later than `now` (the clock went back)
   is neither fresh nor usable: the item needs a fetch, whose result
   replaces it.
5. Answering from an entry: status outside 200 to 299 gives the `HTTP`
   reply; a media type that is not text gives the `not text` reply;
   otherwise the content reply, built from `plaintext`:

   ```python
   doc = plaintext.extract(entry.content, url=spec.url, fetched_at=<entry fetched_at>,
                           content_type=entry.content_type)
   if doc.title is not None and len(doc.title) > TITLE_MAX:
       doc = dataclasses.replace(doc, title=doc.title[:TITLE_MAX - 3] + "...")
   text = plaintext.render(doc)
   ```

   with `extract`'s defaults (width 69, `max_chars` 12,000,
   `max_input_bytes` 2,000,000; the content is at most `URL_MAX_BYTES`,
   500,000, for URL specs), so a long page is cut at 12,000
   characters with the extractor's note (`[Truncated: the full text is
   longer than this reply.]`). The **media type** is the stored
   `content_type` up to its first `;`, stripped and lower-cased. It is
   text when the stored `content_type` is NULL, or the media type starts
   with `text/` or is `application/xhtml+xml`.

   **Extraction is memoised.** `plaintext.extract` is called through the
   `plaintext` module (so tests can count calls). Each `Robot` keeps the
   `Document`s it extracted in a dict keyed by `(key, fetched_at,
   content_type)` of the entry, holding at most `EXTRACT_MEMO` (32)
   entries; adding one more drops the oldest added. A hit skips
   `extract`; the title cut and `render` still run. So N items answered
   from one entry extract it once, and a refetch (new `fetched_at`)
   extracts again.

   **Budget.** The item lease is the slice 1 60 seconds. Extracting
   500,000 bytes, the most a URL spec fetches, took at most 1.7 seconds
   in measurements on the development machine (12 cores; tables and
   deeply nested tags were slowest; plain text 0.14 seconds), so one
   item stays well inside its lease. Hardware 10 times slower would still
   finish in about 17 seconds (an estimate, not measured). At most one
   extraction runs per item claim, and the memo removes repeats.
6. A **need** with `steps >= MAX_STEPS` gets the internal error reply
   instead (`error_class=steps` in the `item_error` event).

`FetchConfigError` as the `error` in row b gives the internal error reply.
An `Exception` other than `sqlite3.Error` from `fault("item.build")` or
from any step above gives the internal error reply, as in slice 1;
`sqlite3.Error` comes out of `run_once` as `StoreUnavailable`.

### The item transaction

After `fault("item.before")`, one `BEGIN IMMEDIATE` transaction with the
slice 1 lease check. For a reply (any row of the table above, or an
error): as slice 1 (deposit if it fits, else `limited`), and also
`DELETE FROM robot_item_waits WHERE item_id = ?` and, when the reply was
built from an entry, `UPDATE fetch_cache SET last_used_at = <now> WHERE
key = ?`.

For a **need**, in order:

1. If the cache row for the key now exists with `fetched_at <= now <
   fresh_until`: set
   the item `state='ready'`, `attempts=0`, `steps=steps+1`, lease cleared.
   (A fetch finished while the item was deciding.)
2. Else, if the account's replies today (`kind != 'notice'`, as in the
   slice 1 limits), plus its other items in `state='waiting'` (each will
   become one reply), plus one, exceed `messages_per_day`: set the item
   `state='limited'`, `finished_at=now`, lease cleared, and delete its
   wait rows. Nothing is fetched for an account that cannot receive the
   answer.
3. Else:

   ```sql
   INSERT INTO fetch_tasks (key, service, url, accept, max_bytes, host, freshness, max_stale,
                            reason, attempts, next_attempt_at, created_at)
   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'demand', 0, <now>, <now>)
   ON CONFLICT(key) DO UPDATE SET reason = 'demand';
   INSERT INTO robot_item_waits (item_id, cache_key, error) VALUES (?, ?, NULL)
   ON CONFLICT(item_id, cache_key) DO UPDATE SET error = NULL;
   ```

   and set the item `state='waiting'`, `attempts=0`, `steps=steps+1`,
   lease cleared, `finished_at` NULL.

Then `fault("item.inside")`, `COMMIT`, `fault("item.after")`. A task that
already exists keeps its attempts, backoff and lease; only its reason
becomes `demand`. Two items waiting for one key share one task.

`attempts` returns to 0 whenever an item commits `waiting` or `ready`, so
it counts claims since the item's last commit; `steps` counts needs.

## Replies for fetch items

`<L>` is the label, `<H>` the host, `<id>` the item id, `<s>` the status
as a decimal number. Bodies are `content_lines`, an empty line and `via
<node.name>`, as slice 1.

| Reply | Subject | `content_lines` | `robot_replies.kind` | Item |
| --- | --- | --- | --- | --- |
| content, fresh | `make_subject("INQUIRY", L)` | the lines of `text` | `content` | `done` |
| content, stale | `make_subject("INQUIRY", L, marker=stale_marker(N))` | `<H> unavailable, try later.`, `Older copy follows, age <N> min.`, `""`, the lines of `text` | `content` | `done` |
| HTTP status | `make_subject("INQUIRY", L, "HTTP <s>")` | `The server answered HTTP <s>.` | `error` | `done` |
| not text | `make_subject("INQUIRY", L, "not text")` | `The address did not return a text page.` | `error` | `done` |
| `try later` | `make_subject("INQUIRY", L, "try later")` | `Could not reach <H>; try later.` | `error` | `done` |
| refused: `FetchURLError` from `url_spec`, or `error` `FetchURLError`, `FetchAddressError`, `FetchRedirectError` | `make_subject("INQUIRY", L, "refused")` | `This node does not fetch this address.` | `error` | `done` |
| `FetchTooLargeError` | `make_subject("INQUIRY", L, "too large")` | `The page is larger than this node fetches.` | `error` | `done` |
| `FetchEncodingError` | `make_subject("INQUIRY", L, "unreadable")` | `The page uses a content encoding this node cannot read.` | `error` | `done` |
| `not available` (`url_items` false, `url` items only) | slice 1 | slice 1 | `error` | `done` |
| internal error | `make_subject("INQUIRY", L, "error")` | `Could not process this item (ref <id>).` (slice 1) | `error` | `failed`, `internal_error` |

"The lines of `text`" is `text.split("\n")` without the final empty
string (`render` ends with one `\n`). `<N>` is the whole number of
minutes from the entry's `fetched_at` to `now`, rounded down, the same
number in the body and in the marker. A stale copy is always at least
its freshness old (60 minutes for URL specs), and URL specs keep copies
for 24 hours, so URL replies show markers from ` (cached 60m)` to
` (cached 23h)`. Examples, for `https://www.example.org/field-day.html`
and for a 300-character URL `U`, both 90 minutes old:

```text
INQUIRY - https://www.example.org/field-day.html (cached 90m)
INQUIRY - <the first 54 characters of U>... (cached 90m)
```

The fresh content reply for the saved NWS product
(`tests/fixtures/robot/http/zone-forecast.http`, from
`tests/fixtures/plaintext/mez023.txt`), fetched at 04:33 UTC, is:

```text
Source: https://tgftp.nws.noaa.gov/data/forecasts/zone/me/mez023.txt
Fetched: 2026-11-25 04:33 UTC

<the text of tests/fixtures/plaintext/mez023.expected.txt>

via N1TEST-10
```

## FetchWorker

`__init__` raises `ValueError` when `config.contact` is `None`, when an
element of `scheduled` is not a `(FetchSpec, timedelta)` pair, or when an
interval is under one minute. It computes `user_agent(config)` once. It
does not touch the database. `fetch=None` means `federated_cms.fetch.fetch`
looked up as a module attribute at each call (so tests can patch it).

`run_once` does at most one fetch and returns `True` when it claimed a
task (whether or not its result was written), else `False`.
`run_until_idle` is as in slice 1. `sqlite3.Error` is raised as
`StoreUnavailable`. The worker never catches an exception that is not an
`Exception`, from `fetch` or from `fault`; an `Exception` from `fault`
propagates too.

### 1. Schedule

Only when `scheduled` is not empty. One `BEGIN IMMEDIATE` transaction.
For each `(spec, interval)`, in order: the spec is **due** when no
`fetch_tasks` row has its key, and either no cache row has it or the
row's `fetched_at <= now - interval`. A due spec gets a task: the columns
of a demand task (above) with `reason='schedule'`. Then
`fault("schedule.inside")`, `COMMIT`; when at least one task was inserted,
log `event=schedule`.

### 2. Claim

`fault("fetch_claim.before")`, then one `BEGIN IMMEDIATE` transaction. A
task is **claimable** when all hold:

- `next_attempt_at <= now`;
- `lease_until IS NULL OR lease_until <= now`;
- no other task with the same `host` has `lease_until > now` (one fetch
  at a time per host);
- no `fetch_hosts` row for its host has `down_until > now`;
- fewer than `FETCH_CONCURRENCY` tasks have `lease_until > now`;
- fewer than `config.node_fetches_per_hour` `fetch_log` rows have
  `started_at > now - 1 hour`.

The first claimable task by `reason = 'schedule'` (demand first), then
`next_attempt_at`, `created_at`, `key` is taken: `attempts =
attempts + 1`, a new `lease_token = secrets.token_hex(16)`, `lease_until =
now + lease_seconds`, and one `fetch_log` row `(now, host)`. Then
`fault("fetch_claim.inside")`, `COMMIT`, `fault("fetch_claim.after")`.
With nothing claimable the transaction commits nothing and `run_once`
returns `False`.

### The fetch call

With no transaction open:

```python
fetch(task.url, user_agent=<user_agent(config)>, accept=task.accept,
      max_bytes=task.max_bytes, deny_networks=config.deny_networks)
```

exactly these arguments. An `Exception` it raises is the outcome; any
other exception propagates with the lease left to expire.

### 3. Result

`fault("fetch_result.before")`, then one `BEGIN IMMEDIATE` transaction.
**Lease check:** the task row still has this worker's `lease_token` and
`lease_until > now`. If not, nothing is written, the transaction rolls
back, `event=fetch_stale` is logged, and `run_once` returns `True`; the
result is discarded. Otherwise, by outcome:

| Outcome | When |
| --- | --- |
| **cached** | a `FetchResult` with a status other than 429 and 500 to 599, except as in the next row |
| **retry** | a `FetchResult` with status 429 or 500 to 599; or, when the key has a **kept copy** (a cache row with status 200 to 299 and `fetched_at <= now < stale_until`), a status outside 200 to 299 other than 404 and 410 (code `http_<status>` for both); or an exception whose class name is not in `PERMANENT_ERRORS` (code: the class name) |
| **failed** | an exception whose class name is in `PERMANENT_ERRORS` |

So only 404 and 410 replace a good copy: a 403, 401, 451 or 3xx answer
to a refresh keeps the copy, and items get it stale with its marker.

**Cached:**

1. Upsert the cache row with every column from the table above,
   `last_error` and `last_error_at` NULL.
2. **Cache cap:** while `SUM(bytes)` of the cache is over
   `config.cache_max_bytes`, delete the row with the smallest
   `(last_used_at, key)` other than the row just written. A total equal
   to the cap is kept. The janitor applies the same rule hourly; this
   step keeps the cache within the cap between janitor runs.
3. Delete the task.
4. Host row: `consecutive_failures=0`, `down_until=NULL`,
   `last_success_at=now`, `last_error=NULL`, `last_attempt_at=now`,
   `failure_key=NULL`, `failure_keys=0` (inserted when absent).
5. Wake: take the ids of items with a wait row for the key, delete the
   wait rows for the key, then set `state='ready'` for each of those
   items that has `state='waiting'` and no wait row left.

**Retry** and **failed**, with `code` the error code:

1. When a cache row for the key exists: `last_error=code`,
   `last_error_at=now`.
2. `UPDATE robot_item_waits SET error = code WHERE cache_key = ?`.
3. Wake: for **failed**, every item with `state='waiting'` and a wait row
   for the key becomes `ready`; for **retry**, the same, but only when the
   key's cache row is usable (`fetched_at <= now < stale_until`).
4. Task (its `reason` as stored when this transaction opened, which an
   item may have changed to `demand` during the fetch): for **failed**
   with `reason='demand'`, delete it. Otherwise, if
   `reason='demand'` and no item with `state='waiting'` has a wait row for
   the key (after step 3), delete it. Otherwise, if `reason='schedule'`
   and no spec in this worker's `scheduled` has the key (its catalog entry
   was removed, or prefetch turned off, before a restart), delete it.
   Otherwise set `next_attempt_at = now
   + delay`, `last_error=code`, lease cleared, where `delay =
   backoff(attempts)`; for a retry from an HTTP result, `delay =
   max(backoff(attempts), min(retry_after(headers.get("retry-after"),
   now) or 0, RETRY_AFTER_MAX))`.
5. Host row (inserted when absent with `consecutive_failures=0`,
   `failure_keys=0`): `last_error=code`, `last_attempt_at=now`. For a
   **host failure** (`code` in `HOST_FAILURES`) also:
   - when `consecutive_failures` was 0: `failure_key = key`,
     `failure_keys = 1`; otherwise, when `key != failure_key`:
     `failure_keys = 2`;
   - `consecutive_failures = consecutive_failures + 1`;
   - when that is at least `HOST_DOWN_AFTER` **and** `failure_keys = 2`:
     `down_until = now + min(2 ** (consecutive_failures - 3) minutes,
     BACKOFF_MAX)`; otherwise `down_until` NULL.

   Any other retry, and **failed**, change none of these four columns.
   One address failing alone never marks its host down; its own task
   backs off instead.

Then `fault("fetch_result.inside")`, `COMMIT`, `fault("fetch_result.after")`,
and log `event=fetch`.

So the first failed attempt answers every waiting item that has a usable
older copy; items with nothing usable keep waiting for a later attempt
until their deadline. A demand task nobody waits for is dropped after a
failure; a scheduled task backs off and stays while its worker still
schedules it.

### Catalog prefetch

`main run` gives every `FetchWorker` it builds `scheduled=
prefetch_schedule(config)`. So with `catalog.prefetch_minutes` set, each
`url:` entry is fetched when the worker starts (no task and no cache row:
due) and again whenever its cache row is `prefetch_minutes` old, as
scheduled tasks under every claim rule above: one fetch at a time per
host, the overall cap, hosts down, backoff and `Retry-After` after a
failure, and the node cap (each claim writes a `fetch_log` row). Demand
tasks are claimed first. A prefetch belongs to no account: it writes no
`robot_items`, `robot_replies` or other per-account row and counts
against no account limit. An item that finds the prefetched copy fresh
is answered from it without a fetch. Removing an entry from the catalog,
or setting `prefetch_minutes = 0`, and restarting stops its prefetch: no
new task is scheduled, and a task already retrying is deleted at its next
result (step 4 above), after at most one more fetch. That extra fetch is
deliberate: a worker cannot tell a task whose entry was removed from a
task another worker (or another process with a newer configuration)
scheduled, so it does not delete unknown `schedule` tasks before
fetching them. The case heals itself after one fetch, and a removed
entry can therefore be fetched once more after a restart.

## Janitor

The slice 2 prune step of `Robot.run_once` (same schedule, same fault
points, same transaction) runs, after `prune_positions(con, now)`:

```python
counts = prune_fetch(con, now, cache_max_bytes=config.cache_max_bytes)
counts["qth_mail"] = prune_qth_mail(con, now)
```

both looked up as module globals at call time. After `COMMIT` and
`fault("prune.after")`, when any count is above zero, `event=janitor` is
logged with every count. The slice 2 `event=prune` is unchanged.

**`prune_fetch(con, now, *, cache_max_bytes)`** raises `ValueError` for a
naive `now`, opens, commits and rolls back nothing, and returns
`{"cache": n, "waits": n, "tasks": n, "hosts": n, "fetch_log": n}`, the
rows deleted by each step, in this order:

1. `cache`: rows with `stale_until <= now` or `fetched_at > now`; then,
   while `SUM(bytes)` is
   over `cache_max_bytes`, the row with the smallest `(last_used_at,
   key)`.
2. `waits`: wait rows whose item is not in state `ready`, `processing`
   or `waiting` (or no longer exists).
3. `tasks`: `demand` tasks with `lease_until` NULL or `<= now` for whose
   key no item with `state='waiting'` has a wait row.
4. `hosts`: rows with `last_attempt_at <= now - HOST_RETENTION` and
   `down_until` NULL or `<= now`.
5. `fetch_log`: rows with `started_at <= now - FETCH_LOG_RETENTION`.

**`prune_qth_mail(con, now)`** raises `ValueError` for a naive `now` and
runs one statement, returning its row count:

```sql
DELETE FROM shared_lab_mailbox_messages
WHERE direction = 'in' AND EXISTS (
    SELECT 1 FROM robot_inbox r
    WHERE r.account = shared_lab_mailbox_messages.account
      AND r.mid = shared_lab_mailbox_messages.mid
      AND instr(',' || r.addresses || ',', ',QTH,') > 0
      AND r.state IN ('done', 'failed', 'ignored')
      AND r.received_at <= ?)          -- stamp(now - POSITION_RETENTION)
```

So the raw bytes of any message sent to `QTH` are deleted from exactly 90
days after it was received, the same rule as its position, once the
message is finished. A message still `queued` or `processing` keeps its
bytes until it has been dispatched (slice 2 then stores nothing, outcome
`expired`), and the next prune deletes them. The `robot_inbox` row stays
(it holds no coordinates).

## Command line

`run` changes; `check` does not.

- `--once`: build the `Robot` and, when `config.contact` is set, one
  `FetchWorker` (real clock, real `fetch`), both in the calling thread.
  Repeat rounds of `robot.run_until_idle()` then
  `worker.run_until_idle()` until a round in which both return 0, at most
  100 rounds, then return 0. An `Exception` from either is logged as
  `event=run_error` and `run` returns 1.
- Without `--once`: when `config.contact` is set, start
  `FETCH_CONCURRENCY` daemon threads named `fcms-fetch-1` to
  `fcms-fetch-4`, each with its own `FetchWorker`, before the main loop.
  Each thread repeats:
  1. `n = worker.run_until_idle(max_steps=FETCH_THREAD_STEPS)` (1, so
     one step: at most one claim and one fetch); an `Exception` is logged
     as `event=run_error` and counts as `n = 0`;
  2. if the shared `threading.Event` `stop` is set, end;
  3. if `n < FETCH_THREAD_STEPS` (nothing was claimable), `stop.wait(1)`,
     and end when it returns `True`; with `n` equal to 1 there may be
     more work, so go round at once.

  So every thread runs at least one step, and checks `stop` after every
  step. The main
  thread runs the `Robot` loop of slice 1 unchanged (`time.sleep(1)`
  between passes). On `KeyboardInterrupt` it sets `stop`, joins every
  fetch thread, and returns 0. Fetch threads never call `time.sleep`.
- **SIGTERM** takes the same path: before starting threads, `run`
  without `--once` calls `previous = signal.signal(signal.SIGTERM,
  handler)` with a handler that raises `KeyboardInterrupt` (in the main
  thread, where Python runs signal handlers). When stopping, it sets
  SIGTERM to `signal.SIG_IGN` while it joins the fetch threads, then
  calls `signal.signal(signal.SIGTERM, previous)` before returning. `--once`
  installs no handler.
- **How long stop takes: at most 50 seconds.** After `stop` is set, each
  fetch thread finishes at most the step it is in: a schedule
  transaction, a claim transaction and a result transaction, each waiting at most the store's 5-second
  SQLite busy timeout (`sqlite3.connect(timeout=5)` in `store.py`), and
  one fetch, bounded by the fetcher's 30-second total timeout
  (`fetch(total_timeout=30.0)`): 5 + 5 + 30 + 5 = 45 seconds. Fetch threads
  never extract pages; extraction runs in the main thread's `Robot`,
  where `KeyboardInterrupt` arrives between bytecodes, so it adds no
  wait, but a main thread inside one SQLite call finishes that call
  before it can set `stop` (up to 5 seconds): 5 + 45 = 50. A second
  SIGTERM while the threads finish is ignored. Threads that are idle end within 1 second
  (`stop.wait(1)`). The lab unit sets `TimeoutStopSec=60`, above this
  bound.
- Every `FetchWorker` built here, in either mode, gets `scheduled=
  prefetch_schedule(config)` ([Catalog prefetch](#catalog-prefetch)).

The `Robot` never calls `fetch`, and nothing in the B2F session does:
mail is queued by the hook, items wait, and fetch threads fill the cache.

## Logging

Logger `federated_cms.robot`, the slice 1 format. New and changed events:

| Event | Level | When | Keys |
| --- | --- | --- | --- |
| `item` | INFO | an item transaction committed | slice 1 keys; `outcome` may now be `waiting` or `ready`; a content reply adds `source=fresh` or `source=stale` |
| `fetch` | INFO | a result transaction committed | `host`, `outcome` (`cached`, `retry`, `failed`), `attempts`; `status` when `fetch` returned a result; `error_class` (the error code) for `retry` and `failed` |
| `fetch_stale` | INFO | a result's lease check failed | `host` |
| `schedule` | INFO | a schedule transaction inserted tasks | `inserted` |
| `janitor` | INFO | a prune deleted rows other than positions | `cache`, `waits`, `tasks`, `hosts`, `fetch_log`, `qth_mail` |
| `item_error` | WARNING | as slice 1; also a need past `MAX_STEPS` | `error_class=steps` for that case |
| `run_error` | ERROR | as slice 1; also from a fetch thread | `error_class` |

**Never logged**, at any level: a URL or any part of one other than the
host, a cache key, an `Accept` value, page content or titles, header
values, or exception messages.

## Changes to earlier tests

These tests asserted slice 1 or 2 behaviour that slice 3 changes. They now
assert only what holds in every slice; the new behaviour is in the slice 3
tests:

- `tests/test_robot.py::HookTests::test_mailbox_creates_slice1_tables_only`
  no longer asserts that `fetch_cache` and `fetch_tasks` are absent.
- `tests/test_robot.py::HappyPathTests::test_url_not_available` and
  `HostileTests::test_long_url_subject` run with `url_items = false`, the
  case that keeps the slice 1 reply.
- `tests/test_robot_config.py`: the catalog-row case
  `url:https://example.org/x.txt` (`unsupported target`) moved to the
  slice 3 tests, where it loads; `test_every_problem_is_reported` uses a
  `cmd:` row for its `unsupported target`.
- `tests/test_robot_qth.py::MigrationTests::test_opening_adds_the_table_and_changes_nothing_else`
  removes the slice 3 tables (checked empty) before comparing.

## Lab check

After the tests pass, against the loopback B2F lab server with the robot
running (`run` without `--once`), never Winlink's own servers: from Winlink
Express or Pat, send to `INQUIRY` with subject `REQUEST` the line
`https://tgftp.nws.noaa.gov/data/forecasts/zone/me/mez023.txt` and a
catalog ID mapped to the same URL with `url:`; the next session brings
two replies and the cache holds one row. With the network unplugged and
the clock past an hour, ask again and check the `Older copy follows`
reply. Record how Express shows the subjects.

## Left for later slices

Handlers with `step()` and `scheduled()`, and the registry entries that
would feed `FetchWorker(scheduled=...)` (5, 6); `cmd:` targets; menus (4);
same-session replies; `node_bytes_per_day`, `parts_per_item`, notices and
`status` (7); the rest of the janitor (7 days for robot-only inbound
mail, 30 days for inbox, items and replies, outbox, counters) and its
batching (7); per-service freshness overrides in config; `ETag`
revalidation (the fetcher sends no extra headers); the "could not process
your message" reply after 3 failed attempts.

## Decisions

Made for this contract on 2026-12-02, against INQUIRY-ROBOT.md:

1. **The fetch worker is its own class, `FetchWorker`**, sharing the
   database with the `Robot` through leases. The `Robot` and the B2F
   session never fetch. `main run` runs the `Robot` in the main thread and
   four fetch threads; `--once` alternates both in one thread.
2. **Per-host serialisation, the overall cap of 4 and the node cap are
   claim conditions on the database**, so they hold across threads and
   processes, and tests check them by running a second worker inside a
   fetch instead of with timing.
3. **`fetch.normalize_url` is exported** for cache keys and catalog
   validation, as INQUIRY-ROBOT.md section 5 asks, making `fetch.py` a
   third file. Its change is a wrapper only.
4. **One key per URL for every `INQUIRY` path**: `url|<URL_ACCEPT>|<normalised
   URL>`, shared by URL items and `url:` entries.
5. **URL freshness 1 hour and `max_stale` 24 hours, fixed**; per-service
   overrides in config come later.
6. **Every final status except 429 and 5xx is cached** (but see 30), so a 404 costs
   one fetch an hour. The user sees non-2xx and non-text answers as
   errors (`HTTP <s>`, `not text`); only the status number is echoed.
7. **The cache time is the worker's clock**, not `FetchResult.fetched_at`,
   so freshness and age use one clock.
8. **Retry or fail.** 429, 5xx and network-class errors are retried with
   backoff; URL, address, redirect, size, encoding and argument errors
   fail at once for demand tasks. Only some retries count against a
   host (29).
9. **Backoff** 1, 2, 4 ... minutes, at most 30, from the task's attempts;
   `Retry-After` (seconds or HTTP date) can lengthen it up to 60 minutes.
   A host is down after 3 consecutive host failures from at least two
   keys (29), for 1, 2, 4 ... minutes up to 30; one cached result clears
   it.
10. **Stale answers come at the first failed attempt**, not at the
    deadline, with the wording of `format_nws_error` (`<host>
    unavailable, try later.`, `Older copy follows, age N min.`). The
    subject also says so (decision 26).
11. **`max_wait` counts from the item's creation.** At the deadline an
    item with nothing usable gets `Could not reach <host>; try later.`
    Items left open by slices 1 and 2 get a deadline from their
    `created_at` when a slice 3 `Robot` starts.
12. **The node cap (`node_fetches_per_hour`) counts claims in a rolling
    hour** from `fetch_log`. Capped tasks wait; items fall back to stale
    data at their deadline. `node_bytes_per_day` stays for slice 7.
13. **`messages_per_day` is checked before fetching**: an account that
    cannot receive another reply today gets its fetch items `limited`
    without a fetch, so the node is not a free relay.
14. **An entry fetched after the item was created is always used**, and
    `steps` stops an item at 8 needs, so a short freshness cannot make an
    item fetch forever. Item `attempts` reset on each committed wait.
15. **A need re-reads the cache under the lock** and turns `ready` if a
    fetch finished meanwhile, so no wake-up is lost between a decision and
    its transaction.
16. **Titles are cut to 200 characters**; `extract` bounds the text but
    not the title. The `Source:` line is the normalised requested URL.
17. **`url_items = false` keeps the slice 1 `not available` reply for URL
    items**; `url:` catalog entries are still fetched (the sysop chose
    them), and `node.contact` is required when either can fetch.
18. **`robot.cache_max_bytes`** (default 200,000,000) bounds the cache;
    the janitor removes expired rows, then least recently used ones.
19. **The janitor runs in the slice 2 prune transaction** (hourly per
    `Robot`), without batching; slice 7 adds batching and the other
    retention rules.
20. **Raw `QTH` mail is deleted 90 days after receipt** by the janitor,
    once its inbox row is finished, closing the `STALE.md` entry "Raw QTH
    mail outlives the 90-day position retention". A report still queued
    keeps its bytes until dispatched, so slice 2's `expired` outcome still
    applies. The `robot_inbox` row stays until the slice 7 rule.
21. **Scheduled fetches are an API** (`FetchWorker(scheduled=...)`) with a
    due rule on the cache's `fetched_at`. In this slice its only user is
    catalog prefetch (decision 25); `SOLAR` (5) and feeds (6) come later.
22. **A fetch result whose lease expired is discarded**; the default
    fetch lease is 120 s, four times the fetcher's 30 s total timeout.
23. **Text media only**: a NULL content type, `text/*` or
    `application/xhtml+xml`, as section 9 of INQUIRY-ROBOT.md asks.
24. **Fetch threads use `Event.wait`**, so the slice 1 test that counts
    `time.sleep` calls in the main loop still holds.

25. **Catalog prefetch** (`catalog.prefetch_minutes`, default 0 = off,
    otherwise 15 minutes to one week) fetches every `url:` entry on that
    interval through the scheduled-fetch API, under the same claim rules
    and caps as demand fetches, and against no account. A schedule task
    whose worker no longer schedules it is deleted at its next result, so
    a removed entry stops after a restart.
26. **A stale reply's subject ends with its age**, ` (cached 90m)`,
    ` (cached 5h)` or ` (cached 3d)`: minutes under 2 hours, hours under
    48 hours, then days, always rounded down. A long label is shortened to
    keep the marker within 80 characters. Fresh replies carry no marker.

27. **URL pages are fetched up to 500,000 bytes** (`URL_MAX_BYTES`), and
    each `Robot` memoises extraction per cache entry, so many items for
    one page extract it once and a 500 KB page extracts in under 2
    seconds of its 60-second lease (measured; see Fetch items).
28. **An account's waiting items count against `messages_per_day`**
    before a fetch is queued, so one account cannot queue more fetches
    than it can receive replies for.
29. **Only network errors and 502, 503, 504 count against a host**, and
    a host is marked down only when its failures come from at least two
    cache keys. One broken address backs off alone.
30. **Only 404 and 410 replace a good copy.** Other non-2xx answers to a
    refresh are retries; the old copy is served stale with its marker.
31. **A cache entry stamped in the future is ignored** by items and
    deleted by the janitor, so a clock stepping back cannot pin an entry
    as fresh.
32. **SIGTERM stops `run` like Ctrl-C**, and fetch threads check `stop`
    after every step, so stopping takes at most one fetch timeout plus
    four SQLite busy waits, 50 seconds, inside systemd's stop timeout.
33. **The cache cap holds after every cached result**, not only hourly,
    and only 2xx text bodies are stored; other results keep their status
    and type with empty content.
34. **A removed prefetch entry may be fetched once more** after a
    restart (see Catalog prefetch).

## Open questions

None.
