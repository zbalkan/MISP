#!/usr/bin/env python3
"""Disposable follow-up: partition fan-out and DDL under a retained-row reader."""
import os
import subprocess
import threading
import time

import experiment_log_retention_partitioning as b


def allocated_bytes(table):
    if b.PG:
        return None
    output = subprocess.check_output(['docker', 'exec', '-u', '0', os.environ['BENCH_CONTAINER'], 'sh', '-c',
        f"find /var/lib/mysql/retention_test -maxdepth 1 -type f -name '{table}*.ibd' -exec stat -c '%b %B' {{}} +"], text=True)
    blocks = [tuple(map(int, line.split())) for line in output.splitlines()]
    assert blocks
    return sum(count * unit for count, unit in blocks)


def scaling(conn):
    # Identical 120-day seed, with a 365-day historical horizon and two future days.
    # The additional historical partitions are deliberately empty: isolate fan-out
    # and per-partition overhead from changes in row count.
    for kind in (None, 'daily', 'monthly'):
        entries = list(b.ranges(kind, b.TODAY - 365 * b.DAY)) if kind else []
        t = time.perf_counter_ns()
        b.create_table(conn, 'bench_sample', kind, entries)
        try:
            b.copy_seed(conn, 'bench_sample')
            migration = (time.perf_counter_ns() - t) / 1e6
            b.execute(conn, 'ANALYZE bench_sample' if b.PG else 'ANALYZE TABLE bench_sample')
            size, metric = b.size_bytes(conn, 'bench_sample', bool(kind))
            b.emit({'type': 'scaling', 'engine': b.ENGINE, 'variant': kind or 'unpartitioned',
                    'partitions': len(entries), 'rows': 120 * b.ROWS_PER_DAY,
                    'relation_bytes': size, 'size_metric': metric,
                    'allocated_bytes': allocated_bytes('bench_sample'), 'copy_ms': round(migration, 3),
                    'queries': b.searches(conn, b.CUTOFF)})
        finally:
            b.drop_table(conn, 'bench_sample')


def reader(ready, proceed, records, errors):
    try:
        with b.connect() as conn:
            b.execute(conn, 'BEGIN')
            assert b.scalar(conn, 'SELECT id FROM bench_sample WHERE created >= %s ORDER BY created,id LIMIT 1',
                            (b.TODAY - b.DAY,)) is not None
            records['read_at'] = time.perf_counter_ns()
            ready.set()
            assert proceed.wait(15)
            time.sleep(2)
            b.execute(conn, 'COMMIT')
            records['released_at'] = time.perf_counter_ns()
    except Exception as e:
        errors.append(str(e))
        ready.set()


def contention(conn):
    cutoff = b.TODAY - b.DAY
    variants = [('batch_10000', False, False), ('daily', True, False)]
    if b.PG:
        variants.append(('daily_detach', True, True))
    for trial in range(3):
        for variant, partitioned, detach in variants[trial % len(variants):] + variants[:trial % len(variants)]:
            entries = list(b.ranges('daily', b.TODAY - 2 * b.DAY, b.TODAY + b.DAY)) if partitioned else []
            b.create_table(conn, 'bench_sample', 'daily' if partitioned else None, entries)
            try:
                cols = ','.join(b.ident(c) for c in b.COLUMNS if c != 'id')
                b.execute(conn, f'INSERT INTO bench_sample ({cols}) SELECT {cols} FROM audit_logs WHERE created >= %s ORDER BY id', (b.TODAY - 2 * b.DAY,))
                assert b.scalar(conn, 'SELECT COUNT(*) FROM bench_sample') == 2 * b.ROWS_PER_DAY
                writes, writer_errors, read_info, read_errors = [], [], {}, []
                stop, writer_ready, read_ready, proceed = (threading.Event() for _ in range(4))
                wt = threading.Thread(target=b.writer, args=(stop, writer_ready, writes, writer_errors), daemon=True)
                rt = threading.Thread(target=reader, args=(read_ready, proceed, read_info, read_errors), daemon=True)
                wt.start()
                rt.start()
                try:
                    assert writer_ready.wait(15) and read_ready.wait(15) and not read_errors
                    time.sleep(0.2)
                    t0 = time.perf_counter_ns()
                    proceed.set()
                    if partitioned:
                        mode = b.drop_partitions(conn, 'bench_sample', [entries[0]], detach)
                    else:
                        mode = 'delete'
                        removed, _ = b.delete_rows(conn, cutoff, 10000)
                        assert removed == b.ROWS_PER_DAY
                    t1 = time.perf_counter_ns()
                    rt.join(15)
                    assert not rt.is_alive() and not read_errors and 'released_at' in read_info
                    time.sleep(0.2)
                finally:
                    proceed.set()
                    stop.set()
                    wt.join(30)
                    rt.join(30)
                assert not wt.is_alive() and not rt.is_alive()
                assert b.scalar(conn, 'SELECT COUNT(*) FROM bench_sample WHERE created < %s', (cutoff,)) == 0
                assert b.scalar(conn, "SELECT COUNT(*) FROM bench_sample WHERE model='RetentionBench'") == b.ROWS_PER_DAY
                b.emit({'type': 'contention', 'engine': b.ENGINE, 'variant': variant, 'trial': trial+1,
                        'ddl_mode': mode, 'reader_hold_after_start_ms': round((read_info['released_at'] - t0) / 1e6, 3),
                        'purge_ms': round((t1 - t0) / 1e6, 3), 'finished_before_reader_release': t1 < read_info['released_at'],
                        'writes_during_reader': b.stats([(end - start)/1e6 for start, end in writes if start <= read_info['released_at'] and end >= t0]),
                        'writes_overlapping_purge': b.stats([(end - start)/1e6 for start, end in writes if start <= t1 and end >= t0]),
                        'writer_errors': writer_errors})
                assert writes and not writer_errors, writer_errors
            finally:
                b.drop_table(conn, 'bench_sample')


def main():
    assert os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('BENCH_DISPOSABLE') == '1'
    b.RESULT.unlink(missing_ok=True)
    with b.connect() as conn:
        assert b.scalar(conn, 'SELECT current_database()' if b.PG else 'SELECT DATABASE()') == 'retention_test'
        if not b.PG:
            assert b.scalar(conn, 'SELECT @@innodb_file_per_table') == 1
        b.emit({'type': 'environment', 'engine': b.ENGINE, 'version': b.scalar(conn, 'SELECT version()'),
                'rows_per_day': b.ROWS_PER_DAY, 'seed_rows': 120 * b.ROWS_PER_DAY, 'reader_hold_seconds': 2})
        b.seed(conn)
        scaling(conn)
        contention(conn)


if __name__ == '__main__':
    main()
