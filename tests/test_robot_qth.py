"""Contract tests for the INQUIRY robot, slice 2: QTH position reports.

See docs/INQUIRY-ROBOT-SLICE2.md. Expected strings, MIDs and values are
written from that contract, not taken from an implementation. Do not change
these tests to make an implementation pass.

Coordinates here are synthetic points (mostly open ocean), never the
location of a real station.
"""
from __future__ import annotations

import dataclasses
import json
from datetime import datetime, timedelta, timezone
import math
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from federated_cms import CMSCore, SQLiteStore
from federated_cms import robot as robot_module
from federated_cms import inquiry
from federated_cms.inquiry import PositionReportError, parse_position_report
from federated_cms.robot import reply_mid
from federated_cms.robot_config import ConfigError, ServiceConfig, load_config
from tests.robot_helpers import (
    ADDRESS, BASIC, FIXTURES, HELP_LINES, NODE, SALT, T0, Crash, FakeClock, RobotEnv,
    body_text, copy_basic, crlf, help_lines, message, native, parse_reply, subject_of,
)

SLICE1_SQL = FIXTURES / "slice1-database.sql"

QTH_TAKES = "QTH takes position reports with a DATE line in UTC and LATITUDE and LONGITUDE lines."

# Synthetic coordinates with exact binary values.
LAT_A, LON_A = "11-30.0000N", "022-15.0000W"     # 11.5, -22.25
LAT_B, LON_B = "33-45.0000S", "044-30.0000E"     # -33.75, 44.5
A = (11.5, -22.25)
B = (-33.75, 44.5)

DAY = timedelta(days=1)
RETENTION = timedelta(days=90)
MICRO = timedelta(microseconds=1)

REASONS = (
    "body too large", "invalid body", "duplicate key", "invalid date", "coordinates must be paired",
    "invalid coordinate", "invalid speed", "invalid course", "comment too long", "date in the future",
)


def stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def report(date="2026/11/25 04:30", lat=LAT_A, lon=LON_A, *extra) -> str:
    lines = []
    if date is not None:
        lines.append("DATE: " + date)
    if lat is not None:
        lines.append("LATITUDE: " + lat)
    if lon is not None:
        lines.append("LONGITUDE: " + lon)
    lines += list(extra)
    return "\r\n".join(lines) + "\r\n"


def qth(mid, body, *, subject="POSITION REPORT", to=("QTH",), **kwargs) -> bytes:
    return message(mid, body, subject=subject, to=to, **kwargs)


def qth_error_lines(reason, address=ADDRESS):
    return [f"Your position report could not be read: {reason}.", "", QTH_TAKES, f"Send commands to {address}."]


def expected_raw(mid, subject, body, *, account="N0CALL", date="2026/11/25 04:33", sender=ADDRESS) -> bytes:
    data = crlf(body)
    header = (f"Mid: {mid}\r\nDate: {date}\r\nType: Private\r\nFrom: {sender}\r\n"
              f"To: {account}\r\nSubject: {subject}\r\nMbo: {NODE}\r\nBody: {len(data)}\r\n\r\n")
    return header.encode("ascii") + data


def qth_error_raw(inbound_mid, reason, *, account="N0CALL", address=ADDRESS, date="2026/11/25 04:33") -> bytes:
    return expected_raw(reply_mid(SALT, account, inbound_mid, 0, 4), f"QTH - position report: {reason}",
                        body_text(*qth_error_lines(reason, address)), account=account, date=date, sender=address)


def positions(env):
    return [tuple(row) for row in env.query(
        "SELECT account, reported_at, received_at, mid, latitude, longitude FROM robot_positions ORDER BY account")]


def row_for(account, reported, received, mid, coords):
    return (account, reported, received, mid, coords[0], coords[1])


def env_with(testcase, toml):
    temp = tempfile.TemporaryDirectory()
    testcase.addCleanup(temp.cleanup)
    return RobotEnv(testcase, copy_basic(Path(temp.name), toml))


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


def traced(con, call):
    """Run call() and return the SQL statements it executed on con."""
    statements = []
    con.set_trace_callback(statements.append)
    try:
        call()
    finally:
        con.set_trace_callback(None)
    return [statement.strip().split()[0].upper() for statement in statements]


def log_events(logs):
    events = []
    for record in logs.records:
        tokens = record.getMessage().split()
        if tokens and tokens[0].startswith("event="):
            events.append((tokens[0][6:], record.levelname, set(tokens[1:])))
    return events


def matching(events, name, *required):
    return [level for event, level, tokens in events if event == name and set(required) <= tokens]


# ---------------------------------------------------------------------------
# Schema, constants and migration
# ---------------------------------------------------------------------------

class SchemaTests(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(robot_module.POSITION_RETENTION, timedelta(days=90))
        self.assertEqual(robot_module.POSITION_FUTURE_LIMIT, timedelta(minutes=60))
        self.assertEqual(robot_module.PRUNE_INTERVAL, timedelta(hours=1))

    def test_table_columns(self):
        env = RobotEnv(self)
        columns = [(row["name"], row["type"], row["notnull"], row["pk"])
                   for row in env.query("PRAGMA table_info(robot_positions)")]
        self.assertEqual(columns, [
            ("account", "TEXT", 0, 1), ("reported_at", "TEXT", 1, 0), ("received_at", "TEXT", 1, 0),
            ("mid", "TEXT", 1, 0), ("latitude", "REAL", 1, 0), ("longitude", "REAL", 1, 0),
        ])

    def test_received_index(self):
        env = RobotEnv(self)
        indexes = {row["name"] for row in env.query("PRAGMA index_list(robot_positions)")}
        self.assertIn("robot_positions_received", indexes)
        self.assertEqual([row["name"] for row in env.query("PRAGMA index_info(robot_positions_received)")],
                         ["received_at"])

    def test_initialize_schema_is_idempotent_and_inserts_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            con = sqlite3.connect(Path(directory) / "x.sqlite")
            try:
                robot_module.initialize_schema(con)
                robot_module.initialize_schema(con)
                self.assertEqual(con.execute("SELECT COUNT(*) FROM robot_positions").fetchone()[0], 0)
                self.assertEqual(con.execute("SELECT COUNT(*) FROM robot_meta").fetchone()[0], 0)
            finally:
                con.close()

    def test_no_retention_setting(self):
        with tempfile.TemporaryDirectory() as directory:
            path = copy_basic(Path(directory), "[robot]\nposition_retention_days = 30")
            with self.assertRaises(ConfigError) as caught:
                load_config(path)
        self.assertEqual(set(caught.exception.problems), {"robot.position_retention_days: unknown key"})


class MigratedEnv(RobotEnv):
    """A database written by the slice 1 code, opened by this code."""

    def __init__(self, testcase):  # mirrors RobotEnv.__init__, but on the fixture database
        self.temp = tempfile.TemporaryDirectory()
        testcase.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        self.path = self.dir / "lab.sqlite"
        con = sqlite3.connect(self.path)
        try:
            con.executescript(SLICE1_SQL.read_text(encoding="ascii"))
        finally:
            con.close()
        self.before = self.snapshot()
        self.store = SQLiteStore(self.path)
        self.clock = FakeClock(T0 + timedelta(minutes=2))
        self.lease_seconds = 10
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


class MigrationTests(unittest.TestCase):
    def test_fixture_is_a_slice1_database(self):
        env = MigratedEnv(self)
        self.assertNotIn("robot_positions", env.before)
        self.assertEqual([(row[1], row[2], row[4], row[5]) for row in env.before["robot_inbox"]], [
            ("OLDHELP00001", "FCMS", "done", None), ("OLDLIST00001", "INQUIRY", "done", None),
            ("OLDQTH000001", "QTH", "ignored", "unsupported"), ("OLDQTH000003", "QTH", "processing", None),
            ("OLDQTH000002", "QTH", "queued", None),
        ])

    def test_opening_adds_the_table_and_changes_nothing_else(self):
        slice3 = ("fetch_cache", "fetch_tasks", "fetch_hosts", "fetch_log", "robot_item_waits")
        env = MigratedEnv(self)
        after = env.snapshot()
        self.assertEqual(after.pop("robot_positions"), [])
        for table in slice3:  # docs/INQUIRY-ROBOT-SLICE3.md
            self.assertEqual(after.pop(table, []), [])
        self.assertEqual(after, env.before)
        env.robot()
        after = env.snapshot()
        after.pop("robot_positions")
        for table in slice3:
            self.assertEqual(after.pop(table, []), [])
        self.assertEqual(after, env.before)  # salt and service address unchanged
        self.assertEqual(env.query("SELECT value FROM robot_meta WHERE name='mid_salt'")[0]["value"], SALT)

    def test_slice1_rows_keep_their_state_and_queued_reports_run(self):
        env = MigratedEnv(self)
        out_before = env.outbox()
        self.assertEqual(env.inbox("OLDQTH000003")["lease_until"], "2026-11-25T04:33:40.000000Z")
        with self.assertLogs("federated_cms.robot", level="INFO") as logs:
            self.assertEqual(env.run(), 2)  # the expired lease of OLDQTH000003 is taken, then OLDQTH000002
        old = env.inbox("OLDQTH000001")
        self.assertEqual((old["state"], old["reason"], old["attempts"]), ("ignored", "unsupported", 1))
        leased = env.inbox("OLDQTH000003")
        self.assertEqual((leased["state"], leased["reason"], leased["attempts"]), ("done", None, 2))
        self.assertIsNone(leased["lease_token"])
        events = log_events(logs)
        self.assertEqual(matching(events, "position", "mid=OLDQTH000003", "outcome=stored"), ["INFO"])
        self.assertEqual(matching(events, "position", "mid=OLDQTH000002", "outcome=stored"), ["INFO"])
        queued = env.inbox("OLDQTH000002")
        self.assertEqual((queued["state"], queued["reason"]), ("done", None))
        expected = parse_position_report("DATE: 2026/11/25 04:31\r\nLATITUDE: 33-33.3333S\r\n"
                                         "LONGITUDE: 044-44.4444E\r\n")
        self.assertEqual(positions(env), [("N0CALL", "2026-11-25T04:31:00.000000Z", "2026-11-25T04:34:00.000000Z",
                                           "OLDQTH000002", expected.latitude, expected.longitude)])
        self.assertEqual(env.outbox(), out_before)

    def test_reopening_keeps_positions(self):
        env = MigratedEnv(self)
        env.run()
        before = positions(env)
        self.assertEqual(len(before), 1)
        store = SQLiteStore(env.path)
        CMSCore(store).lab_mailbox()
        robot = robot_module.Robot(store, env.config, clock=env.clock, lease_seconds=10)
        self.assertEqual(positions(env), before)
        robot.run_until_idle()
        self.assertEqual(positions(env), before)

    def test_table_without_index_gets_the_index(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "x.sqlite"
            con = sqlite3.connect(path)
            try:
                con.execute("CREATE TABLE robot_positions (account TEXT PRIMARY KEY, reported_at TEXT NOT NULL, "
                            "received_at TEXT NOT NULL, mid TEXT NOT NULL, latitude REAL NOT NULL, "
                            "longitude REAL NOT NULL)")
                con.execute("INSERT INTO robot_positions VALUES ('N0CALL', '2026-11-25T04:30:00.000000Z', "
                            "'2026-11-25T04:33:00.000000Z', 'KEEP1', 11.5, -22.25)")
                con.commit()
            finally:
                con.close()
            CMSCore(SQLiteStore(path)).lab_mailbox()
            con = sqlite3.connect(path)
            try:
                indexes = [row[1] for row in con.execute("PRAGMA index_list(robot_positions)")]
                rows = con.execute("SELECT mid FROM robot_positions").fetchall()
            finally:
                con.close()
        self.assertIn("robot_positions_received", indexes)
        self.assertEqual(rows, [("KEEP1",)])

    def test_new_mail_after_migration(self):
        env = MigratedEnv(self)
        env.run()
        env.deliver(qth("NEWQTH000001", report("2026/11/25 04:35")))
        env.deliver(qth("NEWQTH000002", report("2026/11/25 04:36", "91-00.0000N")))
        env.run()
        self.assertEqual(positions(env), [row_for("N0CALL", "2026-11-25T04:35:00.000000Z",
                                                  "2026-11-25T04:35:00.000000Z", "NEWQTH000001", A)])
        self.assertEqual(env.outbox()[-1][1], qth_error_raw("NEWQTH000002", "invalid coordinate",
                                                            date="2026/11/25 04:35"))
        self.assertEqual(len(env.outbox()), 3)


# ---------------------------------------------------------------------------
# Dispatch of QTH mail
# ---------------------------------------------------------------------------

class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.env = RobotEnv(self)

    def test_valid_report_is_stored_without_reply(self):
        self.assertTrue(self.env.deliver(qth("QTH1", report())))
        self.assertEqual(self.env.inbox("QTH1")["addresses"], "QTH")
        self.assertEqual(self.env.run(), 1)  # one dispatch, no items
        self.assertEqual(self.env.outbox(), [])
        self.assertEqual(self.env.replies(), [])
        self.assertEqual(self.env.items(), [])
        inbox = self.env.inbox("QTH1")
        self.assertEqual((inbox["state"], inbox["reason"], inbox["attempts"], inbox["finished_at"]),
                         ("done", None, 1, "2026-11-25T04:33:00.000000Z"))
        self.assertIsNone(inbox["lease_token"])
        self.assertEqual(positions(self.env), [row_for("N0CALL", "2026-11-25T04:30:00.000000Z",
                                                       "2026-11-25T04:33:00.000000Z", "QTH1", A)])

    def test_received_at_is_the_inbox_time_not_the_worker_time(self):
        self.env.clock.advance(1.25)
        self.env.deliver(qth("QTH1", report()))
        self.env.clock.advance(600)
        self.env.run()
        self.assertEqual(positions(self.env)[0][2], "2026-11-25T04:33:01.250000Z")

    def test_other_fields_are_read_but_not_stored(self):
        body = report("2026/11/25 04:30", LAT_B, LON_B, "SPEED: 12.5", "COURSE: 271T", "COMMENT: on the move",
                      "X-UNKNOWN: ignored", "free text without a colon")
        self.env.deliver(qth("QTH1", body))
        self.env.run()
        self.assertEqual(positions(self.env), [row_for("N0CALL", "2026-11-25T04:30:00.000000Z",
                                                       "2026-11-25T04:33:00.000000Z", "QTH1", B)])
        self.assertEqual(self.env.outbox(), [])

    def test_extreme_and_zero_coordinates(self):
        cases = [("90-00.0000N", "180-00.0000W", (90.0, -180.0)),
                 ("89-60.0000S", "179-60.0000E", (-90.0, 180.0)),
                 ("00-00.0000 ", "000-00.0000 ", (0.0, 0.0))]
        for number, (lat, lon, coords) in enumerate(cases):
            with self.subTest(lat=lat):
                mid = f"EDGE{number}"
                self.env.clock.advance(60)
                self.env.deliver(qth(mid, report(f"2026/11/25 04:3{number}", lat, lon)))
                self.env.run()
                stored = positions(self.env)[0]
                self.assertEqual((stored[3], stored[4], stored[5]), (mid, coords[0], coords[1]))
        self.assertEqual(math.copysign(1.0, positions(self.env)[0][4]), 1.0)
        self.assertEqual(math.copysign(1.0, positions(self.env)[0][5]), 1.0)

    def test_report_without_coordinates_stores_nothing_and_gets_no_reply(self):
        self.env.deliver(qth("QTH1", report(lat=None, lon=None)))
        self.env.run()
        self.assertEqual(positions(self.env), [])
        self.assertEqual(self.env.outbox(), [])
        self.assertEqual((self.env.inbox("QTH1")["state"], self.env.inbox("QTH1")["reason"]), ("done", None))

    def test_report_without_coordinates_keeps_the_stored_position(self):
        self.env.deliver(qth("QTH1", report("2026/11/25 04:20")))
        self.env.deliver(qth("QTH2", report("2026/11/25 04:30", None, None)))
        self.env.run()
        self.assertEqual([row[3] for row in positions(self.env)], ["QTH1"])

    def test_subject_is_not_read(self):
        for number, subject in enumerate((None, "", "REQUEST", "anything at all [K7QX]")):
            self.env.deliver(qth(f"SUBJ{number}", report(f"2026/11/25 04:2{number}"), subject=subject))
        self.env.run()
        self.assertEqual([row[3] for row in positions(self.env)], ["SUBJ3"])
        self.assertEqual(self.env.outbox(), [])

    def test_identity_is_the_b2f_account(self):
        self.env.deliver(qth("QTH1", report(), sender="N1TEST"))
        self.env.run()
        self.assertEqual([row[0] for row in positions(self.env)], ["N0CALL"])
        rows = self.env.query("SELECT value FROM robot_counters WHERE name='from_mismatch'")
        self.assertEqual([row["value"] for row in rows], [1])

    def test_accounts_are_separate(self):
        self.env.deliver(qth("QTH1", report("2026/11/25 04:30", LAT_A, LON_A)))
        self.env.deliver(qth("QTH2", report("2026/11/25 04:20", LAT_B, LON_B), sender="N1TEST"), account="N1TEST")
        self.env.run()
        self.assertEqual(positions(self.env), [
            row_for("N0CALL", "2026-11-25T04:30:00.000000Z", "2026-11-25T04:33:00.000000Z", "QTH1", A),
            row_for("N1TEST", "2026-11-25T04:20:00.000000Z", "2026-11-25T04:33:00.000000Z", "QTH2", B),
        ])

    def test_cc_qth_is_not_a_report(self):
        self.env.deliver(qth("QTH1", report(), to=("N1TEST",), cc=("QTH",)))
        self.env.run()
        self.assertIsNone(self.env.inbox("QTH1"))
        self.assertEqual(positions(self.env), [])

    def test_qth_named_many_times_is_one_layer(self):
        self.env.deliver(qth("QTH1", report(), to=("QTH",) * 50))
        self.assertEqual(self.env.inbox("QTH1")["addresses"], "QTH")
        self.env.run()
        self.assertEqual(len(positions(self.env)), 1)

    def test_x_location_is_never_stored(self):
        location = ("X-Location: 11.500000N, 22.250000W (Grid square)",)
        self.env.deliver(native("XL1", "HELP\r\n", extra=location))
        self.env.deliver(message("XL2", "LIST\r\n", extra=location))
        self.env.deliver(qth("XL3", report(lat=None, lon=None), extra=location))
        self.env.run()
        self.assertEqual(positions(self.env), [])
        self.assertEqual(self.env.inbox("XL3")["state"], "done")
        self.assertEqual(len(self.env.outbox()), 2)

    def test_qth_and_inquiry(self):
        self.env.deliver(qth("BOTH1", "LIST\r\n", subject="REQUEST", to=("QTH", "INQUIRY")))
        self.assertEqual(self.env.inbox("BOTH1")["addresses"], "INQUIRY,QTH")
        self.env.run()
        out = self.env.outbox()
        self.assertEqual([subject_of(raw) for _, raw in out],
                         ["QTH - position report: invalid date", "INQUIRY: LIST"])
        self.assertEqual(out[0], (reply_mid(SALT, "N0CALL", "BOTH1", 0, 4), qth_error_raw("BOTH1", "invalid date")))
        self.assertEqual(out[1][0], reply_mid(SALT, "N0CALL", "BOTH1", 1, 1))
        self.assertEqual((self.env.inbox("BOTH1")["state"], self.env.inbox("BOTH1")["reason"]),
                         ("done", "parse_error"))
        self.assertEqual(positions(self.env), [])

    def test_valid_report_with_inquiry_error_is_stored(self):
        self.env.deliver(qth("BOTH2", report(), to=("INQUIRY", "QTH")))  # subject POSITION REPORT
        self.env.run()
        self.assertEqual([subject_of(raw) for _, raw in self.env.outbox()],
                         ["INQUIRY - REQUEST: invalid subject"])
        self.assertEqual(self.env.outbox()[0][0], reply_mid(SALT, "N0CALL", "BOTH2", 0, 1))
        self.assertEqual([row[3] for row in positions(self.env)], ["BOTH2"])
        self.assertEqual(self.env.inbox("BOTH2")["reason"], "parse_error")

    def test_qth_and_service_address_skip_report_lines(self):
        self.env.deliver(native("BOTH3", report() + "HELP\r\n", to=("QTH", "FCMS")))
        self.assertEqual(self.env.inbox("BOTH3")["addresses"], "FCMS,QTH")
        self.env.run()
        self.assertEqual([row[3] for row in positions(self.env)], ["BOTH3"])
        out = self.env.outbox()
        self.assertEqual(out, [(reply_mid(SALT, "N0CALL", "BOTH3", 1, 1), expected_raw(
            reply_mid(SALT, "N0CALL", "BOTH3", 1, 1), "FCMS - HELP", body_text(*HELP_LINES)))])
        self.assertEqual((self.env.inbox("BOTH3")["state"], self.env.inbox("BOTH3")["reason"]), ("done", None))

    def test_service_address_alone_reads_report_lines_as_commands(self):
        self.env.deliver(native("FCMS1", report() + "HELP\r\n"))
        self.env.run()
        self.assertEqual(positions(self.env), [])
        out = self.env.outbox()
        self.assertEqual([subject_of(raw) for _, raw in out], ["FCMS - lines not understood", "FCMS - HELP"])
        self.assertEqual(out[0], (reply_mid(SALT, "N0CALL", "FCMS1", 0, 3), expected_raw(
            reply_mid(SALT, "N0CALL", "FCMS1", 0, 3), "FCMS - lines not understood", body_text(
                "These lines were not understood:",
                "Line 1: DATE: 2026/11/25 04:30 (unknown command)",
                "Line 2: LATITUDE: 11-30.0000N (unknown command)",
                "Line 3: LONGITUDE: 022-15.0000W (unknown command)",
                "", *HELP_LINES))))

    def test_three_layers_part_order(self):
        self.env.deliver(native("ALL1", "HELP\r\n", subject="NOPE", to=("FCMS", "QTH", "INQUIRY")))
        self.assertEqual(self.env.inbox("ALL1")["addresses"], "FCMS,INQUIRY,QTH")
        self.env.run()
        out = self.env.outbox()
        self.assertEqual([mid for mid, _ in out], [reply_mid(SALT, "N0CALL", "ALL1", 0, 1),
                                                    reply_mid(SALT, "N0CALL", "ALL1", 0, 4),
                                                    reply_mid(SALT, "N0CALL", "ALL1", 1, 1)])
        self.assertEqual([subject_of(raw) for _, raw in out],
                         ["INQUIRY - REQUEST: invalid subject", "QTH - position report: invalid date", "FCMS - HELP"])
        self.assertEqual([row["kind"] for row in self.env.replies()], ["error", "error", "content"])
        self.assertEqual(self.env.inbox("ALL1")["reason"], "parse_error")

    def test_unsupported_is_only_an_old_service_address(self):
        with self.env.db() as con:
            con.execute("INSERT INTO robot_meta (name, value) VALUES ('service_address', 'OLDADDR')")
        self.env.deliver(native("OLD1", report(), to=("OLDADDR",)))
        self.env.deliver(native("OLD2", report(), to=("OLDADDR", "QTH")))
        self.assertEqual(self.env.inbox("OLD2")["addresses"], "OLDADDR,QTH")
        self.env.run()
        self.assertEqual((self.env.inbox("OLD1")["state"], self.env.inbox("OLD1")["reason"]),
                         ("ignored", "unsupported"))
        self.assertEqual((self.env.inbox("OLD2")["state"], self.env.inbox("OLD2")["reason"]), ("done", None))
        self.assertEqual([row[3] for row in positions(self.env)], ["OLD2"])
        self.assertEqual(self.env.outbox(), [])


class ReportLineTests(unittest.TestCase):
    """The native layer skips report lines when QTH is also addressed."""

    def setUp(self):
        self.env = env_with(self, "[limits]\ninvalid_per_day = 100\nrequests_per_hour = 100")

    def rejected_reply(self, mid, *lines):
        rmid = reply_mid(SALT, "N0CALL", mid, 0, 3)
        return (rmid, expected_raw(rmid, "FCMS - lines not understood",
                                   body_text("These lines were not understood:", *lines, "", *HELP_LINES)))

    def test_which_lines_are_report_lines(self):
        body = ("\ufeff date : 2026/11/25 04:30\r\n"     # 1 skipped: BOM, spaces, lower case
                "Latitude:11-30.0000N\r\n"                 # 2 skipped
                "LONGITUDE: 022-15.0000W\r\n"              # 3 skipped
                "\tSPEED : 3\r\n"                          # 4 skipped: tab and space around the key
                "COURSE:\r\n"                              # 5 skipped: empty value
                "comment: one: two\r\n"                    # 6 skipped
                "DATE\r\n"                                 # 7 no colon
                "COMMENTS: x\r\n"                          # 8 not a key
                "X-DATE: 1\r\n"                            # 9 not a key
                "LAT\u0131TUDE: 1\r\n"                     # 10 dotless i is not folded
                "D ATE: 1\r\n"                             # 11 not a key
                "HELP\r\n")                                # 12
        self.env.deliver(native("LINES1", body, to=("QTH", "FCMS")))
        self.env.run()
        out = self.env.outbox()
        self.assertEqual(out[0], self.rejected_reply(
            "LINES1",
            "Line 7: DATE (unknown command)",
            "Line 8: COMMENTS: x (unknown command)",
            "Line 9: X-DATE: 1 (unknown command)",
            "Line 10: LAT?TUDE: 1 (invalid characters)",
            "Line 11: D ATE: 1 (unknown command)"))
        # The empty COURSE makes the report itself invalid; the line is still skipped.
        self.assertEqual([subject_of(raw) for _, raw in out[1:]],
                         ["QTH - position report: invalid course", "FCMS - HELP"])
        self.assertEqual(positions(self.env), [])

    def test_bare_line_ends_keep_numbers(self):
        self.env.deliver(native("LINES2", "DATE: 2026/11/25 04:30\rNOPE\nLATITUDE: 11-30.0000N\r\n"
                                "LONGITUDE: 022-15.0000W\nBAD\r", to=("QTH", "FCMS")))
        self.env.run()
        self.assertEqual(self.env.outbox(), [self.rejected_reply(
            "LINES2", "Line 2: NOPE (unknown command)", "Line 5: BAD (unknown command)")])
        self.assertEqual([row[3] for row in positions(self.env)], ["LINES2"])

    def test_only_report_lines_give_no_native_reply(self):
        self.env.deliver(native("ONLY1", report("2026/11/25 04:30", LAT_A, LON_A, "SPEED: 4", "COMMENT: hi"),
                                to=("QTH", "FCMS")))
        self.env.run()
        self.assertEqual(self.env.outbox(), [])
        self.assertEqual(self.env.items(), [])
        self.assertEqual((self.env.inbox("ONLY1")["state"], self.env.inbox("ONLY1")["reason"]), ("done", None))
        self.assertEqual([row[3] for row in positions(self.env)], ["ONLY1"])

    def test_invalid_report_lines_are_skipped_too(self):
        self.env.deliver(native("ONLY2", report(lon=None) + "\r\n\r\n", to=("QTH", "FCMS")))
        self.env.run()
        self.assertEqual(self.env.outbox(), [(reply_mid(SALT, "N0CALL", "ONLY2", 0, 4),
                                              qth_error_raw("ONLY2", "coordinates must be paired"))])
        self.assertEqual(self.env.items(), [])

    def test_empty_body_still_gets_help(self):
        self.env.deliver(native("EMPTY1", "", to=("QTH", "FCMS")))
        self.env.run()
        self.assertEqual([subject_of(raw) for _, raw in self.env.outbox()],
                         ["QTH - position report: invalid date", "FCMS - HELP"])

    def test_only_comments_and_blank_lines_still_get_help(self):
        self.env.deliver(native("EMPTY2", "\r\n; note\r\n", to=("QTH", "FCMS")))
        self.env.run()
        self.assertEqual([subject_of(raw) for _, raw in self.env.outbox()],
                         ["QTH - position report: invalid date", "FCMS - HELP"])

    def test_quoted_original_still_ends_the_commands(self):
        body = (report() + "HELP\r\n----- Message from FCMS sent 2026/11/25 04:00 -----\r\nNOPE\r\n")
        self.env.deliver(native("QUOTE1", body, to=("QTH", "FCMS")))
        self.env.run()
        self.assertEqual([subject_of(raw) for _, raw in self.env.outbox()],
                         ["FCMS - HELP"])
        self.assertEqual([row[3] for row in positions(self.env)], ["QUOTE1"])

    def test_undecodable_body_in_both_layers(self):
        self.env.deliver(native("UNDEC1", b"DATE: 2026/11/25 04:30\r\n\x81\x8d\r\n", to=("QTH", "FCMS")))
        self.env.run()
        self.assertEqual([subject_of(raw) for _, raw in self.env.outbox()],
                         ["FCMS - message: invalid body", "QTH - position report: invalid body"])

    def test_inquiry_layer_skips_report_lines(self):
        self.env.deliver(qth("INQ1", report() + "LIST\r\nNOPE!\r\n", subject="REQUEST", to=("QTH", "INQUIRY")))
        self.env.run()
        out = self.env.outbox()
        self.assertEqual([subject_of(raw) for _, raw in out],
                         ["INQUIRY - REQUEST: lines not understood", "INQUIRY: LIST"])
        self.assertIn(b"\r\nLine 5: NOPE! (invalid item)\r\n\r\nINQUIRY takes", out[0][1])
        self.assertNotIn(b"DATE", out[0][1])
        self.assertEqual([row[3] for row in positions(self.env)], ["INQ1"])
        self.assertEqual(self.env.inbox("INQ1")["reason"], None)

    def test_inquiry_layer_with_only_report_lines_gives_nothing(self):
        self.env.deliver(qth("INQ2", report(), subject="REQUEST", to=("QTH", "INQUIRY")))
        self.env.run()
        self.assertEqual(self.env.outbox(), [])
        self.assertEqual((self.env.inbox("INQ2")["state"], self.env.inbox("INQ2")["reason"]), ("done", None))
        self.assertEqual([row[3] for row in positions(self.env)], ["INQ2"])

    def test_inquiry_layer_without_qth_reads_report_lines(self):
        self.env.deliver(message("INQ3", report() + "LIST\r\n"))
        self.env.run()
        out = self.env.outbox()
        self.assertEqual([subject_of(raw) for _, raw in out],
                         ["INQUIRY - REQUEST: lines not understood", "INQUIRY: LIST"])
        self.assertIn(b"Line 1: DATE: 2026/11/25 04:30 (invalid item)", out[0][1])
        self.assertEqual(positions(self.env), [])

    def test_inquiry_empty_request_without_blanked_lines_is_still_an_error(self):
        self.env.deliver(qth("INQ4", "\r\n; note\r\n", subject="REQUEST", to=("QTH", "INQUIRY")))
        self.env.run()
        self.assertEqual([subject_of(raw) for _, raw in self.env.outbox()],
                         ["INQUIRY - REQUEST: empty request", "QTH - position report: invalid date"])

    def test_inquiry_subject_is_still_checked(self):
        self.env.deliver(qth("INQ5", report(), subject="POSITION REPORT", to=("QTH", "INQUIRY")))
        self.env.run()
        self.assertEqual([subject_of(raw) for _, raw in self.env.outbox()], ["INQUIRY - REQUEST: invalid subject"])
        self.assertEqual([row[3] for row in positions(self.env)], ["INQ5"])

    def test_line_ends_are_only_cr_and_lf(self):
        # U+0085 is a line end for str.splitlines(), not for the parser: the whole line is a DATE line.
        self.env.deliver(native("NEL1", "DATE: x\u0085HELP\r\n", to=("QTH", "FCMS")))
        self.env.run()
        self.assertEqual([subject_of(raw) for _, raw in self.env.outbox()], ["QTH - position report: invalid date"])
        self.assertEqual(self.env.items(), [])

    def test_key_is_trimmed_like_the_parser(self):
        self.env.deliver(native("NBSP1", "\u00a0Date: 2026/11/25 04:30\u2003\r\nHELP\r\n", to=("QTH", "FCMS")))
        self.env.run()
        self.assertEqual([subject_of(raw) for _, raw in self.env.outbox()], ["FCMS - HELP"])

    def test_only_ascii_letters_are_upper_cased(self):
        self.env.deliver(native("LONGS1", "DATE: 2026/11/25 04:30\r\n\u017fPEED: 1\r\n", to=("QTH", "FCMS")))
        self.env.run()
        self.assertEqual(self.env.outbox(), [self.rejected_reply("LONGS1", "Line 2: ?PEED: 1 (invalid characters)")])

    def test_service_verbs_named_like_keys(self):
        config = dataclasses.replace(self.env.config, services=(
            ServiceConfig(verb="DATE", handler="test", description="a service named DATE", options={}),))
        robot = self.env.robot(config=config)
        self.env.deliver(native("VERB1", "DATE\r\nDATE :x\r\nDATE 1\r\nDATE: 2026/11/25 04:30\r\n",
                                to=("QTH", "FCMS")))
        robot.run_once()  # dispatch only
        items = [(row["seq"], row["kind"], json.loads(row["request_json"])) for row in self.env.items("VERB1")]
        self.assertEqual(items, [
            (1, "command", {"kind": "service", "value": "DATE", "arguments": "", "choice": None}),
            (2, "command", {"kind": "service", "value": "DATE", "arguments": "1", "choice": None}),
        ])
        # "DATE :x" and "DATE: 2026/11/25 04:30" are report lines: a duplicate key for the QTH layer.
        self.assertEqual([subject_of(raw) for _, raw in self.env.outbox()],
                         ["QTH - position report: duplicate key"])


# ---------------------------------------------------------------------------
# Invalid reports
# ---------------------------------------------------------------------------

def invalid_bodies():
    """(reason, body) for every reason; each body is otherwise a full report."""
    return [
        ("body too large", report("2026/11/25 04:30", LAT_A, LON_A, "COMMENT: " + "x" * 9000)),
        ("invalid body", b"DATE: 2026/11/25 04:30\r\nLATITUDE: 11-30.0000N\r\nLONGITUDE: 022-15.0000W\r\n\x81\x8d\r\n"),
        ("duplicate key", report() + "DATE: 2026/11/25 04:31\r\n"),
        ("invalid date", report("2026/13/01 00:00")),
        ("invalid date", report(None)),
        ("invalid date", report("25/11/2026 04:30")),
        ("coordinates must be paired", report(lon=None)),
        ("coordinates must be paired", report(lat=None)),
        ("invalid coordinate", report(lat="91-00.0000N")),
        ("invalid coordinate", report(lon="22.25W")),
        ("invalid speed", report("2026/11/25 04:30", LAT_A, LON_A, "SPEED: fast")),
        ("invalid course", report("2026/11/25 04:30", LAT_A, LON_A, "COURSE: 400T")),
        ("comment too long", report("2026/11/25 04:30", LAT_A, LON_A, "COMMENT: " + "x" * 81)),
        ("date in the future", report("2026/11/25 05:34")),
    ]


class InvalidReportTests(unittest.TestCase):
    def setUp(self):
        self.env = env_with(self, "[limits]\ninvalid_per_day = 1000\nrequests_per_hour = 1000")

    def test_every_reason_gets_one_exact_reply(self):
        self.assertEqual({reason for reason, _ in invalid_bodies()}, set(REASONS))
        for number, (reason, body) in enumerate(invalid_bodies()):
            with self.subTest(reason=reason, number=number):
                mid = f"BAD{number:02d}"
                before = len(self.env.outbox())
                self.env.deliver(qth(mid, body))
                self.assertEqual(self.env.run(), 1)
                out = self.env.outbox()[before:]
                self.assertEqual(out, [(reply_mid(SALT, "N0CALL", mid, 0, 4), qth_error_raw(mid, reason))])
                inbox = self.env.inbox(mid)
                self.assertEqual((inbox["state"], inbox["reason"]), ("done", "parse_error"))
                reply = self.env.query("SELECT * FROM robot_replies WHERE reply_mid=?", (out[0][0],))[0]
                self.assertEqual((reply["account"], reply["item_id"], reply["kind"], reply["body_bytes"],
                                  reply["created_at"]),
                                 ("N0CALL", None, "error", len(crlf(body_text(*qth_error_lines(reason)))),
                                  "2026-11-25T04:33:00.000000Z"))
        self.assertEqual(positions(self.env), [])
        self.assertEqual(self.env.items(), [])

    def test_golden_reply(self):
        self.env.deliver(qth("BAD1", report(lat="91-00.0000N")))
        self.env.run()
        mid, raw = self.env.outbox()[0]
        self.assertEqual(mid, reply_mid(SALT, "N0CALL", "BAD1", 0, 4))
        self.assertEqual(raw, (
            f"Mid: {mid}\r\nDate: 2026/11/25 04:33\r\nType: Private\r\nFrom: FCMS\r\nTo: N0CALL\r\n"
            "Subject: QTH - position report: invalid coordinate\r\nMbo: N1TEST-10\r\nBody: 190\r\n\r\n"
            "Your position report could not be read: invalid coordinate.\r\n"
            "\r\n"
            "QTH takes position reports with a DATE line in UTC and LATITUDE and LONGITUDE lines.\r\n"
            "Send commands to FCMS.\r\n"
            "\r\n"
            "via N1TEST-10\r\n").encode("ascii"))
        # 59 + 0 + 84 + 22 + 0 + 13 characters in 6 lines, plus 6 CRLF = 190.
        self.assertEqual(len(QTH_TAKES), 84)

    def test_reply_names_the_configured_address(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = copy_basic(Path(temp.name))
        path.write_text(path.read_text().replace('[node]\n', '[node]\nservice_address = "NODE-A"\n'))
        robot = self.env.robot(config=load_config(path))
        self.env.deliver(qth("BAD1", report(lon=None)))
        robot.run_until_idle()
        self.assertEqual(self.env.outbox()[0][1],
                         qth_error_raw("BAD1", "coordinates must be paired", address="NODE-A"))

    def test_reply_never_holds_the_body(self):
        body = report("2026/11/25 03:17", "77-17.1717N", "133-31.3131W", "SPEED: SECRETSPEED",
                      "COMMENT: SECRETCOMMENT")
        self.env.deliver(qth("BAD1", body, extra=("X-Location: 55.555555N, 66.666666W (SECRETLOC)",)))
        self.env.run()
        (_, raw), = self.env.outbox()
        for text in (b"SECRET", b"77-17", b"1717", b"133-31", b"3131", b"77.28", b"133.52", b"03:17", b"55.55",
                     b"66.66"):
            self.assertNotIn(text, raw)
        self.assertEqual(raw, qth_error_raw("BAD1", "invalid speed"))

    def test_invalid_report_keeps_the_stored_position(self):
        self.env.deliver(qth("GOOD1", report("2026/11/25 04:20")))
        self.env.deliver(qth("BAD1", report("2026/11/25 04:30", LAT_B, LON_B, "COURSE: 999M")))
        self.env.run()
        self.assertEqual([row[3] for row in positions(self.env)], ["GOOD1"])

    def test_replies_are_printable_ascii(self):
        bodies = ["DATE: 2026/11/25 04:30\x00\r\n", "DATE: 2026/11/25 04:30\r\nLATITUDE: ١١-30.0000N\r\n"
                  "LONGITUDE: 022-15.0000W\r\n", "\x1b[31mDATE: x\r\n", "DATE: 2026/11/25 04:30\r\nCOMMENT: " + "é" * 81]
        for number, body in enumerate(bodies):
            self.env.deliver(qth(f"ASC{number}", body))
        self.env.run()
        out = self.env.outbox()
        self.assertEqual(len(out), 4)
        for _, raw in out:
            self.assertTrue(re.fullmatch(rb"[\x20-\x7e\r\n]*", raw), raw[:200])
        self.assertEqual([subject_of(raw) for _, raw in out], [
            "QTH - position report: invalid date", "QTH - position report: invalid coordinate",
            "QTH - position report: invalid date", "QTH - position report: comment too long"])


class FutureDateTests(unittest.TestCase):
    def setUp(self):
        self.env = RobotEnv(self)

    def test_exactly_sixty_minutes_ahead_is_accepted(self):
        self.env.deliver(qth("FUT1", report("2026/11/25 05:33")))
        self.env.run()
        self.assertEqual(positions(self.env)[0][1:4],
                         ("2026-11-25T05:33:00.000000Z", "2026-11-25T04:33:00.000000Z", "FUT1"))
        self.assertEqual(self.env.outbox(), [])

    def test_one_minute_more_is_refused(self):
        self.env.deliver(qth("FUT2", report("2026/11/25 05:34")))
        self.env.run()
        self.assertEqual(positions(self.env), [])
        self.assertEqual(self.env.outbox()[0][1], qth_error_raw("FUT2", "date in the future"))

    def test_seconds_of_received_at_count(self):
        self.env.clock.advance(0.5)
        self.env.deliver(qth("FUT3", report("2026/11/25 05:33")))  # 05:33:00 <= 05:33:00.5
        self.env.run()
        self.assertEqual(len(positions(self.env)), 1)

    def test_compared_with_received_at_not_the_worker_clock(self):
        self.env.deliver(qth("FUT4", report("2026/11/25 05:34")))
        self.env.deliver(qth("FUT5", report("2026/11/25 05:33", LAT_B, LON_B)))
        self.env.clock.advance(3 * 3600)  # the worker runs three hours later
        self.env.run()
        self.assertEqual(self.env.inbox("FUT4")["reason"], "parse_error")
        self.assertEqual([row[3] for row in positions(self.env)], ["FUT5"])
        self.assertEqual(subject_of(self.env.outbox()[0][1]), "QTH - position report: date in the future")

    def test_far_future_cannot_block_later_reports(self):
        self.env.deliver(qth("FUT6", report("9999/12/31 23:59", LAT_B, LON_B)))
        self.env.deliver(qth("NOW1", report("2026/11/25 04:30")))
        self.env.run()
        self.assertEqual([row[3] for row in positions(self.env)], ["NOW1"])


# ---------------------------------------------------------------------------
# Ordering of reports
# ---------------------------------------------------------------------------

class OrderingTests(unittest.TestCase):
    def setUp(self):
        self.env = RobotEnv(self)

    def test_newer_date_replaces(self):
        self.env.deliver(qth("R1", report("2026/11/25 04:10", LAT_A, LON_A)))
        self.env.run()
        self.env.clock.advance(60)
        self.env.deliver(qth("R2", report("2026/11/25 04:20", LAT_B, LON_B)))
        self.env.run()
        self.assertEqual(positions(self.env), [row_for("N0CALL", "2026-11-25T04:20:00.000000Z",
                                                       "2026-11-25T04:34:00.000000Z", "R2", B)])

    def test_older_date_is_not_stored(self):
        self.env.deliver(qth("R1", report("2026/11/25 04:20", LAT_B, LON_B)))
        self.env.run()
        self.env.clock.advance(60)
        self.env.deliver(qth("R2", report("2026/11/25 04:10", LAT_A, LON_A)))
        self.env.run()
        self.assertEqual(positions(self.env), [row_for("N0CALL", "2026-11-25T04:20:00.000000Z",
                                                       "2026-11-25T04:33:00.000000Z", "R1", B)])
        self.assertEqual(self.env.outbox(), [])
        self.assertEqual((self.env.inbox("R2")["state"], self.env.inbox("R2")["reason"]), ("done", None))

    def test_equal_date_received_later_replaces(self):
        self.env.deliver(qth("R1", report("2026/11/25 04:20", LAT_A, LON_A)))
        self.env.clock.advance(60)
        self.env.deliver(qth("R2", report("2026/11/25 04:20", LAT_B, LON_B)))
        self.env.run()
        self.assertEqual(positions(self.env), [row_for("N0CALL", "2026-11-25T04:20:00.000000Z",
                                                       "2026-11-25T04:34:00.000000Z", "R2", B)])

    def test_resent_report_refreshes_received_at(self):
        self.env.deliver(qth("R1", report()))
        self.env.run()
        self.env.clock.advance(30 * 86400)
        self.env.deliver(qth("R2", report()))
        self.env.run()
        self.assertEqual(positions(self.env), [row_for("N0CALL", "2026-11-25T04:30:00.000000Z",
                                                       "2026-12-25T04:33:00.000000Z", "R2", A)])

    def test_equal_date_and_time_larger_mid_wins_in_either_order(self):
        for order in (("QTHB", "QTHA"), ("QTHA", "QTHB")):
            with self.subTest(order=order):
                env = RobotEnv(self)
                for mid in order:
                    coords = (LAT_B, LON_B) if mid == "QTHB" else (LAT_A, LON_A)
                    env.deliver(qth(mid, report("2026/11/25 04:20", *coords)))
                env.run()
                self.assertEqual(positions(env), [row_for("N0CALL", "2026-11-25T04:20:00.000000Z",
                                                          "2026-11-25T04:33:00.000000Z", "QTHB", B)])

    def test_dispatch_order_does_not_change_the_result(self):
        self.env.deliver(qth("R1", report("2026/11/25 04:20", LAT_A, LON_A)))
        self.env.clock.advance(1)
        self.env.deliver(qth("R2", report("2026/11/25 04:20", LAT_B, LON_B)))
        with self.assertRaises(Crash):
            self.env.run(fault=fault_once("claim_inbox.after"))  # R1 is leased, then the worker dies
        self.env.run()  # R2 is dispatched first
        self.assertEqual([row[3] for row in positions(self.env)], ["R2"])
        self.env.clock.advance(10)  # R1's lease (until 04:33:11) has expired
        with self.assertLogs("federated_cms.robot", level="INFO") as logs:
            self.env.run()
        self.assertEqual(self.env.inbox("R1")["state"], "done")
        self.assertEqual(positions(self.env), [row_for("N0CALL", "2026-11-25T04:20:00.000000Z",
                                                       "2026-11-25T04:33:01.000000Z", "R2", B)])
        self.assertEqual(matching(log_events(logs), "position", "account=N0CALL", "mid=R1", "outcome=older"),
                         ["INFO"])

    def test_old_year_sorts_before_a_recent_one(self):
        self.env.deliver(qth("OLDY", report("0999/01/01 00:00", LAT_B, LON_B)))
        self.env.run()
        self.assertEqual(positions(self.env), [row_for("N0CALL", "0999-01-01T00:00:00.000000Z",
                                                       "2026-11-25T04:33:00.000000Z", "OLDY", B)])
        self.env.deliver(qth("NEWY", report("2026/11/25 04:20", LAT_A, LON_A)))
        self.env.deliver(qth("OLDZ", report("1000/01/01 00:00", LAT_B, LON_B)))
        self.env.run()
        self.assertEqual([row[1:4] for row in positions(self.env)],
                         [("2026-11-25T04:20:00.000000Z", "2026-11-25T04:33:00.000000Z", "NEWY")])


# ---------------------------------------------------------------------------
# position_for
# ---------------------------------------------------------------------------

class PositionForTests(unittest.TestCase):
    def setUp(self):
        self.env = RobotEnv(self)
        self.env.deliver(qth("QTH1", report("2026/11/25 04:30", LAT_A, LON_A)))
        self.env.deliver(qth("QTH2", report("2026/11/25 04:20", LAT_B, LON_B), sender="N1TEST"), account="N1TEST")
        self.env.run()

    def lookup(self, account, now):
        with self.env.db() as con:
            return robot_module.position_for(con, account, now)

    def test_returns_the_accounts_own_position(self):
        position = self.lookup("N0CALL", T0)
        self.assertIsInstance(position, robot_module.Position)
        self.assertEqual(position, robot_module.Position(
            latitude=11.5, longitude=-22.25,
            reported_at=datetime(2026, 11, 25, 4, 30, tzinfo=timezone.utc), received_at=T0))
        self.assertEqual(position.reported_at.utcoffset(), timedelta(0))
        self.assertEqual(position.received_at.utcoffset(), timedelta(0))
        other = self.lookup("N1TEST", T0)
        self.assertEqual((other.latitude, other.longitude), B)

    def test_fields_and_frozen(self):
        self.assertEqual([field.name for field in dataclasses.fields(robot_module.Position)],
                         ["latitude", "longitude", "reported_at", "received_at"])
        position = self.lookup("N0CALL", T0)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            position.latitude = 0.0

    def test_no_other_accounts_position(self):
        for account in ("N0CALL-1", "n0call", "N0CAL", "N2NONE", "", "%", "N0CALL OR 1=1"):
            with self.subTest(account=account):
                self.assertIsNone(self.lookup(account, T0))

    def test_expiry_boundary(self):
        self.assertIsNotNone(self.lookup("N0CALL", T0 + RETENTION - MICRO))
        self.assertIsNone(self.lookup("N0CALL", T0 + RETENTION))
        self.assertIsNone(self.lookup("N0CALL", T0 + RETENTION + DAY))
        self.assertEqual(len(positions(self.env)), 2)  # reading does not delete

    def test_now_in_another_timezone(self):
        eastern = timezone(timedelta(hours=-5))
        self.assertIsNotNone(self.lookup("N0CALL", (T0 + RETENTION - MICRO).astimezone(eastern)))
        self.assertIsNone(self.lookup("N0CALL", (T0 + RETENTION).astimezone(eastern)))

    def test_naive_now_is_refused(self):
        with self.assertRaises(ValueError):
            self.lookup("N0CALL", datetime(2026, 11, 25, 4, 33))

    def test_runs_exactly_one_select(self):
        con = self.env.db()
        try:
            for now in (T0, T0 + RETENTION + DAY):
                with self.subTest(now=now):
                    self.assertEqual(traced(con, lambda: robot_module.position_for(con, "N0CALL", now)),
                                     ["SELECT"])
            self.assertEqual(traced(con, lambda: robot_module.position_for(con, "N2NONE", T0)), ["SELECT"])
            self.assertFalse(con.in_transaction)
        finally:
            con.close()

    def test_old_year_round_trips(self):
        env = RobotEnv(self)
        env.deliver(qth("OLDY", report("0999/01/01 00:00")))
        env.run()
        with env.db() as con:
            position = robot_module.position_for(con, "N0CALL", T0)
        self.assertEqual(position.reported_at, datetime(999, 1, 1, tzinfo=timezone.utc))


# ---------------------------------------------------------------------------
# Pruning
# ---------------------------------------------------------------------------

def insert_position(env, account, received_at, mid="SEED1"):
    with env.db() as con:
        con.execute("INSERT INTO robot_positions (account, reported_at, received_at, mid, latitude, longitude) "
                    "VALUES (?, ?, ?, ?, ?, ?)", (account, stamp(received_at), stamp(received_at), mid, A[0], A[1]))


class PruneFunctionTests(unittest.TestCase):
    def setUp(self):
        self.env = RobotEnv(self)
        insert_position(self.env, "N0AAA", T0 - RETENTION - MICRO)
        insert_position(self.env, "N0BBB", T0 - RETENTION)
        insert_position(self.env, "N0CCC", T0 - RETENTION + MICRO)
        insert_position(self.env, "N0DDD", T0)

    def test_deletes_expired_rows_only(self):
        with self.env.db() as con:
            self.assertEqual(robot_module.prune_positions(con, T0), 2)
        self.assertEqual([row[0] for row in positions(self.env)], ["N0CCC", "N0DDD"])
        with self.env.db() as con:
            self.assertEqual(robot_module.prune_positions(con, T0), 0)

    def test_runs_exactly_one_delete(self):
        con = self.env.db()
        try:
            con.execute("BEGIN IMMEDIATE")
            result = []
            self.assertEqual(traced(con, lambda: result.append(robot_module.prune_positions(con, T0))), ["DELETE"])
            self.assertEqual(result, [2])
            self.assertTrue(con.in_transaction)
            con.execute("ROLLBACK")
        finally:
            con.close()
        self.assertEqual(len(positions(self.env)), 4)

    def test_naive_now_is_refused(self):
        with self.env.db() as con:
            with self.assertRaises(ValueError):
                robot_module.prune_positions(con, datetime(2026, 11, 25, 4, 33))
        self.assertEqual(len(positions(self.env)), 4)


class PruneTests(unittest.TestCase):
    def setUp(self):
        self.env = RobotEnv(self)
        self.env.deliver(qth("QTH1", report()))
        self.env.run()

    def test_ninety_days_boundary(self):
        self.env.clock.now = T0 + RETENTION - MICRO
        self.assertFalse(self.env.robot().run_once())
        self.assertEqual(len(positions(self.env)), 1)
        self.env.clock.now = T0 + RETENTION
        self.assertFalse(self.env.robot().run_once())
        self.assertEqual(positions(self.env), [])

    def test_first_call_prunes_even_with_work_queued(self):
        self.env.clock.now = T0 + RETENTION
        self.env.deliver(native("HELP1", "HELP"))
        robot = self.env.robot()
        self.assertTrue(robot.run_once())
        self.assertEqual(positions(self.env), [])
        self.assertEqual(self.env.inbox("HELP1")["state"], "done")

    def test_at_most_once_an_hour_per_robot(self):
        robot = self.env.robot()
        self.assertFalse(robot.run_once())  # prunes nothing; next prune at T0 + 1 h
        insert_position(self.env, "N1TEST", T0 - RETENTION + timedelta(minutes=30))
        self.env.clock.advance(30 * 60)
        robot.run_once()
        self.assertEqual(len(positions(self.env)), 2)  # expired but not yet due
        with self.env.db() as con:
            self.assertIsNone(robot_module.position_for(con, "N1TEST", self.env.clock()))
        self.env.clock.now = T0 + timedelta(hours=1) - MICRO
        robot.run_once()
        self.assertEqual(len(positions(self.env)), 2)
        self.env.clock.now = T0 + timedelta(hours=1)
        robot.run_once()
        self.assertEqual([row[0] for row in positions(self.env)], ["N0CALL"])

    def test_interval_counts_from_the_last_prune(self):
        robot = self.env.robot()
        robot.run_once()
        self.env.clock.advance(3600)
        robot.run_once()  # second prune at T0 + 1 h
        insert_position(self.env, "N1TEST", T0 - RETENTION + timedelta(hours=1, minutes=30))
        self.env.clock.now = T0 + timedelta(hours=2) - MICRO
        robot.run_once()
        self.assertEqual(len(positions(self.env)), 2)
        self.env.clock.now = T0 + timedelta(hours=2)
        robot.run_once()
        self.assertEqual(len(positions(self.env)), 1)

    def test_run_until_idle_counts_are_unchanged(self):
        insert_position(self.env, "N1TEST", T0 - RETENTION)
        self.assertEqual(self.env.run(), 0)
        self.assertEqual([row[0] for row in positions(self.env)], ["N0CALL"])

    def test_prune_event(self):
        insert_position(self.env, "N1TEST", T0 - RETENTION)
        insert_position(self.env, "N2TEST", T0 - RETENTION - DAY)
        with self.assertLogs("federated_cms.robot", level="DEBUG") as logs:
            self.env.robot().run_once()
            self.env.clock.advance(3600)
            self.env.robot().run_once()  # nothing to delete: no event
        events = log_events(logs)
        self.assertEqual(matching(events, "prune", "deleted=2"), ["INFO"])
        self.assertEqual(len([event for event in events if event[0] == "prune"]), 1)

    def test_crash_in_prune(self):
        for point in ("prune.before", "prune.inside", "prune.after"):
            with self.subTest(point=point):
                env = RobotEnv(self)
                insert_position(env, "N1TEST", T0 - RETENTION)
                fault = fault_once(point)
                with self.assertRaises(Crash):
                    env.robot(fault=fault).run_once()
                self.assertEqual(fault.state["hit"], 1)
                self.assertEqual(len(positions(env)), 0 if point == "prune.after" else 1)
                env.robot().run_once()
                self.assertEqual(positions(env), [])

    def test_prune_points_only_when_due(self):
        seen = []
        robot = self.env.robot(fault=seen.append)
        robot.run_once()
        robot.run_once()
        self.assertEqual([point for point in seen if point.startswith("prune.")],
                         ["prune.before", "prune.inside", "prune.after"])
        self.assertEqual(seen[:3], ["prune.before", "prune.inside", "prune.after"])

    def test_crash_inside_leaves_the_prune_due(self):
        insert_position(self.env, "N1TEST", T0 - RETENTION)
        state = {"crashed": False}

        def fault(name):
            if name == "prune.inside" and not state["crashed"]:
                state["crashed"] = True
                raise RuntimeError("disk full")
        robot = self.env.robot(fault=fault)
        with self.assertRaises(RuntimeError):
            robot.run_once()
        self.assertEqual(len(positions(self.env)), 2)
        robot.run_once()  # same object, same instant: still due
        self.assertEqual([row[0] for row in positions(self.env)], ["N0CALL"])

    def test_report_past_retention_at_dispatch_is_not_stored(self):
        env = RobotEnv(self)
        env.deliver(qth("LATE1", report()))
        env.clock.now = T0 + RETENTION  # the worker was stopped for 90 days
        with self.assertLogs("federated_cms.robot", level="INFO") as logs:
            env.run()
        self.assertEqual(positions(env), [])
        self.assertEqual(env.inbox("LATE1")["state"], "done")
        self.assertEqual(matching(log_events(logs), "position", "account=N0CALL", "mid=LATE1", "outcome=expired"),
                         ["INFO"])

    def test_expired_row_counts_as_no_row(self):
        env = RobotEnv(self)
        robot = env.robot()
        self.assertFalse(robot.run_once())  # this robot's next prune is at T0 + 1 h
        # An expired row with a later DATE, not yet pruned, does not hold back a new report.
        with env.db() as con:
            con.execute("INSERT INTO robot_positions VALUES ('N0CALL', '2026-11-25T04:31:00.000000Z', ?, 'GONE1', "
                        "1.0, 2.0)", (stamp(T0 - RETENTION),))
        env.deliver(qth("NEW1", report("2026/11/25 04:30")))
        robot.run_until_idle()
        self.assertEqual(positions(env), [row_for("N0CALL", "2026-11-25T04:30:00.000000Z",
                                                  "2026-11-25T04:33:00.000000Z", "NEW1", A)])


# ---------------------------------------------------------------------------
# Limits and loop rules
# ---------------------------------------------------------------------------

class LimitTests(unittest.TestCase):
    def test_reports_do_not_count_toward_requests_per_hour(self):
        env = env_with(self, "[limits]\nrequests_per_hour = 2")
        for minute in range(5):
            env.deliver(qth(f"HOUR{minute}", report(f"2026/11/25 04:2{minute}")))
            env.clock.advance(60)
        env.deliver(qth("HOURBAD", report(lon=None)))  # an invalid report does not count either
        env.run()
        self.assertEqual([env.inbox(f"HOUR{n}")["state"] for n in range(5)], ["done"] * 5)
        self.assertEqual([row[3] for row in positions(env)], ["HOUR4"])
        for number in range(3):
            env.deliver(native(f"REQ{number}", "HELP"))
        env.run()
        self.assertEqual([(env.inbox(f"REQ{n}")["state"], env.inbox(f"REQ{n}")["reason"]) for n in range(3)],
                         [("done", None), ("done", None), ("ignored", "limited")])

    def test_reports_are_not_stopped_by_requests_per_hour(self):
        env = env_with(self, "[limits]\nrequests_per_hour = 1")
        env.deliver(native("REQ0", "HELP"))
        env.deliver(native("REQ1", "HELP"))
        env.deliver(qth("HOUR0", report("2026/11/25 04:20")))
        env.deliver(qth("HOURBAD", report(lon=None)))
        env.run()
        self.assertEqual(env.inbox("REQ1")["reason"], "limited")
        self.assertEqual((env.inbox("HOUR0")["state"], env.inbox("HOUR0")["reason"]), ("done", None))
        self.assertEqual([row[3] for row in positions(env)], ["HOUR0"])
        self.assertEqual((env.inbox("HOURBAD")["state"], env.inbox("HOURBAD")["reason"]), ("done", "parse_error"))
        self.assertEqual([subject_of(raw) for _, raw in env.outbox()],
                         ["QTH - position report: coordinates must be paired", "FCMS - HELP"])

    def test_report_with_another_address_counts(self):
        env = env_with(self, "[limits]\nrequests_per_hour = 1")
        env.deliver(native("REQ0", "HELP"))
        env.deliver(native("BOTH0", report("2026/11/25 04:20"), to=("QTH", "FCMS")))
        env.deliver(qth("BOTH1", report("2026/11/25 04:21"), subject="REQUEST", to=("QTH", "INQUIRY")))
        env.run()
        self.assertEqual(env.inbox("BOTH0")["reason"], "limited")
        self.assertEqual(env.inbox("BOTH1")["reason"], "limited")
        self.assertEqual(positions(env), [])
        env.clock.advance(3600)
        env.deliver(native("BOTH2", report("2026/11/25 04:22"), to=("QTH", "FCMS")))
        env.run()
        self.assertEqual(env.inbox("BOTH2")["state"], "done")
        self.assertEqual([row[3] for row in positions(env)], ["BOTH2"])

    def test_invalid_reports_count_toward_invalid_per_day(self):
        env = env_with(self, "[limits]\ninvalid_per_day = 2")
        for number in range(3):
            env.deliver(qth(f"INV{number}", report(lon=None)))
        env.deliver(qth("INV3", report(), to=("QTH", "INQUIRY")))  # INQUIRY layer error at the limit
        env.run()
        self.assertEqual([env.inbox(f"INV{n}")["reason"] for n in range(4)],
                         ["parse_error", "parse_error", "invalid_limit", "invalid_limit"])
        self.assertEqual(len(env.outbox()), 2)
        self.assertEqual(positions(env), [])  # ignored messages store nothing

    def test_undelivered_max_drops_a_valid_report(self):
        env = env_with(self, "[limits]\nundelivered_max = 1")
        env.deliver(native("HELP1", "HELP"))
        env.run()
        env.deliver(qth("QTH1", report()))
        env.run()
        self.assertEqual((env.inbox("QTH1")["state"], env.inbox("QTH1")["reason"]), ("ignored", "limited"))
        self.assertEqual(positions(env), [])

    def test_error_reply_dropped_when_the_day_is_full(self):
        env = env_with(self, "[limits]\nmessages_per_day = 1")
        env.deliver(native("HELP1", "HELP"))
        env.run()
        env.deliver(qth("BAD1", report(lon=None)))
        env.run()
        self.assertEqual([subject_of(raw) for _, raw in env.outbox()], ["FCMS - HELP"])
        self.assertEqual((env.inbox("BAD1")["state"], env.inbox("BAD1")["reason"]), ("done", "parse_error"))

    def test_bytes_per_day_counts_the_error_reply(self):
        size = len(crlf(body_text(*qth_error_lines("coordinates must be paired"))))
        env = env_with(self, f"[limits]\nbytes_per_day = {size}")
        env.deliver(qth("BAD1", report(lon=None)))
        env.deliver(qth("BAD2", report(lat=None)))
        env.run()
        self.assertEqual([row["body_bytes"] for row in env.replies()], [size])

    def test_loop_rules_and_blocks_store_nothing(self):
        env = env_with(self, '[robot]\nblocked = ["N0BAD"]')
        env.deliver(qth("LOOP1", report(), sender="SERVICE"))
        env.deliver(qth("AUTO1", report(), extra=("Auto-Submitted: auto-generated",)))
        env.deliver(qth("BLK1", report(), sender="N0BAD"), account="N0BAD")
        env.deliver(qth("LOOP2", report()), account="QTH")
        with self.assertLogs("federated_cms.robot", level="INFO") as logs:
            env.run()
        self.assertEqual(env.inbox("LOOP1")["reason"], "loop_name")
        self.assertEqual(env.inbox("AUTO1")["reason"], "auto_submitted")
        self.assertEqual(env.inbox("BLK1", "N0BAD")["reason"], "blocked")
        self.assertEqual(env.inbox("LOOP2", "QTH")["reason"], "loop_name")
        self.assertEqual(positions(env), [])
        self.assertEqual(env.all_out(), [])
        self.assertEqual([event for event in log_events(logs) if event[0] == "position"], [])

    def test_own_reply_sent_to_qth_is_ignored(self):
        env = RobotEnv(self)
        env.deliver(qth("BAD1", report(lon=None)))
        env.run()
        mid, raw = env.outbox()[0]
        echoed = raw.replace(b"To: N0CALL", b"To: QTH").replace(b"From: FCMS", b"From: N0CALL")
        env.deliver(echoed)
        env.run()
        self.assertEqual((env.inbox(mid)["state"], env.inbox(mid)["reason"]), ("ignored", "loop_mid"))
        self.assertEqual(len(env.outbox()), 1)


# ---------------------------------------------------------------------------
# Crashes, leases and idempotency
# ---------------------------------------------------------------------------

POINTS = ("prune.before", "prune.inside", "prune.after", "claim_inbox.before", "claim_inbox.inside",
          "claim_inbox.after", "dispatch.before", "dispatch.inside", "dispatch.after")


class CrashTests(unittest.TestCase):
    def check_point(self, point, raw, mid):
        env = RobotEnv(self)
        env.deliver(raw)
        fault = fault_once(point)
        with self.assertRaises(Crash):
            env.run(fault=fault)
        self.assertEqual(fault.state["hit"], 1)
        inbox = env.inbox(mid)
        if point in ("claim_inbox.inside", "prune.before", "prune.inside", "prune.after", "claim_inbox.before"):
            self.assertEqual((inbox["state"], inbox["attempts"]), ("queued", 0))
        if point in ("claim_inbox.after", "dispatch.before", "dispatch.inside"):
            self.assertEqual((inbox["state"], inbox["attempts"]), ("processing", 1))
            self.assertEqual(positions(env), [])
            self.assertEqual(env.outbox(), [])
            self.assertEqual(env.replies(), [])
        if point == "dispatch.after":
            self.assertEqual(inbox["state"], "done")
        env.clock.advance(11)  # past the 10 s lease, same minute
        env.run()
        return env

    def test_valid_report_at_every_point(self):
        for point in POINTS:
            with self.subTest(point=point):
                env = self.check_point(point, qth("CR1", report()), "CR1")
                self.assertEqual(positions(env), [row_for("N0CALL", "2026-11-25T04:30:00.000000Z",
                                                          "2026-11-25T04:33:00.000000Z", "CR1", A)])
                self.assertEqual(env.outbox(), [])
                self.assertEqual(env.inbox("CR1")["state"], "done")

    def test_invalid_report_at_every_point(self):
        for point in POINTS:
            with self.subTest(point=point):
                env = self.check_point(point, qth("CR2", report(lon=None)), "CR2")
                self.assertEqual(env.outbox(), [(reply_mid(SALT, "N0CALL", "CR2", 0, 4),
                                                 qth_error_raw("CR2", "coordinates must be paired"))])
                self.assertEqual(len(env.replies()), 1)
                self.assertEqual((env.inbox("CR2")["state"], env.inbox("CR2")["reason"]), ("done", "parse_error"))
                self.assertEqual(positions(env), [])

    def test_attempts_limit(self):
        env = RobotEnv(self)
        env.deliver(qth("CR3", report()))

        def always(name):
            if name == "dispatch.inside":
                raise Crash(name)
        for _ in range(3):
            with self.assertRaises(Crash):
                env.run(fault=always)
            env.clock.advance(11)
        env.run(fault=always)
        row = env.inbox("CR3")
        self.assertEqual((row["state"], row["reason"], row["attempts"]), ("failed", "attempts", 3))
        self.assertEqual(positions(env), [])
        self.assertEqual(env.outbox(), [])

    def test_stale_dispatch_cannot_store(self):
        env = RobotEnv(self)
        env.deliver(qth("CR4", report()))
        with self.assertLogs("federated_cms.robot", level="INFO") as logs:
            env.robot(fault=fault_once("dispatch.before", action=lambda: env.clock.advance(10))).run_once()
            env.robot(fault=fault_once("dispatch.before", action=lambda: env.clock.advance(10))).run_once()
        self.assertEqual(positions(env), [])
        self.assertEqual(matching(log_events(logs), "stale", "account=N0CALL", "mid=CR4"), ["INFO", "INFO"])
        self.assertEqual([event for event in log_events(logs) if event[0] == "position"], [])
        env.run()
        self.assertEqual([row[3] for row in positions(env)], ["CR4"])

    def test_stale_dispatch_cannot_overwrite_a_newer_takeover(self):
        env = RobotEnv(self)
        env.deliver(qth("CR5", report()))

        def takeover():
            env.clock.advance(10)
            env.run()  # a second worker takes the expired lease and finishes
        env.robot(fault=fault_once("dispatch.before", action=takeover)).run_once()
        self.assertEqual(env.inbox("CR5")["attempts"], 2)
        self.assertEqual(positions(env), [row_for("N0CALL", "2026-11-25T04:30:00.000000Z",
                                                  "2026-11-25T04:33:00.000000Z", "CR5", A)])

    def test_replayed_dispatch_writes_the_same_row(self):
        env = RobotEnv(self)
        env.deliver(qth("RP1", report()))
        env.deliver(qth("RP2", report(lat=None)))
        env.run()
        before_positions = positions(env)
        before_out = env.outbox()
        with env.db() as con:
            con.execute("UPDATE robot_inbox SET state='queued', reason=NULL, attempts=0, lease_token=NULL, "
                        "lease_until=NULL, finished_at=NULL")
        env.clock.advance(86400)
        with self.assertLogs("federated_cms.robot", level="INFO") as logs:
            env.run()
        self.assertEqual(positions(env), before_positions)
        self.assertEqual(env.outbox(), before_out)
        self.assertEqual(len(env.replies()), 1)
        self.assertEqual(matching(log_events(logs), "position", "mid=RP1", "outcome=stored"), ["INFO"])

    def test_duplicate_delivery_is_one_request(self):
        env = RobotEnv(self)
        raw = qth("DUP1", report())
        self.assertTrue(env.deliver(raw))
        self.assertFalse(env.deliver(raw))
        env.run()
        self.assertEqual(len(env.query("SELECT * FROM robot_inbox")), 1)
        self.assertEqual(len(positions(env)), 1)


# ---------------------------------------------------------------------------
# Logging and privacy
# ---------------------------------------------------------------------------

SECRET_TEXT = ("77-17", "1717", "133-31", "3131", "77.28", "133.52", "-133", "03:17", "T03:", "2026/11",
               "SECRET", "12.5", "271", "55.55", "66.66")


class PrivacyTests(unittest.TestCase):
    def test_logs_never_hold_position_data(self):
        env = env_with(self, "[limits]\ninvalid_per_day = 100\nrequests_per_hour = 100")
        secret = report("2026/11/25 03:17", "77-17.1717N", "133-31.3131W", "SPEED: 12.5", "COURSE: 271T",
                        "COMMENT: SECRETCOMMENT")
        location = ("X-Location: 55.555555N, 66.666666W (SECRETLOC)",)
        with self.assertLogs("federated_cms.robot", level="DEBUG") as logs:
            env.deliver(qth("PRIVA", secret, extra=location))
            env.deliver(qth("PRIVB", secret.replace("03:17", "03:16"), extra=location))  # older
            env.deliver(qth("PRIVC", secret.replace("SPEED: 12.5", "SPEED: SECRETSPEED")))  # invalid
            env.deliver(qth("PRIVD", "DATE: 2026/11/25 03:17\r\nCOMMENT: SECRET 77-17.1717N\r\n"))
            env.deliver(native("PRIVE", "HELP\r\n", extra=location))
            env.deliver(qth("PRIVF", secret, to=("QTH", "INQUIRY", "FCMS")))
            env.run()
            env.clock.now = T0 + RETENTION + DAY
            env.robot().run_once()
        output = "\n".join(logs.output)
        for text in SECRET_TEXT:
            self.assertNotIn(text, output)
        events = log_events(logs)
        self.assertEqual(matching(events, "position", "account=N0CALL", "mid=PRIVA", "outcome=stored"), ["INFO"])
        self.assertEqual(matching(events, "position", "account=N0CALL", "mid=PRIVB", "outcome=older"), ["INFO"])
        self.assertEqual(matching(events, "position", "account=N0CALL", "mid=PRIVC", "outcome=invalid",
                                  "reason=invalid_speed"), ["INFO"])
        self.assertEqual(matching(events, "position", "account=N0CALL", "mid=PRIVD", "outcome=no_coordinates"),
                         ["INFO"])
        self.assertEqual(matching(events, "position", "mid=PRIVE"), [])
        self.assertEqual(matching(events, "prune", "deleted=1"), ["INFO"])

    def test_reason_tokens(self):
        env = env_with(self, "[limits]\ninvalid_per_day = 100\nrequests_per_hour = 100")
        with self.assertLogs("federated_cms.robot", level="INFO") as logs:
            for number, (reason, body) in enumerate(invalid_bodies()):
                env.deliver(qth(f"TOK{number:02d}", body))
            env.run()
        events = log_events(logs)
        for number, (reason, _) in enumerate(invalid_bodies()):
            with self.subTest(reason=reason):
                token = "reason=" + reason.replace(" ", "_")
                self.assertEqual(matching(events, "position", "account=N0CALL", f"mid=TOK{number:02d}",
                                          "outcome=invalid", token), ["INFO"])

    def test_exception_text_is_not_logged(self):
        env = RobotEnv(self)
        env.deliver(qth("EXC1", report("2026/11/25 03:17", "77-17.1717N", "133-31.3131W")))

        def broken(con, now):
            raise sqlite3.OperationalError("77-17.1717N SECRET")
        with self.assertLogs("federated_cms.robot", level="DEBUG") as logs:
            env.run()
            with patch.object(robot_module, "prune_positions", side_effect=broken):
                with self.assertRaises(robot_module.StoreUnavailable):
                    env.robot().run_once()
        output = "\n".join(logs.output)
        for text in SECRET_TEXT:
            self.assertNotIn(text, output)

    def test_positions_are_never_in_another_accounts_mail(self):
        env = RobotEnv(self)
        env.deliver(qth("OTHER1", report("2026/11/25 03:17", "77-17.1717N", "133-31.3131W"), sender="N1TEST"),
                    account="N1TEST")
        env.deliver(native("MINE1", "HELP\r\n"))
        env.deliver(message("MINE2", "LIST\r\nNODE_INFO\r\nNOPE\r\n"))
        env.deliver(qth("MINE3", report(lon=None)))
        env.deliver(native("MINE4", "WX\r\n", to=("QTH", "FCMS")))
        env.run()
        out = env.outbox("N0CALL")
        self.assertGreaterEqual(len(out), 5)
        for _, raw in out:
            for text in (b"77-17", b"1717", b"133-31", b"3131", b"77.28", b"133.52"):
                self.assertNotIn(text, raw)
        self.assertEqual(env.outbox("N1TEST"), [])
        with env.db() as con:
            self.assertIsNone(robot_module.position_for(con, "N0CALL", T0))


# ---------------------------------------------------------------------------
# Hostile input
# ---------------------------------------------------------------------------

class HostileTests(unittest.TestCase):
    def setUp(self):
        self.env = env_with(self, "[limits]\ninvalid_per_day = 100\nrequests_per_hour = 100")

    def test_huge_body(self):
        self.env.deliver(qth("HUGE1", report() + "COMMENT: x\r\n" + "A" * 60000 + "\r\n"))
        self.env.run()
        (_, raw), = self.env.outbox()
        self.assertEqual(raw, qth_error_raw("HUGE1", "body too large"))
        self.assertEqual(positions(self.env), [])

    def test_many_lines(self):
        self.env.deliver(qth("LINES1", report() + "x\r\n" * 2700))
        self.env.run()
        self.assertEqual([row[3] for row in positions(self.env)], ["LINES1"])
        self.assertEqual(self.env.outbox(), [])

    def test_sql_text_in_fields(self):
        self.env.deliver(qth("SQL1", report("2026/11/25 04:30", LAT_A, LON_A,
                                            "COMMENT: '); DROP TABLE robot_positions; --")))
        self.env.run()
        self.assertEqual([row[3] for row in positions(self.env)], ["SQL1"])

    def test_header_tricks_do_not_make_a_report(self):
        self.env.deliver(message("TRK1", report(), to=("N0CALL\rTo: QTH",)))
        self.env.deliver(message("TRK2", report(), to=("QTH ",)))
        self.env.deliver(message("TRK3", report(), to=("SERVICE",)))
        self.env.run()
        for mid in ("TRK1", "TRK2", "TRK3"):
            self.assertIsNone(self.env.inbox(mid))
        self.assertEqual(positions(self.env), [])

    def test_many_accounts(self):
        for number in range(30):
            account = f"N{number}TST"
            self.env.deliver(qth(f"ACC{number}", report(), sender=account), account=account)
        self.env.run()
        self.assertEqual(len(positions(self.env)), 30)
        self.assertEqual({row[0] for row in positions(self.env)}, {f"N{n}TST" for n in range(30)})

    def test_cp1252_body(self):
        self.env.deliver(qth("CP1", report("2026/11/25 04:30", LAT_A, LON_A).encode("ascii") +
                             b"COMMENT: caf\xe9\r\n"))
        self.env.run()
        self.assertEqual([row[3] for row in positions(self.env)], ["CP1"])


# ---------------------------------------------------------------------------
# Review additions: QTH cap, prune timing, parser reasons, boundaries
# ---------------------------------------------------------------------------

class QthCapTests(unittest.TestCase):
    def deliver_sixty(self, env):
        for number in range(60):
            env.deliver(qth(f"CAP{number:02d}", report("2026/11/25 04:30")))
            env.clock.advance(1)

    def test_constant(self):
        self.assertEqual(robot_module.QTH_PER_HOUR, 60)

    def test_sixtieth_is_stored_sixty_first_is_limited(self):
        env = RobotEnv(self)
        self.deliver_sixty(env)
        env.deliver(qth("CAP60", report("2026/11/25 04:31", LAT_B, LON_B)))
        env.run()
        self.assertEqual([env.inbox(f"CAP{n:02d}")["state"] for n in range(60)], ["done"] * 60)
        self.assertEqual((env.inbox("CAP60")["state"], env.inbox("CAP60")["reason"]), ("ignored", "limited"))
        self.assertEqual(positions(env), [row_for("N0CALL", "2026-11-25T04:30:00.000000Z",
                                                  "2026-11-25T04:33:59.000000Z", "CAP59", A)])
        self.assertEqual(env.outbox(), [])

    def test_sixty_first_invalid_report_gets_no_reply(self):
        env = RobotEnv(self)
        self.deliver_sixty(env)
        env.deliver(qth("CAP60", report(lon=None)))
        env.run()
        self.assertEqual((env.inbox("CAP60")["state"], env.inbox("CAP60")["reason"]), ("ignored", "limited"))
        self.assertEqual(env.outbox(), [])

    def test_window_rolls(self):
        env = RobotEnv(self)
        self.deliver_sixty(env)
        env.deliver(qth("CAP60", report("2026/11/25 04:31")))
        env.clock.now = T0 + timedelta(seconds=3660)  # CAP00 to CAP59 and CAP60 are all an hour old or more
        env.deliver(qth("CAP61", report("2026/11/25 05:30", LAT_B, LON_B)))
        env.run()
        self.assertEqual(env.inbox("CAP61")["state"], "done")
        self.assertEqual([row[3] for row in positions(env)], ["CAP61"])

    def test_other_requests_do_not_count_toward_the_cap(self):
        env = env_with(self, "[limits]\nrequests_per_hour = 1000")
        for number in range(5):
            env.deliver(native(f"REQ{number}", "HELP"))
        self.deliver_sixty(env)
        env.deliver(native("BOTH1", report("2026/11/25 04:31", LAT_B, LON_B), to=("QTH", "FCMS")))
        env.run()
        self.assertEqual(env.inbox("CAP59")["state"], "done")
        self.assertEqual(env.inbox("BOTH1")["state"], "done")
        self.assertEqual([row[3] for row in positions(env)], ["BOTH1"])


class PruneTimingTests(unittest.TestCase):
    def setUp(self):
        self.env = RobotEnv(self)

    def recording_fault(self, crash_at):
        seen = []
        state = {"crashed": False}

        def fault(name):
            seen.append(name)
            if name == crash_at and not state["crashed"]:
                state["crashed"] = True
                raise Crash(name)
        return fault, seen

    def test_crash_at_prune_after_does_not_prune_again_within_the_hour(self):
        fault, seen = self.recording_fault("prune.after")
        robot = self.env.robot(fault=fault)
        with self.assertRaises(Crash):
            robot.run_once()
        insert_position(self.env, "N1TEST", T0 - RETENTION - DAY)
        del seen[:]
        self.env.clock.now = T0 + timedelta(hours=1) - MICRO
        robot.run_once()
        self.assertEqual([name for name in seen if name.startswith("prune.")], [])
        self.assertEqual(len(positions(self.env)), 1)
        self.env.clock.now = T0 + timedelta(hours=1)
        robot.run_once()
        self.assertEqual(positions(self.env), [])

    def test_crash_at_prune_before_stays_due(self):
        insert_position(self.env, "N1TEST", T0 - RETENTION - DAY)
        fault, seen = self.recording_fault("prune.before")
        robot = self.env.robot(fault=fault)
        with self.assertRaises(Crash):
            robot.run_once()
        self.assertEqual(len(positions(self.env)), 1)
        robot.run_once()  # same object, same instant
        self.assertEqual(seen.count("prune.before"), 2)
        self.assertEqual(positions(self.env), [])

    def test_clock_moving_back_more_than_an_hour_makes_prune_due(self):
        robot = self.env.robot()
        robot.run_once()  # prune at T0; next at T0 + 1 h
        insert_position(self.env, "N1TEST", T0 - RETENTION - DAY)
        robot.run_once()  # same instant: not due
        self.assertEqual(len(positions(self.env)), 1)
        self.env.clock.now = T0 - timedelta(minutes=30)  # next prune is 1 h 30 min ahead
        robot.run_once()
        self.assertEqual(positions(self.env), [])

    def test_clock_moving_back_exactly_to_the_last_prune_is_not_due(self):
        robot = self.env.robot()
        self.env.clock.advance(60)
        robot.run_once()  # prune at T0 + 1 min; next at T0 + 1 h 1 min
        insert_position(self.env, "N1TEST", T0 - RETENTION - DAY)
        self.env.clock.now = T0 + timedelta(minutes=1)
        robot.run_once()  # exactly one hour before the next prune
        self.assertEqual(len(positions(self.env)), 1)
        self.env.clock.now = T0 + timedelta(minutes=1) - MICRO
        robot.run_once()  # more than one hour before it
        self.assertEqual(positions(self.env), [])


class ParserReasonTests(unittest.TestCase):
    def test_unknown_reason_is_invalid_body(self):
        env = RobotEnv(self)
        env.deliver(qth("ODD1", report()))
        with patch.object(inquiry, "parse_position_report", side_effect=PositionReportError("SECRET 77-17")):
            with self.assertLogs("federated_cms.robot", level="DEBUG") as logs:
                env.run()
        self.assertEqual(env.outbox(), [(reply_mid(SALT, "N0CALL", "ODD1", 0, 4), qth_error_raw("ODD1", "invalid body"))])
        for _, _, raw in env.all_out():
            self.assertNotIn(b"SECRET", raw)
            self.assertNotIn(b"77-17", raw)
        output = "\n".join(logs.output)
        self.assertNotIn("SECRET", output)
        self.assertNotIn("77-17", output)
        self.assertEqual(matching(log_events(logs), "position", "mid=ODD1", "outcome=invalid", "reason=invalid_body"),
                         ["INFO"])
        self.assertEqual(positions(env), [])

    def test_known_reasons_pass_through(self):
        for reason in REASONS[:-1]:
            with self.subTest(reason=reason):
                env = RobotEnv(self)
                env.deliver(qth("ODD2", report()))
                with patch.object(inquiry, "parse_position_report", side_effect=PositionReportError(reason)):
                    env.run()
                self.assertEqual(env.outbox()[0][1], qth_error_raw("ODD2", reason))


class BoundaryTests(unittest.TestCase):
    def setUp(self):
        self.env = RobotEnv(self)

    def test_received_with_seconds_and_date_just_over_an_hour(self):
        self.env.clock.advance(30)  # received 04:33:30
        self.env.deliver(qth("SEC1", report("2026/11/25 05:34")))
        self.env.run()
        self.assertEqual(self.env.outbox()[0][1], qth_error_raw("SEC1", "date in the future"))
        self.assertEqual(positions(self.env), [])

    def test_received_one_microsecond_after_the_cutoff_is_stored(self):
        self.env.deliver(qth("EDGE1", report()))
        self.env.clock.now = T0 + RETENTION - MICRO  # received_at is cutoff + 1 microsecond
        self.env.run()
        self.assertEqual([row[3] for row in positions(self.env)], ["EDGE1"])

    def test_x_location_never_reaches_a_robot_table(self):
        self.env.deliver(qth("XLOC1", report("2026/11/25 04:30", LAT_B, LON_B),
                             extra=("X-Location: 55.555555N, 66.666666W (Grid square)",)))
        self.env.run()
        self.assertEqual(positions(self.env), [row_for("N0CALL", "2026-11-25T04:30:00.000000Z",
                                                       "2026-11-25T04:33:00.000000Z", "XLOC1", B)])
        tables = [row["name"] for row in self.env.query(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'robot_%'")]
        self.assertIn("robot_positions", tables)
        for table in tables:
            for row in self.env.query(f'SELECT * FROM "{table}"'):
                for value in tuple(row):
                    if isinstance(value, str):
                        self.assertNotIn("55.55", value, table)
                        self.assertNotIn("66.66", value, table)
                    elif isinstance(value, float):
                        self.assertFalse(abs(abs(value) - 55.555555) < 0.01 or abs(abs(value) - 66.666666) < 0.01,
                                         table)


if __name__ == "__main__":
    unittest.main()
