"""Test helpers for the INQUIRY robot, slice 3 (docs/INQUIRY-ROBOT-SLICE3.md).

A fake `fetch` returning saved responses, fixture loading, and a database
environment with a fetch worker. This file is test code, not part of the
contract.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import tempfile
from types import MappingProxyType

from federated_cms import fetch as fetch_module
from federated_cms.fetch import FetchResult
from federated_cms import robot as robot_module
from tests.robot_helpers import FIXTURES, T0, RobotEnv, copy_basic

HTTP = FIXTURES / "http"
PLAINTEXT = FIXTURES.parent / "plaintext"
UA_PATTERN = r"federated-cms/\S+ \(N1TEST-10; sysop@example\.org\)"
ACCEPT = "text/html,application/xhtml+xml,text/plain;q=0.9,text/*;q=0.8"
KEPT_HEADERS = ("cache-control", "content-encoding", "content-language", "content-length", "content-type",
                "date", "etag", "expires", "last-modified", "location", "retry-after")


class UnexpectedFetch(BaseException):
    """A fetch the test did not script. BaseException, so the worker cannot swallow it."""


def stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def load_http(name: str) -> tuple[int, str, dict[str, str], bytes]:
    """Parse a saved response: status line, headers, blank line, body."""
    raw = (HTTP / name).read_bytes()
    head, body = raw.split(b"\r\n\r\n", 1)
    lines = head.decode("ascii").split("\r\n")
    _, status, reason = lines[0].split(" ", 2)
    headers = {}
    for line in lines[1:]:
        key, value = line.split(": ", 1)
        headers[key.lower()] = value
    return int(status), reason, headers, body


def result(url: str, status: int = 200, headers: dict[str, str] | None = None, body: bytes = b"",
           reason: str = "OK") -> FetchResult:
    """A FetchResult as the real fetcher builds it. `fetched_at` is deliberately a day off."""
    headers = {k.lower(): v for k, v in (headers or {}).items() if k.lower() in KEPT_HEADERS}
    content_type = headers.get("content-type")
    media = None
    if content_type is not None:
        part = content_type.split(";", 1)[0].strip().lower()
        media = part if part.count("/") == 1 else None
    return FetchResult(url=url, status=status, reason=reason, headers=MappingProxyType(headers),
                       content_type=content_type, media_type=media, content=body, encoded_bytes=len(body),
                       address="93.184.215.14", redirects=(), fetched_at=T0 - timedelta(days=1), elapsed=0.25)


def saved(url: str, name: str) -> FetchResult:
    status, reason, headers, body = load_http(name)
    return result(url, status, headers, body, reason)


class FakeFetch:
    """Scripted `fetch`. Each URL has a queue of outcomes; the last one repeats.

    An outcome is a fixture name, a FetchResult, an exception instance (raised),
    or a callable taking (url, kwargs) and returning one of those.
    """

    def __init__(self):
        self.routes: dict[str, list] = {}
        self.calls: list[tuple[str, dict]] = []

    def add(self, url: str, *outcomes) -> "FakeFetch":
        self.routes.setdefault(url, []).extend(outcomes)
        return self

    def urls(self) -> list[str]:
        return [url for url, _ in self.calls]

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        queue = self.routes.get(url)
        if not queue:
            raise UnexpectedFetch(url)
        outcome = queue.pop(0) if len(queue) > 1 else queue[0]
        while callable(outcome) and not isinstance(outcome, type):
            outcome = outcome(url, kwargs)
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, str):
            return saved(url, outcome)
        return outcome


class FetchEnv(RobotEnv):
    """RobotEnv plus fetch workers sharing its fake clock."""

    def __init__(self, testcase, config_path=None, *, lease_seconds: int = 10):
        if config_path is None:
            super().__init__(testcase, lease_seconds=lease_seconds)
        else:
            super().__init__(testcase, config_path, lease_seconds=lease_seconds)
        self.fake = FakeFetch()

    def worker(self, *, fetch=None, fault=None, lease_seconds=120, scheduled=(), config=None):
        # Looked up at call time so a missing class fails each test, not the import.
        return robot_module.FetchWorker(self.store, config or self.config, clock=self.clock,
                           fetch=self.fake if fetch is None else fetch,
                           lease_seconds=lease_seconds, fault=fault, scheduled=scheduled)

    def settle(self, rounds: int = 20, **kwargs) -> None:
        """Alternate the robot and one fetch worker until neither has work."""
        robot = self.robot()
        worker = self.worker(**kwargs)
        for _ in range(rounds):
            if robot.run_until_idle() == 0 and worker.run_until_idle() == 0:
                return
        raise AssertionError("work did not settle")

    def tasks(self):
        return self.query("SELECT * FROM fetch_tasks ORDER BY key")

    def cache(self):
        return self.query("SELECT * FROM fetch_cache ORDER BY key")

    def waits(self):
        return self.query("SELECT * FROM robot_item_waits ORDER BY item_id, cache_key")

    def hosts(self):
        return self.query("SELECT * FROM fetch_hosts ORDER BY host")

    def fetch_log(self):
        return self.query("SELECT started_at, host FROM fetch_log ORDER BY rowid")


def env_with(testcase, toml: str = "", catalog: str = "", **kwargs) -> FetchEnv:
    """A FetchEnv on a copy of the basic fixture with extra TOML and catalog rows."""
    temp = tempfile.TemporaryDirectory()
    testcase.addCleanup(temp.cleanup)
    path = copy_basic(Path(temp.name), toml)
    if catalog:
        with open(path.parent / "catalog.tsv", "a", encoding="ascii", newline="\n") as handle:
            handle.write(catalog)
    return FetchEnv(testcase, path, **kwargs)


def key_for(url: str) -> str:
    return "url|" + ACCEPT + "|" + url


def log_events(logs):
    events = []
    for record in logs.records:
        tokens = record.getMessage().split()
        if tokens and tokens[0].startswith("event="):
            events.append((tokens[0][6:], record.levelname, set(tokens[1:])))
    return events


def matching(events, name, *required):
    return [level for event, level, tokens in events if event == name and set(required) <= tokens]


def ua_ok(value: str) -> bool:
    return re.fullmatch(UA_PATTERN, value) is not None


__all__ = ["ACCEPT", "FakeFetch", "FetchEnv", "HTTP", "PLAINTEXT", "UnexpectedFetch", "env_with", "fetch_module",
           "key_for", "load_http", "log_events", "matching", "result", "saved", "stamp", "ua_ok"]
