"""Durable, lease-based inquiry robot for the laboratory mailbox."""

from __future__ import annotations
import argparse
import base64
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
import email.utils
import hashlib
import importlib.metadata
import json
import logging
import re
import secrets
import sqlite3
import sys
import time
import threading
import signal
from urllib.parse import urlsplit

from . import inquiry, b2_message, fetch, plaintext
from .robot_config import ConfigError, RobotConfig, Limits, CatalogEntry, ServiceConfig, load_config
from .store import SQLiteStore, StoreUnavailable

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS robot_meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS robot_inbox (account TEXT NOT NULL, mid TEXT NOT NULL, addresses
TEXT NOT NULL, received_at TEXT NOT NULL, state TEXT NOT NULL CHECK (state IN
('queued','processing','done','failed','ignored')), reason TEXT, attempts INTEGER NOT NULL
DEFAULT 0, next_attempt_at TEXT NOT NULL, lease_token TEXT, lease_until TEXT, finished_at TEXT,
PRIMARY KEY (account, mid));
CREATE INDEX IF NOT EXISTS robot_inbox_ready ON robot_inbox(state, next_attempt_at);
CREATE INDEX IF NOT EXISTS robot_inbox_account_time ON robot_inbox(account, received_at);
CREATE TABLE IF NOT EXISTS robot_items (id INTEGER PRIMARY KEY, account TEXT NOT NULL, mid TEXT
NOT NULL, seq INTEGER NOT NULL, kind TEXT NOT NULL CHECK (kind IN
('list','help','catalog','url','command','choice','more')), request_json TEXT NOT NULL, state
TEXT NOT NULL CHECK (state IN ('ready','processing','waiting','done','failed','limited')),
steps INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, deadline TEXT NOT NULL,
lease_token TEXT, lease_until TEXT, error TEXT, created_at TEXT NOT NULL, finished_at TEXT,
UNIQUE (account, mid, seq), FOREIGN KEY (account, mid) REFERENCES robot_inbox(account, mid));
CREATE INDEX IF NOT EXISTS robot_items_state ON robot_items(state, deadline);
CREATE TABLE IF NOT EXISTS robot_replies (account TEXT NOT NULL, reply_mid TEXT NOT NULL,
item_id INTEGER, kind TEXT NOT NULL CHECK (kind IN ('content','menu','error','notice')),
body_bytes INTEGER NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY (account, reply_mid));
CREATE INDEX IF NOT EXISTS robot_replies_account_time ON robot_replies(account, created_at);
CREATE INDEX IF NOT EXISTS robot_replies_mid ON robot_replies(reply_mid);
CREATE TABLE IF NOT EXISTS robot_counters (day TEXT NOT NULL, name TEXT NOT NULL, value INTEGER
NOT NULL, PRIMARY KEY (day, name));
CREATE TABLE IF NOT EXISTS robot_positions (
account TEXT PRIMARY KEY, reported_at TEXT NOT NULL, received_at TEXT NOT NULL,
mid TEXT NOT NULL, latitude REAL NOT NULL, longitude REAL NOT NULL);
CREATE INDEX IF NOT EXISTS robot_positions_received ON robot_positions(received_at);
CREATE TABLE IF NOT EXISTS fetch_cache (
key TEXT PRIMARY KEY, service TEXT NOT NULL, url TEXT NOT NULL, status INTEGER NOT NULL,
content_type TEXT, content BLOB NOT NULL, bytes INTEGER NOT NULL, fetched_at TEXT NOT NULL,
fresh_until TEXT NOT NULL, stale_until TEXT NOT NULL, last_used_at TEXT NOT NULL,
last_error TEXT, last_error_at TEXT);
CREATE INDEX IF NOT EXISTS fetch_cache_lru ON fetch_cache(last_used_at);
CREATE INDEX IF NOT EXISTS fetch_cache_stale ON fetch_cache(stale_until);
CREATE TABLE IF NOT EXISTS fetch_tasks (
key TEXT PRIMARY KEY, service TEXT NOT NULL, url TEXT NOT NULL, accept TEXT NOT NULL,
max_bytes INTEGER NOT NULL, host TEXT NOT NULL, freshness INTEGER NOT NULL,
max_stale INTEGER NOT NULL, reason TEXT NOT NULL CHECK (reason IN ('demand','schedule')),
attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT NOT NULL, lease_token TEXT,
lease_until TEXT, last_error TEXT, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS fetch_tasks_ready ON fetch_tasks(next_attempt_at);
CREATE INDEX IF NOT EXISTS fetch_tasks_host ON fetch_tasks(host);
CREATE TABLE IF NOT EXISTS fetch_hosts (host TEXT PRIMARY KEY,
consecutive_failures INTEGER NOT NULL DEFAULT 0, down_until TEXT, last_success_at TEXT,
last_error TEXT, last_attempt_at TEXT NOT NULL, failure_key TEXT,
failure_keys INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS fetch_log (started_at TEXT NOT NULL, host TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS fetch_log_started ON fetch_log(started_at);
CREATE TABLE IF NOT EXISTS robot_item_waits (
item_id INTEGER NOT NULL REFERENCES robot_items(id) ON DELETE CASCADE,
cache_key TEXT NOT NULL, error TEXT, PRIMARY KEY (item_id, cache_key));
CREATE INDEX IF NOT EXISTS robot_item_waits_key ON robot_item_waits(cache_key);

"""

POSITION_RETENTION = timedelta(days=90)
POSITION_FUTURE_LIMIT = timedelta(minutes=60)
PRUNE_INTERVAL = timedelta(hours=1)
QTH_PER_HOUR = 60


@dataclass(frozen=True)
class Position:
    """A retained position and its report and receipt times."""

    latitude: float
    longitude: float
    reported_at: datetime
    received_at: datetime


def initialize_schema(con):
    """Create the robot tables without inserting metadata."""
    con.executescript(SCHEMA)


def stamp(value):
    """Handle stamp."""
    value = value.astimezone(timezone.utc)
    return f'{value.year:04d}' + value.strftime('-%m-%dT%H:%M:%S.%fZ')


def position_for(con, account, now):
    """Read an account's position if it has not expired."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('naive time')
    row = con.execute(
        'SELECT latitude,longitude,reported_at,received_at FROM robot_positions WHERE account=?',
        (account,),
    ).fetchone()
    if row is None or row[3] <= stamp(now - POSITION_RETENTION):
        return None
    return Position(
        row[0], row[1], datetime.fromisoformat(row[2].replace('Z', '+00:00')),
        datetime.fromisoformat(row[3].replace('Z', '+00:00')),
    )


def prune_positions(con, now):
    """Delete expired positions in the caller's transaction."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('naive time')
    return con.execute(
        'DELETE FROM robot_positions WHERE received_at <= ?', (stamp(now - POSITION_RETENTION),)
    ).rowcount


def _blank_report_lines(body):
    """Blank position fields while preserving their line endings."""
    parts = re.split(r'(\r\n|\r|\n)', body)
    blanked = False
    for index in range(0, len(parts), 2):
        line = parts[index]
        if index == 0:
            line = line.removeprefix('\ufeff')
        key, sep, _ = line.partition(':')
        key = key.strip().translate(
            str.maketrans('abcdefghijklmnopqrstuvwxyz', 'ABCDEFGHIJKLMNOPQRSTUVWXYZ')
        )
        if sep and key in {'DATE', 'LATITUDE', 'LONGITUDE', 'SPEED', 'COURSE', 'COMMENT'}:
            parts[index] = ''
            blanked = True
    return ''.join(parts), blanked


def classify(raw, *, service_address):
    """Identify robot recipients in validated To headers."""
    inquiry.check_service_address(service_address)
    found = set()
    for name, value in b2_message.message_headers(raw):
        if name != 'to':
            continue
        for part in re.split('[,;]', value.decode('latin-1')):
            part = part.strip(' \t')
            if not part or any(not ' ' <= c <= '~' for c in part):
                continue
            try:
                local = inquiry.address_local_part(part)
            except ValueError:
                continue
            if local in {'INQUIRY', 'QTH', service_address}:
                found.add(local)
    return frozenset(found)


def robot_addresses(raw, *, service_address):
    """Classify safely at an untrusted input boundary."""
    try:
        return classify(raw, service_address=service_address)
    except Exception:
        return frozenset()


def enqueue_inbound(con, account, mid, raw, received_at):
    """Queue robot mail as part of the caller's transaction."""
    row = con.execute("SELECT value FROM robot_meta WHERE name='service_address'").fetchone()
    address = row[0] if row else inquiry.DEFAULT_SERVICE_ADDRESS
    try:
        inquiry.check_service_address(address)
    except (TypeError, ValueError):
        address = inquiry.DEFAULT_SERVICE_ADDRESS
    now = stamp(received_at)
    try:
        addresses = classify(raw, service_address=address)
    except Exception as exc:
        con.execute(
            'INSERT OR IGNORE INTO robot_inbox (account,mid,addresses,received'
            '_at,state,reason,attempts,next_attempt_at,finished_at) VALUES '
            "(?,?,'',?,'ignored','unreadable',0,?,?)",
            (account, mid, now, now, now),
        )
        log.warning(
            'event=unreadable account=%s mid=%s error_class=%s', account, mid, type(exc).__name__
        )
        return False
    if not addresses:
        return False
    return (
        con.execute(
            'INSERT OR IGNORE INTO robot_inbox (account,mid,addresses,received'
            "_at,state,attempts,next_attempt_at) VALUES (?,?,?,?,'queued',0,?)",
            (account, mid, ','.join(sorted(addresses)), now, now),
        ).rowcount
        == 1
    )


class ReplyError(ValueError):
    """A reply cannot be represented safely as a B2 message."""


def reply_mid(salt, account, inbound_mid, seq, part):
    """Derive a stable reply identifier."""
    return base64.b32encode(
        hashlib.sha256(f'{salt}|{account}|{inbound_mid}|{seq}|{part}'.encode('ascii')).digest()
    ).decode('ascii')[:12]


def make_subject(prefix, label, suffix='', marker=''):
    """Format a bounded printable subject."""
    label = ''.join(c if ' ' <= c <= '~' else '?' for c in label)
    end = (': ' + suffix if suffix else '') + marker
    result = prefix + ' - ' + label + end
    if len(result) > 80:
        n = 80 - len(prefix) - 3 - len(end) - 3
        if n < 1:
            raise ValueError('subject too long')
        result = prefix + ' - ' + label[:n] + '...' + end
    return result


def build_reply(*, mid, account, node_name, service_address, subject, body, now):
    """Build and validate a synthetic B2 reply."""
    try:
        if (
            not re.fullmatch(r'[A-Z0-9]{1,12}', mid)
            or not re.fullmatch(r'[A-Z0-9]{1,6}(?:-[0-9]{1,2})?', account)
            or not re.fullmatch(r'[A-Z0-9]{1,6}(?:-[0-9]{1,2})?', node_name)
        ):
            raise ValueError()
        inquiry.check_service_address(service_address)
        if len(subject) > 80 or any(not ' ' <= c <= '~' for c in subject):
            raise ValueError()
        if any(not (' ' <= c <= '~' or c == '\n') for c in body):
            raise ValueError()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError()
        data = body.replace('\n', '\r\n').encode('ascii')
        date = now.astimezone(timezone.utc).strftime('%Y/%m/%d %H:%M')
        raw = (
            (
                f'Mid: {mid}\r\nDate: {date}\r\nType: Private\r\n'
                f'From: {service_address}\r\nTo: {account}\r\nSubject: {subject}\r\n'
                f'Mbo: {node_name}\r\nBody: {len(data)}\r\n\r\n'
            ).encode('ascii')
            + data
        )
        if b2_message.message_mid(raw) != mid:
            raise ValueError()
        return raw
    except (ValueError, TypeError, AttributeError, OverflowError) as exc:
        raise ReplyError('invalid reply') from exc


def _clean(text):
    """Handle clean."""
    return ''.join(c if ' ' <= c <= '~' else '?' for c in text)


class Robot:
    """Dispatch queued requests and process one leased item at a time."""

    def __init__(self, store, config, *, clock, lease_seconds=60, fault=None):
        """Handle init."""
        self.store, self.config, self.clock, self.lease_seconds, self.fault = (
            store,
            config,
            clock,
            lease_seconds,
            fault,
        )
        self._next_prune = None
        self._extract_memo = {}
        # Imported here: lab_mailbox imports this module.
        from .lab_mailbox import initialize_schema as initialize_mailbox_schema

        try:
            with store._connect() as con:
                initialize_mailbox_schema(con)
                initialize_schema(con)
                rows = con.execute("SELECT id,created_at FROM robot_items "
                                   "WHERE deadline=created_at "
                                   "AND state IN ('ready','processing')").fetchall()
                for item in rows:
                    created = datetime.fromisoformat(item['created_at'].replace('Z', '+00:00'))
                    deadline = stamp(created + timedelta(minutes=config.max_wait_minutes))
                    con.execute('UPDATE robot_items SET deadline=? WHERE id=?',
                                (deadline, item['id']))
                con.execute(
                    "INSERT OR IGNORE INTO robot_meta VALUES ('mid_salt',?)",
                    (secrets.token_hex(16),),
                )
                self.salt = con.execute(
                    "SELECT value FROM robot_meta WHERE name='mid_salt'"
                ).fetchone()[0]
                con.execute(
                    "INSERT INTO robot_meta VALUES ('service_address',?) ON "
                    'CONFLICT(name) DO UPDATE SET value=excluded.value',
                    (config.service_address,),
                )
        except sqlite3.Error as exc:
            raise StoreUnavailable('robot unavailable') from exc

    def _fault(self, point):
        """Handle fault."""
        if self.fault:
            self.fault(point)

    def _claim(self, item):
        """Handle claim."""
        name = 'item' if item else 'inbox'
        self._fault('claim_' + name + '.before')
        now = self.clock()
        ts = stamp(now)
        token = secrets.token_hex(16)
        with self.store._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            if item:
                row = con.execute(
                    "SELECT * FROM robot_items WHERE state='ready' OR "
                    "(state='processing' AND lease_until<=?) OR "
                    "(state='waiting' AND deadline<=?) ORDER BY id LIMIT 1",
                    (ts, ts),
                ).fetchone()
            else:
                row = con.execute(
                    "SELECT rowid AS rid,* FROM robot_inbox WHERE (state='queued' AND "
                    "next_attempt_at<=?) OR (state='processing' AND lease_until<=?) "
                    'ORDER BY received_at,rowid LIMIT 1',
                    (ts, ts),
                ).fetchone()
            if row is None:
                con.execute('COMMIT')
                return None
            table = 'robot_items' if item else 'robot_inbox'
            where = 'id=?' if item else 'account=? AND mid=?'
            key = (row['id'],) if item else (row['account'], row['mid'])
            if row['attempts'] >= 3:
                col = 'error' if item else 'reason'
                con.execute(
                    f"UPDATE {table} SET state='failed',{col}='attempts',finished_at=?,"
                    f"lease_token=NULL,lease_until=NULL WHERE {where}",
                    (ts, *key),
                )
                con.execute('COMMIT')
                suffix = f" item={row['id']}" if item else ''
                log.warning(
                    'event=attempts account=%s mid=%s%s', row['account'], row['mid'], suffix
                )
                return (None, None)
            con.execute(
                f"UPDATE {table} SET state='processing',attempts=attempts+1,"
                f"lease_token=?,lease_until=? WHERE {where}",
                (token, stamp(now + timedelta(seconds=self.lease_seconds)), *key),
            )
            self._fault('claim_' + name + '.inside')
            con.execute('COMMIT')
        self._fault('claim_' + name + '.after')
        return row, token

    def run_once(self):
        """Claim and process at most one inbox row or item."""
        try:
            current = self.clock()
            if (
                self._next_prune is None or current >= self._next_prune
                or current < self._next_prune - PRUNE_INTERVAL
            ):
                self._fault('prune.before')
                with self.store._connect() as con:
                    con.execute('BEGIN IMMEDIATE')
                    now = self.clock()
                    deleted = prune_positions(con, now)
                    counts = prune_fetch(con, now, cache_max_bytes=self.config.cache_max_bytes)
                    counts['qth_mail'] = prune_qth_mail(con, now)
                    self._fault('prune.inside')
                    con.execute('COMMIT')
                self._next_prune = now + PRUNE_INTERVAL
                self._fault('prune.after')
                if deleted:
                    log.info('event=prune deleted=%s', deleted)
                if any(counts.values()):
                    log.info('event=janitor %s', ' '.join(f'{k}={v}' for k, v in counts.items()))
            claim = self._claim(False)
            if claim is not None:
                if claim[0] is not None:
                    self._dispatch(*claim)
                return True
            claim = self._claim(True)
            if claim is not None:
                if claim[0] is not None:
                    self._item(*claim)
                return True
            return False
        except sqlite3.Error as exc:
            raise StoreUnavailable('robot unavailable') from exc

    def run_until_idle(self, max_steps=100_000):
        """Run until no ready work remains or the step bound is reached."""
        count = 0
        for _ in range(max_steps):
            if not self.run_once():
                break
            count += 1
        return count

    def _valid(self, con, table, row, token, now):
        """Handle valid."""
        if table == 'robot_inbox':
            result = con.execute(
                'SELECT 1 FROM robot_inbox WHERE account=? AND mid=? AND '
                "state='processing' AND lease_token=? AND lease_until>?",
                (row['account'], row['mid'], token, now),
            ).fetchone()
        else:
            result = con.execute(
                "SELECT 1 FROM robot_items WHERE id=? AND state='processing' AND "
                'lease_token=? AND lease_until>?',
                (row['id'], token, now),
            ).fetchone()
        if not result:
            suffix = f" item={row['id']}" if table == 'robot_items' else ''
            log.info('event=stale account=%s mid=%s%s', row['account'], row['mid'], suffix)
        return bool(result)

    def _help(self):
        """Handle help."""
        a = self.config.service_address
        return [
            f'Send commands to {a}, one per line.',
            '',
            'HELP         this list',
            'HELP <verb>  about one service',
            *[
                f'{s.verb:<13}{s.description}'
                for s in sorted(self.config.services, key=lambda s: s.verb)
            ],
            '',
            'Send LIST, catalog IDs and web addresses to INQUIRY with subject REQUEST.',
        ]

    def _takes(self):
        """Handle takes."""
        address = self.config.service_address
        return f'INQUIRY takes catalog IDs, LIST and web addresses. Send commands to {address}.'

    def _rejected(self, rejected, native):
        """Handle rejected."""
        lines = ['These lines were not understood:'] + [
            f'Line {r.line_number}: {_clean(r.text)} ({r.reason})' for r in rejected[:20]
        ]
        if len(rejected) > 20:
            lines.append(f'...and {len(rejected) - 20} more.')
        return lines + [''] + (self._help() if native else [self._takes()])

    def _parse(self, raw, addresses, received_at):
        """Handle parse."""
        headers = b2_message.message_headers(raw)
        values = {}
        for k, v in headers:
            values.setdefault(k, []).append(v.decode('latin-1'))
        sender = values.get('from', [''])[0]
        local = None
        if sender and all(' ' <= c <= '~' for c in sender):
            try:
                local = inquiry.address_local_part(sender)
            except ValueError:
                pass
        bodybytes = raw.split(b'\r\n\r\n', 1)[1][: int(values['body'][0])]
        try:
            body = bodybytes.decode('utf-8')
        except UnicodeDecodeError:
            try:
                body = bodybytes.decode('cp1252')
            except UnicodeDecodeError:
                body = None
        items = []
        replies = []
        error = False
        a = self.config.service_address
        services = frozenset(s.verb for s in self.config.services) | {'HELP'}
        report = None
        qth_error = None
        blanked = False
        if 'QTH' in addresses:
            try:
                if body is None:
                    raise inquiry.PositionReportError('invalid body')
                report = inquiry.parse_position_report(body)
            except inquiry.PositionReportError as exc:
                allowed = {
                    'body too large', 'invalid body', 'duplicate key', 'invalid date',
                    'coordinates must be paired', 'invalid coordinate', 'invalid speed',
                    'invalid course', 'comment too long',
                }
                qth_error = str(exc) if str(exc) in allowed else 'invalid body'
            else:
                received = datetime.fromisoformat(received_at.replace('Z', '+00:00'))
                if report.date > received + POSITION_FUTURE_LIMIT:
                    qth_error = 'date in the future'
            if qth_error:
                report = None
                error = True
                replies.append(
                    (4, make_subject('QTH', 'position report', qth_error), [
                        f'Your position report could not be read: {qth_error}.',
                        '',
                        'QTH takes position reports with a DATE line in UTC and LATITUDE '
                        'and LONGITUDE lines.',
                        f'Send commands to {a}.',
                    ])
                )
            if body is not None:
                body, blanked = _blank_report_lines(body)
        for native in (False, True):
            if (a if native else 'INQUIRY') not in addresses:
                continue
            try:
                if body is None:
                    raise inquiry.InquiryError('invalid body')
                request = (
                    inquiry.parse_commands(body, services=services)
                    if native
                    else inquiry.parse_inquiry(
                        values.get('subject', [''])[0], body, services=services
                    )
                )
            except inquiry.InquiryError as exc:
                reason = str(exc)
                if not native and blanked and reason == 'empty request':
                    continue
                error = True
                if native:
                    replies.append(
                        (
                            3,
                            make_subject(a, 'message', reason),
                            [f'Your message could not be read: {reason}.', ''] + self._help(),
                        )
                    )
                else:
                    replies.append(
                        (
                            1,
                            make_subject('INQUIRY', 'REQUEST', reason),
                            [
                                f'Your request could not be read: {reason}.',
                                '',
                                'Requests to INQUIRY need the subject REQUEST and one item per '
                                'line.',
                                self._takes(),
                            ],
                        )
                    )
                continue
            if request.rejected:
                replies.append(
                    (
                        3 if native else 1,
                        (
                            make_subject(a, 'lines not understood')
                            if native
                            else make_subject('INQUIRY', 'REQUEST', 'lines not understood')
                        ),
                        self._rejected(request.rejected, native),
                    )
                )
            selected = list(request.items)
            if native and not selected and not request.rejected and not blanked:
                selected = [inquiry.InquiryItem('service', 'HELP')]
            if not native:
                commands = [x for x in selected if x.kind == 'service']
                selected = [x for x in selected if x.kind != 'service']
                if commands:
                    lines = [f'These lines are {a} commands and were not run:', '']
                    lines += [
                        _clean(
                            x.value
                            + (' ' + x.arguments if x.arguments else '')
                            + (' | ' + x.choice if x.choice is not None else '')
                        )
                        for x in commands
                    ]
                    lines += [
                        '',
                        f'Send them in a new message to {a}, one per line, with any subject.',
                        'INQUIRY takes catalog IDs, LIST and web addresses.',
                    ]
                    replies.append(
                        (2, make_subject('INQUIRY', 'REQUEST', 'send commands to ' + a), lines)
                    )
            items.extend(selected)
        return local, values, items, replies, error, report, qth_error

    def _prepare_reply(self, row, seq, part, subject, lines):
        """Construct a reply before opening its deposit transaction."""
        mid = reply_mid(self.salt, row['account'], row['mid'], seq, part)
        body = '\n'.join(lines + ['', f'via {self.config.node_name}']) + '\n'
        raw = build_reply(
            mid=mid,
            account=row['account'],
            node_name=self.config.node_name,
            service_address=self.config.service_address,
            subject=subject,
            body=body,
            now=self.clock(),
        )
        return mid, raw, len(body.replace('\n', '\r\n').encode('ascii'))

    def _deposit(self, con, row, prepared, item_id, kind, now):
        """Check daily limits and deposit a prepared reply atomically."""
        mid, raw, size = prepared
        ts = stamp(now)
        day = ts[:10] + 'T00:00:00.000000Z'
        tomorrow = stamp(
            (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        )
        n, total = con.execute(
            'SELECT COUNT(*),COALESCE(SUM(body_bytes),0) FROM robot_replies '
            "WHERE account=? AND kind!='notice' AND created_at>=? AND "
            'created_at<?',
            (row['account'], day, tomorrow),
        ).fetchone()
        limits = self.config.limits_for(row['account'])
        if n + 1 > limits.messages_per_day or total + size > limits.bytes_per_day:
            return False
        con.execute(
            'INSERT OR IGNORE INTO '
            'shared_lab_mailbox_messages(account,mid,direction,raw) VALUES '
            "(?,?,'out',?)",
            (row['account'], mid, raw),
        )
        con.execute(
            'INSERT OR IGNORE INTO robot_replies(account,reply_mid,item_id,kin'
            'd,body_bytes,created_at) VALUES (?,?,?,?,?,?)',
            (row['account'], mid, item_id, kind, size, ts),
        )
        return True

    def _dispatch(self, row, token):
        """Handle dispatch."""
        with self.store._connect() as con:
            msg = con.execute(
                'SELECT raw FROM shared_lab_mailbox_messages WHERE account=? AND '
                "mid=? AND direction='in'",
                (row['account'], row['mid']),
            ).fetchone()
        local = None
        values = {}
        items = []
        replies = []
        error = False
        report = None
        qth_error = None
        if msg:
            local, values, items, replies, error, report, qth_error = self._parse(
                bytes(msg[0]), set(row['addresses'].split(',')), row['received_at']
            )
        prepared_replies = [
            self._prepare_reply(row, 0, part, subject, lines)
            for part, subject, lines in sorted(replies)
        ]
        self._fault('dispatch.before')
        with self.store._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            now = self.clock()
            ts = stamp(now)
            if not self._valid(con, 'robot_inbox', row, token, ts):
                con.execute('ROLLBACK')
                return
            state = 'ignored'
            reason = None
            account = row['account']
            limits = self.config.limits_for(account)
            day = ts[:10] + 'T00:00:00.000000Z'
            tomorrow = stamp(
                (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            )
            if msg and local != account:
                con.execute(
                    "INSERT INTO robot_counters VALUES (?, 'from_mismatch', 1) ON "
                    'CONFLICT(day,name) DO UPDATE SET value=value+1',
                    (ts[:10],),
                )
            if not msg:
                state, reason = 'failed', 'missing'
            elif account in (
                inquiry.RESERVED_ADDRESSES | {self.config.node_name, self.config.service_address}
            ) or local in (
                inquiry.RESERVED_ADDRESSES | {self.config.node_name, self.config.service_address}
            ):
                reason = 'loop_name'
            elif con.execute(
                'SELECT 1 FROM robot_replies WHERE reply_mid=?', (row['mid'],)
            ).fetchone():
                reason = 'loop_mid'
            elif any(
                v.split(';', 1)[0].strip(' \t').lower() != 'no'
                for v in values.get('auto-submitted', [])
            ):
                reason = 'auto_submitted'
            elif account in self.config.blocked:
                reason = 'blocked'
            elif not set(row['addresses'].split(',')) & {
                'QTH', 'INQUIRY', self.config.service_address
            }:
                reason = 'unsupported'
            elif (
                con.execute(
                    'SELECT COUNT(*) FROM robot_inbox WHERE account=? AND '
                    'received_at>? AND (received_at<? OR (received_at=? AND rowid<=?)) '
                    + ('AND addresses=?' if row['addresses'] == 'QTH' else 'AND addresses!=?'),
                    (
                        account,
                        stamp(
                            datetime.fromisoformat(row['received_at'].replace('Z', '+00:00'))
                            - timedelta(hours=1)
                        ),
                        row['received_at'],
                        row['received_at'],
                        row['rid'],
                        'QTH',
                    ),
                ).fetchone()[0]
                > (QTH_PER_HOUR if row['addresses'] == 'QTH' else limits.requests_per_hour)
            ):
                reason = 'limited'
            elif (
                con.execute(
                    'SELECT COUNT(*) FROM shared_lab_mailbox_messages WHERE account=? '
                    "AND direction='out' AND delivered=0",
                    (account,),
                ).fetchone()[0]
                >= limits.undelivered_max
            ):
                reason = 'limited'
            elif (
                error
                and con.execute(
                    'SELECT COUNT(*) FROM robot_inbox WHERE account=? AND '
                    "reason='parse_error' AND finished_at>=? AND finished_at<?",
                    (account, day, tomorrow),
                ).fetchone()[0]
                >= limits.invalid_per_day
            ):
                reason = 'invalid_limit'
            else:
                state = 'done'
                reason = 'parse_error' if error else None
                position_outcome = None
                if 'QTH' in row['addresses'].split(','):
                    if qth_error:
                        position_outcome = 'invalid'
                    elif report.latitude is None:
                        position_outcome = 'no_coordinates'
                    elif row['received_at'] <= stamp(now - POSITION_RETENTION):
                        position_outcome = 'expired'
                    else:
                        changed = con.execute(
                            'INSERT INTO robot_positions '
                            '(account,reported_at,received_at,mid,latitude,longitude) '
                            'VALUES (?,?,?,?,?,?) ON CONFLICT(account) DO UPDATE SET '
                            'reported_at=excluded.reported_at,received_at=excluded.received_at, '
                            'mid=excluded.mid,latitude=excluded.latitude, '
                            'longitude=excluded.longitude '
                            'WHERE robot_positions.received_at <= ? OR '
                            '(excluded.reported_at,excluded.received_at,excluded.mid) >= '
                            '(robot_positions.reported_at,robot_positions.received_at,'
                            'robot_positions.mid)',
                            (
                                account, stamp(report.date), row['received_at'], row['mid'],
                                report.latitude, report.longitude, stamp(now - POSITION_RETENTION),
                            ),
                        ).rowcount
                        position_outcome = 'stored' if changed else 'older'
                for seq, item in enumerate(items, 1):
                    kind = {
                        'update_catalog': 'list',
                        'service': 'help' if item.value == 'HELP' else 'command',
                    }.get(item.kind, item.kind)
                    con.execute(
                        'INSERT OR IGNORE INTO robot_items(account,mid,seq,kind,request_js'
                        'on,state,deadline,created_at) VALUES (?,?,?,?,?,?,?,?)',
                        (
                            account,
                            row['mid'],
                            seq,
                            kind,
                            json.dumps(asdict(item), sort_keys=True),
                            'ready' if seq <= limits.items_per_request else 'limited',
                            stamp(now + timedelta(minutes=self.config.max_wait_minutes)),
                            ts,
                        ),
                    )
                for prepared in prepared_replies:
                    self._deposit(con, row, prepared, None, 'error', now)
            con.execute(
                'UPDATE robot_inbox SET '
                'state=?,reason=?,finished_at=?,lease_token=NULL,lease_until=NULL '
                'WHERE account=? AND mid=?',
                (state, reason, ts, account, row['mid']),
            )
            self._fault('dispatch.inside')
            con.execute('COMMIT')
        self._fault('dispatch.after')
        if state == 'done' and position_outcome is not None:
            if qth_error:
                log.info(
                    'event=position account=%s mid=%s outcome=invalid reason=%s',
                    account, row['mid'], qth_error.replace(' ', '_'),
                )
            else:
                log.info(
                    'event=position account=%s mid=%s outcome=%s',
                    account, row['mid'], position_outcome,
                )
        log.info(
            'event=dispatch account=%s mid=%s outcome=%s', account, row['mid'], reason or state
        )

    def _list(self):
        """Build a catalog listing with a bounded content length."""
        heading = f'Catalog of {self.config.node_name}. Send an ID to INQUIRY with subject REQUEST.'
        entries = sorted(self.config.catalog, key=lambda entry: (entry.category, entry.id))
        if not entries:
            return [heading, '', 'No items.']
        lines = [heading]
        category = None
        # Record the length at each entry boundary so truncation is linear.
        boundaries = [(1, len(heading) + 1)]
        size = len(heading) + 1
        for entry in entries:
            extra = (['', entry.category] if entry.category != category else []) + [
                f'{entry.id}  {entry.description}'
            ]
            lines.extend(extra)
            size += sum(len(line) + 1 for line in extra)
            boundaries.append((len(lines), size))
            category = entry.category
        if size <= 12000:
            return lines
        for count in range(len(entries) - 1, -1, -1):
            end, length = boundaries[count]
            notice = f'Items not shown: {len(entries) - count}.'
            if length + 1 + len(notice) + 1 <= 12000:
                return lines[:end] + ['', notice]
        return lines[:1]

    def _item_reply(self, row, data):
        """Handle item reply."""
        a = self.config.service_address
        kind = row['kind']
        value = data['value']
        arg = data['arguments']
        label = value + (' ' + arg if arg and kind in ('help', 'command') else '')
        if kind == 'help':
            if not arg:
                return make_subject(a, 'HELP'), self._help(), 'content'
            if arg.upper() == 'HELP':
                return (
                    make_subject(a, label),
                    ['HELP lists the commands this node answers. HELP <verb> explains one.'],
                    'content',
                )
            if arg.upper() == 'LIST':
                return (
                    make_subject(a, label),
                    [
                        'LIST returns the catalog of items on this node. Send it to '
                        'INQUIRY with subject REQUEST.'
                    ],
                    'content',
                )
            return (
                make_subject(a, label, 'not found'),
                [f'No service {arg} on this node.', ''] + self._help(),
                'error',
            )
        if kind == 'list':
            return 'INQUIRY: LIST', self._list(), 'content'
        if kind == 'catalog':
            entry = next((e for e in self.config.catalog if e.id == value), None)
            if entry:
                return make_subject('INQUIRY', value), entry.text.splitlines(), 'content'
            return (
                make_subject('INQUIRY', value, 'not found'),
                [f'No item {value} on this node. Send LIST for the catalog.'],
                'error',
            )
        if kind == 'url':
            return (
                make_subject('INQUIRY', value, 'not available'),
                ['This node does not fetch web pages.'],
                'error',
            )
        raise ValueError('unknown item')

    def _fetch_item(self, row, data, now):
        """Decide whether a URL item needs a fetch or can be answered."""
        label = data['value']
        if row['kind'] == 'catalog':
            entry = next((e for e in self.config.catalog if e.id == label), None)
            if not entry or not entry.target.startswith('url:'):
                return None
            label = entry.target[4:]
        elif row['kind'] != 'url' or not self.config.url_items:
            return None
        try:
            spec = url_spec(label)
        except fetch.FetchURLError:
            return (None, None, make_subject('INQUIRY', label, 'refused'),
                    ['This node does not fetch this address.'], 'error', None)
        ts = stamp(now)
        with self.store._connect() as con:
            entry = con.execute('SELECT * FROM fetch_cache WHERE key=?', (spec.key,)).fetchone()
            wait = con.execute('SELECT error FROM robot_item_waits WHERE item_id=? AND cache_key=?',
                               (row['id'], spec.key)).fetchone()
        error = wait['error'] if wait else None
        fresh = bool(entry and entry['fetched_at'] <= ts and (
            ts < entry['fresh_until'] or entry['fetched_at'] >= row['created_at']))
        usable = bool(entry and entry['fetched_at'] <= ts < entry['stale_until'])
        stale = not fresh and usable and (error is not None or ts >= row['deadline'])
        host = urlsplit(spec.url).hostname
        if fresh or stale:
            status = entry['status']
            if not 200 <= status < 300:
                return (spec, entry, make_subject('INQUIRY', label, f'HTTP {status}'),
                        [f'The server answered HTTP {status}.'], 'error', None)
            if not _text_type(entry['content_type']):
                return (spec, entry, make_subject('INQUIRY', label, 'not text'),
                        ['The address did not return a text page.'], 'error', None)
            memo_key = (spec.key, entry['fetched_at'], entry['content_type'])
            doc = self._extract_memo.get(memo_key)
            if doc is None:
                date = datetime.fromisoformat(entry['fetched_at'].replace('Z', '+00:00'))
                doc = plaintext.extract(entry['content'], url=spec.url, fetched_at=date,
                                        content_type=entry['content_type'])
                if len(self._extract_memo) >= EXTRACT_MEMO:
                    del self._extract_memo[next(iter(self._extract_memo))]
                self._extract_memo[memo_key] = doc
            if doc.title is not None and len(doc.title) > TITLE_MAX:
                doc = replace(doc, title=doc.title[:TITLE_MAX - 3] + '...')
            lines = plaintext.render(doc).splitlines()
            marker = ''
            if stale:
                date = datetime.fromisoformat(entry['fetched_at'].replace('Z', '+00:00'))
                age = int((now - date).total_seconds() // 60)
                marker = stale_marker(age)
                lines = [f'{host} unavailable, try later.',
                         f'Older copy follows, age {age} min.', ''] + lines
            return (spec, entry, make_subject('INQUIRY', label, marker=marker), lines,
                    'content', 'stale' if stale else 'fresh')
        if error in PERMANENT_ERRORS:
            if error == 'FetchConfigError':
                raise ValueError('fetch configuration')
            if error == 'FetchTooLargeError':
                suffix, message = 'too large', 'The page is larger than this node fetches.'
            elif error == 'FetchEncodingError':
                suffix = 'unreadable'
                message = 'The page uses a content encoding this node cannot read.'
            else:
                suffix, message = 'refused', 'This node does not fetch this address.'
            return spec, None, make_subject('INQUIRY', label, suffix), [message], 'error', None
        if ts >= row['deadline']:
            return (spec, None, make_subject('INQUIRY', label, 'try later'),
                    [f'Could not reach {host}; try later.'], 'error', None)
        if row['steps'] >= MAX_STEPS:
            raise _StepError()
        return spec, None, None, None, None, None

    def _item(self, row, token):
        """Build and atomically commit an item reply or a fetch wait."""
        data = json.loads(row['request_json'])
        failed = False
        spec = None
        entry = None
        source = None
        try:
            self._fault('item.build')
            decision = self._fetch_item(row, data, self.clock())
            if decision is None:
                subject, lines, kind = self._item_reply(row, data)
            else:
                spec, entry, subject, lines, kind, source = decision
            prepared = (self._prepare_reply(row, row['seq'], 1, subject, lines)
                        if subject is not None else None)
        except (sqlite3.Error, StoreUnavailable):
            raise
        except Exception as exc:
            failed = True
            label = data['value'] + (
                ' ' + data['arguments']
                if data['arguments'] and row['kind'] in ('help', 'command') else ''
            )
            if row['kind'] == 'catalog':
                target = next((e.target for e in self.config.catalog if e.id == label), '')
                if target.startswith('url:'):
                    label = target[4:]
            subject = make_subject(
                self.config.service_address if row['kind'] in ('help', 'command') else 'INQUIRY',
                label, 'error',
            )
            kind = 'error'
            error_class = 'steps' if isinstance(exc, _StepError) else type(exc).__name__
            log.warning('event=item_error account=%s mid=%s item=%s error_class=%s',
                        row['account'], row['mid'], row['id'], error_class)
            prepared = self._prepare_reply(row, row['seq'], 1, subject,
                                           [f"Could not process this item (ref {row['id']})."])
        self._fault('item.before')
        with self.store._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            now = self.clock()
            ts = stamp(now)
            if not self._valid(con, 'robot_items', row, token, ts):
                con.execute('ROLLBACK')
                return
            if prepared is None:
                current = con.execute('SELECT * FROM fetch_cache WHERE key=?',
                                      (spec.key,)).fetchone()
                if current and current['fetched_at'] <= ts < current['fresh_until']:
                    state = 'ready'
                else:
                    day = ts[:10] + 'T00:00:00.000000Z'
                    tomorrow = stamp((now + timedelta(days=1)).replace(
                        hour=0, minute=0, second=0, microsecond=0))
                    replies = con.execute(
                        "SELECT COUNT(*) FROM robot_replies WHERE account=? AND kind!='notice' "
                        'AND created_at>=? AND created_at<?', (row['account'], day, tomorrow)
                    ).fetchone()[0]
                    waiting = con.execute(
                        "SELECT COUNT(*) FROM robot_items WHERE account=? AND state='waiting' "
                        'AND id!=?', (row['account'], row['id'])
                    ).fetchone()[0]
                    limit = self.config.limits_for(row['account']).messages_per_day
                    if replies + waiting + 1 > limit:
                        state = 'limited'
                        con.execute('DELETE FROM robot_item_waits WHERE item_id=?', (row['id'],))
                    else:
                        _insert_task(con, spec, 'demand', ts)
                        con.execute('INSERT INTO robot_item_waits VALUES (?,?,NULL) '
                                    'ON CONFLICT(item_id,cache_key) DO UPDATE SET error=NULL',
                                    (row['id'], spec.key))
                        state = 'waiting'
                con.execute('UPDATE robot_items SET state=?,attempts=?,steps=steps+?,'
                            'lease_token=NULL,lease_until=NULL,finished_at=? WHERE id=?',
                            (state, row['attempts'] + 1 if state == 'limited' else 0,
                             0 if state == 'limited' else 1,
                             ts if state == 'limited' else None, row['id']))
            else:
                fits = self._deposit(con, row, prepared, row['id'], kind, now)
                state = ('failed' if failed else 'done') if fits else 'limited'
                con.execute('UPDATE robot_items SET state=?,error=?,finished_at=?,lease_token=NULL,'
                            'lease_until=NULL WHERE id=?',
                            (state, 'internal_error' if failed and fits else None, ts, row['id']))
                con.execute('DELETE FROM robot_item_waits WHERE item_id=?', (row['id'],))
                if entry is not None:
                    con.execute('UPDATE fetch_cache SET last_used_at=? WHERE key=?', (ts, spec.key))
            self._fault('item.inside')
            con.execute('COMMIT')
        self._fault('item.after')
        log.info('event=item account=%s mid=%s item=%s kind=%s outcome=%s%s',
                 row['account'], row['mid'], row['id'], row['kind'], state,
                 ' source=' + source if source else '')


class _StepError(Exception):
    """An item exceeded its maximum number of fetch needs."""


URL_ACCEPT = 'text/html,application/xhtml+xml,text/plain;q=0.9,text/*;q=0.8'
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
PERMANENT_ERRORS = frozenset({
    'FetchURLError', 'FetchAddressError', 'FetchRedirectError', 'FetchTooLargeError',
    'FetchEncodingError', 'FetchConfigError',
})
HOST_FAILURES = frozenset({
    'FetchConnectError', 'FetchTimeoutError', 'FetchTLSError', 'http_502', 'http_503', 'http_504',
})
EXTRACT_MEMO = 32
FETCH_THREAD_STEPS = 1


@dataclass(frozen=True)
class FetchSpec:
    """A cache key and the parameters used to retrieve it."""

    key: str
    url: str
    accept: str
    max_bytes: int
    freshness: timedelta
    max_stale: timedelta


def url_spec(url):
    """Build the shared fetch specification for a URL."""
    url = fetch.normalize_url(url)
    return FetchSpec('url|' + URL_ACCEPT + '|' + url, url, URL_ACCEPT, URL_MAX_BYTES,
                     URL_FRESHNESS, URL_MAX_STALE)


def user_agent(config):
    """Build the identifying agent string for requests."""
    if config.contact is None:
        raise ValueError('contact required')
    try:
        version = importlib.metadata.version('federated-cms')
    except importlib.metadata.PackageNotFoundError:
        version = 'unknown'
    return f'federated-cms/{version} ({config.node_name}; {config.contact})'


def backoff(attempts):
    """Return the exponential retry delay."""
    if attempts < 1:
        raise ValueError('invalid attempts')
    return timedelta(minutes=2 ** min(attempts - 1, 5)) if attempts < 6 else BACKOFF_MAX


def retry_after(value, now):
    """Parse a Retry-After header into an uncapped delay."""
    if value is None:
        return None
    try:
        value = value.strip(' \t')
        if re.fullmatch(r'[0-9]{1,10}', value):
            return timedelta(seconds=int(value))
        date = email.utils.parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(date - now, timedelta(0))
    except Exception:
        return None


def stale_marker(age_minutes):
    """Format the age marker used in stale subjects."""
    if age_minutes < 0:
        raise ValueError('negative age')
    if age_minutes < 120:
        return f' (cached {age_minutes}m)'
    if age_minutes < 2880:
        return f' (cached {age_minutes // 60}h)'
    return f' (cached {age_minutes // 1440}d)'


def prefetch_schedule(config):
    """Return unique configured catalog URL schedules."""
    result = []
    seen = set()
    if config.prefetch_minutes:
        for entry in config.catalog:
            if entry.target.startswith('url:'):
                spec = url_spec(entry.target[4:])
                if spec.key not in seen:
                    seen.add(spec.key)
                    result.append((spec, timedelta(minutes=config.prefetch_minutes)))
    return tuple(result)


def _text_type(content_type):
    """Identify content types that can be rendered as text."""
    if content_type is None:
        return True
    media = content_type.split(';', 1)[0].strip().lower()
    return media.startswith('text/') or media == 'application/xhtml+xml'


def _cap_cache(con, maximum, keep=None):
    """Evict least recently used entries until the byte cap is met.

    Sizes come from length(content), which equals the bytes column but
    SQLite answers from the record header without reading the BLOB's
    overflow pages, so the cap costs one pass however many rows it evicts.
    """
    total = con.execute('SELECT COALESCE(SUM(length(content)),0) FROM fetch_cache').fetchone()[0]
    if total <= maximum:
        return 0
    victims = []
    rows = con.execute(
        'SELECT key, length(content) FROM fetch_cache WHERE key != ? ORDER BY last_used_at,key',
        (keep or '',),
    )
    for key, size in rows:
        if total <= maximum:
            break
        victims.append(key)
        total -= size
    count = 0
    for key in victims:
        count += con.execute('DELETE FROM fetch_cache WHERE key=?', (key,)).rowcount
    return count


def prune_fetch(con, now, *, cache_max_bytes):
    """Prune cache and worker bookkeeping in the caller's transaction."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('naive time')
    ts = stamp(now)
    counts = {}
    counts['cache'] = con.execute(
        'DELETE FROM fetch_cache WHERE stale_until<=? OR fetched_at>?', (ts, ts)
    ).rowcount
    counts['cache'] += _cap_cache(con, cache_max_bytes)
    counts['waits'] = con.execute(
        "DELETE FROM robot_item_waits WHERE NOT EXISTS (SELECT 1 FROM robot_items i "
        "WHERE i.id=robot_item_waits.item_id AND i.state IN ('ready','processing','waiting'))"
    ).rowcount
    counts['tasks'] = con.execute(
        "DELETE FROM fetch_tasks WHERE reason='demand' AND (lease_until IS NULL OR lease_until<=?) "
        "AND NOT EXISTS (SELECT 1 FROM robot_item_waits w JOIN robot_items i ON i.id=w.item_id "
        "WHERE w.cache_key=fetch_tasks.key AND i.state='waiting')", (ts,)
    ).rowcount
    counts['hosts'] = con.execute(
        'DELETE FROM fetch_hosts WHERE last_attempt_at<=? '
        'AND (down_until IS NULL OR down_until<=?)',
        (stamp(now - HOST_RETENTION), ts),
    ).rowcount
    counts['fetch_log'] = con.execute(
        'DELETE FROM fetch_log WHERE started_at<=?', (stamp(now - FETCH_LOG_RETENTION),)
    ).rowcount
    return counts


def prune_qth_mail(con, now):
    """Delete expired raw position reports that have finished dispatch."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('naive time')
    return con.execute(
        "DELETE FROM shared_lab_mailbox_messages WHERE direction='in' AND EXISTS ("
        'SELECT 1 FROM robot_inbox r WHERE r.account=shared_lab_mailbox_messages.account '
        "AND r.mid=shared_lab_mailbox_messages.mid AND instr(',' || r.addresses || ',', ',QTH,')>0 "
        "AND r.state IN ('done','failed','ignored') AND r.received_at<=?)",
        (stamp(now - POSITION_RETENTION),),
    ).rowcount


def _insert_task(con, spec, reason, ts):
    """Insert a task, preserving any existing task's lease and backoff."""
    con.execute(
        'INSERT INTO fetch_tasks (key,service,url,accept,max_bytes,host,freshness,max_stale,'
        'reason,attempts,next_attempt_at,created_at) VALUES (?,?,?,?,?,?,?,?,?,0,?,?) '
        "ON CONFLICT(key) DO UPDATE SET reason=CASE WHEN excluded.reason='demand' "
        "THEN 'demand' ELSE fetch_tasks.reason END",
        (spec.key, spec.key.split('|', 1)[0], spec.url, spec.accept, spec.max_bytes,
         urlsplit(spec.url).hostname, int(spec.freshness.total_seconds()),
         int(spec.max_stale.total_seconds()), reason, ts, ts),
    )


class FetchWorker:
    """Claim network work and publish results through database leases."""

    def __init__(self, store, config, *, clock, fetch=None, lease_seconds=FETCH_LEASE_SECONDS,
                 fault=None, scheduled=()):
        """Configure a worker without opening the database."""
        self.agent = user_agent(config)
        self.store = store
        self.config = config
        self.clock = clock
        self.fetch = fetch
        self.lease_seconds = lease_seconds
        self.fault = fault
        self.scheduled = tuple(scheduled)
        for pair in self.scheduled:
            if (not isinstance(pair, (tuple, list)) or len(pair) != 2
                    or not isinstance(pair[0], FetchSpec) or not isinstance(pair[1], timedelta)
                    or pair[1] < timedelta(minutes=1)):
                raise ValueError('invalid schedule')

    def _fault(self, point):
        """Invoke a configured crash injection hook."""
        if self.fault:
            self.fault(point)

    def _schedule(self):
        """Insert due scheduled tasks."""
        if not self.scheduled:
            return
        with self.store._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            now = self.clock()
            ts = stamp(now)
            inserted = 0
            for spec, interval in self.scheduled:
                task = con.execute('SELECT 1 FROM fetch_tasks WHERE key=?', (spec.key,)).fetchone()
                cache = con.execute('SELECT fetched_at FROM fetch_cache WHERE key=?',
                                    (spec.key,)).fetchone()
                if not task and (not cache or cache[0] <= stamp(now - interval)):
                    _insert_task(con, spec, 'schedule', ts)
                    inserted += 1
            self._fault('schedule.inside')
            con.execute('COMMIT')
        if inserted:
            log.info('event=schedule inserted=%s', inserted)

    def _claim(self):
        """Claim one eligible task under all shared caps."""
        self._fault('fetch_claim.before')
        with self.store._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            now = self.clock()
            ts = stamp(now)
            active = con.execute('SELECT COUNT(*) FROM fetch_tasks WHERE lease_until>?',
                                 (ts,)).fetchone()[0]
            recent = con.execute('SELECT COUNT(*) FROM fetch_log WHERE started_at>?',
                                 (stamp(now - timedelta(hours=1)),)).fetchone()[0]
            row = None
            if active < FETCH_CONCURRENCY and recent < self.config.node_fetches_per_hour:
                row = con.execute(
                    'SELECT t.* FROM fetch_tasks t WHERE t.next_attempt_at<=? '
                    'AND (t.lease_until IS NULL OR t.lease_until<=?) '
                    'AND NOT EXISTS (SELECT 1 FROM fetch_tasks x WHERE x.host=t.host '
                    'AND x.lease_until>?) AND NOT EXISTS (SELECT 1 FROM fetch_hosts h '
                    'WHERE h.host=t.host AND h.down_until>?) '
                    "ORDER BY (t.reason='schedule'),t.next_attempt_at,t.created_at,t.key LIMIT 1",
                    (ts, ts, ts, ts),
                ).fetchone()
            if row is None:
                con.execute('COMMIT')
                return None
            token = secrets.token_hex(16)
            con.execute('UPDATE fetch_tasks SET attempts=attempts+1,lease_token=?,lease_until=? '
                        'WHERE key=?',
                        (token, stamp(now + timedelta(seconds=self.lease_seconds)), row['key']))
            con.execute('INSERT INTO fetch_log VALUES (?,?)', (ts, row['host']))
            self._fault('fetch_claim.inside')
            con.execute('COMMIT')
        self._fault('fetch_claim.after')
        return row, token

    def _result(self, row, token, result):
        """Commit a fetch outcome if its lease is still current."""
        self._fault('fetch_result.before')
        with self.store._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            now = self.clock()
            ts = stamp(now)
            task = con.execute('SELECT * FROM fetch_tasks WHERE key=? AND lease_token=? '
                               'AND lease_until>?', (row['key'], token, ts)).fetchone()
            if task is None:
                con.execute('ROLLBACK')
                log.info('event=fetch_stale host=%s', row['host'])
                return
            cache = con.execute('SELECT * FROM fetch_cache WHERE key=?', (row['key'],)).fetchone()
            usable = bool(cache and cache['fetched_at'] <= ts < cache['stale_until'])
            kept = usable and 200 <= cache['status'] < 300
            status = None
            if isinstance(result, Exception):
                code = type(result).__name__
                outcome = 'failed' if code in PERMANENT_ERRORS else 'retry'
            else:
                status = result.status
                retry = status == 429 or 500 <= status <= 599
                retry = retry or (kept and not 200 <= status < 300 and status not in (404, 410))
                outcome = 'retry' if retry else 'cached'
                code = f'http_{status}' if retry else None
            if outcome == 'cached':
                content = result.content if 200 <= status < 300 and _text_type(
                    result.content_type) else b''
                con.execute(
                    'INSERT OR REPLACE INTO fetch_cache VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (task['key'], task['service'], task['url'], status, result.content_type,
                     content, len(content), ts, stamp(now + timedelta(seconds=task['freshness'])),
                     stamp(now + timedelta(seconds=task['max_stale'])),
                     ts, None, None),
                )
                _cap_cache(con, self.config.cache_max_bytes, task['key'])
                con.execute('DELETE FROM fetch_tasks WHERE key=?', (task['key'],))
                con.execute(
                    'INSERT INTO fetch_hosts (host,last_attempt_at,last_success_at) VALUES (?,?,?) '
                    'ON CONFLICT(host) DO UPDATE SET consecutive_failures=0,down_until=NULL,'
                    'last_success_at=excluded.last_success_at,last_error=NULL,'
                    'last_attempt_at=excluded.last_attempt_at,failure_key=NULL,failure_keys=0',
                    (task['host'], ts, ts),
                )
                ids = con.execute('SELECT item_id FROM robot_item_waits WHERE cache_key=?',
                                  (task['key'],)).fetchall()
                con.execute('DELETE FROM robot_item_waits WHERE cache_key=?', (task['key'],))
                for item in ids:
                    con.execute("UPDATE robot_items SET state='ready' "
                                "WHERE id=? AND state='waiting' "
                                'AND NOT EXISTS (SELECT 1 FROM robot_item_waits WHERE item_id=?)',
                                (item[0], item[0]))
            else:
                self._failure(con, task, now, code, outcome, usable, result)
            self._fault('fetch_result.inside')
            con.execute('COMMIT')
        self._fault('fetch_result.after')
        detail = ''
        if status is not None:
            detail += f' status={status}'
        if code is not None:
            detail += f' error_class={code}'
        log.info('event=fetch host=%s outcome=%s attempts=%s%s',
                 row['host'], outcome, task['attempts'], detail)

    def _failure(self, con, task, now, code, outcome, usable, result):
        """Apply retry bookkeeping and wake eligible waiting items."""
        ts = stamp(now)
        key = task['key']
        con.execute('UPDATE fetch_cache SET last_error=?,last_error_at=? WHERE key=?',
                    (code, ts, key))
        con.execute('UPDATE robot_item_waits SET error=? WHERE cache_key=?', (code, key))
        if outcome == 'failed' or usable:
            con.execute("UPDATE robot_items SET state='ready' WHERE state='waiting' AND id IN "
                        '(SELECT item_id FROM robot_item_waits WHERE cache_key=?)', (key,))
        waiting = con.execute(
            "SELECT 1 FROM robot_item_waits w JOIN robot_items i ON i.id=w.item_id "
            "WHERE w.cache_key=? AND i.state='waiting' LIMIT 1", (key,)
        ).fetchone()
        known = any(spec.key == key for spec, _ in self.scheduled)
        remove = (task['reason'] == 'demand' and (outcome == 'failed' or not waiting))
        remove = remove or (task['reason'] == 'schedule' and not known)
        if remove:
            con.execute('DELETE FROM fetch_tasks WHERE key=?', (key,))
        else:
            delay = backoff(task['attempts'])
            if not isinstance(result, Exception):
                retry = retry_after(result.headers.get('retry-after'), now) or timedelta(0)
                delay = max(delay, min(retry, RETRY_AFTER_MAX))
            con.execute('UPDATE fetch_tasks SET next_attempt_at=?,last_error=?,lease_token=NULL,'
                        'lease_until=NULL WHERE key=?', (stamp(now + delay), code, key))
        con.execute('INSERT OR IGNORE INTO fetch_hosts (host,last_attempt_at) VALUES (?,?)',
                    (task['host'], ts))
        host = con.execute('SELECT * FROM fetch_hosts WHERE host=?', (task['host'],)).fetchone()
        if code in HOST_FAILURES and outcome == 'retry':
            failures = host['consecutive_failures'] + 1
            first = host['failure_key'] if host['consecutive_failures'] else key
            keys = host['failure_keys'] if host['consecutive_failures'] else 1
            if key != first:
                keys = 2
            down = None
            if failures >= HOST_DOWN_AFTER and keys == 2:
                down = stamp(now + backoff(failures - 2))
            con.execute('UPDATE fetch_hosts SET consecutive_failures=?,failure_key=?,'
                        'failure_keys=?,down_until=? WHERE host=?',
                        (failures, first, keys, down, task['host']))
        con.execute('UPDATE fetch_hosts SET last_error=?,last_attempt_at=? WHERE host=?',
                    (code, ts, task['host']))

    def run_once(self):
        """Schedule and perform at most one fetch."""
        try:
            self._schedule()
            claim = self._claim()
            if claim is None:
                return False
            row, token = claim
            try:
                call = self.fetch if self.fetch is not None else fetch.fetch
                result = call(row['url'], user_agent=self.agent, accept=row['accept'],
                              max_bytes=row['max_bytes'], deny_networks=self.config.deny_networks)
            except Exception as exc:
                result = exc
            self._result(row, token, result)
            return True
        except sqlite3.Error as exc:
            raise StoreUnavailable('robot unavailable') from exc

    def run_until_idle(self, max_steps=100_000):
        """Run until no task can be claimed or the step limit is reached."""
        count = 0
        for _ in range(max_steps):
            if not self.run_once():
                break
            count += 1
        return count


def main(argv=None):
    """Validate configuration or run the robot worker."""
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest='command', required=True)
    check = sub.add_parser('check')
    check.add_argument('--config', required=True)
    run = sub.add_parser('run')
    run.add_argument('--config', required=True)
    run.add_argument('--database', required=True)
    run.add_argument('--once', action='store_true')
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.command == 'check':
        print('ok')
        return 0
    store = SQLiteStore(args.database)
    clock = lambda: datetime.now(timezone.utc)
    robot = Robot(store, config, clock=clock)
    schedule = prefetch_schedule(config)
    if args.once:
        worker = None
        if config.contact:
            worker = FetchWorker(store, config, clock=clock, scheduled=schedule)
        try:
            for _ in range(100):
                items = robot.run_until_idle()
                fetched = worker.run_until_idle() if worker else 0
                if not items and not fetched:
                    break
            return 0
        except Exception as exc:
            log.error('event=run_error error_class=%s', type(exc).__name__)
            return 1
    stop = threading.Event()
    threads = []

    def handle_term(signum, frame):
        """Interrupt the main loop on termination."""
        raise KeyboardInterrupt()

    def fetch_loop(worker):
        """Run one fetch at a time until shutdown is requested."""
        while True:
            try:
                count = worker.run_until_idle(max_steps=FETCH_THREAD_STEPS)
            except Exception as exc:
                log.error('event=run_error error_class=%s', type(exc).__name__)
                count = 0
            if stop.is_set():
                return
            if count < FETCH_THREAD_STEPS and stop.wait(1):
                return

    previous = signal.signal(signal.SIGTERM, handle_term)
    try:
        if config.contact:
            for index in range(FETCH_CONCURRENCY):
                worker = FetchWorker(store, config, clock=clock, scheduled=schedule)
                thread = threading.Thread(target=fetch_loop, args=(worker,), daemon=True,
                                          name=f'fcms-fetch-{index + 1}')
                threads.append(thread)
                thread.start()
        while True:
            try:
                robot.run_until_idle()
            except Exception as exc:
                log.error('event=run_error error_class=%s', type(exc).__name__)
            time.sleep(1)
    except KeyboardInterrupt:
        return 0
    finally:
        stop.set()
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            for thread in threads:
                thread.join()
        finally:
            signal.signal(signal.SIGTERM, previous)


if __name__ == '__main__':
    sys.exit(main())
