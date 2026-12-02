"""Configuration and bounded catalog loading for the inquiry robot."""

import ipaddress
import re
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Mapping

from .inquiry import check_service_address
from . import fetch

HANDLERS = {}
CALL = re.compile(r'[A-Z0-9]{1,6}(?:-[0-9]{1,2})?\Z')


class ConfigError(ValueError):
    """All configuration problems found in one load."""

    def __init__(self, problems):
        """Handle init."""
        self.problems = tuple(problems)
        super().__init__('\n'.join(self.problems))


@dataclass(frozen=True)
class Limits:
    items_per_request: int = 32
    requests_per_hour: int = 10
    messages_per_day: int = 100
    bytes_per_day: int = 1_000_000
    parts_per_item: int = 12
    invalid_per_day: int = 5
    undelivered_max: int = 100


@dataclass(frozen=True)
class CatalogEntry:
    id: str
    category: str
    target: str
    description: str
    text: str


@dataclass(frozen=True)
class ServiceConfig:
    verb: str
    handler: str
    description: str
    options: Mapping[str, object]


@dataclass(frozen=True)
class RobotConfig:
    config_dir: Path
    node_name: str
    contact: str | None = None
    service_address: str = 'FCMS'
    menu_expiry_days: int = 7
    max_wait_minutes: int = 360
    same_session_wait_seconds: int = 2
    url_items: bool = True
    deny_networks: tuple[str, ...] = ()
    blocked: frozenset[str] = frozenset()
    limits: Limits = Limits()
    account_limits: Mapping[str, Limits] = field(default_factory=dict)
    node_fetches_per_hour: int = 600
    node_bytes_per_day: int = 5_000_000
    catalog: tuple[CatalogEntry, ...] = ()
    services: tuple[ServiceConfig, ...] = ()
    cache_max_bytes: int = 200_000_000
    prefetch_minutes: int = 0

    def limits_for(self, account: str) -> Limits:
        """Return the account override, if present."""
        return (self.account_limits or {}).get(account, self.limits)


def _safe(value):
    """Handle safe."""
    return ''.join(c if ' ' <= c <= '~' else '?' for c in str(value))


def _inside(root, value):
    """Handle inside."""
    path = (root / value).resolve()
    return path if path.is_relative_to(root) else None


def _catalog(root, name, reserved, problems):
    """Handle catalog."""
    try:
        path = _inside(root, name)
    except (OSError, ValueError):
        problems.append('catalog.file: not found')
        return ()
    if path is None:
        problems.append('catalog.file: outside config directory')
        return ()
    try:
        if not path.is_file():
            raise OSError()
        with path.open('rb') as f:
            data = f.read(2_000_001)
    except (OSError, ValueError):
        problems.append('catalog.file: not found')
        return ()
    if len(data) > 2_000_000:
        problems.append('catalog.file: too large')
        return ()
    lines = [(i, line.removesuffix(b'\r')) for i, line in enumerate(data.split(b'\n'), 1)]
    lines = [(i, line) for i, line in lines if line and not line.startswith(b'#')]
    if len(lines) > 10000:
        problems.append('catalog: too many entries')
        return ()
    entries, seen = [], set()
    for number, raw in lines:
        reason = None
        if any(c > 127 for c in raw):
            reason = 'not ASCII'
        elif any(c < 32 and c != 9 or c == 127 for c in raw):
            reason = 'invalid characters'
        else:
            parts = raw.decode('ascii').split('\t')
            if len(parts) != 4:
                reason = 'wrong number of fields'
            else:
                ident, category, target, description = parts
                if not re.fullmatch(r'[A-Z0-9][A-Z0-9_.-]{0,63}', ident):
                    reason = 'invalid ID'
                elif ident in reserved:
                    reason = 'reserved ID'
                elif ident in seen:
                    reason = 'duplicate ID'
                elif not re.fullmatch(r'[A-Z0-9_]{1,32}', category):
                    reason = 'invalid category'
                elif not 1 <= len(description) <= 80:
                    reason = 'invalid description'
                elif target.startswith('cmd:'):
                    reason = 'unsupported target'
                elif target.startswith('url:'):
                    try:
                        fetch.normalize_url(target[4:])
                    except fetch.FetchURLError:
                        reason = 'invalid URL'
                    else:
                        entries.append(CatalogEntry(ident, category, target, description, ''))
                elif not target.startswith('text:') or not target[5:]:
                    reason = 'invalid target'
                else:
                    try:
                        path = _inside(root, target[5:])
                    except (OSError, ValueError):
                        path = None
                        reason = 'text file missing'
                    if path is None:
                        if reason is None:
                            reason = 'text file outside config directory'
                    else:
                        try:
                            if not path.is_file():
                                raise OSError()
                            with path.open('rb') as f:
                                text = f.read(12001)
                        except (OSError, ValueError):
                            reason = 'text file missing'
                        else:
                            if len(text) > 12000:
                                reason = 'text file too large'
                            elif any(c > 127 for c in text):
                                reason = 'text file not ASCII'
                            else:
                                text = (
                                    text.decode('ascii').replace('\r\n', '\n').replace('\r', '\n')
                                )
                                if any(not (' ' <= c <= '~' or c == '\n') for c in text):
                                    reason = 'text file has control characters'
                                elif not text:
                                    reason = 'text file empty'
                                else:
                                    entries.append(
                                        CatalogEntry(
                                            ident,
                                            category,
                                            target,
                                            description,
                                            text if text.endswith('\n') else text + '\n',
                                        )
                                    )
                # Duplicate detection includes earlier rows with valid IDs.
                if re.fullmatch(r'[A-Z0-9][A-Z0-9_.-]{0,63}', ident):
                    seen.add(ident)
        if reason:
            problems.append(f'catalog:{number}: {reason}')
    return tuple(entries)


def load_config(path: str | Path) -> RobotConfig:
    """Load and validate a TOML configuration and its static catalog."""
    path = Path(path)
    root = path.resolve().parent
    try:
        with path.open('rb') as f:
            data = f.read(1_000_001)
    except OSError:
        raise ConfigError(['config: cannot read']) from None
    if len(data) > 1_000_000:
        raise ConfigError(['config: too large'])
    try:
        doc = tomllib.loads(data.decode('utf-8'))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ConfigError(['config: invalid TOML']) from None
    problems = []

    def problem(path, why):
        """Handle problem."""
        problems.append(f'{path}: {why}')

    def unknown(obj, prefix, allowed):
        """Handle unknown."""
        for key in obj:
            if key not in allowed:
                problem(prefix + _safe(key), 'unknown key')

    def table(obj, key, prefix='', required=False):
        """Handle table."""
        val = obj.get(key, {})
        if not isinstance(val, dict):
            problem(prefix + key, 'must be a table')
            return None
        return val

    def string(obj, key, prefix, default=None, required=False):
        """Handle string."""
        if key not in obj:
            if required:
                problem(prefix + key, 'required')
            return default
        val = obj[key]
        if not isinstance(val, str):
            problem(prefix + key, 'must be a string')
            return default
        return val

    def integer(obj, key, prefix, default, lo, hi):
        """Handle integer."""
        val = obj.get(key, default)
        if type(val) is not int:
            problem(prefix + key, 'must be an integer')
            return default
        if not lo <= val <= hi:
            problem(prefix + key, 'out of range')
            return default
        return val

    unknown(doc, '', {'node', 'robot', 'limits', 'catalog', 'service'})
    node = table(doc, 'node')
    robot = table(doc, 'robot')
    lim = table(doc, 'limits')
    cat = table(doc, 'catalog')
    name = None
    contact = None
    address = 'FCMS'
    if node is not None:
        unknown(node, 'node.', {'name', 'contact', 'service_address'})
        name = string(node, 'name', 'node.', required=True)
        if name is not None and not CALL.fullmatch(name):
            problem('node.name', 'invalid value')
        contact = string(node, 'contact', 'node.')
        if contact is not None and (
            len(contact) > 128
            or not (
                re.fullmatch(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', contact)
                or re.fullmatch(r'https?://[!-~]+', contact)
            )
        ):
            problem('node.contact', 'invalid value')
        address = string(node, 'service_address', 'node.', 'FCMS')
        try:
            check_service_address(address)
        except (TypeError, ValueError):
            problem('node.service_address', 'invalid value')
    opts = {
        'menu_expiry_days': 7,
        'max_wait_minutes': 360,
        'same_session_wait_seconds': 2,
        'url_items': True,
        'deny_networks': (),
        'blocked': frozenset(),
        'cache_max_bytes': 200_000_000,
    }
    if robot is not None:
        unknown(robot, 'robot.', set(opts))
        for key, lo, hi in [
            ('cache_max_bytes', 2_000_000, 100_000_000_000),
            ('menu_expiry_days', 1, 90),
            ('max_wait_minutes', 1, 10080),
            ('same_session_wait_seconds', 0, 10),
        ]:
            opts[key] = integer(robot, key, 'robot.', opts[key], lo, hi)
        val = robot.get('url_items', True)
        if type(val) is not bool:
            problem('robot.url_items', 'must be a boolean')
        else:
            opts['url_items'] = val
        for key in ('deny_networks', 'blocked'):
            val = robot.get(key, [])
            if not isinstance(val, list) or any(not isinstance(x, str) for x in val):
                problem('robot.' + key, 'must be a list of strings')
                continue
            for i, item in enumerate(val):
                try:
                    if key == 'deny_networks':
                        ipaddress.ip_network(item, strict=True)
                    elif not CALL.fullmatch(item):
                        raise ValueError()
                except ValueError:
                    problem(f'robot.{key}[{i}]', 'invalid value')
            opts[key] = tuple(val) if key == 'deny_networks' else frozenset(val)
    names = {f.name for f in fields(Limits)}
    defaults = Limits()
    limits = defaults
    accounts = {}
    node_fetch = 600
    node_bytes = 5_000_000

    def read_limits(obj, prefix, base):
        """Handle read limits."""
        vals = {}
        for key in names:
            hi = (
                32
                if key == 'items_per_request'
                else 50 if key == 'parts_per_item' else 1_000_000_000
            )
            vals[key] = integer(obj, key, prefix, getattr(base, key), 1, hi)
        return Limits(**vals)

    if lim is not None:
        unknown(lim, 'limits.', names | {'accounts', 'node_fetches_per_hour', 'node_bytes_per_day'})
        limits = read_limits(lim, 'limits.', defaults)
        node_fetch = integer(lim, 'node_fetches_per_hour', 'limits.', 600, 1, 1_000_000_000)
        node_bytes = integer(lim, 'node_bytes_per_day', 'limits.', 5_000_000, 1, 1_000_000_000)
        acc = table(lim, 'accounts', 'limits.')
        if acc is not None:
            for key, val in acc.items():
                prefix = 'limits.accounts.' + _safe(key)
                if not CALL.fullmatch(key):
                    problem(prefix, 'invalid value')
                if not isinstance(val, dict):
                    problem(prefix, 'must be a table')
                    continue
                unknown(val, prefix + '.', names)
                accounts[key] = read_limits(val, prefix + '.', limits)
    services = []
    verbs = set()
    reserved = {'LIST', 'HELP', 'MORE', 'UPDATE_CAT'}
    service = doc.get('service', [])
    if not isinstance(service, list) or any(not isinstance(x, dict) for x in service):
        problem('service', 'must be a list of tables')
    else:
        for i, obj in enumerate(service):
            prefix = f'service[{i}].'
            unknown(obj, prefix, {'verb', 'handler', 'description', 'options'})
            verb = string(obj, 'verb', prefix, required=True)
            handler = string(obj, 'handler', prefix, required=True)
            desc = string(obj, 'description', prefix, required=True)
            options = table(obj, 'options', prefix)
            if verb is not None:
                if not re.fullmatch(r'[A-Z]{2,10}', verb):
                    problem(prefix + 'verb', 'invalid value')
                else:
                    reserved.add(verb)
                    if verb in {'LIST', 'HELP', 'MORE'}:
                        problem(prefix + 'verb', 'reserved')
                    elif verb in verbs:
                        problem(prefix + 'verb', 'duplicate')
                    verbs.add(verb)
            if handler is not None and handler not in HANDLERS:
                problem(prefix + 'handler', 'unknown handler')
            if desc is not None and (
                not 1 <= len(desc) <= 60 or any(not ' ' <= c <= '~' for c in desc)
            ):
                problem(prefix + 'description', 'invalid value')
            services.append(ServiceConfig(verb, handler, desc, options or {}))
    catalog = ()
    prefetch = 0
    if cat is not None:
        unknown(cat, 'catalog.', {'file', 'prefetch_minutes'})
        prefetch = integer(cat, 'prefetch_minutes', 'catalog.', 0, 0, 10080)
        if 0 < prefetch < 15:
            problem('catalog.prefetch_minutes', 'out of range')
            prefetch = 0
        filename = string(cat, 'file', 'catalog.', required='catalog' in doc)
        if filename is not None:
            catalog = _catalog(root, filename, reserved, problems)
    if node is not None and 'contact' not in node and (
        opts['url_items'] or any(e.target.startswith('url:') for e in catalog)
    ):
        problem('node.contact', 'required')
    if problems:
        raise ConfigError(problems)
    return RobotConfig(
        root,
        name,
        contact,
        address,
        **opts,
        limits=limits,
        account_limits=accounts,
        node_fetches_per_hour=node_fetch,
        node_bytes_per_day=node_bytes,
        catalog=catalog,
        services=tuple(services),
        prefetch_minutes=prefetch,
    )
