#!/usr/bin/env python3
"""Read saved Phase 1/2 campaigns and write a NEW, evidence-qualified memory report.

No Docker, reruns, or changes to source results. Limits absent from old evidence
remain unknown: Docker stats' displayed ceiling is not a configured memory limit.
"""
import argparse
import csv
import importlib.util
import json
from collections import defaultdict
from pathlib import Path
import re
import statistics

spec = importlib.util.spec_from_file_location('summary', Path(__file__).with_name('summarize-runs.py'))
summary = importlib.util.module_from_spec(spec)
spec.loader.exec_module(summary)
MIB = 1024 ** 2


def read(path):
    return json.loads(path.read_text())


def phase2(parent):
    config = read(parent / 'campaign.json')
    expected = 1 if config['family'] == 'soak' else config['reps']
    for trial in read(parent / 'trials.json'):
        directory = (parent / trial['trial']).resolve()
        if not directory.is_relative_to(parent.resolve()):
            raise ValueError('trial path escapes campaign')
        runtime = directory / 'runtime-before.json'
        metadata = {x['name']: x for x in read(runtime)} if runtime.exists() else {}
        for name, resource in trial['resources'].items():
            role = re.sub(r'^perf-p2-[a-f0-9]+-', '', name)
            yield {'campaign': str(parent.resolve()), 'family': config['family'],
                   'scenario': f'{trial["case"]}/c{trial["streams"]}', 'component': role,
                   'rep': trial['rep'], 'expected_reps': expected,
                   'invalid': bool(trial['invalid']),
                   'mean_mib': resource['memory_bytes_mean'] / MIB,
                   'peak_mib': resource['memory_bytes_peak'] / MIB,
                   'limit_bytes': metadata.get(name, {}).get('memory_limit_bytes'),
                   'source': str(directory / 'resources.csv')}


def phase1(parent):
    # Aggregate per-target resources without mixing the mock with the tested vendor.
    reps = sorted(parent.glob('rep-*'))
    for rep in reps:
        runs = list(rep.glob('*/resources.csv'))
        if len(runs) != 1:
            raise ValueError(f'{rep}: expected exactly one resources.csv')
        run = runs[0].parent
        valid = (run / 'run-status.txt').exists() and (run / 'run-status.txt').read_text().strip() == 'exit_status=0'
        with runs[0].open() as handle:
            for resource in csv.DictReader(handle):
                target = resource['PHASE']
                client = read(run / f'fortio-{target}.json')
                runtime = run / f'runtime-{target}-resources.json'
                metadata = read(runtime) if runtime.exists() else {}
                own = resource['CONTAINER'] == metadata.get('name')
                yield {'campaign': str(parent.resolve()), 'family': 'phase1',
                       'scenario': f'{target}/q{client["RequestedQPS"]}/c{client["NumThreads"]}/payload{resource["PAYLOAD"]}',
                       'component': resource['CONTAINER'].removeprefix('perf-'),
                       'rep': rep.name, 'expected_reps': max(5, len(reps)), 'invalid': not valid,
                       'mean_mib': summary.memory_bytes(resource['AVG_MEM']) / MIB,
                       'peak_mib': summary.memory_bytes(resource['PEAK_MEM']) / MIB,
                       'limit_bytes': metadata.get('memory_limit_bytes') if own else None,
                       'source': str(runs[0])}


def aggregate(records):
    groups = defaultdict(list)
    for record in records:
        for field in ('mean_mib', 'peak_mib'):
            summary.number(record[field])
        groups[tuple(record[k] for k in ('campaign', 'family', 'scenario', 'component'))].append(record)
    rows = []
    for key, trials in sorted(groups.items()):
        if len({r['rep'] for r in trials}) != len(trials):
            raise ValueError(f'duplicate repetition: {key}')
        row = dict(zip(('campaign', 'family', 'scenario', 'component'), key))
        limits = {r['limit_bytes'] for r in trials}
        row.update(N=len(trials), expected_reps=trials[0]['expected_reps'],
                   invalid_trials=sum(r['invalid'] for r in trials),
                   configured_limits_bytes=sorted(x for x in limits if x is not None),
                   limit_evidence_complete=None not in limits)
        for field in ('mean_mib', 'peak_mib'):
            values = [r[field] for r in trials]
            median, mean, sd, low, high, cv = summary.distribution(values)
            row[field] = dict(median=median, mean=mean, sd=sd if len(values) > 1 else None,
                             min=low, max=high, cv_percent=cv if len(values) > 1 else None)
        row['status'] = ('invalid' if row['invalid_trials'] else
                         'incomplete' if len(trials) != row['expected_reps'] else
                         'single_soak_descriptive' if row['family'] == 'soak' else
                         'insufficient_repetitions' if len(trials) < 5 else 'descriptive')
        row['sources'] = [r['source'] for r in trials]
        rows.append(row)
    return rows


def discover(roots):
    found = set()
    for root in roots:
        if not root.is_dir():
            raise ValueError(f'not a results directory: {root}')
        candidates = [root, *[p.parent for p in root.rglob('campaign.json')],
                      *[p.parent for p in root.rglob('resources-summary.csv')]]
        for candidate in candidates:
            if (candidate / 'campaign.json').exists() and (candidate / 'trials.json').exists():
                found.add(('phase2', candidate.resolve()))
            elif (candidate / 'resources-summary.csv').exists():
                found.add(('phase1', candidate.resolve()))
    if not found:
        raise ValueError('no saved Phase 1/2 campaign found')
    return sorted(found)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('results', nargs='+', type=Path)
    parser.add_argument('--out', required=True, type=Path, help='new directory; existing directory refused')
    args = parser.parse_args()
    records = []
    for kind, parent in discover(args.results):
        records.extend(phase2(parent) if kind == 'phase2' else phase1(parent))
    rows = aggregate(records)
    args.out.mkdir(parents=True, exist_ok=False)
    (args.out / 'memory.json').write_text(json.dumps(rows, indent=2, allow_nan=False) + '\n')
    lines = ['# Memory evidence', '',
             'Docker sampled memory, not process RSS. Peaks are sampled peaks, not instantaneous maxima. '
             'Each mean is the arithmetic average of in-window samples. SD/CV describe variation '
             'between repetitions; a single soak has no repetition SD/CV. '
             'Limits: unknown = not recorded; 0 = no explicit Docker limit, not unlimited host RAM. '
             'Components are separate; do not add their individual peaks to claim a simultaneous stack peak. '
             'This report is descriptive and does not override campaign validity or repeatability verdicts.', '',
             '| Campaign | Scenario | Component | N | Mean MiB (median ± SD) | Peak MiB (median / max) | Limit | Status |',
             '|---|---|---|---:|---:|---:|---|---|']
    for r in rows:
        m, p = r['mean_mib'], r['peak_mib']
        sd = 'n/a' if m['sd'] is None else f'{m["sd"]:.2f}'
        limit = 'unknown' if not r['limit_evidence_complete'] else ', '.join(str(x) for x in r['configured_limits_bytes']) + ' bytes'
        lines.append(f'| {Path(r["campaign"]).name} | {r["scenario"]} | {r["component"]} | {r["N"]} | {m["median"]:.2f} ± {sd} | {p["median"]:.2f} / {p["max"]:.2f} | {limit} | {r["status"]} |')
    (args.out / 'memory.md').write_text('\n'.join(lines) + '\n')
    print(args.out)


if __name__ == '__main__':
    main()
