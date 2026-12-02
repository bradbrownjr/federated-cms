"""Contract tests for the INQUIRY robot, slice 3: URL items, `url:` targets and the cache.

See docs/INQUIRY-ROBOT-SLICE3.md. Expected strings, MIDs and values are
written from that contract, not taken from an implementation. Do not change
these tests to make an implementation pass.

No test reaches the Internet: `fetch` is a fake with saved responses
(tests/fixtures/robot/http), or the real fetcher with a fake `Network`
that connects to a server on 127.0.0.1. Time comes from a fake clock.
"""
from __future__ import annotations

import collections
import contextlib
import dataclasses
import signal
import sys
import functools
import io
import re
import socket
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from federated_cms import CMSCore, SQLiteStore
from federated_cms import fetch as fetch_module
from federated_cms import plaintext
from federated_cms import robot as robot_module
from federated_cms.b2_message import message_mid
from federated_cms.robot import reply_mid
from federated_cms.robot_config import CatalogEntry, ConfigError, RobotConfig, load_config
from tests.lab_mailbox_helpers import mailbox_call
from tests.robot_fetch_helpers import (
    ACCEPT, HTTP, PLAINTEXT, FakeFetch, FetchEnv, UnexpectedFetch, env_with, key_for, load_http,
    log_events, matching, result, stamp, ua_ok,
)
from tests.robot_helpers import (
    BASIC, FIXTURES, NODE, SALT, T0, Crash, FakeClock, body_text, copy_basic, crlf, message, native,
    parse_reply, subject_of,
)

SLICE2_SQL = FIXTURES / "slice2-database.sql"
M1, M2, M3 = "REQ000000001", "REQ000000002", "REQ000000003"
URL_PAGE = "https://www.example.org/field-day.html"
URL_ZONE = "https://tgftp.nws.noaa.gov/data/forecasts/zone/me/mez023.txt"
HOST = "www.example.org"
MICRO = timedelta(microseconds=1)
HOUR = timedelta(hours=1)
DEADLINE = T0 + timedelta(minutes=360)
ZONE_ROW = f"ZONE_YORK\tWX_ME\turl:{URL_ZONE}\tCoastal York zone forecast\n"
# 80 - len("INQUIRY") - 3 - len(": not available") - 3 = 52 characters of the URL.
ZONE_NOT_AVAILABLE = "INQUIRY - " + URL_ZONE[:52] + "...: not available"


def mid_for(seq, *, inbound=M1, account="N0CALL"):
    return reply_mid(SALT, account, inbound, seq, 1)


def expected_raw(mid, subject, body, *, account="N0CALL", date="2026/11/25 04:33"):
    data = crlf(body)
    header = (f"Mid: {mid}\r\nDate: {date}\r\nType: Private\r\nFrom: FCMS\r\n"
              f"To: {account}\r\nSubject: {subject}\r\nMbo: {NODE}\r\nBody: {len(data)}\r\n\r\n")
    return header.encode("ascii") + data


def page_lines(url=URL_PAGE, fetched="2026-11-25 04:33"):
    return ["Field Day notes", f"Source: {url}", f"Fetched: {fetched} UTC", "",
            "Field Day notes", "===============", "",
            "Set up at 18:00 UTC. Bring the 20 m dipole and a cafe thermos.", "",
            "* Logging laptop", "* Spare coax"]


def zone_lines(fetched="2026-11-25 04:33"):
    text = (PLAINTEXT / "mez023.expected.txt").read_text(encoding="ascii").rstrip("\n")
    return [f"Source: {URL_ZONE}", f"Fetched: {fetched} UTC", ""] + text.split("\n")


def stale_lines(age, host=HOST):
    return [f"{host} unavailable, try later.", f"Older copy follows, age {age} min.", ""]


def request(mid, *lines, **kwargs):
    return message(mid, "".join(line + "\r\n" for line in lines), **kwargs)


def row_tuple(row, columns):
    return tuple(row[column] for column in columns)


def fault_once(point, exception=Crash, action=None):
    state = {"hit": 0}

    def fault(name):
        if name == point:
            state["hit"] += 1
            if state["hit"] == 1:
                if action is not None:
                    action()
                    return
                raise exception(point)
    fault.state = state
    return fault


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

class ConfigTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def config(self, toml="", catalog=""):
        directory = Path(tempfile.mkdtemp(dir=self.dir))
        path = copy_basic(directory, toml)
        if catalog:
            with open(path.parent / "catalog.tsv", "a", encoding="ascii", newline="\n") as handle:
                handle.write(catalog)
        return path

    def problems(self, toml="", catalog=""):
        with self.assertRaises(ConfigError) as caught:
            load_config(self.config(toml, catalog))
        return set(caught.exception.problems)

    def test_url_entry_loads(self):
        config = load_config(self.config(catalog=ZONE_ROW))
        entry = [e for e in config.catalog if e.id == "ZONE_YORK"][0]
        self.assertEqual(entry, CatalogEntry("ZONE_YORK", "WX_ME", "url:" + URL_ZONE, "Coastal York zone forecast", ""))

    def test_url_target_kept_as_written(self):
        config = load_config(self.config(catalog="CASE1\tCAT\turl:HTTPS://WWW.Example.org:443/A#frag\tEntry\n"))
        self.assertEqual([e.target for e in config.catalog if e.id == "CASE1"],
                         ["url:HTTPS://WWW.Example.org:443/A#frag"])

    def test_invalid_urls(self):
        # The catalog fixture has 5 lines (one comment, one blank), so the new row is line 6.
        for target in ("url:", "url:ftp://example.org/x", "url:https://localhost/x", "url:https://example.org:8080/x",
                       "url:https://user@example.org/x", "url:http://127.1/", "url:https://example.org/a b",
                       "url:https://exa mple.org/", "url:example.org/x", "url:https://example/x"):
            with self.subTest(target=target):
                self.assertEqual(self.problems(catalog=f"BAD1\tCAT\t{target}\tEntry\n"), {"catalog:6: invalid URL"})

    def test_other_prefixes(self):
        cases = [("cmd:HELP", "unsupported target"), ("URL:https://example.org/", "invalid target"),
                 ("Url:https://example.org/", "invalid target"), ("https://example.org/", "invalid target")]
        for target, reason in cases:
            with self.subTest(target=target):
                self.assertEqual(self.problems(catalog=f"BAD1\tCAT\t{target}\tEntry\n"), {f"catalog:6: {reason}"})

    def test_earlier_row_checks_win(self):
        self.assertEqual(self.problems(catalog="bad\tCAT\turl:\tEntry\n"), {"catalog:6: invalid ID"})
        self.assertEqual(self.problems(catalog="OK1\tcat\turl:\tEntry\n"), {"catalog:6: invalid category"})
        self.assertEqual(self.problems(catalog="OK1\tCAT\turl:\t\n"), {"catalog:6: invalid description"})

    def test_contact_required_for_url_entries(self):
        temp = Path(tempfile.mkdtemp(dir=self.dir))
        (temp / "files").mkdir()
        (temp / "catalog.tsv").write_text(ZONE_ROW, encoding="ascii")
        path = temp / "robot.toml"
        path.write_text('[node]\nname = "N1TEST-10"\n[robot]\nurl_items = false\n[catalog]\nfile = "catalog.tsv"\n',
                        encoding="ascii")
        with self.assertRaises(ConfigError) as caught:
            load_config(path)
        self.assertEqual(caught.exception.problems, ("node.contact: required",))
        path.write_text('[node]\nname = "N1TEST-10"\n[catalog]\nfile = "catalog.tsv"\n', encoding="ascii")
        with self.assertRaises(ConfigError) as caught:
            load_config(path)
        self.assertEqual(caught.exception.problems, ("node.contact: required",))  # once, not twice
        (temp / "catalog.tsv").write_text("", encoding="ascii")
        path.write_text('[node]\nname = "N1TEST-10"\n[robot]\nurl_items = false\n[catalog]\nfile = "catalog.tsv"\n',
                        encoding="ascii")
        self.assertIsNone(load_config(path).contact)

    def test_invalid_url_row_does_not_require_contact(self):
        temp = Path(tempfile.mkdtemp(dir=self.dir))
        (temp / "catalog.tsv").write_text("BAD1\tCAT\turl:ftp://x.org/\tEntry\n", encoding="ascii")
        path = temp / "robot.toml"
        path.write_text('[node]\nname = "N1TEST-10"\n[robot]\nurl_items = false\n[catalog]\nfile = "catalog.tsv"\n',
                        encoding="ascii")
        with self.assertRaises(ConfigError) as caught:
            load_config(path)
        self.assertEqual(set(caught.exception.problems), {"catalog:1: invalid URL"})

    def test_cache_max_bytes(self):
        self.assertEqual(load_config(BASIC).cache_max_bytes, 200_000_000)
        for value in (2_000_000, 100_000_000_000):
            with self.subTest(value=value):
                self.assertEqual(load_config(self.config(f"[robot]\ncache_max_bytes = {value}")).cache_max_bytes, value)
        for value, problem in (("1_999_999", "out of range"), ("100_000_000_001", "out of range"),
                               ('"big"', "must be an integer"), ("true", "must be an integer"),
                               ("2e6", "must be an integer")):
            with self.subTest(value=value):
                self.assertEqual(self.problems(f"[robot]\ncache_max_bytes = {value}"),
                                 {f"robot.cache_max_bytes: {problem}"})

    def test_prefetch_minutes(self):
        self.assertEqual(load_config(BASIC).prefetch_minutes, 0)
        # The basic fixture ends with its [catalog] table, so these lines belong to it.
        for value in (0, 15, 60, 10080):
            with self.subTest(value=value):
                self.assertEqual(load_config(self.config(f"prefetch_minutes = {value}")).prefetch_minutes, value)
        for value, problem in (("-1", "out of range"), ("1", "out of range"), ("14", "out of range"),
                               ("10081", "out of range"), ("1_000_000", "out of range"),
                               ('"60"', "must be an integer"), ("true", "must be an integer"),
                               ("false", "must be an integer"), ("60.0", "must be an integer")):
            with self.subTest(value=value):
                self.assertEqual(self.problems(f"prefetch_minutes = {value}"),
                                 {f"catalog.prefetch_minutes: {problem}"})
        self.assertEqual(self.problems("[robot]\nprefetch_minutes = 60"), {"robot.prefetch_minutes: unknown key"})

    def test_config_field_order(self):
        names = [field.name for field in dataclasses.fields(RobotConfig)]
        self.assertEqual(names[names.index("services"):], ["services", "cache_max_bytes", "prefetch_minutes"])

    def test_list_shows_url_entries(self):
        env = env_with(self, catalog=ZONE_ROW)
        env.deliver(request(M1, "LIST"))
        env.run()
        lines = parse_reply(env.outbox()[0][1])[1].split("\r\n")
        self.assertIn("WX_ME", lines)
        self.assertIn("ZONE_YORK  Coastal York zone forecast", lines)


# ---------------------------------------------------------------------------
# Schema, constants and migration
# ---------------------------------------------------------------------------

def columns(env, table):
    return [(row["name"], row["type"], row["notnull"], row["pk"]) for row in env.query(f"PRAGMA table_info({table})")]


def indexes(env, table):
    return {row["name"]: [c["name"] for c in env.query(f"PRAGMA index_info({row['name']})")]
            for row in env.query(f"PRAGMA index_list({table})") if not row["name"].startswith("sqlite_")}


class SchemaTests(unittest.TestCase):
    def test_constants(self):
        r = robot_module
        self.assertEqual(r.URL_ACCEPT, ACCEPT)
        self.assertEqual((r.URL_MAX_BYTES, r.URL_FRESHNESS, r.URL_MAX_STALE),
                         (500_000, timedelta(hours=1), timedelta(hours=24)))
        self.assertEqual((r.FETCH_CONCURRENCY, r.FETCH_LEASE_SECONDS, r.BACKOFF_MAX, r.RETRY_AFTER_MAX),
                         (4, 120, timedelta(minutes=30), timedelta(minutes=60)))
        self.assertEqual((r.HOST_DOWN_AFTER, r.MAX_STEPS, r.TITLE_MAX), (3, 8, 200))
        self.assertEqual((r.FETCH_LOG_RETENTION, r.HOST_RETENTION), (timedelta(hours=24), timedelta(days=7)))
        self.assertEqual(r.PERMANENT_ERRORS, frozenset({
            "FetchURLError", "FetchAddressError", "FetchRedirectError", "FetchTooLargeError",
            "FetchEncodingError", "FetchConfigError"}))

    def test_tables(self):
        env = FetchEnv(self)
        self.assertEqual(columns(env, "fetch_cache"), [
            ("key", "TEXT", 0, 1), ("service", "TEXT", 1, 0), ("url", "TEXT", 1, 0), ("status", "INTEGER", 1, 0),
            ("content_type", "TEXT", 0, 0), ("content", "BLOB", 1, 0), ("bytes", "INTEGER", 1, 0),
            ("fetched_at", "TEXT", 1, 0), ("fresh_until", "TEXT", 1, 0), ("stale_until", "TEXT", 1, 0),
            ("last_used_at", "TEXT", 1, 0), ("last_error", "TEXT", 0, 0), ("last_error_at", "TEXT", 0, 0)])
        self.assertEqual(columns(env, "fetch_tasks"), [
            ("key", "TEXT", 0, 1), ("service", "TEXT", 1, 0), ("url", "TEXT", 1, 0), ("accept", "TEXT", 1, 0),
            ("max_bytes", "INTEGER", 1, 0), ("host", "TEXT", 1, 0), ("freshness", "INTEGER", 1, 0),
            ("max_stale", "INTEGER", 1, 0), ("reason", "TEXT", 1, 0), ("attempts", "INTEGER", 1, 0),
            ("next_attempt_at", "TEXT", 1, 0), ("lease_token", "TEXT", 0, 0), ("lease_until", "TEXT", 0, 0),
            ("last_error", "TEXT", 0, 0), ("created_at", "TEXT", 1, 0)])
        self.assertEqual(columns(env, "fetch_hosts"), [
            ("host", "TEXT", 0, 1), ("consecutive_failures", "INTEGER", 1, 0), ("down_until", "TEXT", 0, 0),
            ("last_success_at", "TEXT", 0, 0), ("last_error", "TEXT", 0, 0), ("last_attempt_at", "TEXT", 1, 0),
            ("failure_key", "TEXT", 0, 0), ("failure_keys", "INTEGER", 1, 0)])
        self.assertEqual(columns(env, "fetch_log"), [("started_at", "TEXT", 1, 0), ("host", "TEXT", 1, 0)])
        self.assertEqual(columns(env, "robot_item_waits"), [
            ("item_id", "INTEGER", 1, 1), ("cache_key", "TEXT", 1, 2), ("error", "TEXT", 0, 0)])

    def test_indexes(self):
        env = FetchEnv(self)
        self.assertEqual(indexes(env, "fetch_cache"), {"fetch_cache_lru": ["last_used_at"],
                                                       "fetch_cache_stale": ["stale_until"]})
        self.assertEqual(indexes(env, "fetch_tasks"), {"fetch_tasks_ready": ["next_attempt_at"],
                                                       "fetch_tasks_host": ["host"]})
        self.assertEqual(indexes(env, "fetch_log"), {"fetch_log_started": ["started_at"]})
        self.assertEqual(indexes(env, "robot_item_waits"), {"robot_item_waits_key": ["cache_key"]})

    def test_reason_check(self):
        env = FetchEnv(self)
        with env.db() as con:
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("INSERT INTO fetch_tasks (key, service, url, accept, max_bytes, host, freshness, max_stale, "
                            "reason, next_attempt_at, created_at) VALUES ('k', 'url', 'u', 'a', 1, 'h', 1, 1, "
                            "'other', 'x', 'x')")

    def test_initialize_schema_is_idempotent_and_inserts_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            con = sqlite3.connect(Path(directory) / "x.sqlite")
            try:
                robot_module.initialize_schema(con)
                robot_module.initialize_schema(con)
                for table in ("fetch_cache", "fetch_tasks", "fetch_hosts", "fetch_log", "robot_item_waits",
                              "robot_meta"):
                    self.assertEqual(con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
            finally:
                con.close()

    def test_new_items_get_the_max_wait_deadline(self):
        env = env_with(self, "[robot]\nmax_wait_minutes = 1")
        env.deliver(request(M1, "LIST", URL_PAGE))
        env.robot().run_once()  # dispatch only
        self.assertEqual([(i["created_at"], i["deadline"]) for i in env.items(M1)],
                         [("2026-11-25T04:33:00.000000Z", "2026-11-25T04:34:00.000000Z")] * 2)


class Slice2Env(FetchEnv):
    """A database written by the slice 2 code, opened by this code."""

    def __init__(self, testcase):  # mirrors RobotEnv.__init__, but on the fixture database
        self.temp = tempfile.TemporaryDirectory()
        testcase.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        self.path = self.dir / "lab.sqlite"
        con = sqlite3.connect(self.path)
        try:
            con.executescript(SLICE2_SQL.read_text(encoding="ascii"))
        finally:
            con.close()
        self.before = self.snapshot()
        self.store = SQLiteStore(self.path)
        self.clock = FakeClock(T0 + timedelta(minutes=2))
        self.lease_seconds = 10
        self.fake = FakeFetch()
        CMSCore(self.store).lab_mailbox()
        self.config = load_config(BASIC)
        patcher = patch("federated_cms.lab_mailbox.time.time", side_effect=lambda: self.clock.timestamp())
        patcher.start()
        testcase.addCleanup(patcher.stop)

    def snapshot(self):
        con = sqlite3.connect(self.path)
        try:
            tables = [row[0] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
            return {table: con.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall() for table in tables}
        finally:
            con.close()


NEW_TABLES = ("fetch_cache", "fetch_tasks", "fetch_hosts", "fetch_log", "robot_item_waits")


class MigrationTests(unittest.TestCase):
    def test_fixture_is_a_slice2_database(self):
        env = Slice2Env(self)
        for table in NEW_TABLES:
            self.assertNotIn(table, env.before)
        self.assertIn("robot_positions", env.before)
        items = [(row[0], row[2], row[4], row[6], row[9], row[13]) for row in env.before["robot_items"]]
        self.assertEqual(items, [
            (1, "OLDURL000001", "url", "done", "2026-11-25T04:33:00.000000Z", "2026-11-25T04:33:00.000000Z"),
            (2, "OLDURL000002", "url", "processing", "2026-11-25T04:33:30.000000Z", "2026-11-25T04:33:30.000000Z"),
            (3, "OLDURL000002", "catalog", "ready", "2026-11-25T04:33:30.000000Z", "2026-11-25T04:33:30.000000Z"),
            (4, "OLDURL000003", "url", "ready", "2026-11-25T04:34:00.000000Z", "2026-11-25T04:34:00.000000Z")])

    def test_opening_adds_the_tables_and_changes_nothing_else(self):
        env = Slice2Env(self)
        after = env.snapshot()
        for table in NEW_TABLES:
            self.assertEqual(after.pop(table), [])
        self.assertEqual(after, env.before)

    def test_robot_gives_open_items_a_deadline(self):
        env = Slice2Env(self)
        env.robot()
        after = env.snapshot()
        for table in NEW_TABLES:
            self.assertEqual(after.pop(table), [])
        items_after = after.pop("robot_items")
        items_before = env.before["robot_items"]
        self.assertEqual(after, {k: v for k, v in env.before.items() if k != "robot_items"})
        self.assertEqual([row[9] for row in items_after], [
            "2026-11-25T04:33:00.000000Z", "2026-11-25T10:33:30.000000Z", "2026-11-25T10:33:30.000000Z",
            "2026-11-25T10:34:00.000000Z"])
        for old, new in zip(items_before, items_after):
            self.assertEqual(old[:9] + old[10:], new[:9] + new[10:])  # only the deadline changed

    def test_deadline_uses_the_configured_max_wait(self):
        env = Slice2Env(self)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env.robot(config=load_config(copy_basic(Path(temp.name), "[robot]\nmax_wait_minutes = 5"))).run_until_idle()
        self.assertEqual(env.query("SELECT deadline FROM robot_items WHERE id = 4")[0][0], "2026-11-25T04:39:00.000000Z")

    def test_open_items_are_answered(self):
        env = Slice2Env(self)
        out_before = env.outbox()
        env.fake.add("https://www.example.org/news.html", "page.http")
        env.fake.add("http://example.com/plain.txt",
                     result("http://example.com/plain.txt", 200, {"Content-Type": "text/plain"}, b"Plain text.\n"))
        env.settle()
        self.assertEqual(sorted(env.fake.urls()), ["http://example.com/plain.txt", "https://www.example.org/news.html"])
        out = env.outbox()
        self.assertEqual(out[:1], out_before)  # the slice 2 "not available" reply, unchanged
        replies = {subject_of(raw): raw for _, raw in out[1:]}
        self.assertEqual(set(replies), {"INQUIRY - https://WWW.Example.org/news.html#top", "INQUIRY - NODE_INFO",
                                        "INQUIRY - http://example.com/plain.txt"})
        self.assertEqual(replies["INQUIRY - https://WWW.Example.org/news.html#top"], expected_raw(
            mid_for(1, inbound="OLDURL000002"), "INQUIRY - https://WWW.Example.org/news.html#top",
            body_text(*page_lines("https://www.example.org/news.html", "2026-11-25 04:35")), date="2026/11/25 04:35"))
        self.assertEqual(replies["INQUIRY - http://example.com/plain.txt"], expected_raw(
            mid_for(1, inbound="OLDURL000003"), "INQUIRY - http://example.com/plain.txt",
            body_text("Source: http://example.com/plain.txt", "Fetched: 2026-11-25 04:35 UTC", "", "Plain text."),
            date="2026/11/25 04:35"))
        self.assertEqual([(i["id"], i["state"]) for i in env.items()], [(1, "done"), (2, "done"), (3, "done"),
                                                                        (4, "done")])
        self.assertEqual(env.waits(), [])
        self.assertEqual(env.tasks(), [])

    def test_slice2_qth_mail_is_pruned_at_ninety_days(self):
        env = Slice2Env(self)
        env.clock.now = T0 + timedelta(days=90) - MICRO
        env.robot().run_once()
        incoming = lambda: [r["mid"] for r in env.query(
            "SELECT mid FROM shared_lab_mailbox_messages WHERE direction='in' ORDER BY rowid")]
        self.assertIn("OLDQTH000001", incoming())
        env.clock.now = T0 + timedelta(days=90)
        env.robot().run_once()
        self.assertEqual(incoming(), ["OLDURL000001", "OLDURL000002", "OLDURL000003"])
        self.assertEqual(env.query("SELECT COUNT(*) FROM robot_positions")[0][0], 0)
        self.assertEqual(env.inbox("OLDQTH000001")["state"], "done")  # the queue row stays


# ---------------------------------------------------------------------------
# URL items: the normal path
# ---------------------------------------------------------------------------

TASK_COLUMNS = ("key", "service", "url", "accept", "max_bytes", "host", "freshness", "max_stale", "reason", "attempts",
                "next_attempt_at", "lease_token", "lease_until", "last_error", "created_at")
CACHE_COLUMNS = ("key", "service", "url", "status", "content_type", "bytes", "fetched_at", "fresh_until",
                 "stale_until", "last_used_at", "last_error", "last_error_at")


class UrlItemTests(unittest.TestCase):
    def setUp(self):
        self.env = FetchEnv(self)

    def test_extraction_runs_once_per_entry(self):
        env = self.env
        env.fake.add(URL_PAGE, "page.http")
        real = plaintext.extract
        calls = []

        def counting(*args, **kwargs):
            calls.append(kwargs["fetched_at"])
            return real(*args, **kwargs)
        robot, worker = env.robot(), env.worker()
        with patch("federated_cms.plaintext.extract", counting):
            for mid, url in ((M1, URL_PAGE), (M2, URL_PAGE), (M3, "https://WWW.Example.org:443/field-day.html#a")):
                env.deliver(request(mid, url))
            robot.run_until_idle()
            self.assertEqual(worker.run_until_idle(), 1)
            robot.run_until_idle()
            self.assertEqual(len(env.outbox()), 3)
            self.assertEqual(calls, [T0])  # three replies, one extraction
            self.assertEqual(env.outbox()[0][1], expected_raw(mid_for(1), "INQUIRY - " + URL_PAGE,
                                                              body_text(*page_lines())))
            env.clock.advance(7200)  # a refetch gives a new entry, extracted again
            env.deliver(request("REQ000000004", URL_PAGE))
            robot.run_until_idle()
            worker.run_until_idle()
            robot.run_until_idle()
            self.assertEqual(calls, [T0, T0 + 2 * HOUR])
            self.assertEqual(len(env.outbox()), 4)

    def test_store_error_leaves_the_item_for_a_retry(self):
        # A transient database error is not the user's fault: no error reply,
        # the item is not failed, and the next run answers it.
        env = self.env
        env.fake.add(URL_PAGE, "page.http")
        env.deliver(request(M1, URL_PAGE))
        robot, worker = env.robot(), env.worker()
        robot.run_until_idle()
        worker.run_until_idle()
        real = robot_module.Robot._fetch_item

        def unavailable(self, *args, **kwargs):
            raise robot_module.StoreUnavailable("database unavailable")
        with patch.object(robot_module.Robot, "_fetch_item", unavailable):
            with self.assertRaises(robot_module.StoreUnavailable):
                robot.run_until_idle()
        self.assertNotEqual(env.items(M1)[0]["state"], "failed")
        self.assertEqual(env.outbox(), [])
        self.assertIs(robot_module.Robot._fetch_item, real)
        env.clock.advance(120)  # past the lease
        robot.run_until_idle()
        self.assertEqual(env.items(M1)[0]["state"], "done")
        self.assertEqual(len(env.outbox()), 1)

    def test_request_waits_then_fetch_then_reply(self):
        env = self.env
        env.fake.add(URL_PAGE, "page.http")
        env.deliver(request(M1, URL_PAGE))
        self.assertEqual(env.run(), 2)  # dispatch, then the item waits
        item = env.items(M1)[0]
        self.assertEqual(row_tuple(item, ("kind", "state", "steps", "attempts", "deadline", "lease_token",
                                          "lease_until", "finished_at")),
                         ("url", "waiting", 1, 0, "2026-11-25T10:33:00.000000Z", None, None, None))
        self.assertEqual([row_tuple(t, TASK_COLUMNS) for t in env.tasks()], [(
            key_for(URL_PAGE), "url", URL_PAGE, ACCEPT, 500_000, HOST, 3600, 86400, "demand", 0,
            "2026-11-25T04:33:00.000000Z", None, None, None, "2026-11-25T04:33:00.000000Z")])
        self.assertEqual([tuple(w) for w in env.waits()], [(item["id"], key_for(URL_PAGE), None)])
        self.assertEqual((env.fake.calls, env.outbox(), env.cache()), ([], [], []))

        env.clock.advance(5)
        self.assertTrue(env.worker().run_once())
        self.assertEqual(len(env.fake.calls), 1)
        url, kwargs = env.fake.calls[0]
        self.assertEqual(url, URL_PAGE)
        self.assertEqual(set(kwargs), {"user_agent", "accept", "max_bytes", "deny_networks"})
        self.assertTrue(ua_ok(kwargs["user_agent"]), kwargs["user_agent"])
        self.assertEqual((kwargs["accept"], kwargs["max_bytes"], tuple(kwargs["deny_networks"])), (ACCEPT, 500_000, ()))
        body = load_http("page.http")[3]
        self.assertEqual([row_tuple(c, CACHE_COLUMNS) for c in env.cache()], [(
            key_for(URL_PAGE), "url", URL_PAGE, 200, "text/html; charset=utf-8", len(body),
            "2026-11-25T04:33:05.000000Z", "2026-11-25T05:33:05.000000Z", "2026-11-26T04:33:05.000000Z",
            "2026-11-25T04:33:05.000000Z", None, None)])
        self.assertEqual(bytes(env.cache()[0]["content"]), body)
        self.assertEqual(env.tasks(), [])
        self.assertEqual(env.waits(), [])
        self.assertEqual(env.items(M1)[0]["state"], "ready")
        self.assertEqual([tuple(h) for h in env.hosts()],
                         [(HOST, 0, None, "2026-11-25T04:33:05.000000Z", None, "2026-11-25T04:33:05.000000Z",
                           None, 0)])
        self.assertEqual([tuple(r) for r in env.fetch_log()], [("2026-11-25T04:33:05.000000Z", HOST)])

        env.clock.advance(5)
        self.assertEqual(env.run(), 1)
        self.assertEqual(env.outbox(), [(mid_for(1), expected_raw(
            mid_for(1), "INQUIRY - " + URL_PAGE, body_text(*page_lines()), date="2026/11/25 04:33"))])
        item = env.items(M1)[0]
        self.assertEqual(row_tuple(item, ("state", "error", "finished_at")),
                         ("done", None, "2026-11-25T04:33:10.000000Z"))
        self.assertEqual([r["kind"] for r in env.replies()], ["content"])
        self.assertEqual(env.cache()[0]["last_used_at"], "2026-11-25T04:33:10.000000Z")
        self.assertEqual(env.waits(), [])

    def test_nws_product_reply(self):
        env = self.env
        env.fake.add(URL_ZONE, "zone-forecast.http")
        env.deliver(request(M1, URL_ZONE))
        env.settle()
        self.assertEqual(env.outbox(), [(mid_for(1), expected_raw(mid_for(1), "INQUIRY - " + URL_ZONE,
                                                                  body_text(*zone_lines())))])

    def test_cached_answer_needs_no_fetch(self):
        env = self.env
        env.fake.add(URL_PAGE, "page.http")
        env.deliver(request(M1, URL_PAGE))
        env.settle()
        env.clock.now = T0 + HOUR - MICRO
        env.deliver(request(M2, URL_PAGE, sender="N1TEST"), account="N1TEST")
        self.assertEqual(env.run(), 2)  # dispatch and a reply; no wait
        self.assertEqual(len(env.fake.calls), 1)
        self.assertEqual(env.tasks(), [])
        raw = env.outbox("N1TEST")[0][1]
        self.assertEqual(raw, expected_raw(mid_for(1, inbound=M2, account="N1TEST"), "INQUIRY - " + URL_PAGE,
                                           body_text(*page_lines()), account="N1TEST", date="2026/11/25 05:32"))
        self.assertEqual(env.cache()[0]["last_used_at"], stamp(T0 + HOUR - MICRO))

    def test_fresh_until_is_exclusive(self):
        env = self.env
        env.fake.add(URL_PAGE, "page.http")
        env.deliver(request(M1, URL_PAGE))
        env.settle()
        env.clock.now = T0 + HOUR
        env.deliver(request(M2, URL_PAGE))
        env.run()
        self.assertEqual(env.items(M2)[0]["state"], "waiting")
        self.assertEqual(len(env.tasks()), 1)

    def test_one_task_for_many_items(self):
        env = self.env
        env.fake.add(URL_PAGE, "page.http")
        env.deliver(request(M1, URL_PAGE, "https://WWW.EXAMPLE.ORG:443/field-day.html#notes"))
        env.deliver(request(M2, "https://www.example.org/field-day.html", sender="N1TEST"), account="N1TEST")
        env.run()
        self.assertEqual([t["key"] for t in env.tasks()], [key_for(URL_PAGE)])
        self.assertEqual(len(env.waits()), 3)
        self.assertEqual({i["state"] for i in env.items()}, {"waiting"})
        env.settle()
        self.assertEqual(len(env.fake.calls), 1)
        self.assertEqual([subject_of(raw) for _, raw in env.outbox()],
                         ["INQUIRY - " + URL_PAGE, "INQUIRY - https://WWW.EXAMPLE.ORG:443/field-day.html#notes"])
        self.assertEqual(len(env.outbox("N1TEST")), 1)
        self.assertEqual(env.waits(), [])

    def test_catalog_url_entry(self):
        env = env_with(self, catalog=ZONE_ROW)
        env.fake.add(URL_ZONE, "zone-forecast.http")
        env.deliver(request(M1, "zone_york", URL_ZONE))
        env.run()
        self.assertEqual([(i["kind"], i["state"]) for i in env.items(M1)], [("catalog", "waiting"), ("url", "waiting")])
        self.assertEqual([t["key"] for t in env.tasks()], [key_for(URL_ZONE)])
        env.settle()
        self.assertEqual(len(env.fake.calls), 1)
        self.assertEqual(env.outbox(), [
            (mid_for(1), expected_raw(mid_for(1), "INQUIRY - " + URL_ZONE, body_text(*zone_lines()))),
            (mid_for(2), expected_raw(mid_for(2), "INQUIRY - " + URL_ZONE, body_text(*zone_lines())))])

    def test_catalog_url_label_is_the_target_url(self):
        env = env_with(self, catalog="CASE1\tCAT\turl:HTTPS://WWW.Example.org:443/field-day.html#x\tEntry\n")
        env.fake.add(URL_PAGE, "page.http")
        env.deliver(request(M1, "CASE1"))
        env.settle()
        self.assertEqual(env.outbox(), [(mid_for(1), expected_raw(
            mid_for(1), "INQUIRY - HTTPS://WWW.Example.org:443/field-day.html#x", body_text(*page_lines())))])

    def test_url_items_off(self):
        env = env_with(self, "[robot]\nurl_items = false", catalog=ZONE_ROW)
        env.fake.add(URL_ZONE, "zone-forecast.http")
        env.deliver(request(M1, URL_ZONE, "ZONE_YORK"))
        env.settle()
        self.assertEqual(env.fake.urls(), [URL_ZONE])  # the catalog entry only
        self.assertEqual(env.outbox(), [
            (mid_for(1), expected_raw(mid_for(1), ZONE_NOT_AVAILABLE,
                                      body_text("This node does not fetch web pages."))),
            (mid_for(2), expected_raw(mid_for(2), "INQUIRY - " + URL_ZONE, body_text(*zone_lines())))])
        self.assertEqual([r["kind"] for r in env.replies()], ["error", "content"])

    def test_url_items_off_ignores_the_cache(self):
        env = env_with(self, "[robot]\nurl_items = false", catalog=ZONE_ROW)
        env.fake.add(URL_ZONE, "zone-forecast.http")
        env.deliver(request(M1, "ZONE_YORK"))
        env.settle()
        env.deliver(request(M2, URL_ZONE))
        env.settle()
        self.assertEqual(subject_of(env.outbox()[1][1]), ZONE_NOT_AVAILABLE)

    def test_long_page_is_truncated_with_the_extractor_note(self):
        lines = [f"Line {n:04d} of a long synthetic page for the reply size test." for n in range(400)]
        text = "\n".join(lines) + "\n"
        env = self.env
        env.fake.add(URL_PAGE, result(URL_PAGE, 200, {"Content-Type": "text/plain"}, text.encode("ascii")))
        env.deliver(request(M1, URL_PAGE))
        env.settle()
        kept = text[:12000]
        kept = kept[:kept.rfind("\n")]
        expected = [f"Source: {URL_PAGE}", "Fetched: 2026-11-25 04:33 UTC", ""] + kept.split("\n") + [
            "", "[Truncated: the full text is longer than this reply.]"]
        self.assertEqual(env.outbox()[0][1], expected_raw(mid_for(1), "INQUIRY - " + URL_PAGE, body_text(*expected)))

    def test_missing_content_type_is_text(self):
        env = self.env
        env.fake.add(URL_PAGE, result(URL_PAGE, 200, {}, b"<html><title>T</title><p>Body text</p></html>"))
        env.deliver(request(M1, URL_PAGE))
        env.settle()
        self.assertEqual(env.outbox()[0][1], expected_raw(mid_for(1), "INQUIRY - " + URL_PAGE, body_text(
            "T", f"Source: {URL_PAGE}", "Fetched: 2026-11-25 04:33 UTC", "", "Body text")))

    def test_text_media_types(self):
        cases = [("text/plain; charset=us-ascii", True), ("TEXT/CSV", True), ("application/xhtml+xml", True),
                 (" text/markdown ;x=1", True), ("application/json", False), ("image/gif", False),
                 ("application/xhtml", False), ("texts/plain", False), ("", False)]
        for content_type, text in cases:
            with self.subTest(content_type=content_type):
                env = FetchEnv(self)
                env.fake.add(URL_PAGE, result(URL_PAGE, 200, {"Content-Type": content_type}, b"Hello.\n"))
                env.deliver(request(M1, URL_PAGE))
                env.settle()
                subject = subject_of(env.outbox()[0][1])
                self.assertEqual(subject, "INQUIRY - " + URL_PAGE if text else f"INQUIRY - {URL_PAGE}: not text")

    def test_not_text(self):
        env = self.env
        env.fake.add(URL_PAGE, "image.http")
        env.deliver(request(M1, URL_PAGE))
        env.settle()
        self.assertEqual(env.outbox(), [(mid_for(1), expected_raw(mid_for(1), f"INQUIRY - {URL_PAGE}: not text",
                                                                  body_text("The address did not return a text page.")))])
        self.assertEqual([r["kind"] for r in env.replies()], ["error"])
        self.assertEqual(env.cache()[0]["status"], 200)  # cached all the same

    def test_http_status_reply_is_cached(self):
        env = self.env
        env.fake.add(URL_PAGE, "not-found.http")
        env.deliver(request(M1, URL_PAGE))
        env.settle()
        self.assertEqual(env.outbox(), [(mid_for(1), expected_raw(mid_for(1), f"INQUIRY - {URL_PAGE}: HTTP 404",
                                                                  body_text("The server answered HTTP 404.")))])
        self.assertEqual(env.items(M1)[0]["state"], "done")
        env.clock.advance(1800)
        env.deliver(request(M2, URL_PAGE))
        env.settle()
        self.assertEqual(len(env.fake.calls), 1)
        self.assertEqual(subject_of(env.outbox()[1][1]), f"INQUIRY - {URL_PAGE}: HTTP 404")

    def test_cached_statuses(self):
        for status in (200, 204, 301, 304, 400, 404, 410, 418, 499):
            with self.subTest(status=status):
                env = FetchEnv(self)
                env.fake.add(URL_PAGE, result(URL_PAGE, status, {"Content-Type": "text/plain"}, b"x\n"))
                env.deliver(request(M1, URL_PAGE))
                env.run()
                env.worker().run_once()
                self.assertEqual([c["status"] for c in env.cache()], [status])
                self.assertEqual(env.tasks(), [])

    def test_title_is_cut(self):
        env = self.env
        env.fake.add(URL_PAGE, result(URL_PAGE, 200, {"Content-Type": "text/html"},
                                      b"<title>" + b"A" * 201 + b"</title><p>x</p>"))
        env.deliver(request(M1, URL_PAGE))
        env.settle()
        lines = parse_reply(env.outbox()[0][1])[1].split("\r\n")
        self.assertEqual(lines[0], "A" * 197 + "...")
        env2 = FetchEnv(self)
        env2.fake.add(URL_PAGE, result(URL_PAGE, 200, {"Content-Type": "text/html"},
                                       b"<title>" + b"A" * 200 + b"</title><p>x</p>"))
        env2.deliver(request(M1, URL_PAGE))
        env2.settle()
        self.assertEqual(parse_reply(env2.outbox()[0][1])[1].split("\r\n")[0], "A" * 200)


# ---------------------------------------------------------------------------
# Failures, stale answers and max_wait
# ---------------------------------------------------------------------------

class StaleTests(unittest.TestCase):
    def cached_env(self, *later):
        env = FetchEnv(self)
        env.fake.add(URL_PAGE, "page.http", *later)
        env.deliver(request(M1, URL_PAGE))
        env.settle()
        self.assertEqual(len(env.outbox()), 1)
        return env

    def test_stale_answer_after_a_failed_refresh(self):
        env = self.cached_env("unavailable.http")
        env.clock.now = T0 + 2 * HOUR
        env.deliver(request(M2, URL_PAGE))
        env.run()
        self.assertEqual(env.items(M2)[0]["state"], "waiting")
        self.assertTrue(env.worker().run_once())
        self.assertEqual(env.items(M2)[0]["state"], "ready")
        self.assertEqual(env.tasks(), [])  # demand task, nobody waits any more
        self.assertEqual([w["error"] for w in env.waits()], ["http_503"])
        cache = env.cache()[0]
        self.assertEqual((cache["fetched_at"], cache["last_error"], cache["last_error_at"]),
                         ("2026-11-25T04:33:00.000000Z", "http_503", "2026-11-25T06:33:00.000000Z"))
        self.assertEqual([tuple(h)[:3] + tuple(h)[4:] for h in env.hosts()],
                         [(HOST, 1, None, "http_503", "2026-11-25T06:33:00.000000Z", key_for(URL_PAGE), 1)])
        with self.assertLogs("federated_cms.robot", level="INFO") as logs:
            env.run()
        self.assertEqual(env.outbox()[1], (mid_for(1, inbound=M2), expected_raw(
            mid_for(1, inbound=M2), "INQUIRY - " + URL_PAGE + " (cached 2h)",
            body_text(*stale_lines(120), *page_lines()),
            date="2026/11/25 06:33")))
        self.assertEqual(env.replies()[1]["kind"], "content")
        self.assertEqual(env.waits(), [])
        self.assertEqual(env.cache()[0]["last_used_at"], "2026-11-25T06:33:00.000000Z")
        self.assertEqual(matching(log_events(logs), "item", "mid=" + M2, "outcome=done", "source=stale"), ["INFO"])

    def test_refresh_answered_403_serves_the_old_copy(self):
        env = self.cached_env(result(URL_PAGE, 403, {"Content-Type": "text/html"}, b"<p>forbidden</p>"))
        env.clock.now = T0 + 2 * HOUR
        env.deliver(request(M2, URL_PAGE))
        env.settle()
        self.assertEqual(env.outbox()[1], (mid_for(1, inbound=M2), expected_raw(
            mid_for(1, inbound=M2), "INQUIRY - " + URL_PAGE + " (cached 2h)",
            body_text(*stale_lines(120), *page_lines()), date="2026/11/25 06:33")))
        cache = env.cache()[0]
        self.assertEqual((cache["status"], cache["fetched_at"], cache["last_error"]),
                         (200, "2026-11-25T04:33:00.000000Z", "http_403"))

    def test_refresh_answered_404_replaces_the_copy(self):
        env = self.cached_env(result(URL_PAGE, 404, {"Content-Type": "text/html"}, b"<p>gone</p>"))
        env.clock.now = T0 + 2 * HOUR
        env.deliver(request(M2, URL_PAGE))
        env.settle()
        self.assertEqual(subject_of(env.outbox()[1][1]), f"INQUIRY - {URL_PAGE}: HTTP 404")
        self.assertEqual(env.cache()[0]["status"], 404)

    def test_entry_from_the_future_is_refetched(self):
        for later in ("page.http", fetch_module.FetchConnectError("down")):
            with self.subTest(later=later):
                env = FetchEnv(self)
                robot, worker = env.robot(), env.worker()
                self.assertFalse(robot.run_once())  # its first prune is done; the next is an hour away
                with env.db() as con:  # the clock went back an hour after this entry was written
                    con.execute("INSERT INTO fetch_cache VALUES (?, 'url', ?, 200, 'text/plain', ?, 6, ?, ?, ?, ?, "
                                "NULL, NULL)", (key_for(URL_PAGE), URL_PAGE, b"Later\n", stamp(T0 + HOUR),
                                                stamp(T0 + 2 * HOUR), stamp(T0 + 25 * HOUR), stamp(T0 + HOUR)))
                env.fake.add(URL_PAGE, later)
                env.deliver(request(M1, URL_PAGE))
                robot.run_until_idle()
                self.assertEqual((env.items(M1)[0]["state"], env.outbox()), ("waiting", []))
                self.assertTrue(worker.run_once())
                robot.run_until_idle()
                self.assertEqual(len(env.fake.calls), 1)
                if later == "page.http":
                    self.assertEqual(env.outbox(), [(mid_for(1), expected_raw(
                        mid_for(1), "INQUIRY - " + URL_PAGE, body_text(*page_lines())))])
                    self.assertEqual(env.cache()[0]["fetched_at"], stamp(T0))
                else:  # the future copy is not usable either: the item keeps waiting
                    self.assertEqual((env.outbox(), env.items(M1)[0]["state"]), ([], "waiting"))
                    self.assertEqual(env.cache()[0]["fetched_at"], stamp(T0 + HOUR))

    def test_stale_subject_marker(self):
        cases = ((timedelta(minutes=60), " (cached 60m)"),
                 (timedelta(minutes=90, seconds=59, microseconds=999999), " (cached 90m)"),
                 (timedelta(minutes=119, seconds=59, microseconds=999999), " (cached 119m)"),
                 (timedelta(minutes=120), " (cached 2h)"),
                 (timedelta(minutes=179, seconds=59), " (cached 2h)"),
                 (timedelta(minutes=180), " (cached 3h)"),
                 (timedelta(hours=24) - MICRO, " (cached 23h)"))
        for age, marker in cases:
            with self.subTest(marker=marker, age=age):
                env = self.cached_env("unavailable.http")
                env.clock.now = T0 + age
                env.deliver(request(M2, URL_PAGE))
                env.settle()
                self.assertEqual([subject_of(raw) for _, raw in env.outbox()],
                                 ["INQUIRY - " + URL_PAGE, "INQUIRY - " + URL_PAGE + marker])

    def test_stale_marker_survives_a_long_label(self):
        url = "https://www.example.org/" + "p" * 300
        env = FetchEnv(self)
        env.fake.add(url, "page.http", "unavailable.http")
        env.deliver(request(M1, url))
        env.settle()
        env.clock.now = T0 + timedelta(minutes=90)
        env.deliver(request(M2, url))
        env.settle()
        subjects = [subject_of(raw) for _, raw in env.outbox()]
        # 80 - len("INQUIRY - ") - 3 = 67 characters fresh; 67 - len(" (cached 90m)") = 54 stale.
        self.assertEqual(subjects, ["INQUIRY - " + url[:67] + "...", "INQUIRY - " + url[:54] + "... (cached 90m)"])
        self.assertEqual([len(subject) for subject in subjects], [80, 80])
        self.assertEqual(parse_reply(env.outbox()[1][1])[1].split("\r\n")[:2], stale_lines(90)[:2])

    def test_catalog_entry_stale_subject(self):
        env = env_with(self, catalog=ZONE_ROW)
        env.fake.add(URL_ZONE, "zone-forecast.http", fetch_module.FetchConnectError("down"))
        env.deliver(request(M1, "ZONE_YORK"))
        env.settle()
        env.clock.now = T0 + timedelta(hours=5, minutes=30)
        env.deliver(request(M2, "ZONE_YORK"))
        env.settle()
        # 10 + 61 + 12 = 83 characters, so the label is cut to 80 - 10 - 12 - 3 = 55.
        self.assertEqual(subject_of(env.outbox()[1][1]), f"INQUIRY - {URL_ZONE[:55]}... (cached 5h)")

    def test_age_rounds_down(self):
        env = self.cached_env(fetch_module.FetchTimeoutError("slow"))
        env.clock.now = T0 + timedelta(minutes=90, seconds=59, microseconds=999999)
        env.deliver(request(M2, URL_PAGE))
        env.settle()
        self.assertIn(b"\r\nOlder copy follows, age 90 min.\r\n", env.outbox()[1][1])

    def test_every_retryable_error_releases_a_usable_copy(self):
        errors = [fetch_module.FetchConnectError("x"), fetch_module.FetchTimeoutError("x"),
                  fetch_module.FetchTLSError("x"), fetch_module.FetchProtocolError("x"), OSError("x"),
                  ValueError("x"), "unavailable.http", "busy.http",
                  result(URL_PAGE, 500, {}, b""), result(URL_PAGE, 599, {}, b"")]
        for error in errors:
            with self.subTest(error=error):
                env = self.cached_env(error)
                env.clock.now = T0 + 2 * HOUR
                env.deliver(request(M2, URL_PAGE))
                env.settle()
                self.assertEqual(parse_reply(env.outbox()[1][1])[1].split("\r\n")[:2], stale_lines(120)[:2])

    def test_permanent_error_with_a_usable_copy_is_stale(self):
        env = self.cached_env(fetch_module.FetchAddressError("refused"))
        env.clock.now = T0 + 3 * HOUR
        env.deliver(request(M2, URL_PAGE))
        env.settle()
        self.assertEqual(parse_reply(env.outbox()[1][1])[1].split("\r\n")[:2], stale_lines(180)[:2])
        self.assertEqual(env.tasks(), [])

    def test_stale_until_is_exclusive(self):
        env = self.cached_env("unavailable.http")
        env.clock.now = T0 + timedelta(hours=24) - MICRO
        env.deliver(request(M2, URL_PAGE))
        env.settle()
        self.assertIn(b"\r\nOlder copy follows, age 1439 min.\r\n", env.outbox()[1][1])
        env = self.cached_env("unavailable.http")
        env.clock.now = T0 + timedelta(hours=24)
        env.deliver(request(M2, URL_PAGE))
        env.run()
        env.worker().run_once()
        self.assertEqual(env.items(M2)[0]["state"], "waiting")  # nothing usable: keep waiting
        self.assertEqual(len(env.tasks()), 1)

    def test_no_copy_waits_until_the_deadline(self):
        env = FetchEnv(self)
        env.fake.add(URL_PAGE, fetch_module.FetchConnectError("down"))
        env.deliver(request(M1, URL_PAGE))
        env.run()
        self.assertTrue(env.worker().run_once())
        item = env.items(M1)[0]
        self.assertEqual((item["state"], item["deadline"]), ("waiting", "2026-11-25T10:33:00.000000Z"))
        self.assertEqual([w["error"] for w in env.waits()], ["FetchConnectError"])
        task = env.tasks()[0]
        self.assertEqual((task["attempts"], task["next_attempt_at"], task["last_error"], task["lease_token"]),
                         (1, "2026-11-25T04:34:00.000000Z", "FetchConnectError", None))
        env.clock.now = DEADLINE - MICRO
        self.assertEqual(env.run(), 0)
        env.clock.now = DEADLINE
        self.assertEqual(env.run(), 1)
        self.assertEqual(env.outbox(), [(mid_for(1), expected_raw(
            mid_for(1), f"INQUIRY - {URL_PAGE}: try later", body_text(f"Could not reach {HOST}; try later."),
            date="2026/11/25 10:33"))])
        self.assertEqual((env.items(M1)[0]["state"], env.replies()[0]["kind"]), ("done", "error"))
        self.assertEqual(env.waits(), [])

    def test_success_before_the_deadline(self):
        env = FetchEnv(self)
        env.fake.add(URL_PAGE, fetch_module.FetchConnectError("down"), "unavailable.http", "page.http")
        env.deliver(request(M1, URL_PAGE))
        env.run()
        worker = env.worker()
        worker.run_once()
        env.clock.now = T0 + timedelta(minutes=1)
        worker.run_once()  # 503 with Retry-After 120: next attempt 2 minutes later
        self.assertEqual(env.tasks()[0]["next_attempt_at"], "2026-11-25T04:36:00.000000Z")
        self.assertFalse(worker.run_once())
        env.clock.now = T0 + timedelta(minutes=3)
        self.assertTrue(worker.run_once())
        env.run()
        self.assertEqual(env.outbox(), [(mid_for(1), expected_raw(
            mid_for(1), "INQUIRY - " + URL_PAGE, body_text(*page_lines(fetched="2026-11-25 04:36")),
            date="2026/11/25 04:36"))])

    def test_deadline_with_a_usable_copy_is_stale(self):
        # The host is down, so no attempt is made; at the deadline the old copy is used.
        env = self.cached_env()
        env.clock.now = T0 + 2 * HOUR
        with env.db() as con:
            con.execute("UPDATE fetch_hosts SET down_until = ?", (stamp(T0 + 10 * HOUR),))
        env.deliver(request(M2, URL_PAGE))
        env.run()
        self.assertFalse(env.worker().run_once())
        env.clock.now = T0 + 8 * HOUR
        env.run()
        self.assertEqual(parse_reply(env.outbox()[1][1])[1].split("\r\n")[:2], stale_lines(480)[:2])

    def test_max_wait_setting(self):
        env = env_with(self, "[robot]\nmax_wait_minutes = 1")
        env.fake.add(URL_PAGE, fetch_module.FetchConnectError("down"))
        env.deliver(request(M1, URL_PAGE))
        env.settle()
        env.clock.now = T0 + timedelta(minutes=1)
        env.run()
        self.assertEqual(subject_of(env.outbox()[0][1]), f"INQUIRY - {URL_PAGE}: try later")

    def permanent(self, error):
        env = FetchEnv(self)
        env.fake.add(URL_PAGE, error)
        env.deliver(request(M1, URL_PAGE))
        env.run()
        self.assertTrue(env.worker().run_once())
        self.assertEqual(env.tasks(), [])
        self.assertEqual(env.items(M1)[0]["state"], "ready")
        self.assertEqual([w["error"] for w in env.waits()], [type(error).__name__])
        self.assertEqual([tuple(h) for h in env.hosts()],
                         [(HOST, 0, None, None, type(error).__name__, "2026-11-25T04:33:00.000000Z", None, 0)])
        env.run()
        return env

    def test_permanent_errors(self):
        cases = [
            (fetch_module.FetchURLError("x"), "refused", "This node does not fetch this address."),
            (fetch_module.FetchAddressError("x"), "refused", "This node does not fetch this address."),
            (fetch_module.FetchRedirectError("x"), "refused", "This node does not fetch this address."),
            (fetch_module.FetchTooLargeError("x"), "too large", "The page is larger than this node fetches."),
            (fetch_module.FetchEncodingError("x"), "unreadable",
             "The page uses a content encoding this node cannot read."),
        ]
        for error, suffix, line in cases:
            with self.subTest(error=type(error).__name__):
                env = self.permanent(error)
                self.assertEqual(env.outbox(), [(mid_for(1), expected_raw(
                    mid_for(1), f"INQUIRY - {URL_PAGE}: {suffix}", body_text(line)))])
                self.assertEqual((env.items(M1)[0]["state"], env.items(M1)[0]["error"]), ("done", None))
                self.assertEqual(env.waits(), [])

    def test_config_error_is_internal(self):
        env = self.permanent(fetch_module.FetchConfigError("bad agent"))
        item = env.items(M1)[0]
        self.assertEqual(env.outbox(), [(mid_for(1), expected_raw(
            mid_for(1), f"INQUIRY - {URL_PAGE}: error", body_text(f"Could not process this item (ref {item['id']}).")))])
        self.assertEqual((item["state"], item["error"]), ("failed", "internal_error"))

    def test_internal_error_label_of_a_catalog_entry_is_its_url(self):
        env = env_with(self, catalog=ZONE_ROW)
        env.fake.add(URL_ZONE, fetch_module.FetchConfigError("x"))
        env.deliver(request(M1, "ZONE_YORK"))
        env.settle()
        item = env.items(M1)[0]
        self.assertEqual(env.outbox(), [(mid_for(1), expected_raw(
            mid_for(1), f"INQUIRY - {URL_ZONE}: error", body_text(f"Could not process this item (ref {item['id']}).")))])

    def test_refused_before_any_task(self):
        env = FetchEnv(self)
        for mid, url in ((M1, "https://localhost/x"), (M2, "http://example.org:8080/x"),
                         (M3, "https://user@example.org/x")):
            env.deliver(request(mid, url))
        env.settle()
        self.assertEqual(env.fake.calls, [])
        self.assertEqual(env.tasks(), [])
        self.assertEqual([subject_of(raw) for _, raw in env.outbox()], [
            "INQUIRY - https://localhost/x: refused", "INQUIRY - http://example.org:8080/x: refused",
            "INQUIRY - https://user@example.org/x: refused"])
        self.assertEqual(parse_reply(env.outbox()[0][1])[1],
                         crlf(body_text("This node does not fetch this address.")).decode())


# ---------------------------------------------------------------------------
# Item rules: limits, steps, lost wake-ups, crash points
# ---------------------------------------------------------------------------

class ItemRuleTests(unittest.TestCase):
    def test_messages_limit_is_checked_before_fetching(self):
        env = env_with(self, "[limits]\nmessages_per_day = 1")
        env.fake.add(URL_PAGE, "page.http")
        env.deliver(request(M1, URL_PAGE))
        env.settle()
        env.clock.advance(60)
        env.deliver(request(M2, "https://other.example.org/"))
        env.settle()
        self.assertEqual(env.fake.urls(), [URL_PAGE])
        item = env.items(M2)[0]
        self.assertEqual(row_tuple(item, ("state", "finished_at")), ("limited", "2026-11-25T04:34:00.000000Z"))
        self.assertEqual((env.tasks(), env.waits(), len(env.outbox())), ([], [], 1))

    def test_waiting_items_count_against_messages_per_day(self):
        env = env_with(self, "[limits]\nmessages_per_day = 2")
        urls = ["https://a.example.org/", "https://b.example.org/", "https://c.example.org/"]
        env.deliver(request(M1, *urls))
        env.run()
        self.assertEqual([i["state"] for i in env.items(M1)], ["waiting", "waiting", "limited"])
        self.assertEqual([t["url"] for t in env.tasks()], urls[:2])
        self.assertEqual(len(env.waits()), 2)
        self.assertEqual(env.fake.calls, [])

    def test_messages_limit_counts_today_only(self):
        env = env_with(self, "[limits]\nmessages_per_day = 1")
        env.fake.add(URL_PAGE, "page.http")
        env.deliver(request(M1, URL_PAGE))
        env.settle()
        env.clock.now = datetime(2026, 11, 26, 0, 0, tzinfo=timezone.utc)
        env.deliver(request(M2, URL_PAGE))
        env.run()
        self.assertEqual(env.items(M2)[0]["state"], "waiting")

    def test_steps_limit(self):
        env = FetchEnv(self)
        env.deliver(request(M1, URL_PAGE))
        env.run()
        with env.db() as con:
            con.execute("UPDATE robot_items SET state='ready', steps=8")
        with self.assertLogs("federated_cms.robot", level="INFO") as logs:
            env.run()
        item = env.items(M1)[0]
        self.assertEqual((item["state"], item["error"], item["steps"]), ("failed", "internal_error", 8))
        self.assertEqual(subject_of(env.outbox()[0][1]), f"INQUIRY - {URL_PAGE}: error")
        self.assertEqual(matching(log_events(logs), "item_error", f"item={item['id']}", "error_class=steps"),
                         ["WARNING"])
        self.assertEqual(env.waits(), [])

    def test_seven_steps_may_still_wait(self):
        env = FetchEnv(self)
        env.deliver(request(M1, URL_PAGE))
        env.run()
        with env.db() as con:
            con.execute("UPDATE robot_items SET state='ready', steps=7")
            con.execute("DELETE FROM fetch_tasks")
        env.run()
        self.assertEqual(row_tuple(env.items(M1)[0], ("state", "steps")), ("waiting", 8))
        self.assertEqual(len(env.tasks()), 1)

    def test_entry_fetched_after_the_item_is_always_used(self):
        # An entry past fresh_until, written after the item was created, counts as fresh for it.
        env = FetchEnv(self)
        env.deliver(request(M1, URL_PAGE))
        env.run()
        with env.db() as con:
            con.execute("UPDATE robot_items SET state='ready'")
            con.execute("INSERT INTO fetch_cache VALUES (?, 'url', ?, 200, 'text/plain', ?, 6, ?, ?, ?, ?, NULL, NULL)",
                        (key_for(URL_PAGE), URL_PAGE, b"Fresh\n", stamp(T0), stamp(T0), stamp(T0 + HOUR), stamp(T0)))
        env.clock.advance(60)
        env.run()
        self.assertEqual(parse_reply(env.outbox()[0][1])[1].split("\r\n")[:4],
                         [f"Source: {URL_PAGE}", "Fetched: 2026-11-25 04:33 UTC", "", "Fresh"])

    def test_need_rechecks_the_cache_under_the_lock(self):
        env = FetchEnv(self)
        env.fake.add(URL_PAGE, "page.http")
        env.deliver(request(M1, URL_PAGE))
        env.run()  # item 1 waits; the task exists
        env.deliver(request(M2, URL_PAGE))
        worker = env.worker()
        fault = fault_once("item.before", action=lambda: worker.run_once())
        with self.assertLogs("federated_cms.robot", level="INFO") as logs:
            env.run(fault=fault)
        self.assertEqual(fault.state["hit"], 3)  # item 2 needs; then the replies of items 1 and 2
        self.assertEqual(len(env.fake.calls), 1)
        self.assertEqual(env.tasks(), [])
        self.assertEqual(env.waits(), [])
        self.assertEqual(len(env.outbox()), 2)
        events = log_events(logs)
        self.assertEqual(matching(events, "item", "mid=" + M2, "outcome=ready"), ["INFO"])

    def test_need_crash_points(self):
        for point in ("item.build", "item.before", "item.inside", "item.after"):
            with self.subTest(point=point):
                env = FetchEnv(self)
                env.fake.add(URL_PAGE, "page.http")
                env.deliver(request(M1, URL_PAGE))
                fault = fault_once(point)
                with self.assertRaises(Crash):
                    env.run(fault=fault)
                item = env.items(M1)[0]
                if point == "item.after":
                    self.assertEqual((item["state"], len(env.tasks()), len(env.waits())), ("waiting", 1, 1))
                else:
                    self.assertEqual((item["state"], env.tasks(), env.waits()), ("processing", [], []))
                env.clock.advance(11)
                env.settle()
                self.assertEqual(len(env.fake.calls), 1)
                self.assertEqual([subject_of(raw) for _, raw in env.outbox()], ["INQUIRY - " + URL_PAGE])
                self.assertEqual(env.items(M1)[0]["state"], "done")

    def test_answer_crash_points(self):
        for point in ("item.build", "item.before", "item.inside", "item.after"):
            with self.subTest(point=point):
                env = FetchEnv(self)
                env.fake.add(URL_PAGE, "page.http")
                env.deliver(request(M1, URL_PAGE))
                env.run()
                env.worker().run_once()
                fault = fault_once(point)
                with self.assertRaises(Crash):
                    env.run(fault=fault)
                env.clock.advance(11)
                env.settle()
                self.assertEqual(len(env.outbox()), 1)
                self.assertEqual(env.items(M1)[0]["state"], "done")
                self.assertEqual(len(env.fake.calls), 1)

    def test_exception_in_build_of_a_fetch_item(self):
        env = FetchEnv(self)
        env.deliver(request(M1, URL_PAGE))
        env.run(fault=fault_once("item.build", exception=lambda point: ValueError("secret-detail")))
        item = env.items(M1)[0]
        self.assertEqual(env.outbox(), [(mid_for(1), expected_raw(
            mid_for(1), f"INQUIRY - {URL_PAGE}: error", body_text(f"Could not process this item (ref {item['id']})."))
        )])
        self.assertEqual(env.tasks(), [])

    def test_waiting_item_attempts_reset(self):
        env = FetchEnv(self)
        env.deliver(request(M1, URL_PAGE))
        env.run()
        self.assertEqual(env.items(M1)[0]["attempts"], 0)
        env.clock.now = DEADLINE
        env.robot().run_once()  # prune and claim nothing else; the item is claimed at the deadline
        env.run()
        self.assertEqual(env.items(M1)[0]["attempts"], 1)
        self.assertEqual(env.items(M1)[0]["state"], "done")

    def test_robot_never_fetches(self):
        env = FetchEnv(self)
        env.deliver(request(M1, URL_PAGE, URL_ZONE))
        with patch("federated_cms.fetch.fetch", side_effect=UnexpectedFetch("robot fetched")):
            env.run()
        self.assertEqual({i["state"] for i in env.items()}, {"waiting"})


# ---------------------------------------------------------------------------
# The real fetcher, through its network seam
# ---------------------------------------------------------------------------

class CannedServer:
    """Answers one HTTP request on 127.0.0.1 with fixed bytes and records the request."""

    def __init__(self, testcase, response: bytes):
        self.response = response
        self.requests: list[bytes] = []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.sock.settimeout(10)
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()
        testcase.addCleanup(self.close)

    def serve(self):
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(10)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            self.requests.append(data)
            conn.sendall(self.response)

    def close(self):
        self.sock.close()
        self.thread.join(10)


class SeamNetwork:
    """`public.example` and every name resolve to a public-looking address mapped to the server."""

    def __init__(self, port):
        self.port = port
        self.resolved: list[str] = []
        self.connected: list[str] = []

    def resolve(self, host, port, timeout):
        self.resolved.append(host)
        return ["93.184.215.14"]

    def connect(self, address, port, timeout):
        self.connected.append(address)
        return socket.create_connection(("127.0.0.1", self.port), timeout=timeout)


class RealFetcherTests(unittest.TestCase):
    def test_reply_through_the_real_fetcher(self):
        env = FetchEnv(self)
        server = CannedServer(self, (HTTP / "zone-forecast.http").read_bytes())
        network = SeamNetwork(server.port)
        env.deliver(request(M1, "http://public.example/forecast.txt"))
        env.settle(fetch=functools.partial(fetch_module.fetch, network=network))
        self.assertEqual(network.connected, ["93.184.215.14"])
        head = server.requests[0].decode("ascii").split("\r\n")
        self.assertEqual(head[0], "GET /forecast.txt HTTP/1.1")
        fields = dict(line.split(": ", 1) for line in head[1:] if line)
        self.assertEqual(fields["Host"], "public.example")
        self.assertEqual(fields["Accept"], ACCEPT)
        self.assertTrue(ua_ok(fields["User-Agent"]), fields["User-Agent"])
        lines = zone_lines()
        lines[0] = "Source: http://public.example/forecast.txt"
        self.assertEqual(env.outbox(), [(mid_for(1), expected_raw(
            mid_for(1), "INQUIRY - http://public.example/forecast.txt", body_text(*lines)))])

    def test_deny_networks_reach_the_fetcher(self):
        env = env_with(self, '[robot]\ndeny_networks = ["93.184.215.0/24"]')
        network = SeamNetwork(9)
        env.deliver(request(M1, "http://public.example/forecast.txt"))
        env.settle(fetch=functools.partial(fetch_module.fetch, network=network))
        self.assertEqual(network.connected, [])
        self.assertEqual(subject_of(env.outbox()[0][1]), "INQUIRY - http://public.example/forecast.txt: refused")

    def test_private_literal_is_refused_without_a_lookup(self):
        env = FetchEnv(self)
        network = SeamNetwork(9)
        env.deliver(request(M1, "http://10.0.0.1/", "http://169.254.169.254/latest/meta-data/"))
        env.settle(fetch=functools.partial(fetch_module.fetch, network=network))
        self.assertEqual((network.resolved, network.connected), ([], []))
        self.assertEqual([subject_of(raw) for _, raw in env.outbox()], [
            "INQUIRY - http://10.0.0.1/: refused", "INQUIRY - http://169.254.169.254/latest/meta-data/: refused"])


# ---------------------------------------------------------------------------
# Hostile input
# ---------------------------------------------------------------------------

class HostileTests(unittest.TestCase):
    def test_hostile_page(self):
        env = FetchEnv(self)
        env.fake.add(URL_PAGE, "hostile.http")
        env.deliver(request(M1, URL_PAGE))
        env.settle()
        mid, raw = env.outbox()[0]
        self.assertTrue(re.fullmatch(rb"[\x20-\x7e\r\n]*", raw))
        self.assertEqual(message_mid(raw), mid)
        fields, body = parse_reply(raw)
        self.assertEqual([name for name, _ in fields], ["Mid", "Date", "Type", "From", "To", "Subject", "Mbo", "Body"])
        lines = body.split("\r\n")
        self.assertEqual(lines[0], "T" * 197 + "...")
        self.assertEqual(lines[1:4], [f"Source: {URL_PAGE}", "Fetched: 2026-11-25 04:33 UTC", ""])
        self.assertNotIn("SCRIPTTEXT", body)
        self.assertNotIn("\x1b", body)
        self.assertEqual(int(dict(fields)["Body"]), len(body.encode("ascii")))
        self.assertEqual(body.count("\r"), body.count("\n"))

    def test_long_url_subject(self):
        url = "https://www.example.org/" + "p" * 2000
        env = FetchEnv(self)
        env.fake.add(url, "page.http")
        env.deliver(request(M1, url))
        env.settle()
        subject = subject_of(env.outbox()[0][1])
        self.assertEqual(subject, "INQUIRY - " + url[:67] + "...")
        self.assertEqual(len(subject), 80)

    def test_long_url_error_subject(self):
        url = "https://localhost/" + "p" * 2000
        env = FetchEnv(self)
        env.deliver(request(M1, url))
        env.settle()
        self.assertEqual(subject_of(env.outbox()[0][1]), "INQUIRY - " + url[:58] + "...: refused")

    def test_query_and_percent_encoding_kept(self):
        url = "https://www.example.org/a%20b?q=1&r=%7E"
        env = FetchEnv(self)
        env.fake.add(url, "page.http")
        env.deliver(request(M1, url + "#frag"))
        env.settle()
        self.assertEqual(env.fake.urls(), [url])
        self.assertIn(f"\r\nSource: {url}\r\n".encode(), env.outbox()[0][1])

    def test_page_text_cannot_add_headers(self):
        env = FetchEnv(self)
        env.fake.add(URL_PAGE, result(URL_PAGE, 200, {"Content-Type": "text/plain"},
                                      b"x\r\n\r\nMid: EVIL00000001\r\nTo: N1TEST\r\nBody: 1\r\n\r\nY"))
        env.deliver(request(M1, URL_PAGE))
        env.settle()
        self.assertEqual([account for account, _, _ in env.all_out()], ["N0CALL"])
        self.assertEqual(message_mid(env.outbox()[0][1]), mid_for(1))

    def test_headers_of_the_response_are_not_echoed(self):
        env = FetchEnv(self)
        env.fake.add(URL_PAGE, result(URL_PAGE, 404, {"Content-Type": "text/html", "Retry-After": "SECRETHEADER"},
                                      b"SECRETBODY", reason="SECRETREASON"))
        env.deliver(request(M1, URL_PAGE))
        env.settle()
        raw = env.outbox()[0][1]
        for text in (b"SECRETHEADER", b"SECRETBODY", b"SECRETREASON"):
            self.assertNotIn(text, raw)

    def test_many_hosts_in_one_request(self):
        env = FetchEnv(self)
        urls = [f"https://h{n:02d}.example.org/" for n in range(32)]
        for url in urls:
            env.fake.add(url, result(url, 200, {"Content-Type": "text/plain"}, b"ok\n"))
        env.deliver(request(M1, *urls))
        env.settle()
        self.assertEqual(len(env.tasks()), 0)
        self.assertEqual(sorted(env.fake.urls()), urls)
        self.assertEqual(len(env.outbox()), 32)


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

class LoggingTests(unittest.TestCase):
    def test_events_and_privacy(self):
        url = "https://www.example.org/SECRETPATH/x?SECRETQUERY=1"
        env = FetchEnv(self)
        env.fake.add(url, "page.http")
        with self.assertLogs("federated_cms.robot", level="DEBUG") as logs:
            env.deliver(request(M1, url))
            env.run()
            env.worker().run_once()
            env.run()
        events = log_events(logs)
        self.assertEqual(matching(events, "item", "mid=" + M1, "outcome=waiting"), ["INFO"])
        self.assertEqual(matching(events, "fetch", f"host={HOST}", "outcome=cached", "status=200", "attempts=1"),
                         ["INFO"])
        self.assertEqual(matching(events, "item", "mid=" + M1, "outcome=done", "source=fresh"), ["INFO"])
        output = "\n".join(logs.output)
        for text in ("SECRET", "q=0.9", "Field Day", "url|", "/x"):
            self.assertNotIn(text, output)

    def test_failure_events(self):
        env = FetchEnv(self)
        env.fake.add(URL_PAGE, fetch_module.FetchTimeoutError("SECRET-MESSAGE"), "unavailable.http",
                     fetch_module.FetchAddressError("SECRET-MESSAGE"))
        with self.assertLogs("federated_cms.robot", level="DEBUG") as logs:
            env.deliver(request(M1, URL_PAGE))
            env.run()
            worker = env.worker()
            worker.run_once()
            env.clock.advance(60)
            worker.run_once()
            env.clock.advance(120)
            worker.run_once()
        events = log_events(logs)
        self.assertEqual(matching(events, "fetch", f"host={HOST}", "outcome=retry", "error_class=FetchTimeoutError",
                                  "attempts=1"), ["INFO"])
        self.assertEqual(matching(events, "fetch", "outcome=retry", "error_class=http_503", "status=503",
                                  "attempts=2"), ["INFO"])
        self.assertEqual(matching(events, "fetch", "outcome=failed", "error_class=FetchAddressError", "attempts=3"),
                         ["INFO"])
        self.assertNotIn("SECRET", "\n".join(logs.output))


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

class CommandLineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.database = self.root / "lab.sqlite"
        self.store = SQLiteStore(self.database)
        CMSCore(self.store).lab_mailbox()

    def call(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = robot_module.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_once_answers_a_url_item(self):
        fake = FakeFetch().add(URL_PAGE, "page.http")
        raw = request("CLI1", URL_PAGE)
        mailbox_call(self.store, "N0CALL", "store_message", "CLI1", raw, "in")
        with patch("federated_cms.fetch.fetch", fake):
            code, _, _ = self.call(["run", "--config", str(BASIC), "--database", str(self.database), "--once"])
        self.assertEqual(code, 0)
        self.assertEqual(len(fake.calls), 1)
        pending = mailbox_call(self.store, "N0CALL", "pending")
        self.assertEqual([subject_of(raw) for _, raw in pending], ["INQUIRY - " + URL_PAGE])

    def prefetch_config(self, minutes=60):
        path = copy_basic(self.root / "prefetch", f"prefetch_minutes = {minutes}")
        with open(path.parent / "catalog.tsv", "a", encoding="ascii", newline="\n") as handle:
            handle.write(ZONE_ROW)
        return path

    def test_once_prefetches_catalog_entries(self):
        fake = FakeFetch().add(URL_ZONE, "zone-forecast.http")
        with patch("federated_cms.fetch.fetch", fake):
            code, _, _ = self.call(["run", "--config", str(self.prefetch_config()), "--database",
                                    str(self.database), "--once"])
        self.assertEqual((code, fake.urls()), (0, [URL_ZONE]))
        with contextlib.closing(sqlite3.connect(self.database)) as con:
            self.assertEqual(con.execute("SELECT url FROM fetch_cache").fetchall(), [(URL_ZONE,)])
            self.assertEqual(con.execute("SELECT count(*) FROM robot_replies").fetchone(), (0,))

    def test_loop_workers_get_the_prefetch_schedule(self):
        path = self.prefetch_config(30)
        built = []
        self_test = self

        class Worker:
            def __init__(self, *args, **kwargs):
                self_test.assertNotIn("fetch", kwargs)  # the real fetch, looked up at each call
                self_test.assertNotIn("network", kwargs)
                built.append(kwargs.get("scheduled"))

            def run_until_idle(self, *args, **kwargs):
                return 0
        with patch.object(robot_module, "FetchWorker", Worker), \
                patch("federated_cms.robot.time.sleep", side_effect=KeyboardInterrupt):
            code, _, _ = self.call(["run", "--config", str(path), "--database", str(self.database)])
        self.assertEqual(code, 0)
        expected = ((robot_module.url_spec(URL_ZONE), timedelta(minutes=30)),)
        self.assertEqual([tuple(s) for s in built], [expected] * 4)

    def test_sigterm_takes_the_interrupt_path(self):
        installed = []

        def fake_signal(signum, handler):
            installed.append((signum, handler))
            return "previous-handler"

        def sleep(seconds):
            installed[0][1](signal.SIGTERM, None)  # SIGTERM arrives while the main loop sleeps
        joined = []
        with patch("federated_cms.robot.signal.signal", side_effect=fake_signal), \
                patch("federated_cms.robot.FetchWorker.run_until_idle", autospec=True, return_value=0), \
                patch("federated_cms.robot.time.sleep", side_effect=sleep):
            code, _, _ = self.call(["run", "--config", str(BASIC), "--database", str(self.database)])
            joined = [t.name for t in threading.enumerate() if t.name.startswith("fcms-fetch-")]
        self.assertEqual((code, joined), (0, []))
        self.assertEqual([signum for signum, _ in installed], [signal.SIGTERM] * 3)
        self.assertEqual(installed[1][1], signal.SIG_IGN)  # a second SIGTERM while threads finish
        self.assertEqual(installed[2][1], "previous-handler")  # restored before returning
        with self.assertRaises(KeyboardInterrupt):
            installed[0][1](signal.SIGTERM, None)

    def test_once_installs_no_signal_handler(self):
        with patch("federated_cms.robot.signal.signal") as installed, \
                patch("federated_cms.fetch.fetch", FakeFetch()):
            code, _, _ = self.call(["run", "--config", str(BASIC), "--database", str(self.database), "--once"])
        self.assertEqual((code, installed.call_count), (0, 0))

    def test_fetch_threads_stop_between_passes(self):
        stops = []
        real_event = threading.Event

        class RecordingEvent(real_event):
            def __init__(self):
                super().__init__()
                if sys._getframe(1).f_globals.get("__name__") == "federated_cms.robot":
                    stops.append(self)  # the stop event, not threading's own events
        lock = threading.Lock()
        after_stop = collections.Counter()
        arguments = set()

        def busy(worker, *args, **kwargs):
            with lock:
                arguments.add((args, tuple(sorted(kwargs.items()))))
                if any(event.is_set() for event in stops):
                    name = threading.current_thread().name
                    after_stop[name] += 1
                    if after_stop[name] > 50:
                        return 0  # lets a thread that ignores stop reach stop.wait, so the test ends
            return 1  # always a full step: there may be more work
        with patch("federated_cms.robot.threading.Event", RecordingEvent), \
                patch("federated_cms.robot.FetchWorker.run_until_idle", autospec=True, side_effect=busy), \
                patch("federated_cms.robot.signal.signal", return_value=None), \
                patch("federated_cms.robot.time.sleep", side_effect=KeyboardInterrupt):
            code, _, _ = self.call(["run", "--config", str(BASIC), "--database", str(self.database)])
        self.assertEqual(code, 0)
        self.assertEqual(len(stops), 1)
        self.assertEqual(arguments, {((), (("max_steps", 1),))})
        self.assertLessEqual(max(after_stop.values(), default=0), 1)  # at most the step already started

    def test_once_reports_a_failing_fetch_pass(self):
        with patch("federated_cms.robot.FetchWorker.run_until_idle", side_effect=ValueError("secret-detail")):
            with self.assertLogs("federated_cms.robot", level="ERROR") as logs:
                code, _, _ = self.call(["run", "--config", str(BASIC), "--database", str(self.database), "--once"])
        self.assertEqual(code, 1)
        self.assertEqual(matching(log_events(logs), "run_error", "error_class=ValueError"), ["ERROR"])
        self.assertNotIn("secret-detail", "\n".join(logs.output))

    def test_loop_starts_and_joins_fetch_threads(self):
        seen = []
        lock = threading.Lock()

        def record(worker, *args, **kwargs):
            with lock:
                seen.append((threading.current_thread().name, threading.current_thread().daemon))
            return 0
        with patch("federated_cms.robot.FetchWorker.run_until_idle", autospec=True, side_effect=record), \
                patch("federated_cms.robot.time.sleep", side_effect=KeyboardInterrupt) as sleep:
            code, _, _ = self.call(["run", "--config", str(BASIC), "--database", str(self.database)])
        self.assertEqual(code, 0)
        self.assertEqual(sorted(set(seen)), [(f"fcms-fetch-{n}", True) for n in range(1, 5)])
        self.assertEqual([call.args for call in sleep.call_args_list], [(1,)])
        self.assertFalse([t for t in threading.enumerate() if t.name.startswith("fcms-fetch-")])

    def test_fetch_thread_errors_are_logged(self):
        with patch("federated_cms.robot.FetchWorker.run_until_idle", side_effect=ValueError("secret-detail")), \
                patch("federated_cms.robot.time.sleep", side_effect=KeyboardInterrupt):
            with self.assertLogs("federated_cms.robot", level="ERROR") as logs:
                code, _, _ = self.call(["run", "--config", str(BASIC), "--database", str(self.database)])
        self.assertEqual(code, 0)
        # Each thread runs at least one pass; a slow main thread may allow more.
        self.assertEqual({r.threadName for r in logs.records if r.getMessage().startswith("event=run_error ")
                          and "error_class=ValueError" in r.getMessage().split()},
                         {f"fcms-fetch-{n}" for n in range(1, 5)})
        self.assertNotIn("secret-detail", "\n".join(logs.output))

    def test_no_fetch_threads_without_a_contact(self):
        path = self.root / "robot.toml"
        path.write_text('[node]\nname = "N1TEST-10"\n[robot]\nurl_items = false\n', encoding="ascii")
        with patch("federated_cms.robot.FetchWorker.run_until_idle", side_effect=AssertionError("no worker")) as run, \
                patch("federated_cms.robot.time.sleep", side_effect=KeyboardInterrupt):
            code, _, _ = self.call(["run", "--config", str(path), "--database", str(self.database)])
            self.assertEqual(self.call(["run", "--config", str(path), "--database", str(self.database), "--once"])[0], 0)
        self.assertEqual(code, 0)
        self.assertEqual(run.call_count, 0)


if __name__ == "__main__":
    unittest.main()
