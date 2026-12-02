"""The robot on a database no client has used yet.

The B2F server creates the shared mailbox tables when a client first
connects. The robot must not depend on that: its janitor deletes old QTH
mail from those tables on its first pass.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from federated_cms import SQLiteStore
from federated_cms.robot import Robot
from federated_cms.robot_config import load_config
from tests.robot_helpers import BASIC

NOW = datetime(2026, 11, 25, 4, 33, tzinfo=timezone.utc)


class FreshDatabaseTests(unittest.TestCase):
    def test_first_pass_without_a_client(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lab.sqlite3"
            store = SQLiteStore(path)
            store.initialize()
            robot = Robot(store, load_config(BASIC), clock=lambda: NOW)
            robot.run_once()  # raised StoreUnavailable: no such table
            con = sqlite3.connect(path)
            try:
                names = {row[0] for row in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
            finally:
                con.close()
            self.assertLessEqual(
                {"shared_lab_mailbox_messages", "shared_lab_mailbox_sessions"}, names)


if __name__ == "__main__":
    unittest.main()
