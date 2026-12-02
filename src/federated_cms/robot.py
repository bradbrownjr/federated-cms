"""Durable, lease-based inquiry robot for the laboratory mailbox."""

from __future__ import annotations
import argparse
import base64
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
import secrets
import sqlite3
import sys
import time

from . import inquiry, b2_message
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


def make_subject(prefix, label, suffix=''):
    """Format a bounded printable subject."""
    label = ''.join(c if ' ' <= c <= '~' else '?' for c in label)
    end = ': ' + suffix if suffix else ''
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
        try:
            with store._connect() as con:
                initialize_schema(con)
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
                    "(state='processing' AND lease_until<=?) ORDER BY id LIMIT 1",
                    (ts,),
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
                    self._fault('prune.inside')
                    con.execute('COMMIT')
                self._next_prune = now + PRUNE_INTERVAL
                self._fault('prune.after')
                if deleted:
                    log.info('event=prune deleted=%s', deleted)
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
                            ts,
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

    def _item(self, row, token):
        """Handle item."""
        data = json.loads(row['request_json'])
        failed = False
        try:
            self._fault('item.build')
            subject, lines, kind = self._item_reply(row, data)
            prepared = self._prepare_reply(row, row['seq'], 1, subject, lines)
        except Exception as exc:
            failed = True
            label = data['value'] + (
                ' ' + data['arguments']
                if data['arguments'] and row['kind'] in ('help', 'command')
                else ''
            )
            subject = make_subject(
                self.config.service_address if row['kind'] in ('help', 'command') else 'INQUIRY',
                label,
                'error',
            )
            lines = [f"Could not process this item (ref {row['id']})."]
            kind = 'error'
            log.warning(
                'event=item_error account=%s mid=%s item=%s error_class=%s',
                row['account'],
                row['mid'],
                row['id'],
                type(exc).__name__,
            )
            prepared = self._prepare_reply(row, row['seq'], 1, subject, lines)
        self._fault('item.before')
        with self.store._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            now = self.clock()
            ts = stamp(now)
            if not self._valid(con, 'robot_items', row, token, ts):
                con.execute('ROLLBACK')
                return
            fits = self._deposit(con, row, prepared, row['id'], kind, now)
            state = ('failed' if failed else 'done') if fits else 'limited'
            con.execute(
                'UPDATE robot_items SET '
                'state=?,error=?,finished_at=?,lease_token=NULL,lease_until=NULL '
                'WHERE id=?',
                (state, 'internal_error' if failed and fits else None, ts, row['id']),
            )
            self._fault('item.inside')
            con.execute('COMMIT')
        self._fault('item.after')
        log.info(
            'event=item account=%s mid=%s item=%s kind=%s outcome=%s',
            row['account'],
            row['mid'],
            row['id'],
            row['kind'],
            state,
        )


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
    robot = Robot(SQLiteStore(args.database), config, clock=lambda: datetime.now(timezone.utc))
    try:
        while True:
            try:
                robot.run_until_idle()
            except Exception as exc:
                log.error('event=run_error error_class=%s', type(exc).__name__)
                if args.once:
                    return 1
            else:
                if args.once:
                    return 0
            time.sleep(1)
    except KeyboardInterrupt:
        return 0


if __name__ == '__main__':
    sys.exit(main())
