#!/usr/bin/env python3
"""Disposable CI benchmark. Uses the checked-in MISP audit_logs DDL; never run on a live DB."""
import datetime as dt
import json
import math
import os
import re
import statistics
import subprocess
import threading
import time
from pathlib import Path

ENGINE = os.environ.get('BENCH_ENGINE', '')
PG = ENGINE == 'postgresql'
DAY = dt.timedelta(days=1)
TODAY = dt.date(2026, 5, 15)
START = TODAY - 120 * DAY
CUTOFF = TODAY - 90 * DAY
ROWS_PER_DAY = int(os.environ.get('BENCH_ROWS_PER_DAY', '4000'))
TRIALS = int(os.environ.get('BENCH_TRIALS', '3'))
RESULT = Path(os.environ.get('BENCH_RESULT', '/tmp/retention-partitioning.jsonl'))
ROOT = Path(__file__).resolve().parents[1]
SCHEMA = {'mariadb': 'MARIADB', 'mysql': 'MYSQL', 'postgresql': 'POSTGRESQL'}
COLUMNS = ('id', 'created', 'user_id', 'org_id', 'authkey_id', 'ip', 'request_type',
           'request_id', 'action', 'model', 'model_id', 'model_title', 'event_id', 'change')


def ident(name):
    assert re.fullmatch(r'[a-z][a-z0-9_]*', name), name
    return ('"' if PG else '`') + name + ('"' if PG else '`')


def emit(data):
    line = json.dumps(data, sort_keys=True)
    with RESULT.open('a', encoding='utf-8') as f:
        f.write(line + '\n')
    print('RESULT ' + line, flush=True)


def connect():
    params = dict(host='127.0.0.1', port=int(os.environ['BENCH_PORT']),
                  user='retention', password='retention-test')
    if PG:
        import psycopg
        conn = psycopg.connect(**params, dbname='retention_test', autocommit=True, connect_timeout=10)
        execute(conn, "SET lock_timeout = '10s'")
        execute(conn, "SET statement_timeout = '180s'")
    else:
        import pymysql
        conn = pymysql.connect(**params, database='retention_test', autocommit=True,
                               connect_timeout=10, read_timeout=180, write_timeout=180)
        execute(conn, 'SET SESSION lock_wait_timeout = 10')
        execute(conn, 'SET SESSION innodb_lock_wait_timeout = 10')
    return conn


def execute(conn, sql, args=None):
    with conn.cursor() as c:
        c.execute(sql, args)
        return c.rowcount


def query(conn, sql, args=None):
    with conn.cursor() as c:
        c.execute(sql, args)
        return c.fetchall()


def scalar(conn, sql, args=None):
    return query(conn, sql, args)[0][0]


def many(conn, sql, args):
    with conn.cursor() as c:
        c.executemany(sql, args)


def month_after(day):
    return (day.replace(day=28) + 4 * DAY).replace(day=1)


def ranges(kind, start=START, end=TODAY + 2 * DAY):
    day = start if kind == 'daily' else start.replace(day=1)
    while day < end:
        stop = day + DAY if kind == 'daily' else month_after(day)
        yield ('p' + day.strftime('%Y%m%d'), day, stop)
        day = stop


def ddl(table, kind=None, composite=True):
    source = (ROOT / 'INSTALL' / (SCHEMA[ENGINE] + '.sql')).read_text()
    table_ddl = re.search(r'^CREATE TABLE [`"]audit_logs[`"] \(.*?\n\)[^;]*;', source, re.M | re.S).group(0)
    table_ddl = table_ddl.replace(ident('audit_logs'), ident(table)).rstrip(';')
    if kind and composite:
        old = 'PRIMARY KEY (' + ident('id') + ')'
        assert table_ddl.count(old) == 1
        table_ddl = table_ddl.replace(old, 'PRIMARY KEY (' + ident('id') + ', ' + ident('created') + ')')
    indexes = []
    if PG:
        indexes = [line.replace('idx_audit_logs_', 'idx_' + table + '_').replace(ident('audit_logs'), ident(table))
                   for line in source.splitlines() if line.startswith('CREATE INDEX "idx_audit_logs_')]
        assert len(indexes) == 7
    return table_ddl, indexes


def child_name(table, name):
    return ident(table + '_' + name)


def add_partition(conn, table, entry):
    name, lo, hi = entry
    if PG:
        execute(conn, f"CREATE TABLE {child_name(table, name)} PARTITION OF {ident(table)} FOR VALUES FROM ('{lo}') TO ('{hi}')")
    else:
        execute(conn, f"ALTER TABLE {ident(table)} ADD PARTITION (PARTITION {ident(name)} VALUES LESS THAN ('{hi}'))")


def create_table(conn, table, kind=None, entries=None, composite=True):
    statement, indexes = ddl(table, kind, composite)
    if kind:
        entries = list(entries if entries is not None else ranges(kind))
        if PG:
            statement += ' PARTITION BY RANGE (created)'
        else:
            parts = ', '.join(f"PARTITION {ident(name)} VALUES LESS THAN ('{hi}')" for name, lo, hi in entries)
            statement += ' PARTITION BY RANGE COLUMNS (created) (' + parts + ')'
    execute(conn, statement)
    if kind and PG:
        for entry in entries:
            add_partition(conn, table, entry)
    for statement in indexes:
        execute(conn, statement)


def drop_table(conn, table):
    execute(conn, 'DROP TABLE IF EXISTS ' + ident(table) + (' CASCADE' if PG else ''))


def seed(conn):
    create_table(conn, 'audit_logs')
    execute(conn, 'CREATE TABLE bench_days (d DATE PRIMARY KEY)')
    execute(conn, 'CREATE TABLE bench_rows (n INTEGER PRIMARY KEY)')
    many(conn, 'INSERT INTO bench_days VALUES (%s)', [(START + i * DAY,) for i in range(120)])
    many(conn, 'INSERT INTO bench_rows VALUES (%s)', [(i,) for i in range(ROWS_PER_DAY)])
    timestamp = (f"d.d::timestamp + floor(r.n * 86400.0 / {ROWS_PER_DAY}) * interval '1 second'" if PG else
                 f'TIMESTAMPADD(SECOND, FLOOR(r.n * 86400.0 / {ROWS_PER_DAY}), d.d)')
    payload = "repeat(md5(concat(d.d, ':', r.n)), 8)"
    if PG:
        payload = "convert_to(" + payload + ", 'UTF8')"
    execute(conn, f"""INSERT INTO audit_logs (created,user_id,org_id,request_type,action,model,model_id,model_title,event_id,{ident('change')})
        SELECT {timestamp}, 1 + MOD(r.n, 100), 1 + MOD(r.n,20), 2, 'add', 'RetentionBench',
               1 + MOD(r.n,2000), concat('Generated audit record ', r.n), 1 + MOD(r.n,1000), {payload}
        FROM bench_days d CROSS JOIN bench_rows r ORDER BY d.d,r.n""")
    assert scalar(conn, 'SELECT COUNT(*) FROM audit_logs') == 120 * ROWS_PER_DAY


def copy_seed(conn, table):
    cols = ','.join(ident(c) for c in COLUMNS)
    execute(conn, f'INSERT INTO {ident(table)} ({cols}) SELECT {cols} FROM audit_logs ORDER BY id')
    # PostgreSQL IDENTITY sequences do not advance on explicit ID inserts.
    if PG:
        scalar(conn, f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), (SELECT MAX(id) FROM {ident(table)}), true)")
    assert query(conn, f'SELECT COUNT(*),MIN(id),MAX(id),SUM(id) FROM {ident(table)}') == query(conn, 'SELECT COUNT(*),MIN(id),MAX(id),SUM(id) FROM audit_logs')


def size_bytes(conn, table, partitioned):
    if PG:
        if partitioned:
            return int(scalar(conn, f"SELECT COALESCE(SUM(pg_total_relation_size(relid)), 0) FROM pg_partition_tree('{table}') WHERE isleaf")), 'pg_relation_bytes'
        return int(scalar(conn, f"SELECT pg_total_relation_size('{table}')")), 'pg_relation_bytes'
    # File-per-table data file lengths; not estimates from INFORMATION_SCHEMA.
    container = os.environ['BENCH_CONTAINER']
    output = subprocess.check_output(['docker', 'exec', '-u', '0', container, 'sh', '-c',
        f"find /var/lib/mysql/retention_test -maxdepth 1 -type f -name '{table}*.ibd' -exec stat -c '%s' {{}} +"], text=True)
    values = [int(x) for x in output.splitlines() if x.strip()]
    assert values, 'No InnoDB file-per-table data files found'
    return sum(values), 'innodb_file_bytes'


def stats(values):
    ordered = sorted(values)
    if not ordered:
        return {'n': 0, 'p50_ms': None, 'p95_ms': None, 'max_ms': None}
    return {'n': len(values), 'p50_ms': round(statistics.median(ordered), 3),
            'p95_ms': round(ordered[math.ceil(0.95 * len(ordered)) - 1], 3), 'max_ms': round(ordered[-1], 3)}


def searches(conn, cutoff):
    # Representative time-bounded, event-history and ID lookup paths. No forced index hints.
    result = {}
    for name, sql, params in (
        ('time', 'SELECT id,created,event_id FROM bench_sample WHERE created >= %s AND created < %s ORDER BY created DESC,id DESC LIMIT 50',
         [(TODAY - (i + 1) * DAY, TODAY - i * DAY) for i in range(20)]),
        ('event', 'SELECT id,created,event_id FROM bench_sample WHERE event_id=%s ORDER BY id DESC LIMIT 50', [(i * 13 + 1,) for i in range(20)]),
        ('id', 'SELECT id,created,event_id FROM bench_sample WHERE id=%s', [(120 * ROWS_PER_DAY - i * 19,) for i in range(20)]),
    ):
        query(conn, sql, params[0])  # warm up
        elapsed = []
        for args in params:
            t = time.perf_counter_ns()
            query(conn, sql, args)
            elapsed.append((time.perf_counter_ns() - t) / 1e6)
        result[name] = stats(elapsed)
    return result


def writer(stop, ready, records, errors):
    try:
        with connect() as conn:
            ready.set()
            while not stop.is_set():
                t = time.perf_counter_ns()
                try:
                    execute(conn, "INSERT INTO bench_sample (created,user_id,org_id,request_type,action,model,model_id) VALUES (%s,1,1,2,'add','RetentionBenchWrite',1)", (TODAY,))
                    records.append((t, time.perf_counter_ns()))
                except Exception as e:
                    errors.append(str(e))
                stop.wait(0.005)
    except Exception as e:
        errors.append(str(e))
        ready.set()


def delete_rows(conn, cutoff, batch):
    total = transactions = 0
    while True:
        execute(conn, 'BEGIN')
        try:
            if not batch:
                count = execute(conn, 'DELETE FROM bench_sample WHERE created < %s', (cutoff,))
            elif PG:
                count = execute(conn, f'DELETE FROM bench_sample WHERE created < %s AND id IN (SELECT id FROM bench_sample WHERE created < %s ORDER BY created,id LIMIT {batch} FOR UPDATE)', (cutoff, cutoff))
            else:
                count = execute(conn, f'DELETE FROM bench_sample WHERE created < %s ORDER BY created,id LIMIT {batch}', (cutoff,))
            execute(conn, 'COMMIT')
        except Exception:
            execute(conn, 'ROLLBACK')
            raise
        total += count
        transactions += 1
        if not batch or count == 0:
            return total, transactions


def drop_partitions(conn, table, entries, detach=False):
    if not entries:
        return 'none'
    if PG:
        if detach:
            for name, _, _ in entries:
                execute(conn, f'ALTER TABLE {ident(table)} DETACH PARTITION {child_name(table, name)} CONCURRENTLY')
        execute(conn, 'DROP TABLE ' + ','.join(child_name(table, name) for name, _, _ in entries))
        return 'detach-concurrently' if detach else 'drop-table'
    names = ','.join(ident(name) for name, _, _ in entries)
    if ENGINE == 'mariadb':
        # MariaDB 10.11 rejects mixing the ALTER options with DROP PARTITION.
        # Use the native range-partition operation, and measure its observed locks.
        execute(conn, f'ALTER TABLE {ident(table)} DROP PARTITION {names}')
        return 'mariadb-native-drop'
    # Put DDL options before the partition list; a comma after a partition
    # name is parsed as another partition identifier by these engines.
    statement = f'ALTER TABLE {ident(table)} ALGORITHM=INPLACE, DROP PARTITION {names}'
    try:
        execute(conn, f'ALTER TABLE {ident(table)} ALGORITHM=INPLACE, LOCK=NONE, DROP PARTITION {names}')
        return 'inplace-lock-none'
    except Exception as e:
        # Characterise unsupported DDL options, not arbitrary execution failures.
        if re.search(r'LOCK=NONE|LOCK=SHARED|LOCK=EXCLUSIVE', str(e), re.I):
            try:
                execute(conn, statement)
                return 'inplace-default-lock'
            except Exception as fallback:
                e = fallback
        raise


def purge(conn, variant, cutoff, entries, stage):
    kind, batch, detach = variant
    expired = [entry for entry in entries if entry[2] <= cutoff]
    # Exact audit reporting for dropped partitions would incur a count. Record its cost separately.
    t = time.perf_counter_ns()
    expected = scalar(conn, 'SELECT COUNT(*) FROM bench_sample WHERE created < %s', (cutoff,))
    count_ms = (time.perf_counter_ns() - t) / 1e6
    before_bytes, size_metric = size_bytes(conn, 'bench_sample', bool(kind))
    records, errors = [], []
    stop, ready = threading.Event(), threading.Event()
    thread = threading.Thread(target=writer, args=(stop, ready, records, errors), daemon=True)
    thread.start()
    assert ready.wait(15), 'Writer did not become ready'
    time.sleep(0.4)  # pre-operation samples
    t0 = time.perf_counter_ns()
    try:
        mode = drop_partitions(conn, 'bench_sample', expired, detach) if kind else 'delete'
        rows, transactions = (0, 0) if kind == 'daily' else delete_rows(conn, cutoff, batch)
        t1 = time.perf_counter_ns()
        time.sleep(0.4)  # post-operation samples
    finally:
        stop.set()
        thread.join(30)
    assert not thread.is_alive(), 'Writer did not stop'
    for entry in expired:
        entries.remove(entry)
    after_bytes, _ = size_bytes(conn, 'bench_sample', bool(kind))
    expected_remaining = (TODAY - cutoff).days * ROWS_PER_DAY
    assert scalar(conn, 'SELECT COUNT(*) FROM bench_sample WHERE created < %s', (cutoff,)) == 0
    assert scalar(conn, "SELECT COUNT(*) FROM bench_sample WHERE model='RetentionBench'") == expected_remaining
    assert scalar(conn, "SELECT COUNT(*) FROM bench_sample WHERE created=%s AND model='RetentionBench'", (cutoff,)) == 1
    assert scalar(conn, "SELECT COUNT(*) FROM bench_sample WHERE model='RetentionBenchWrite' AND id<=%s", (120 * ROWS_PER_DAY,)) == 0
    assert scalar(conn, 'SELECT COUNT(*) FROM bench_sample') == expected_remaining + scalar(conn, "SELECT COUNT(*) FROM bench_sample WHERE model='RetentionBenchWrite'")
    assert records, f'No concurrent writes succeeded: {errors}'
    if not kind:
        assert rows == expected
    overlapping = [(b-a)/1e6 for a,b in records if a <= t1 and b >= t0]
    before = [(b-a)/1e6 for a,b in records if b < t0]
    after = [(b-a)/1e6 for a,b in records if a > t1]
    return {'stage': stage, 'expired_rows': expected, 'retained_seed_rows': expected_remaining,
            'purge_ms': round((t1-t0)/1e6, 3), 'precount_ms': round(count_ms, 3),
            'row_deletions': rows, 'delete_transactions': transactions, 'partitions_dropped': len(expired),
            'ddl_mode': mode, 'bytes_before': before_bytes, 'bytes_after': after_bytes, 'size_metric': size_metric,
            'writes': stats([(b-a)/1e6 for a,b in records]), 'writes_before': stats(before),
            'writes_overlapping': stats(overlapping), 'writes_after': stats(after), 'writer_errors': errors,
            'queries': searches(conn, cutoff)}


def lifecycle(conn):
    table = 'bench_rollover'
    today = ('p' + TODAY.strftime('%Y%m%d'), TODAY, TODAY + DAY)
    tomorrow = ('p' + (TODAY + DAY).strftime('%Y%m%d'), TODAY + DAY, TODAY + 2 * DAY)
    # A direct timestamp partitioning attempt with the actual PK should be rejected.
    try:
        create_table(conn, table, 'daily', [today], composite=False)
    except Exception as e:
        message = str(e)
        assert re.search(r'primary|unique|partition', message, re.I), message
        emit({'type': 'original_primary_key', 'engine': ENGINE, 'accepted': False, 'error': message})
    else:
        emit({'type': 'original_primary_key', 'engine': ENGINE, 'accepted': True})
    finally:
        drop_table(conn, table)
    create_table(conn, table, 'daily', [today])
    insert = f"INSERT INTO {table} (created,user_id,org_id,request_type,action,model,model_id) VALUES (%s,1,1,2,'add','RetentionProbe',1)"
    execute(conn, insert, (TODAY,))
    try:
        execute(conn, insert, (TODAY + DAY,))
        missing_future = 'accepted'
    except Exception as e:
        assert 'partition' in str(e).lower(), str(e)
        missing_future = 'rejected'
    add_partition(conn, table, tomorrow)
    execute(conn, insert, (TODAY + DAY,))
    assert scalar(conn, f'SELECT COUNT(*) FROM {table} WHERE created >= %s', (TODAY + DAY,)) >= 1
    drop_partitions(conn, table, [today])
    assert scalar(conn, f'SELECT COUNT(*) FROM {table} WHERE created < %s', (TODAY + DAY,)) == 0
    try:
        execute(conn, insert, (TODAY,))
        late = 'accepted'
    except Exception as e:
        assert 'partition' in str(e).lower(), str(e)
        late = 'rejected'
    # Same ID, different timestamp: the composite key no longer enforces ID uniqueness.
    original_id = scalar(conn, f'SELECT MIN(id) FROM {table} WHERE created >= %s', (TODAY + DAY,))
    execute(conn, f"INSERT INTO {table} (id,created,user_id,org_id,request_type,action,model,model_id) VALUES (%s,%s,1,1,2,'add','RetentionProbe',2)", (original_id, dt.datetime.combine(TODAY + DAY, dt.time(0,0,1))))
    duplicates = scalar(conn, f'SELECT COUNT(*) FROM {table} WHERE id=%s', (original_id,))
    emit({'type': 'rollover', 'engine': ENGINE, 'missing_future_partition': missing_future,
          'insert_after_add': 'passed', 'late_arrival_after_drop': late, 'rows_with_same_id': duplicates})
    drop_table(conn, table)


def main():
    assert os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('BENCH_DISPOSABLE') == '1'
    assert ENGINE in SCHEMA and ROWS_PER_DAY >= 1 and TRIALS >= 1
    RESULT.unlink(missing_ok=True)
    conn = connect()
    try:
        assert scalar(conn, 'SELECT current_database()' if PG else 'SELECT DATABASE()') == 'retention_test'
        if not PG:
            assert scalar(conn, 'SELECT @@innodb_file_per_table') == 1
        emit({'type': 'environment', 'engine': ENGINE, 'version': scalar(conn, 'SELECT version()'),
              'rows_per_day': ROWS_PER_DAY, 'seed_rows': 120 * ROWS_PER_DAY, 'trials': TRIALS,
              'start': str(START), 'today': str(TODAY), 'cutoff': str(CUTOFF)})
        lifecycle(conn)
        seed(conn)
        variants = {'single': (None, 0, False), 'batch_1000': (None, 1000, False),
                    'batch_10000': (None, 10000, False), 'batch_100000': (None, 100000, False),
                    'daily': ('daily', 0, False), 'monthly': ('monthly', 10000, PG)}
        if PG:
            variants['daily_detach'] = ('daily', 0, True)
        names = list(variants)
        for trial in range(TRIALS):
            # Rotate order to avoid giving the same candidate the first/last position every time.
            for name in names[trial:] + names[:trial]:
                kind, batch, detach = variants[name]
                entries = list(ranges(kind)) if kind else []
                t = time.perf_counter_ns()
                create_table(conn, 'bench_sample', kind, entries)
                copy_seed(conn, 'bench_sample')
                migration_ms = (time.perf_counter_ns()-t)/1e6
                try:
                    execute(conn, 'ANALYZE bench_sample' if PG else 'ANALYZE TABLE bench_sample')
                    for stage, cutoff in [('backlog', CUTOFF), ('steady', CUTOFF + DAY)]:
                        emit({'type': 'benchmark', 'engine': ENGINE, 'variant': name, 'trial': trial+1,
                              'migration_ms': round(migration_ms,3), 'partition_count_initial': len(list(ranges(kind))) if kind else 0,
                              **purge(conn, variants[name], cutoff, entries, stage)})
                finally:
                    drop_table(conn, 'bench_sample')
    finally:
        conn.close()


if __name__ == '__main__':
    main()
