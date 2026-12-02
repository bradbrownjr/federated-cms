"""Contract tests for the INQUIRY robot, slice 3: the fetch worker, the cache rules and the janitor.

See docs/INQUIRY-ROBOT-SLICE3.md. Expected values are written from that
contract, not taken from an implementation. Do not change these tests to
make an implementation pass.

Concurrency is tested without threads or sleeps: a fake `fetch` runs a
second worker while the first one's fetch is "in flight", so the claim
rules are checked against a live lease.
"""
from __future__ import annotations

import dataclasses
import importlib.metadata
import re
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from federated_cms import SQLiteStore
from federated_cms import fetch as fetch_module
from federated_cms import robot as robot_module
from federated_cms.fetch import FetchURLError
from federated_cms.robot_config import load_config
from tests.robot_fetch_helpers import (
    ACCEPT, FakeFetch, FetchEnv, env_with, key_for, log_events, matching, result, stamp, ua_ok,
)
from tests.robot_helpers import BASIC, T0, Crash, copy_basic, message, subject_of

M1, M2 = "REQ000000001", "REQ000000002"
MICRO = timedelta(microseconds=1)
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
PAGE = "https://www.example.org/page.html"
OTHER = "https://www.example.org/a.txt"  # same host as PAGE; its key sorts first


def request(mid, *lines, **kwargs):
    return message(mid, "".join(line + "\r\n" for line in lines), **kwargs)


def ok(url, body=b"ok\n"):
    return result(url, 200, {"Content-Type": "text/plain"}, body)


def insert_task(env, url, *, reason="demand", next_attempt=T0, created=T0, attempts=0, host=None):
    host = host or re.match(r"https?://([^/:]+)", url).group(1)
    with env.db() as con:
        con.execute("INSERT INTO fetch_tasks (key, service, url, accept, max_bytes, host, freshness, max_stale, reason, "
                    "attempts, next_attempt_at, created_at) VALUES (?, 'url', ?, ?, 2000000, ?, 3600, 86400, ?, ?, ?, ?)",
                    (key_for(url), url, ACCEPT, host, reason, attempts, stamp(next_attempt), stamp(created)))


def waiting_env(testcase, *urls, toml=""):
    """URL items dispatched and waiting, one demand task per key."""
    env = env_with(testcase, toml) if toml else FetchEnv(testcase)
    env.deliver(request(M1, *urls))
    env.run()
    return env


def recorder():
    seen = []
    return seen, seen.append


# ---------------------------------------------------------------------------
# Pure functions
# ---------------------------------------------------------------------------

class NormalizeUrlTests(unittest.TestCase):
    def test_normalised(self):
        cases = [
            ("HTTPS://WWW.Example.ORG:443/a?b=1#c", "https://www.example.org/a?b=1"),
            ("http://example.org", "http://example.org/"),
            ("http://example.org:80/x?", "http://example.org/x"),
            ("http://example.org:443/x", "http://example.org:443/x"),
            ("https://[2001:DB8::1]/", "https://[2001:db8::1]/"),
            ("https://example.org/A%20b/%7e", "https://example.org/A%20b/%7e"),
            ("http://10.0.0.1/", "http://10.0.0.1/"),
        ]
        for url, expected in cases:
            with self.subTest(url=url):
                self.assertEqual(fetch_module.normalize_url(url), expected)

    def test_refused(self):
        for url in ("", "ftp://example.org/", "https://localhost/", "http://example.org:8080/", "https://a b.org/",
                    "https://user@example.org/", "http://127.1/", "https://example/", "https://x.local/",
                    "https://example.org/é", "https://[fe80::1%25eth0]/", "http://example.org./",
                    "https://Example.ORG../", None, b"http://example.org/", 5):
            with self.subTest(url=url):
                with self.assertRaises(FetchURLError) as caught:
                    fetch_module.normalize_url(url)
                self.assertIsNone(caught.exception.url)

    def test_ports(self):
        self.assertEqual(fetch_module.normalize_url("http://example.org:8080/", ports=(8080,)),
                         "http://example.org:8080/")
        self.assertEqual(fetch_module.normalize_url("http://example.org:8080/", ports=iter([8080])),
                         "http://example.org:8080/")
        with self.assertRaises(FetchURLError):
            fetch_module.normalize_url("http://example.org/", ports=(8080,))


class SpecTests(unittest.TestCase):
    def test_url_spec(self):
        spec = robot_module.url_spec("HTTPS://WWW.Example.org/a#b")
        self.assertEqual(spec, robot_module.FetchSpec(
            key="url|" + ACCEPT + "|https://www.example.org/a", url="https://www.example.org/a", accept=ACCEPT,
            max_bytes=500_000, freshness=timedelta(hours=1), max_stale=timedelta(hours=24)))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            spec.url = "x"
        with self.assertRaises(FetchURLError):
            robot_module.url_spec("https://localhost/")

    def test_user_agent(self):
        config = load_config(BASIC)
        self.assertTrue(ua_ok(robot_module.user_agent(config)))
        with patch("importlib.metadata.version", return_value="9.9"):
            self.assertEqual(robot_module.user_agent(config), "federated-cms/9.9 (N1TEST-10; sysop@example.org)")
        with patch("importlib.metadata.version", side_effect=importlib.metadata.PackageNotFoundError("x")):
            self.assertEqual(robot_module.user_agent(config), "federated-cms/unknown (N1TEST-10; sysop@example.org)")
        with self.assertRaises(ValueError):
            robot_module.user_agent(dataclasses.replace(config, contact=None))

    def test_user_agent_is_accepted_by_the_fetcher(self):
        # A contact URL is a contact too; the fetcher's argument check must pass before any network use.
        config = dataclasses.replace(load_config(BASIC), contact="https://example.org/sysop")
        with self.assertRaises(fetch_module.FetchURLError):  # URL check comes after the argument check
            fetch_module.fetch("ftp://x/", user_agent=robot_module.user_agent(config), accept=ACCEPT)

    def test_backoff(self):
        self.assertEqual([robot_module.backoff(n) for n in range(1, 8)],
                         [timedelta(minutes=m) for m in (1, 2, 4, 8, 16, 30, 30)])
        self.assertEqual(robot_module.backoff(1000), timedelta(minutes=30))
        for bad in (0, -1):
            with self.assertRaises(ValueError):
                robot_module.backoff(bad)

    def test_retry_after(self):
        now = T0
        cases = [
            (None, None), ("120", timedelta(seconds=120)), (" 120\t", timedelta(seconds=120)), ("0", timedelta(0)),
            ("9999999999", timedelta(seconds=9_999_999_999)), ("99999999999", None), ("-5", None), ("1.5", None),
            ("", None), ("abc", None), ("１２０", None), ("12 0", None),
            ("+60", None), ("1_0", None), ("0x10", None),
            ("Wed, 25 Nov 2026 05:03:00 GMT", timedelta(minutes=30)),
            ("Wed, 25 Nov 2026 05:03:00", timedelta(minutes=30)),
            ("Wed, 25 Nov 2026 04:00:00 GMT", timedelta(0)),
            ("Wed, 32 Nov 2026 05:03:00 GMT", None), ("Wed, 25 Nov 2026 05:03:00 +0100", timedelta(0)),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(robot_module.retry_after(value, now), expected)


# ---------------------------------------------------------------------------
# The worker: construction, claims and results
# ---------------------------------------------------------------------------

class WorkerInitTests(unittest.TestCase):
    def test_contact_required(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "robot.toml"
            path.write_text('[node]\nname = "N1TEST-10"\n[robot]\nurl_items = false\n', encoding="ascii")
            config = load_config(path)
        with self.assertRaises(ValueError):
            robot_module.FetchWorker(SQLiteStore(":memory:"), config, clock=lambda: T0)

    def test_scheduled_is_checked(self):
        config = load_config(BASIC)
        spec = robot_module.url_spec("https://feeds.example.org/a.txt")
        for scheduled in ([(spec, timedelta(seconds=59))], [(spec,)], [("x", MINUTE)], [(spec, 60)],
                          [(spec, MINUTE, 1)]):
            with self.subTest(scheduled=scheduled):
                with self.assertRaises(ValueError):
                    robot_module.FetchWorker(SQLiteStore(":memory:"), config, clock=lambda: T0, scheduled=scheduled)
        robot_module.FetchWorker(SQLiteStore(":memory:"), config, clock=lambda: T0, scheduled=[(spec, MINUTE)])

    def test_init_does_not_touch_the_database(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStore(Path(directory) / "missing" / "x.sqlite")
            robot_module.FetchWorker(store, load_config(BASIC), clock=lambda: T0)
            self.assertFalse((Path(directory) / "missing").exists())

    def test_idle(self):
        env = FetchEnv(self)
        seen, fault = recorder()
        self.assertFalse(env.worker(fault=fault).run_once())
        self.assertEqual(seen, ["fetch_claim.before"])
        self.assertEqual(env.worker().run_until_idle(), 0)


class ClaimTests(unittest.TestCase):
    def test_claim_and_points(self):
        env = waiting_env(self, PAGE)
        observed = {}

        def during(url, kwargs):
            observed["task"] = dict(env.tasks()[0])
            observed["log"] = [tuple(r) for r in env.fetch_log()]
            return ok(url)
        env.fake.add(PAGE, during)
        env.clock.advance(7)
        seen, fault = recorder()
        self.assertTrue(env.worker(fault=fault).run_once())
        self.assertEqual(seen, ["fetch_claim.before", "fetch_claim.inside", "fetch_claim.after",
                                "fetch_result.before", "fetch_result.inside", "fetch_result.after"])
        task = observed["task"]
        self.assertEqual((task["attempts"], task["lease_until"]), (1, "2026-11-25T04:35:07.000000Z"))
        self.assertTrue(re.fullmatch(r"[0-9a-f]{32}", task["lease_token"]))
        self.assertEqual(observed["log"], [("2026-11-25T04:33:07.000000Z", "www.example.org")])

    def test_exact_fetch_arguments(self):
        env = env_with(self, '[robot]\ndeny_networks = ["192.0.2.0/24", "2001:db8::/32"]')
        env.deliver(request(M1, PAGE))
        env.run()
        env.fake.add(PAGE, ok(PAGE))
        env.worker().run_once()
        (url, kwargs), = env.fake.calls
        self.assertEqual(url, PAGE)
        self.assertEqual(sorted(kwargs), ["accept", "deny_networks", "max_bytes", "user_agent"])
        self.assertEqual(tuple(kwargs["deny_networks"]), ("192.0.2.0/24", "2001:db8::/32"))
        self.assertEqual((kwargs["accept"], kwargs["max_bytes"]), (ACCEPT, 500_000))
        self.assertTrue(ua_ok(kwargs["user_agent"]))

    def test_task_columns_are_used(self):
        env = FetchEnv(self)
        with env.db() as con:
            con.execute("INSERT INTO fetch_tasks (key, service, url, accept, max_bytes, host, freshness, max_stale, "
                        "reason, next_attempt_at, created_at) VALUES ('svc|text/csv|https://data.example.org/x', "
                        "'svc', 'https://data.example.org/x', 'text/csv', 1234, 'data.example.org', 60, 600, "
                        "'schedule', ?, ?)", (stamp(T0), stamp(T0)))
        env.fake.add("https://data.example.org/x", ok("https://data.example.org/x", b"a,b\n"))
        env.worker().run_once()
        self.assertEqual(env.fake.calls[0][1]["accept"], "text/csv")
        self.assertEqual(env.fake.calls[0][1]["max_bytes"], 1234)
        cache = env.cache()[0]
        self.assertEqual((cache["key"], cache["service"], cache["url"], cache["fresh_until"], cache["stale_until"],
                          cache["bytes"]),
                         ("svc|text/csv|https://data.example.org/x", "svc", "https://data.example.org/x",
                          "2026-11-25T04:34:00.000000Z", "2026-11-25T04:43:00.000000Z", 4))

    def test_order(self):
        env = FetchEnv(self)
        insert_task(env, "https://s1.example.org/", reason="schedule", next_attempt=T0 - HOUR, created=T0 - HOUR)
        insert_task(env, "https://d3.example.org/", next_attempt=T0, created=T0 - HOUR)
        insert_task(env, "https://d2.example.org/", next_attempt=T0 - MINUTE, created=T0)
        insert_task(env, "https://d4.example.org/", next_attempt=T0, created=T0)
        insert_task(env, "https://d1.example.org/", next_attempt=T0, created=T0)  # same times as d4: key order
        insert_task(env, "https://later.example.org/", next_attempt=T0 + MICRO)
        for url in ("https://s1.example.org/", "https://d1.example.org/", "https://d2.example.org/",
                    "https://d3.example.org/", "https://d4.example.org/", "https://later.example.org/"):
            env.fake.add(url, ok(url))
        self.assertEqual(env.worker().run_until_idle(), 5)
        self.assertEqual(env.fake.urls(), ["https://d2.example.org/", "https://d3.example.org/",
                                           "https://d1.example.org/", "https://d4.example.org/",
                                           "https://s1.example.org/"])
        env.clock.advance(0.000001)
        self.assertTrue(env.worker().run_once())

    def test_cache_upsert_replaces_every_column(self):
        env = waiting_env(self, PAGE)
        env.fake.add(PAGE, result(PAGE, 200, {"Content-Type": "text/plain"}, b"one\n"),
                     result(PAGE, 200, {"Content-Type": "text/html; charset=utf-8"}, b"<p>two</p>"))
        env.worker().run_once()
        with env.db() as con:
            con.execute("UPDATE fetch_cache SET last_error='x', last_error_at='y'")
        env.clock.advance(7200)
        env.deliver(request(M2, PAGE))
        env.run()
        env.worker().run_once()
        cache = env.cache()[0]
        self.assertEqual((cache["status"], cache["content_type"], bytes(cache["content"]), cache["bytes"],
                          cache["fetched_at"], cache["fresh_until"], cache["stale_until"], cache["last_used_at"],
                          cache["last_error"], cache["last_error_at"]),
                         (200, "text/html; charset=utf-8", b"<p>two</p>", 10, "2026-11-25T06:33:00.000000Z",
                          "2026-11-25T07:33:00.000000Z", "2026-11-26T06:33:00.000000Z", "2026-11-25T06:33:00.000000Z",
                          None, None))

    def refresh(self, second):
        env = waiting_env(self, PAGE)
        env.fake.add(PAGE, result(PAGE, 200, {"Content-Type": "text/plain"}, b"one\n"), second)
        env.worker().run_once()
        env.settle()
        env.clock.advance(7200)
        env.deliver(request(M2, PAGE))
        env.run()
        self.assertTrue(env.worker().run_once())
        return env

    def test_404_and_410_replace_a_kept_copy(self):
        for status in (404, 410):
            with self.subTest(status=status):
                env = self.refresh(result(PAGE, status, {"Content-Type": "text/html"}, b"<p>gone</p>"))
                cache = env.cache()[0]
                self.assertEqual((cache["status"], cache["content_type"], bytes(cache["content"]), cache["bytes"],
                                  cache["fetched_at"], cache["last_error"]),
                                 (status, "text/html", b"", 0, "2026-11-25T06:33:00.000000Z", None))
                self.assertEqual(env.tasks(), [])

    def test_other_statuses_keep_a_kept_copy(self):
        for status in (403, 401, 400, 451, 418, 301, 204):
            with self.subTest(status=status):
                env = self.refresh(result(PAGE, status, {"Content-Type": "text/html"}, b"<p>no</p>"))
                cache = env.cache()[0]
                if status == 204:  # 2xx replaces
                    self.assertEqual((cache["status"], cache["last_error"]), (204, None))
                    continue
                self.assertEqual((cache["status"], bytes(cache["content"]), cache["fetched_at"], cache["last_error"],
                                  cache["last_error_at"]),
                                 (200, b"one\n", "2026-11-25T04:33:00.000000Z", f"http_{status}",
                                  "2026-11-25T06:33:00.000000Z"))
                self.assertEqual(env.items(M2)[0]["state"], "ready")  # woken: the copy is usable
                self.assertEqual([w["error"] for w in env.waits()], [f"http_{status}"])
                self.assertEqual(env.tasks(), [])  # a demand task nobody waits for
                host = env.hosts()[0]
                self.assertEqual((host["consecutive_failures"], host["last_error"]), (0, f"http_{status}"))

    def test_without_a_kept_copy_any_status_is_cached(self):
        for status, stored in ((403, (403, b"", 0)), (301, (301, b"", 0))):
            with self.subTest(status=status):
                env = waiting_env(self, PAGE)
                env.fake.add(PAGE, result(PAGE, status, {"Content-Type": "text/html"}, b"<p>no</p>"))
                env.worker().run_once()
                cache = env.cache()[0]
                self.assertEqual((cache["status"], bytes(cache["content"]), cache["bytes"]), stored)
        # An expired 2xx copy is not kept.
        env = waiting_env(self, PAGE)
        env.fake.add(PAGE, ok(PAGE), result(PAGE, 403, {}, b""))
        env.worker().run_once()
        env.settle()
        env.clock.advance(24 * 3600)
        env.deliver(request(M2, PAGE))
        env.run()
        env.worker().run_once()
        self.assertEqual(env.cache()[0]["status"], 403)

    def test_only_2xx_text_bodies_are_stored(self):
        cases = [("image/gif", 200, b"GIF89a", b""), ("application/pdf", 200, b"%PDF", b""),
                 ("text/plain", 200, b"t\n", b"t\n"), (None, 200, b"n\n", b"n\n"),
                 ("application/xhtml+xml", 200, b"<p/>", b"<p/>"), ("text/html", 404, b"<p>x</p>", b"")]
        for content_type, status, body, stored in cases:
            with self.subTest(content_type=content_type, status=status):
                env = waiting_env(self, PAGE)
                headers = {} if content_type is None else {"Content-Type": content_type}
                env.fake.add(PAGE, result(PAGE, status, headers, body))
                env.worker().run_once()
                cache = env.cache()[0]
                self.assertEqual((cache["status"], cache["content_type"], bytes(cache["content"]), cache["bytes"]),
                                 (status, content_type, stored, len(stored)))

    def test_ipv6_host_is_stored_without_brackets(self):
        url = "https://[2001:DB8::1]/x"
        env = waiting_env(self, url)
        self.assertEqual([(t["url"], t["host"]) for t in env.tasks()], [("https://[2001:db8::1]/x", "2001:db8::1")])
        env.fake.add("https://[2001:db8::1]/x", fetch_module.FetchConnectError("x"))
        env.worker().run_once()
        self.assertEqual([(h["host"], r["host"]) for h, r in zip(env.hosts(), env.fetch_log())],
                         [("2001:db8::1", "2001:db8::1")])


class CacheCapTests(unittest.TestCase):
    """The cap is applied in the result transaction, not only by the janitor."""

    LATER = "https://z.example.org/1"  # its key sorts after PAGE's, so PAGE is claimed first

    def env(self):
        env = waiting_env(self, PAGE, self.LATER, toml="[robot]\ncache_max_bytes = 2_000_000")
        add_cache(env, "https://a.example.org/", used=T0 - 2 * MINUTE, size=1_000_000)
        add_cache(env, "https://b.example.org/", used=T0 - MINUTE, size=900_000)
        return env

    def test_exactly_the_cap_stays_then_the_oldest_goes(self):
        env = self.env()
        env.fake.add(PAGE, ok(PAGE, b"p" * 100_000)).add(self.LATER, ok(self.LATER, b"z"))
        worker = env.worker()
        self.assertTrue(worker.run_once())  # 2,000,000 bytes: at the cap, nothing evicted
        self.assertEqual(sorted(c["url"] for c in env.cache()), ["https://a.example.org/", "https://b.example.org/",
                                                                PAGE])
        self.assertTrue(worker.run_once())  # one byte over: the least recently used row goes
        self.assertEqual(sorted(c["url"] for c in env.cache()), ["https://b.example.org/", PAGE, self.LATER])
        self.assertEqual(sum(c["bytes"] for c in env.cache()), 1_000_001)

    def test_the_new_row_is_never_evicted(self):
        env = self.env()
        with env.db() as con:  # both old rows look more recently used than the new one
            con.execute("UPDATE fetch_cache SET last_used_at = ?", (stamp(T0 + HOUR),))
            con.execute("UPDATE fetch_cache SET bytes = 1_000_000, content = ?", (b"y" * 1_000_000,))
        env.fake.add(PAGE, ok(PAGE, b"p" * 100))
        env.worker().run_once()
        self.assertEqual(sorted(c["url"] for c in env.cache()), ["https://b.example.org/", PAGE])

    def test_non_text_results_take_no_space(self):
        env = self.env()
        with env.db() as con:
            con.execute("UPDATE fetch_cache SET bytes = 1_000_000, content = ?", (b"y" * 1_000_000,))
        env.fake.add(PAGE, result(PAGE, 200, {"Content-Type": "image/gif"}, b"G" * 100_000))
        env.worker().run_once()
        self.assertEqual(len(env.cache()), 3)  # 2,000,000 bytes plus an empty image row
        self.assertEqual([(c["content_type"], c["bytes"]) for c in env.cache() if c["url"] == PAGE],
                         [("image/gif", 0)])


# ---------------------------------------------------------------------------
# Concurrency: per host, overall, leases
# ---------------------------------------------------------------------------

class ConcurrencyTests(unittest.TestCase):
    def test_one_fetch_at_a_time_per_host(self):
        a1, a2, b1 = "https://a.example.org/1", "https://a.example.org/2", "https://b.example.org/1"
        env = waiting_env(self, a1, a2, b1)
        inner = {}

        def during_a1(url, kwargs):
            inner["second"] = env.worker().run_once()   # a.example.org is busy: takes b1
            inner["third"] = env.worker().run_once()    # a2 waits for a1; nothing else
            return ok(url)
        env.fake.add(a1, during_a1).add(a2, ok(a2)).add(b1, ok(b1))
        self.assertTrue(env.worker().run_once())
        self.assertEqual(inner, {"second": True, "third": False})
        self.assertEqual(env.fake.urls(), [a1, b1])
        self.assertTrue(env.worker().run_once())
        self.assertEqual(env.fake.urls(), [a1, b1, a2])

    def test_hosts_differ_by_name_not_port_or_scheme(self):
        a, b = "http://a.example.org/x", "https://a.example.org/y"
        env = waiting_env(self, a, b)
        inner = {}

        def during(url, kwargs):
            inner["other"] = env.worker().run_once()
            return ok(url)
        env.fake.add(a, during).add(b, ok(b))
        env.worker().run_once()
        self.assertEqual(inner, {"other": False})

    def test_at_most_four_fetches(self):
        urls = [f"https://h{n}.example.org/" for n in range(1, 6)]
        env = waiting_env(self, *urls)
        results = []

        def nested(url, kwargs):
            results.append(env.worker().run_once())
            return ok(url)
        for url in urls[:4]:
            env.fake.add(url, nested)
        env.fake.add(urls[4], ok(urls[4]))
        self.assertTrue(env.worker().run_once())
        self.assertEqual(env.fake.urls(), urls[:4])
        self.assertEqual(results, [False, True, True, True])  # the fifth found four leases live
        self.assertTrue(env.worker().run_once())
        self.assertEqual(env.fake.urls(), urls)

    def test_expired_lease_is_taken_and_the_late_result_discarded(self):
        env = waiting_env(self, PAGE)
        inner = {}

        def slow(url, kwargs):
            env.clock.advance(121)
            inner["takeover"] = env.worker().run_once()
            return ok(url, b"late\n")
        env.fake.add(PAGE, slow, ok(PAGE, b"second\n"))
        with self.assertLogs("federated_cms.robot", level="INFO") as logs:
            self.assertTrue(env.worker().run_once())
        self.assertEqual(inner, {"takeover": True})
        self.assertEqual(len(env.fake.calls), 2)
        self.assertEqual([bytes(c["content"]) for c in env.cache()], [b"second\n"])
        self.assertEqual(env.tasks(), [])
        self.assertEqual(matching(log_events(logs), "fetch_stale", "host=www.example.org"), ["INFO"])
        self.assertEqual(len(matching(log_events(logs), "fetch", "outcome=cached")), 1)

    def test_lease_boundary(self):
        env = waiting_env(self, PAGE)
        inner = []

        def slow(url, kwargs):
            env.clock.advance(120)  # lease_until is exactly now: the lease has expired
            inner.append(env.worker().run_once())
            return ok(url)
        env.fake.add(PAGE, slow, ok(PAGE))
        env.worker().run_once()
        self.assertEqual(inner, [True])

    def test_lease_seconds_argument(self):
        env = waiting_env(self, PAGE)
        observed = []
        env.fake.add(PAGE, lambda url, kwargs: observed.append(env.tasks()[0]["lease_until"]) or ok(url))
        env.worker(lease_seconds=30).run_once()
        self.assertEqual(observed, ["2026-11-25T04:33:30.000000Z"])


# ---------------------------------------------------------------------------
# Node cap
# ---------------------------------------------------------------------------

class NodeCapTests(unittest.TestCase):
    def test_rolling_hour(self):
        urls = ["https://c1.example.org/", "https://c2.example.org/", "https://c3.example.org/"]
        env = env_with(self, "[limits]\nnode_fetches_per_hour = 2")
        env.deliver(request(M1, *urls))
        env.run()
        for url in urls:
            env.fake.add(url, ok(url))
        self.assertEqual(env.worker().run_until_idle(), 2)
        env.clock.now = T0 + timedelta(minutes=30)
        self.assertFalse(env.worker().run_once())
        env.clock.now = T0 + HOUR - MICRO
        self.assertFalse(env.worker().run_once())
        env.clock.now = T0 + HOUR
        self.assertTrue(env.worker().run_once())
        self.assertEqual(sorted(env.fake.urls()), urls)

    def test_failures_count(self):
        env = env_with(self, "[limits]\nnode_fetches_per_hour = 1")
        env.deliver(request(M1, "https://c1.example.org/", "https://c2.example.org/"))
        env.run()
        env.fake.add("https://c1.example.org/", fetch_module.FetchConnectError("x"))
        self.assertTrue(env.worker().run_once())
        env.clock.advance(120)
        self.assertFalse(env.worker().run_once())

    def test_cap_applies_to_scheduled_fetches(self):
        env = env_with(self, "[limits]\nnode_fetches_per_hour = 1")
        spec = robot_module.url_spec("https://feeds.example.org/a.txt")
        env.fake.add(spec.url, ok(spec.url))
        worker = env.worker(scheduled=[(spec, MINUTE)])
        self.assertTrue(worker.run_once())
        env.clock.advance(120)
        self.assertFalse(worker.run_once())
        self.assertEqual(len(env.tasks()), 1)


# ---------------------------------------------------------------------------
# Backoff, Retry-After, hosts down
# ---------------------------------------------------------------------------

class BackoffTests(unittest.TestCase):
    def test_backoff_and_host_down_progression(self):
        env = waiting_env(self, PAGE)
        env.fake.add(PAGE, fetch_module.FetchConnectError("down"))
        # One earlier host failure from another key of the same host, so the run spans two keys.
        with env.db() as con:
            con.execute("INSERT INTO fetch_hosts (host, consecutive_failures, last_attempt_at, failure_key, "
                        "failure_keys) VALUES ('www.example.org', 1, ?, 'other-key', 1)", (stamp(T0 - MINUTE),))
        expected = [  # minutes after T0: claim time, next attempt, task attempts, host failures, host down until
            (0, 1, 1, 2, None), (1, 3, 2, 3, 2), (3, 7, 3, 4, 5), (7, 15, 4, 5, 11), (15, 31, 5, 6, 23),
            (31, 61, 6, 7, 47), (61, 91, 7, 8, 91), (91, 121, 8, 9, 121)]
        for claim, next_at, attempts, failures, down in expected:
            with self.subTest(claim=claim):
                env.clock.now = T0 + claim * MINUTE
                self.assertTrue(env.worker().run_once())
                task, host = env.tasks()[0], env.hosts()[0]
                self.assertEqual(task["next_attempt_at"], stamp(T0 + next_at * MINUTE))
                self.assertEqual((task["attempts"], task["last_error"]), (attempts, "FetchConnectError"))
                self.assertEqual((host["consecutive_failures"], host["down_until"], host["failure_key"],
                                  host["failure_keys"]),
                                 (failures, None if down is None else stamp(T0 + down * MINUTE), "other-key", 2))
                env.clock.now = T0 + next_at * MINUTE - MICRO
                self.assertFalse(env.worker().run_once())

    def test_one_key_never_marks_its_host_down(self):
        for outcome, failures, code in ((fetch_module.FetchConnectError("x"), 4, "FetchConnectError"),
                                        (result(PAGE, 503, {}), 4, "http_503"),
                                        (result(PAGE, 500, {}), 0, "http_500")):
            with self.subTest(code=code):
                env = waiting_env(self, PAGE, OTHER)
                env.fake.add(PAGE, outcome).add(OTHER, ok(OTHER))
                with env.db() as con:  # OTHER is due after PAGE's fourth attempt, before its fifth (15 minutes)
                    con.execute("UPDATE fetch_tasks SET next_attempt_at = ? WHERE url = ?",
                                (stamp(T0 + 8 * MINUTE), OTHER))
                for claim in (0, 1, 3, 7):
                    env.clock.now = T0 + claim * MINUTE
                    self.assertTrue(env.worker().run_once())
                host = env.hosts()[0]
                self.assertEqual((host["consecutive_failures"], host["down_until"], host["last_error"]),
                                 (failures, None, code))
                self.assertEqual((host["failure_key"], host["failure_keys"]),
                                 (key_for(PAGE), 1) if failures else (None, 0))
                env.clock.now = T0 + 8 * MINUTE
                self.assertTrue(env.worker().run_once())  # the host is still claimable
                self.assertEqual(env.fake.urls()[-1], OTHER)

    def test_two_keys_mark_the_host_down(self):
        env = waiting_env(self, PAGE, OTHER)
        env.fake.add(PAGE, result(PAGE, 503, {})).add(OTHER, result(OTHER, 503, {}))
        worker = env.worker()
        self.assertEqual(worker.run_until_idle(), 2)  # OTHER (key order), then PAGE
        host = env.hosts()[0]
        self.assertEqual((host["consecutive_failures"], host["down_until"], host["failure_key"], host["failure_keys"]),
                         (2, None, key_for(OTHER), 2))
        env.clock.now = T0 + MINUTE
        self.assertTrue(worker.run_once())
        host = env.hosts()[0]
        self.assertEqual((host["consecutive_failures"], host["down_until"]), (3, stamp(T0 + 2 * MINUTE)))
        self.assertFalse(worker.run_once())  # the other task is due, but the host is down

    def test_which_retries_are_host_failures(self):
        counted = [fetch_module.FetchConnectError("x"), fetch_module.FetchTimeoutError("x"),
                   fetch_module.FetchTLSError("x"), result(PAGE, 502, {}), result(PAGE, 503, {}),
                   result(PAGE, 504, {})]
        not_counted = [fetch_module.FetchProtocolError("x"), OSError("x"), ValueError("x"), result(PAGE, 429, {}),
                       result(PAGE, 500, {}), result(PAGE, 501, {}), result(PAGE, 505, {}), result(PAGE, 599, {})]
        for outcomes, failures in ((counted, 1), (not_counted, 0)):
            for outcome in outcomes:
                with self.subTest(outcome=outcome if isinstance(outcome, Exception) else outcome.status):
                    env = waiting_env(self, PAGE)
                    env.fake.add(PAGE, outcome)
                    env.worker().run_once()
                    self.assertEqual((env.tasks()[0]["attempts"], env.hosts()[0]["consecutive_failures"]),
                                     (1, failures))

    def test_a_cached_result_clears_the_run(self):
        env = waiting_env(self, PAGE, OTHER)
        env.fake.add(OTHER, fetch_module.FetchConnectError("x")).add(PAGE, ok(PAGE))
        env.worker().run_until_idle()
        self.assertEqual(tuple(env.hosts()[0])[1:3] + tuple(env.hosts()[0])[6:], (0, None, None, 0))

    def test_host_down_blocks_other_tasks_of_the_host(self):
        a1, a2, b1 = "https://a.example.org/1", "https://a.example.org/2", "https://b.example.org/1"
        env = waiting_env(self, a1, a2, b1)
        env.fake.add(a1, fetch_module.FetchTimeoutError("x")).add(a2, fetch_module.FetchTimeoutError("x"), ok(a2))
        env.fake.add(b1, ok(b1))
        worker = env.worker()
        self.assertEqual(worker.run_until_idle(), 3)  # a1, a2 fail (2 failures), b1 cached
        env.clock.now = T0 + MINUTE
        self.assertTrue(worker.run_once())  # a1 again: third failure, a.example.org down for 1 minute
        host = [h for h in env.hosts() if h["host"] == "a.example.org"][0]
        self.assertEqual((host["consecutive_failures"], host["down_until"]), (3, stamp(T0 + 2 * MINUTE)))
        self.assertFalse(worker.run_once())  # a2 is due but its host is down
        env.clock.now = T0 + 2 * MINUTE - MICRO
        self.assertFalse(worker.run_once())
        env.clock.now = T0 + 2 * MINUTE
        self.assertTrue(worker.run_once())  # a2 succeeds
        host = [h for h in env.hosts() if h["host"] == "a.example.org"][0]
        self.assertEqual((host["consecutive_failures"], host["down_until"], host["last_success_at"],
                          host["last_error"]), (0, None, stamp(T0 + 2 * MINUTE), None))

    def test_permanent_errors_do_not_count_against_the_host(self):
        env = waiting_env(self, "https://a.example.org/1", "https://a.example.org/2")
        env.fake.add("https://a.example.org/1", fetch_module.FetchConnectError("x"))
        env.fake.add("https://a.example.org/2", fetch_module.FetchTooLargeError("x"))
        env.worker().run_until_idle()
        host = env.hosts()[0]
        self.assertEqual((host["consecutive_failures"], host["last_error"]), (1, "FetchTooLargeError"))

    def test_retry_after(self):
        cases = [
            ("unavailable.http", 1, timedelta(minutes=2), "http_503"),  # 503, Retry-After: 120
            ("busy.http", 1, timedelta(minutes=30), "http_429"),  # 429, an HTTP date 30 minutes ahead
            (result(PAGE, 503, {"Retry-After": "99999"}), 1, timedelta(minutes=60), "http_503"),
            (result(PAGE, 503, {"Retry-After": "30"}), 3, timedelta(minutes=4), "http_503"),
            (result(PAGE, 500, {"Retry-After": "garbage"}), 1, timedelta(minutes=1), "http_500"),
            (result(PAGE, 502, {}), 2, timedelta(minutes=2), "http_502"),
        ]
        for outcome, attempts, delay, code in cases:
            with self.subTest(code=code, attempts=attempts, delay=delay):
                env = waiting_env(self, PAGE)
                with env.db() as con:
                    con.execute("UPDATE fetch_tasks SET attempts = ?", (attempts - 1,))
                env.fake.add(PAGE, outcome)
                env.worker().run_once()
                task = env.tasks()[0]
                self.assertEqual((task["attempts"], task["next_attempt_at"], task["last_error"]),
                                 (attempts, stamp(T0 + delay), code))

    def test_retry_after_ignored_for_exceptions_and_cached_results(self):
        env = waiting_env(self, PAGE)
        env.fake.add(PAGE, fetch_module.FetchTimeoutError("x"))
        env.worker().run_once()
        self.assertEqual(env.tasks()[0]["next_attempt_at"], stamp(T0 + MINUTE))


# ---------------------------------------------------------------------------
# Task lifecycle
# ---------------------------------------------------------------------------

class TaskLifecycleTests(unittest.TestCase):
    def test_demand_task_without_waiters_is_dropped_after_a_failure(self):
        env = waiting_env(self, PAGE)
        env.fake.add(PAGE, fetch_module.FetchConnectError("x"))
        env.worker().run_once()
        env.clock.now = T0 + timedelta(hours=6)
        env.run()  # the item gives up at its deadline
        self.assertEqual(len(env.tasks()), 1)
        self.assertTrue(env.worker().run_once())
        self.assertEqual(env.tasks(), [])

    def test_demand_task_with_waiters_backs_off(self):
        env = waiting_env(self, PAGE)
        env.fake.add(PAGE, fetch_module.FetchConnectError("x"))
        env.worker().run_once()
        task = env.tasks()[0]
        self.assertEqual((task["lease_token"], task["lease_until"], task["reason"]), (None, None, "demand"))

    def test_scheduled_task_stays_after_any_failure(self):
        for error in (fetch_module.FetchConnectError("x"), fetch_module.FetchAddressError("x")):
            with self.subTest(error=type(error).__name__):
                env = FetchEnv(self)
                spec = robot_module.url_spec("https://feeds.example.org/a.txt")
                env.fake.add(spec.url, error)
                worker = env.worker(scheduled=[(spec, timedelta(minutes=10))])
                self.assertTrue(worker.run_once())
                task = env.tasks()[0]
                self.assertEqual((task["reason"], task["attempts"], task["next_attempt_at"], task["last_error"]),
                                 ("schedule", 1, stamp(T0 + MINUTE), type(error).__name__))
                env.clock.now = T0 + MINUTE
                self.assertTrue(worker.run_once())
                self.assertEqual(env.tasks()[0]["next_attempt_at"], stamp(T0 + 3 * MINUTE))

    def test_success_wakes_only_items_without_other_waits(self):
        env = waiting_env(self, PAGE)
        item = env.items(M1)[0]["id"]
        with env.db() as con:
            con.execute("INSERT INTO robot_item_waits (item_id, cache_key) VALUES (?, 'other|x|https://x.example.org/')",
                        (item,))
        env.fake.add(PAGE, ok(PAGE))
        env.worker().run_once()
        self.assertEqual(env.items(M1)[0]["state"], "waiting")
        self.assertEqual([w["cache_key"] for w in env.waits()], ["other|x|https://x.example.org/"])

    def test_failed_wakes_waiting_items_only(self):
        env = waiting_env(self, PAGE)
        with env.db() as con:
            con.execute("UPDATE robot_items SET state='processing', lease_token='t', lease_until=?",
                        (stamp(T0 + HOUR),))
        env.fake.add(PAGE, fetch_module.FetchAddressError("x"))
        env.worker().run_once()
        self.assertEqual(env.items(M1)[0]["state"], "processing")
        self.assertEqual([w["error"] for w in env.waits()], ["FetchAddressError"])


# ---------------------------------------------------------------------------
# Scheduled fetches
# ---------------------------------------------------------------------------

class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.env = FetchEnv(self)
        self.spec = robot_module.url_spec("https://feeds.example.org/a.txt")
        self.url = self.spec.url

    def test_due_rule(self):
        env = self.env
        env.fake.add(self.url, ok(self.url))
        worker = env.worker(scheduled=[(self.spec, timedelta(minutes=10))])
        with self.assertLogs("federated_cms.robot", level="INFO") as logs:
            self.assertTrue(worker.run_once())
        self.assertEqual(matching(log_events(logs), "schedule", "inserted=1"), ["INFO"])
        self.assertEqual(env.tasks(), [])
        self.assertEqual(env.cache()[0]["fetched_at"], stamp(T0))
        env.clock.now = T0 + timedelta(minutes=10) - MICRO
        self.assertFalse(worker.run_once())
        env.clock.now = T0 + timedelta(minutes=10)
        self.assertTrue(worker.run_once())
        self.assertEqual(len(env.fake.calls), 2)

    def test_inserted_task(self):
        env = self.env
        observed = []
        env.fake.add(self.url, lambda url, kwargs: observed.append(dict(env.tasks()[0])) or ok(url))
        env.worker(scheduled=[(self.spec, timedelta(minutes=10))]).run_once()
        task = observed[0]
        self.assertEqual({k: task[k] for k in ("key", "service", "url", "accept", "max_bytes", "host", "freshness",
                                                "max_stale", "reason", "attempts", "next_attempt_at", "created_at")},
                         {"key": self.spec.key, "service": "url", "url": self.url, "accept": ACCEPT,
                          "max_bytes": 500_000, "host": "feeds.example.org", "freshness": 3600, "max_stale": 86400,
                          "reason": "schedule", "attempts": 1, "next_attempt_at": stamp(T0), "created_at": stamp(T0)})

    def test_a_fresh_demand_fetch_delays_the_schedule(self):
        env = self.env
        env.fake.add(self.url, ok(self.url))
        env.deliver(request(M1, self.url))
        env.clock.now = T0 + timedelta(minutes=5)
        env.settle()
        worker = env.worker(scheduled=[(self.spec, timedelta(minutes=10))])
        env.clock.now = T0 + timedelta(minutes=14)
        self.assertFalse(worker.run_once())
        env.clock.now = T0 + timedelta(minutes=15)
        self.assertTrue(worker.run_once())

    def test_existing_task_is_not_duplicated(self):
        env = self.env
        env.fake.add(self.url, "unavailable.http")
        worker = env.worker(scheduled=[(self.spec, MINUTE)])
        worker.run_once()
        env.clock.now = T0 + timedelta(seconds=90)
        self.assertFalse(worker.run_once())
        self.assertEqual([(t["reason"], t["attempts"]) for t in env.tasks()], [("schedule", 1)])
        self.assertEqual(len(env.fake.calls), 1)

    def test_demand_takes_over_a_scheduled_task(self):
        env = self.env
        env.fake.add(self.url, "unavailable.http", ok(self.url))
        env.worker(scheduled=[(self.spec, MINUTE)]).run_once()
        env.deliver(request(M1, self.url))
        env.run()
        task = env.tasks()[0]
        self.assertEqual((task["reason"], task["attempts"], task["next_attempt_at"]),
                         ("demand", 1, stamp(T0 + 2 * MINUTE)))

    def test_demand_first(self):
        env = self.env
        env.fake.add(self.url, ok(self.url)).add(PAGE, ok(PAGE))
        env.deliver(request(M1, PAGE))
        env.clock.now = T0 + MINUTE
        env.run()
        self.assertTrue(env.worker(scheduled=[(self.spec, MINUTE)]).run_once())
        self.assertEqual(env.fake.urls(), [PAGE])

    def test_schedule_order_and_crash(self):
        env = self.env
        other = robot_module.url_spec("https://feeds.example.org/b.txt")
        fault_hit = []

        def fault(name):
            if name == "schedule.inside" and not fault_hit:
                fault_hit.append(name)
                raise Crash(name)
        with self.assertRaises(Crash):
            env.worker(fault=fault, scheduled=[(self.spec, MINUTE), (other, MINUTE)]).run_once()
        self.assertEqual(env.tasks(), [])
        seen, record = recorder()
        env.fake.add(self.url, ok(self.url)).add(other.url, ok(other.url))
        env.worker(fault=record, scheduled=[(self.spec, MINUTE), (other, MINUTE)]).run_until_idle()
        self.assertEqual(seen[0], "schedule.inside")
        self.assertEqual(env.fake.urls(), [self.url, other.url])  # equal times: key order


# ---------------------------------------------------------------------------
# Catalog prefetch
# ---------------------------------------------------------------------------

ZONE = "https://tgftp.nws.noaa.gov/data/forecasts/zone/me/mez023.txt"
FEED = "https://feeds.example.org/b.txt"
ZONE_ROW = f"ZONE_YORK\tWX_ME\turl:{ZONE}\tCoastal York zone forecast\n"
ZONE_DUP = "ZONE_DUP\tWX_ME\turl:https://TGFTP.nws.noaa.gov:443/data/forecasts/zone/me/mez023.txt#top\tSame\n"
FEED_ROW = f"FEED_B\tFEEDS\turl:{FEED}\tFeed B\n"


class PrefetchTests(unittest.TestCase):
    def env(self, minutes=30, rows=ZONE_ROW + ZONE_DUP + FEED_ROW, extra=""):
        # The basic fixture ends with its [catalog] table, so the first line belongs to it.
        return env_with(self, f"prefetch_minutes = {minutes}\n{extra}", rows)

    def load(self, minutes, rows):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = copy_basic(Path(temp.name), f"prefetch_minutes = {minutes}")
        with open(path.parent / "catalog.tsv", "a", encoding="ascii", newline="\n") as handle:
            handle.write(rows)
        return load_config(path)

    def worker(self, env, config=None):
        config = config or env.config
        return env.worker(config=config, scheduled=robot_module.prefetch_schedule(config))

    def test_schedule_from_config(self):
        self.assertEqual(robot_module.prefetch_schedule(self.env().config),
                         ((robot_module.url_spec(ZONE), timedelta(minutes=30)),
                          (robot_module.url_spec(FEED), timedelta(minutes=30))))  # ZONE_DUP shares ZONE's key
        self.assertEqual(robot_module.prefetch_schedule(self.env(minutes=0).config), ())
        self.assertEqual(robot_module.prefetch_schedule(self.load(15, "")), ())  # text entries only
        self.assertEqual(robot_module.prefetch_schedule(self.load(10080, FEED_ROW)),
                         ((robot_module.url_spec(FEED), timedelta(minutes=10080)),))

    def test_fetched_at_start_for_no_account(self):
        env = self.env()
        env.fake.add(ZONE, "zone-forecast.http").add(FEED, ok(FEED))
        with self.assertLogs("federated_cms.robot", level="INFO") as logs:
            self.assertEqual(self.worker(env).run_until_idle(), 2)
        self.assertEqual(sorted(env.fake.urls()), [FEED, ZONE])
        self.assertEqual(matching(log_events(logs), "schedule", "inserted=2"), ["INFO"])
        self.assertEqual(env.tasks(), [])
        self.assertEqual(sorted(c["url"] for c in env.cache()), [FEED, ZONE])
        self.assertEqual(len(env.fetch_log()), 2)
        for table in ("robot_inbox", "robot_items", "robot_replies"):
            self.assertEqual(env.query(f"SELECT * FROM {table}"), [])
        self.assertFalse(self.worker(env).run_once())

    def test_prefetched_copy_answers_without_a_fetch(self):
        env = self.env(extra="[limits.accounts.N0CALL]\nmessages_per_day = 1")
        env.fake.add(ZONE, "zone-forecast.http").add(FEED, ok(FEED))
        self.worker(env).run_until_idle()
        env.clock.advance(600)
        env.deliver(request(M1, "ZONE_YORK"))
        env.run()
        self.assertEqual(len(env.fake.calls), 2)
        self.assertEqual([(r["kind"], subject_of(raw)) for r, (_, raw) in zip(env.replies(), env.outbox())],
                         [("content", "INQUIRY - " + ZONE)])
        self.assertEqual(env.items(M1)[0]["state"], "done")

    def test_rescheduled_after_success(self):
        env = self.env(rows=ZONE_ROW)
        env.fake.add(ZONE, "zone-forecast.http")
        worker = self.worker(env)
        self.assertTrue(worker.run_once())
        env.clock.now = T0 + 30 * MINUTE - MICRO
        self.assertFalse(worker.run_once())
        env.clock.now = T0 + 30 * MINUTE
        self.assertTrue(worker.run_once())
        self.assertFalse(worker.run_once())
        self.assertEqual(env.fake.urls(), [ZONE, ZONE])
        self.assertEqual((env.cache()[0]["fetched_at"], env.tasks()), (stamp(T0 + 30 * MINUTE), []))

    def test_rescheduled_after_failure_with_backoff(self):
        env = self.env(rows=ZONE_ROW)
        env.fake.add(ZONE, result(ZONE, 503, {}), fetch_module.FetchConnectError("x"), "zone-forecast.http")
        worker = self.worker(env)
        self.assertTrue(worker.run_once())
        self.assertEqual([(t["reason"], t["attempts"], t["next_attempt_at"], t["last_error"]) for t in env.tasks()],
                         [("schedule", 1, stamp(T0 + MINUTE), "http_503")])
        env.clock.now = T0 + MINUTE - MICRO
        self.assertFalse(worker.run_once())
        env.clock.now = T0 + MINUTE
        self.assertTrue(worker.run_once())
        self.assertEqual([(t["attempts"], t["next_attempt_at"]) for t in env.tasks()], [(2, stamp(T0 + 3 * MINUTE))])
        env.clock.now = T0 + 3 * MINUTE
        self.assertTrue(worker.run_once())
        self.assertEqual((env.cache()[0]["fetched_at"], env.tasks()), (stamp(T0 + 3 * MINUTE), []))
        env.clock.now = T0 + 33 * MINUTE - MICRO
        self.assertFalse(worker.run_once())
        env.clock.now = T0 + 33 * MINUTE
        self.assertTrue(worker.run_once())
        self.assertEqual(len(env.fake.calls), 4)

    def removed_case(self, config):
        env = self.env(rows=ZONE_ROW + FEED_ROW)
        env.fake.add(ZONE, "zone-forecast.http").add(FEED, fetch_module.FetchConnectError("x"))
        self.assertEqual(self.worker(env).run_until_idle(), 2)  # ZONE cached; FEED retrying
        self.assertEqual([(t["url"], t["reason"]) for t in env.tasks()], [(FEED, "schedule")])
        worker = self.worker(env, config)  # the restart
        env.clock.now = T0 + MINUTE
        self.assertTrue(worker.run_once())  # the retry already due: one more fetch, then the task goes
        self.assertEqual((env.fake.urls()[2:], env.tasks()), ([FEED], []))
        env.clock.now = T0 + 2 * HOUR
        return env, worker

    def test_removed_entry_stops_after_a_restart(self):
        env, worker = self.removed_case(self.load(30, ZONE_ROW))
        self.assertTrue(worker.run_once())
        self.assertFalse(worker.run_once())
        self.assertEqual(env.fake.urls()[3:], [ZONE])  # the entry still listed is prefetched again

    def test_prefetch_turned_off_stops_after_a_restart(self):
        env, worker = self.removed_case(self.load(0, ZONE_ROW + FEED_ROW))
        self.assertFalse(worker.run_once())
        self.assertEqual(len(env.fake.calls), 3)

    def test_one_fetch_at_a_time_per_host(self):
        a, b = "https://feeds.example.org/a.txt", "https://feeds.example.org/b.txt"
        env = self.env(rows=f"FEED_A\tFEEDS\turl:{a}\tA\nFEED_B\tFEEDS\turl:{b}\tB\n")
        inner = []

        def nested(url, kwargs):
            inner.append(self.worker(env).run_once())
            return ok(url)
        env.fake.add(a, nested).add(b, ok(b))
        self.assertTrue(self.worker(env).run_once())
        self.assertEqual(inner, [False])
        self.assertTrue(self.worker(env).run_once())
        self.assertEqual(env.fake.urls(), [a, b])

    def test_demand_first_and_the_node_cap(self):
        env = self.env(rows=ZONE_ROW, extra="[limits]\nnode_fetches_per_hour = 1")
        env.fake.add(ZONE, "zone-forecast.http").add(PAGE, ok(PAGE))
        env.deliver(request(M1, PAGE))
        env.run()
        worker = self.worker(env)
        self.assertTrue(worker.run_once())
        self.assertEqual([(t["url"], t["reason"]) for t in env.tasks()], [(ZONE, "schedule")])
        env.clock.now = T0 + HOUR - MICRO
        self.assertFalse(worker.run_once())
        env.clock.now = T0 + HOUR
        self.assertTrue(worker.run_once())
        self.assertEqual(env.fake.urls(), [PAGE, ZONE])

    def test_host_down_holds_the_prefetch(self):
        env = self.env(rows=ZONE_ROW)
        env.fake.add(ZONE, "zone-forecast.http")
        with env.db() as con:
            con.execute("INSERT INTO fetch_hosts (host, consecutive_failures, down_until, last_attempt_at) "
                        "VALUES ('tgftp.nws.noaa.gov', 3, ?, ?)", (stamp(T0 + MINUTE), stamp(T0)))
        worker = self.worker(env)
        self.assertFalse(worker.run_once())
        self.assertEqual([t["reason"] for t in env.tasks()], ["schedule"])
        env.clock.now = T0 + MINUTE
        self.assertTrue(worker.run_once())


# ---------------------------------------------------------------------------
# Subject marker
# ---------------------------------------------------------------------------

class MarkerTests(unittest.TestCase):
    def test_stale_marker(self):
        cases = [(0, " (cached 0m)"), (1, " (cached 1m)"), (60, " (cached 60m)"), (119, " (cached 119m)"),
                 (120, " (cached 2h)"), (179, " (cached 2h)"), (180, " (cached 3h)"), (1439, " (cached 23h)"),
                 (2879, " (cached 47h)"), (2880, " (cached 2d)"), (4319, " (cached 2d)"), (4320, " (cached 3d)"),
                 (525_600, " (cached 365d)")]
        for minutes, marker in cases:
            with self.subTest(minutes=minutes):
                self.assertEqual(robot_module.stale_marker(minutes), marker)
        with self.assertRaises(ValueError):
            robot_module.stale_marker(-1)

    def test_make_subject_keeps_the_marker(self):
        make, marker = robot_module.make_subject, " (cached 90m)"
        self.assertEqual(make("INQUIRY", "https://x.example.org/", marker=marker),
                         "INQUIRY - https://x.example.org/ (cached 90m)")
        self.assertEqual(make("INQUIRY", "a", "x", marker=marker), "INQUIRY - a: x (cached 90m)")
        fits = "u" * 57  # 10 + 57 + 13 = 80
        self.assertEqual(make("INQUIRY", fits, marker=marker), "INQUIRY - " + fits + marker)
        self.assertEqual(make("INQUIRY", fits + "v", marker=marker), "INQUIRY - " + "u" * 54 + "..." + marker)
        label = "https://www.example.org/" + "p" * 300
        subject = make("INQUIRY", label, marker=marker)
        self.assertEqual((subject, len(subject)), ("INQUIRY - " + label[:54] + "..." + marker, 80))
        self.assertEqual(make("INQUIRY", label, "x", marker=" (cached 3d)"),
                         "INQUIRY - " + label[:52] + "...: x (cached 3d)")
        self.assertEqual(make("INQUIRY", label), "INQUIRY - " + label[:67] + "...")  # slice 1, unchanged
        self.assertEqual(make("INQUIRY", "caf\u00e9\x1b", marker=marker), "INQUIRY - caf?? (cached 90m)")
        with self.assertRaises(ValueError):
            make("P" * 61, "label", marker=marker)  # 80 - 61 - 3 - 13 - 3 = 0


# ---------------------------------------------------------------------------
# Crash points
# ---------------------------------------------------------------------------

POINTS = ("fetch_claim.before", "fetch_claim.inside", "fetch_claim.after",
          "fetch_result.before", "fetch_result.inside", "fetch_result.after")


class CrashTests(unittest.TestCase):
    def crash(self, point):
        env = waiting_env(self, PAGE)
        env.fake.add(PAGE, ok(PAGE))
        hit = []

        def fault(name):
            if name == point and not hit:
                hit.append(name)
                raise Crash(name)
        with self.assertRaises(Crash):
            env.worker(fault=fault).run_once()
        return env

    def test_each_point(self):
        for point in POINTS:
            with self.subTest(point=point):
                env = self.crash(point)
                task = env.tasks()[0] if env.tasks() else None
                fetched = point.startswith("fetch_result")
                self.assertEqual(len(env.fake.calls), 1 if fetched else 0)
                if point in ("fetch_claim.before", "fetch_claim.inside"):
                    self.assertEqual((task["attempts"], task["lease_token"], env.fetch_log()), (0, None, []))
                elif point == "fetch_result.after":
                    self.assertIsNone(task)
                    self.assertEqual(env.items(M1)[0]["state"], "ready")
                else:
                    self.assertEqual(task["attempts"], 1)
                    self.assertIsNotNone(task["lease_token"])
                    self.assertEqual(env.cache(), [])
                    self.assertEqual(env.items(M1)[0]["state"], "waiting")
                    self.assertFalse(env.worker().run_once())  # the lease is live
                    env.clock.advance(120)
                self.assertEqual(env.worker().run_until_idle(), 0 if point == "fetch_result.after" else 1)
                env.run()
                self.assertEqual(len(env.cache()), 1)
                self.assertEqual(len(env.outbox()), 1)
                self.assertEqual(env.tasks(), [])

    def test_crash_inside_fetch(self):
        env = waiting_env(self, PAGE)
        env.fake.add(PAGE, Crash("power cut"), ok(PAGE))
        with self.assertRaises(Crash):
            env.worker().run_once()
        self.assertEqual(env.tasks()[0]["attempts"], 1)
        env.clock.advance(120)
        self.assertTrue(env.worker().run_once())
        self.assertEqual(env.tasks(), [])
        self.assertEqual(env.items(M1)[0]["state"], "ready")

    def test_exception_from_fault_propagates(self):
        env = waiting_env(self, PAGE)
        env.fake.add(PAGE, ok(PAGE))

        def fault(name):
            if name == "fetch_result.before":
                raise ValueError("x")
        with self.assertRaises(ValueError):
            env.worker(fault=fault).run_once()

    def test_store_errors(self):
        env = waiting_env(self, PAGE)
        env.fake.add(PAGE, ok(PAGE))
        with env.db() as con:
            con.execute("DROP TABLE fetch_log")
        with self.assertRaises(robot_module.StoreUnavailable):
            env.worker().run_once()


# ---------------------------------------------------------------------------
# Janitor
# ---------------------------------------------------------------------------

def add_cache(env, url, *, fetched=T0, stale=T0 + HOUR, used=T0, size=3):
    with env.db() as con:
        con.execute("INSERT INTO fetch_cache VALUES (?, 'url', ?, 200, 'text/plain', ?, ?, ?, ?, ?, ?, NULL, NULL)",
                    (key_for(url), url, b"x" * size, size, stamp(fetched), stamp(fetched), stamp(stale), stamp(used)))


def traced(con, call):
    statements = []
    con.set_trace_callback(statements.append)
    try:
        call()
    finally:
        con.set_trace_callback(None)
    return [statement.strip().split()[0].upper() for statement in statements]


class PruneFetchTests(unittest.TestCase):
    def prune(self, env, now, cache_max_bytes=200_000_000):
        with env.db() as con:
            return robot_module.prune_fetch(con, now, cache_max_bytes=cache_max_bytes)

    def test_cache_expiry(self):
        env = FetchEnv(self)
        add_cache(env, "https://a.example.org/", stale=T0)
        add_cache(env, "https://b.example.org/", stale=T0 + MICRO)
        self.assertEqual(self.prune(env, T0), {"cache": 1, "waits": 0, "tasks": 0, "hosts": 0, "fetch_log": 0})
        self.assertEqual([c["url"] for c in env.cache()], ["https://b.example.org/"])

    def test_entries_from_the_future(self):
        env = FetchEnv(self)
        add_cache(env, "https://a.example.org/", fetched=T0)
        add_cache(env, "https://b.example.org/", fetched=T0 + MICRO, stale=T0 + timedelta(days=1))
        self.assertEqual(self.prune(env, T0)["cache"], 1)
        self.assertEqual([c["url"] for c in env.cache()], ["https://a.example.org/"])

    def test_least_recently_used_over_the_cap(self):
        env = FetchEnv(self)
        add_cache(env, "https://a.example.org/", used=T0 + 2 * MINUTE, size=900_000)
        add_cache(env, "https://b.example.org/", used=T0, size=900_000)
        add_cache(env, "https://c.example.org/", used=T0 + MINUTE, size=900_000)
        add_cache(env, "https://d.example.org/", used=T0, size=100_000)
        # 2.8 MB over a 1.8 MB cap: b (oldest, key before d) leaves 1.9 MB, then d leaves exactly 1.8 MB.
        self.assertEqual(self.prune(env, T0, 1_800_000)["cache"], 2)
        self.assertEqual([c["url"] for c in env.cache()], ["https://a.example.org/", "https://c.example.org/"])
        self.assertEqual(self.prune(env, T0, 1_800_000)["cache"], 0)  # exactly the cap stays
        self.assertEqual(self.prune(env, T0, 1_799_999)["cache"], 1)
        self.assertEqual([c["url"] for c in env.cache()], ["https://a.example.org/"])

    def test_cap_cost_does_not_grow_with_evictions(self):
        # Each statement over fetch_cache scans the table, inside the write lock:
        # evicting twenty entries must take no more statements than evicting two.
        counts = []
        for evicted in (2, 20):
            env = FetchEnv(self)
            for index in range(evicted):
                add_cache(env, "https://e%d.example.org/" % index, used=T0, size=1_000)
            add_cache(env, "https://keep.example.org/", used=T0 + MINUTE, size=1_000)
            with env.db() as con:
                statements = traced(
                    con, lambda: robot_module.prune_fetch(con, T0, cache_max_bytes=1_000))
            self.assertEqual([c["url"] for c in env.cache()], ["https://keep.example.org/"])
            counts.append(statements.count("SELECT"))
        self.assertEqual(counts[0], counts[1])

    def test_waits_tasks_hosts_log(self):
        env = waiting_env(self, "https://w.example.org/")
        waiting = env.items(M1)[0]["id"]
        with env.db() as con:
            con.execute("INSERT INTO robot_items (account, mid, seq, kind, request_json, state, deadline, created_at) "
                        "VALUES ('N0CALL', ?, 2, 'url', '{}', 'done', 'x', 'x')", (M1,))
            done = con.execute("SELECT max(id) FROM robot_items").fetchone()[0]
            con.execute("INSERT INTO robot_item_waits VALUES (?, 'k-done', 'x')", (done,))
            con.execute("INSERT INTO robot_item_waits VALUES (?, ?, NULL)", (done, key_for("https://orphan.example.org/")))
        insert_task(env, "https://orphan.example.org/")
        insert_task(env, "https://leased.example.org/")
        insert_task(env, "https://sched.example.org/", reason="schedule")
        with env.db() as con:
            con.execute("UPDATE fetch_tasks SET lease_until = ? WHERE host = 'leased.example.org'",
                        (stamp(T0 + MICRO),))
            for host, attempt, down in (("old.example.org", T0 - timedelta(days=7), None),
                                        ("new.example.org", T0 - timedelta(days=7) + MICRO, None),
                                        ("downold.example.org", T0 - timedelta(days=8), T0 + MICRO)):
                con.execute("INSERT INTO fetch_hosts (host, consecutive_failures, down_until, last_attempt_at) "
                            "VALUES (?, 0, ?, ?)", (host, None if down is None else stamp(down), stamp(attempt)))
            for started in (T0 - timedelta(hours=24), T0 - timedelta(hours=24) + MICRO):
                con.execute("INSERT INTO fetch_log VALUES (?, 'x.example.org')", (stamp(started),))
        self.assertEqual(self.prune(env, T0), {"cache": 0, "waits": 2, "tasks": 1, "hosts": 1, "fetch_log": 1})
        self.assertEqual([w["item_id"] for w in env.waits()], [waiting])
        self.assertEqual([t["host"] for t in env.tasks()], ["leased.example.org", "sched.example.org",
                                                            "w.example.org"])
        self.assertEqual([h["host"] for h in env.hosts()], ["downold.example.org", "new.example.org"])
        self.assertEqual(len(env.fetch_log()), 1)

    def test_no_transaction_control_and_naive_time(self):
        env = FetchEnv(self)
        with env.db() as con:
            statements = traced(con, lambda: robot_module.prune_fetch(con, T0, cache_max_bytes=2_000_000))
            self.assertFalse({"BEGIN", "COMMIT", "ROLLBACK", "INSERT", "UPDATE"} & set(statements))
            for function in (lambda: robot_module.prune_fetch(con, datetime(2026, 11, 25), cache_max_bytes=2_000_000),
                             lambda: robot_module.prune_qth_mail(con, datetime(2026, 11, 25))):
                with self.assertRaises(ValueError):
                    function()


class PruneQthMailTests(unittest.TestCase):
    def test_ninety_days(self):
        env = FetchEnv(self)
        report = "DATE: 2026/11/25 04:30\r\nLATITUDE: 11-30.0000N\r\nLONGITUDE: 022-15.0000W\r\n"
        env.deliver(message("QTH1", report, subject="POSITION REPORT", to=("QTH",)))
        env.deliver(message("BOTH1", report, to=("QTH", "INQUIRY")))
        env.deliver(message("INQ1", "LIST\r\n"))
        env.deliver(message("PLAIN1", "hello", to=("N1TEST",)))
        env.run()
        incoming = lambda: [r["mid"] for r in env.query(
            "SELECT mid FROM shared_lab_mailbox_messages WHERE direction='in' ORDER BY rowid")]
        out_before = env.outbox()
        with env.db() as con:
            self.assertEqual(robot_module.prune_qth_mail(con, T0 + timedelta(days=90) - MICRO), 0)
            statements = traced(con, lambda: self.assertEqual(
                robot_module.prune_qth_mail(con, T0 + timedelta(days=90)), 2))
        self.assertEqual(statements, ["DELETE"])
        self.assertEqual(incoming(), ["INQ1", "PLAIN1"])
        self.assertEqual(env.outbox(), out_before)
        self.assertEqual(len(env.query("SELECT * FROM robot_inbox")), 3)

    def test_unfinished_messages_keep_their_bytes(self):
        env = FetchEnv(self)
        report = "DATE: 2026/11/25 04:30\r\nLATITUDE: 11-30.0000N\r\nLONGITUDE: 022-15.0000W\r\n"
        env.deliver(message("QUEUED1", report, subject="POSITION REPORT", to=("QTH",)))
        env.deliver(message("LEASED1", report, subject="POSITION REPORT", to=("QTH",)))
        env.deliver(message("FAILED1", report, subject="POSITION REPORT", to=("QTH",)))
        with env.db() as con:
            con.execute("UPDATE robot_inbox SET state='processing', lease_token='t', lease_until='x' "
                        "WHERE mid='LEASED1'")
            con.execute("UPDATE robot_inbox SET state='failed', reason='attempts' WHERE mid='FAILED1'")
            self.assertEqual(robot_module.prune_qth_mail(con, T0 + timedelta(days=91)), 1)
        self.assertEqual([r["mid"] for r in env.query(
            "SELECT mid FROM shared_lab_mailbox_messages WHERE direction='in' ORDER BY rowid")], ["QUEUED1", "LEASED1"])

    def test_late_dispatch_then_prune(self):
        env = FetchEnv(self)
        report = "DATE: 2026/11/25 04:30\r\nLATITUDE: 11-30.0000N\r\nLONGITUDE: 022-15.0000W\r\n"
        env.deliver(message("LATE1", report, subject="POSITION REPORT", to=("QTH",)))
        env.clock.now = T0 + timedelta(days=90)
        robot = env.robot()
        robot.run_until_idle()  # prunes first (bytes kept: queued), then dispatches
        self.assertEqual(env.inbox("LATE1")["state"], "done")
        self.assertEqual(len(env.query("SELECT * FROM shared_lab_mailbox_messages WHERE mid='LATE1'")), 1)
        env.clock.advance(3600)
        robot.run_once()
        self.assertEqual(env.query("SELECT * FROM shared_lab_mailbox_messages WHERE mid='LATE1'"), [])


class JanitorRunTests(unittest.TestCase):
    def test_robot_runs_the_janitor_in_the_prune_step(self):
        env = FetchEnv(self)
        add_cache(env, "https://a.example.org/", stale=T0)
        calls = []
        real_fetch, real_qth = robot_module.prune_fetch, robot_module.prune_qth_mail

        def spy_fetch(con, now, *, cache_max_bytes):
            calls.append(("fetch", now, cache_max_bytes, con.in_transaction))
            return real_fetch(con, now, cache_max_bytes=cache_max_bytes)

        def spy_qth(con, now):
            calls.append(("qth", now, con.in_transaction))
            return real_qth(con, now)
        seen, fault = recorder()
        with patch.object(robot_module, "prune_fetch", spy_fetch), patch.object(robot_module, "prune_qth_mail", spy_qth):
            with self.assertLogs("federated_cms.robot", level="INFO") as logs:
                env.robot(fault=fault).run_once()
                env.robot(fault=fault).run_once()
        self.assertEqual(calls[:2], [("fetch", T0, 200_000_000, True), ("qth", T0, True)])
        self.assertEqual(seen[:3], ["prune.before", "prune.inside", "prune.after"])
        self.assertEqual(matching(log_events(logs), "janitor", "cache=1", "waits=0", "tasks=0", "hosts=0",
                                  "fetch_log=0", "qth_mail=0"), ["INFO"])
        self.assertEqual(env.cache(), [])

    def test_configured_cache_cap(self):
        env = env_with(self, "[robot]\ncache_max_bytes = 2_000_000")
        add_cache(env, "https://a.example.org/", size=1_500_000, used=T0)
        add_cache(env, "https://b.example.org/", size=1_000_000, used=T0 + MINUTE)
        env.robot().run_once()
        self.assertEqual([c["url"] for c in env.cache()], ["https://b.example.org/"])

    def test_crash_inside_rolls_the_janitor_back(self):
        env = FetchEnv(self)
        add_cache(env, "https://a.example.org/", stale=T0)

        def fault(name):
            if name == "prune.inside":
                raise Crash(name)
        with self.assertRaises(Crash):
            env.robot(fault=fault).run_once()
        self.assertEqual(len(env.cache()), 1)


if __name__ == "__main__":
    unittest.main()
