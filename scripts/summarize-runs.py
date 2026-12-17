#!/usr/bin/env python3
"""Aggregate raw Fortio trials; distinguish invalid data from variable measurements."""

import argparse
import base64
import csv
import hashlib
import json
import math
import re
import statistics
from collections import defaultdict
from pathlib import Path


def number(value):
    value = float(str(value).rstrip('%'))
    if not math.isfinite(value) or value < 0:
        raise ValueError(f'expected a finite non-negative number, got {value}')
    return value


def memory_bytes(value):
    for suffix, scale in [('TiB', 1024**4), ('GiB', 1024**3), ('MiB', 1024**2), ('KiB', 1024),
                          ('TB', 10**12), ('GB', 10**9), ('MB', 10**6), ('KB', 1000), ('B', 1)]:
        if value.endswith(suffix):
            return number(value[:-len(suffix)]) * scale
    raise ValueError(f'invalid memory value: {value}')


def distribution(values):
    mean = statistics.mean(values)
    sd = statistics.stdev(values) if len(values) > 1 else 0.0
    return statistics.median(values), mean, sd, min(values), max(values), 100 * sd / mean if mean else 0.0


def write_csv(path, fields, rows):
    with path.open('w', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(fields)
        writer.writerows(rows)


def summarize(parent, reps, api, targets, max_cv=5, min_headroom=1.2):
    invalid, variation = [], []
    groups, resources = defaultdict(list), defaultdict(list)
    trials, payloads, scenarios, settings = [], set(), set(), set()
    expected_reps = {f'rep-{i}' for i in range(1, reps + 1)}
    actual_reps = {p.name for p in parent.glob('rep-*') if p.is_dir()}
    if actual_reps != expected_reps:
        invalid.append(f'expected repetitions {sorted(expected_reps)}, found {sorted(actual_reps)}')
    if reps < 5:
        variation.append(f'only {reps} repetitions; at least 5 required for the campaign repeatability check')

    for rep in sorted(expected_reps):
        runs = [p for p in (parent / rep).glob('*') if p.is_dir()]
        if len(runs) != 1:
            invalid.append(f'{rep}: expected one run directory, found {len(runs)}')
            continue
        run = runs[0]
        if not (run / 'run-status.txt').is_file() or (run / 'run-status.txt').read_text().strip() != 'exit_status=0':
            invalid.append(f'{rep}: missing successful run-status.txt')
        found = {p.stem.removeprefix('fortio-') for p in run.glob('fortio-*.json')}
        if found != set(targets):
            invalid.append(f'{rep}: expected targets {targets}, found {sorted(found)}')
        for target in targets:
            try:
                data = json.loads((run / f'fortio-{target}.json').read_text())
                hist = data['DurationHistogram']
                total = number(hist['Count'])
                success = number(data['RetCodes'].get('200', 0))
                qps = 0.0 if data['RequestedQPS'] == 'max' else number(data['RequestedQPS'])
                actual = number(data['ActualQPS'])
                duration = number(data['ActualDuration']) / 1e9
                duration_text = data['RequestedDuration']
                if not re.fullmatch(r'(?:[0-9.]+[hms])+', duration_text):
                    raise ValueError(f'invalid requested duration: {duration_text}')
                requested_seconds = sum(float(n) * {'h': 3600, 'm': 60, 's': 1}[u]
                                        for n, u in re.findall(r'([0-9.]+)([hms])', duration_text))
                if requested_seconds <= 0 or duration < requested_seconds * .98:
                    raise ValueError('measurement ended before the requested duration')
                requested_duration = f'{requested_seconds:g}'
                settings.add(tuple(data.get(field) for field in
                                   ('Version', 'Uniform', 'Jitter', 'NoCatchUp', 'H2', 'DisableKeepAlive',
                                    'DisableFastClient', 'HTTP10', 'Resolution')))
                connections = int(data['NumThreads'])
                payload = base64.b64decode(data['Payload'], validate=True)
                request = json.loads(payload)
                if api == 'anthropic' and ('max_tokens' not in request or not data['URL'].endswith('/v1/messages')):
                    raise ValueError('not the requested Anthropic workload')
                if total <= 0 or success != total or sum(map(number, data['RetCodes'].values())) != total:
                    raise ValueError(f'failed requests: {data["RetCodes"]}, histogram count={total}')
                if duration <= 0 or connections <= 0 or not math.isclose(actual, total / duration, rel_tol=1e-6):
                    raise ValueError('inconsistent duration, concurrency or throughput')
                if qps and not 0.98 * qps <= actual <= 1.02 * qps:
                    invalid.append(f'{rep}/{target}: actual QPS {actual:.2f} is outside +/-2% of {qps:g}')
                # Compare full input bytes, including the newline actually sent by bt.
                payloads.add(hashlib.sha256(payload).hexdigest())
                scenario = (f'{qps:g}', str(connections), requested_duration, str(len(payload)))
                scenarios.add(scenario)
                key = (target, *scenario)
                percentiles = {p['Percentile']: number(p['Value']) * 1000 for p in hist['Percentiles']}
                values = {'THROUGHPUT': actual, **{f'P{p}': percentiles[p] for p in (50, 90, 99)}}
                for metric, value in values.items():
                    groups[(key, metric)].append(value)
                trials.append([rep, target, *scenario, int(total), actual, number(hist['Avg']) * 1000,
                               *(percentiles[p] for p in (50, 90, 99)), data.get('SocketCount', ''),
                               data.get('Uniform', ''), data.get('Jitter', ''), data.get('NoCatchUp', '')])
            except (OSError, ValueError, KeyError, TypeError) as error:
                invalid.append(f'{rep}/{target}: {error}')

        try:
            with (run / 'resources.csv').open() as handle:
                rows = list(csv.DictReader(handle))
            expected = {(target, container) for target in targets
                        for container in ({'perf-mock-server'} if target == 'direct'
                                          else {f'perf-{target}', 'perf-mock-server'})}
            seen = set()
            for row in rows:
                key = (row['PHASE'], row['CONTAINER'])
                if key in seen or key not in expected:
                    raise ValueError(f'duplicate/unexpected resource row: {key}')
                seen.add(key)
                if number(row['SAMPLES']) < 5:
                    invalid.append(f'{rep}/{key}: fewer than 5 resource samples')
                for metric, parser in [('AVG_CPU%', number), ('PEAK_CPU%', number),
                                       ('AVG_MEM', memory_bytes), ('PEAK_MEM', memory_bytes)]:
                    resources[((row['PAYLOAD'], *key), metric)].append(parser(row[metric]))
            if seen != expected:
                invalid.append(f'{rep}: missing resource rows: {sorted(expected - seen)}')
        except (OSError, ValueError, KeyError, TypeError) as error:
            invalid.append(f'{rep}/resources: {error}')

    if len(settings) != 1:
        invalid.append('Fortio version, transport, histogram or pacing settings differ across trials')
    if len(payloads) != 1 or len(scenarios) != 1:
        invalid.append('trials must use one identical request payload and one QPS/concurrency/duration scenario')
    summaries, medians = [], {}
    for (key, metric), values in sorted(groups.items()):
        stats = distribution(values)
        unit = 'requests/s' if metric == 'THROUGHPUT' else 'ms'
        check = 'PASS'
        if len(values) != reps:
            invalid.append(f'{key} {metric}: expected {reps} values, found {len(values)}')
            check = 'INCOMPLETE'
        elif stats[-1] > max_cv:
            variation.append(f'{key[0]} {metric}: CV {stats[-1]:.2f}% exceeds {max_cv:.2f}% '
                             f'(range {stats[3]:.6f}–{stats[4]:.6f} {unit})')
            check = 'VARIABLE'
        summaries.append([api, *key, len(values), metric, *stats, unit, check])
        medians[(key[0], metric)] = stats[0]

    if scenarios and all(s[0] == '0' for s in scenarios) and len(targets) > 1:
        direct = medians.get(('direct', 'THROUGHPUT'), 0)
        fastest = max((v for (t, m), v in medians.items() if t != 'direct' and m == 'THROUGHPUT'), default=0)
        if not direct or direct < fastest * min_headroom:
            invalid.append(f'insufficient direct headroom: direct={direct:.2f}, fastest gateway={fastest:.2f}, '
                           f'required ratio={min_headroom:g}')

    resource_summary = []
    for (key, metric), values in sorted(resources.items()):
        if len(values) != reps:
            invalid.append(f'resource {key} {metric}: expected {reps} values, found {len(values)}')
        unit = 'percent_of_one_logical_cpu' if 'CPU' in metric else 'bytes'
        resource_summary.append([*key, len(values), metric, unit, *distribution(values)])

    stat_fields = ['MEDIAN', 'MEAN', 'SD', 'MIN', 'MAX', 'CV%']
    write_csv(parent / 'summary.csv', ['API', 'DEST', 'QPS', 'CONS', 'DUR', 'PAYLOAD', 'N', 'METRIC',
                                      *stat_fields, 'UNIT', 'CHECK'], summaries)
    write_csv(parent / 'resources-summary.csv', ['PAYLOAD', 'PHASE', 'CONTAINER', 'N', 'METRIC', 'UNIT',
                                                *stat_fields], resource_summary)
    write_csv(parent / 'trials.csv', ['REP', 'DEST', 'QPS', 'CONS', 'DUR', 'PAYLOAD_BYTES', 'REQUESTS',
                                    'THROUGHPUT_QPS', 'MEAN_MS', 'P50_MS', 'P90_MS', 'P99_MS',
                                    'SOCKETS', 'UNIFORM', 'JITTER', 'NO_CATCH_UP'], trials)
    for filename, problems, success in [
        ('validity.txt', invalid, 'complete, consistent trials and resource data; HTTP and pacing checks passed'),
        ('repeatability.txt', variation, f'at least 5 trials; all gated metrics have CV <= {max_cv:g}%'),
        ('publishability.txt', invalid + variation, 'validity and repeatability checks passed'),
    ]:
        (parent / filename).write_text('NOT PUBLISHABLE\n' + ''.join(f'- {p}\n' for p in problems)
                                      if problems else f'PASS: {success}\n')
    print((parent / 'publishability.txt').read_text(), end='')
    return 2 if invalid else 3 if variation else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('parent', type=Path)
    parser.add_argument('--reps', type=int, required=True)
    parser.add_argument('--api', choices=['openai', 'anthropic'], required=True)
    parser.add_argument('--targets', required=True)
    parser.add_argument('--max-cv', type=number, default=5)
    parser.add_argument('--min-headroom', type=number, default=1.2)
    args = parser.parse_args()
    targets = args.targets.split()
    if args.reps < 1 or not targets or len(targets) != len(set(targets)) or args.min_headroom < 1:
        parser.error('require positive reps, unique targets and min-headroom >= 1')
    return summarize(args.parent, args.reps, args.api, targets, args.max_cv, args.min_headroom)


if __name__ == '__main__':
    raise SystemExit(main())
