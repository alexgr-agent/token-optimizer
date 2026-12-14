"""Bill sidechain requests without retaining the transcript history in RAM."""
from contextlib import closing
import sqlite3

from . import transcript_stream

_FIELDS = ('inp', 'out', 'cr', 'cc', 'cc_1h', 'cc_5m')
_NAMES = ('fi', 'out', 'cr', 'cw', 'cw1h', 'cw5m')
_COLUMNS = ','.join(_FIELDS)
_TYPES = ','.join(f'{key} INTEGER NOT NULL' for key in _FIELDS)
_MAXIMA = ','.join(f'{key}=max({key},excluded.{key})' for key in _FIELDS)
_CURRENT = ','.join(f'current.{key}' for key in _FIELDS)
_SEEN = ','.join(f'seen.{key}' for key in _FIELDS)


def _sqlite_token(value):
    # Counts are nonnegative. SQLite sorts BLOBs after INTEGERs, so an
    # oversized count keeps the same MAX ordering as an integer when encoded
    # in fixed-width big-endian form. The parser uses finite Python floats as
    # input to int(), so 128 bytes covers its entire range.
    return value if value.bit_length() <= 63 else value.to_bytes(128, 'big')


def _token(value):
    return int.from_bytes(value, 'big') if isinstance(value, bytes) else value or 0


def _read(facade, path, conn):
    """Reduce streamed chunks to each part's largest usage in one transcript."""
    is_side = bool(facade._sidechain_path_reason(path))
    first_prompt = False
    conversation = False
    with transcript_stream.open_transcript(path) as lines:
        for line in lines:
            if len(line) > facade.codex_session.MAX_JSONL_LINE_CHARS:
                continue
            try:
                record = facade.json.loads(line)
            except facade.json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            kind = record.get('type')
            is_side = is_side or record.get('isSidechain') is True
            if kind == 'user' and not first_prompt and not is_side:
                prompt = facade._osrc_prompt_text(record)
                first_prompt = bool(prompt)
                is_side = bool(prompt and ('OSRC::PROGRESS' in prompt or 'OSRC::DONE' in prompt))
            conversation = conversation or kind in ('user', 'assistant')
            if kind != 'assistant':
                continue
            msg = record.get('message')
            if not isinstance(msg, dict):
                continue
            usage = msg.get('usage')
            if not isinstance(usage, dict) or not usage:
                continue
            key = facade._usage_request_key(record, msg)
            if key is None:
                # Rows are never removed within a file, so max(rowid) is the
                # map size the full parser uses, without counting every row.
                size, = conn.execute('SELECT coalesce(max(rowid),0) FROM current').fetchone()
                key = f'__noreq__{size}'
            for index, (model, buckets) in enumerate(facade._billed_usage_parts(usage, facade._record_model(msg))):
                part = f'{key}#advisor{index}' if index else key
                shareable = facade._request_base_key(part) is not None
                conn.execute(
                    f'INSERT INTO current VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET '
                    f'{_MAXIMA},model=CASE WHEN excluded.model=? THEN model ELSE excluded.model END',
                    (part.encode('utf-8', 'surrogatepass'), shareable, model.encode('utf-8', 'surrogatepass'),
                     *(_sqlite_token(buckets[k]) for k in _FIELDS), b'unknown'))
    return conversation and is_side


def scan(facade, candidates):
    # An empty filename creates a private, automatically deleted SQLite file.
    # Keep disk backing explicit and bound the pager cache across all files.
    totals = {}
    sessions = 0
    with closing(sqlite3.connect('')) as conn:
        conn.executescript(f'''
            PRAGMA temp_store=FILE;
            PRAGMA cache_size=-4096;
            PRAGMA journal_mode=OFF;
            CREATE TABLE current (key BLOB PRIMARY KEY, shared INTEGER, model BLOB, {_TYPES});
            CREATE TABLE seen (key BLOB PRIMARY KEY, {_TYPES}) WITHOUT ROWID;
        ''')
        with conn:
            for path in candidates:
                if path.parent.name != 'subagents' and not facade._scan_jsonl_is_sidechain(path):
                    continue
                conn.execute('DELETE FROM current')
                try:
                    if not _read(facade, path, conn):
                        continue
                except OSError:
                    continue
                sessions += 1
                # Newer files claim first. An older copy contributes only tokens
                # beyond the maxima already claimed, at that copy's own model.
                local = {}
                for model, previously_seen, *fields in conn.execute(
                        f'SELECT current.model,seen.key IS NOT NULL,{_CURRENT},{_SEEN} FROM current '
                        'LEFT JOIN seen ON current.shared AND current.key=seen.key ORDER BY current.rowid'):
                    if not model or model.startswith(b'<'):
                        continue
                    net = [max(_token(raw) - _token(prior), 0)
                           for raw, prior in zip(fields[:len(_FIELDS)], fields[len(_FIELDS):])]
                    if previously_seen and not any(net):
                        continue
                    slot = local.setdefault(model.decode('utf-8', 'surrogatepass'), [0] * len(_FIELDS))
                    for index, value in enumerate(net):
                        slot[index] += value
                for model, fields in local.items():
                    slot = totals.setdefault(model, dict.fromkeys(_NAMES, 0.0))
                    for name, value in zip(_NAMES, fields):
                        slot[name] += float(value)
                conn.execute(f'INSERT INTO seen SELECT key,{_COLUMNS} FROM current WHERE shared '
                             f'ON CONFLICT(key) DO UPDATE SET {_MAXIMA}')
    return sessions, totals
