"""Regression checks for result integrity and resource-window filtering (no Docker needed)."""
import base64
import contextlib
import csv
import importlib.util
import io
import json
import os
import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('summary', SCRIPTS / 'summarize-runs.py')
summary = importlib.util.module_from_spec(spec)
spec.loader.exec_module(summary)


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.parent = Path(self.temp.name)
        self.targets = ['direct', 'litellm']
        for rep in range(1, 6):
            run = self.parent / f'rep-{rep}' / 'run'
            run.mkdir(parents=True)
            (run / 'run-status.txt').write_text('exit_status=0\n')
            for target in self.targets:
                data = {
                    'DurationHistogram': {'Count': 6000, 'Avg': 0.001, 'Percentiles':
                                          [{'Percentile': p, 'Value': .001} for p in (50, 90, 99)]},
                    'RetCodes': {'200': 6000}, 'RequestedQPS': '100', 'ActualQPS': 100,
                    'ActualDuration': 60_000_000_000, 'RequestedDuration': '1m0s', 'NumThreads': 32,
                    'Payload': base64.b64encode(b'{"model":"mock","max_tokens":128}').decode(),
                    'URL': 'http://127.0.0.1:8081/v1/messages', 'SocketCount': 32,
                }
                (run / f'fortio-{target}.json').write_text(json.dumps(data))
            (run / 'resources.csv').write_text(
                'PAYLOAD,PHASE,CONTAINER,SAMPLES,AVG_CPU%,PEAK_CPU%,AVG_MEM,PEAK_MEM\n'
                '1024,direct,perf-mock-server,20,10%,12%,10MiB,12MiB\n'
                '1024,litellm,perf-litellm,20,20%,25%,1GiB,1GiB\n'
                '1024,litellm,perf-mock-server,20,10%,12%,10MiB,12MiB\n')

    def result(self, reps=5):
        with contextlib.redirect_stdout(io.StringIO()):
            return summary.summarize(self.parent, reps, 'anthropic', self.targets)

    def edit(self, rep, target, change):
        path = self.parent / f'rep-{rep}' / 'run' / f'fortio-{target}.json'
        data = json.loads(path.read_text())
        change(data)
        path.write_text(json.dumps(data))

    def test_valid_data_uses_raw_ms_not_rounded_csv(self):
        for path in self.parent.glob('rep-*/run'):
            (path / 'latency.csv').write_text('garbage')
        self.assertEqual(self.result(), 0)
        with (self.parent / 'summary.csv').open() as handle:
            row = next(r for r in csv.DictReader(handle) if r['METRIC'] == 'P99')
        self.assertEqual(float(row['MEDIAN']), 1)
        self.assertEqual(row['UNIT'], 'ms')

    def test_variation_is_separate_from_validity(self):
        self.edit(5, 'litellm', lambda d: d['DurationHistogram']['Percentiles'][2].update(Value=.002))
        self.assertEqual(self.result(), 3)
        self.assertTrue((self.parent / 'validity.txt').read_text().startswith('PASS:'))
        self.assertIn('litellm P99', (self.parent / 'repeatability.txt').read_text())

    def test_entire_missing_target_cannot_pass(self):
        for path in self.parent.glob('rep-*/run/fortio-litellm.json'):
            path.unlink()
        self.assertEqual(self.result(), 2)

    def test_missing_or_duplicate_resources_cannot_pass(self):
        path = self.parent / 'rep-1/run/resources.csv'
        original = path.read_text()
        path.write_text(original.splitlines()[0] + '\n')
        self.assertEqual(self.result(), 2)
        path.write_text(original + original.splitlines()[-1] + '\n')
        self.assertEqual(self.result(), 2)

    def test_errors_nan_and_payload_changes_cannot_pass(self):
        for change in [lambda d: d['RetCodes'].update({'500': 1}),
                       lambda d: d.update(ActualQPS=float('nan')),
                       lambda d: d.update(Payload=base64.b64encode(b'{"model":"other","max_tokens":128}').decode())]:
            with self.subTest(change=change):
                path = self.parent / 'rep-1/run/fortio-litellm.json'
                original = path.read_text()
                self.edit(1, 'litellm', change)
                self.assertEqual(self.result(), 2)
                path.write_text(original)

    def test_incomplete_run_cannot_pass(self):
        (self.parent / 'rep-1/run/run-status.txt').write_text('exit_status=1\n')
        self.assertEqual(self.result(), 2)

    def test_one_trial_is_not_repeatability_evidence(self):
        for rep in range(2, 6):
            shutil.rmtree(self.parent / f'rep-{rep}')
        self.assertEqual(self.result(reps=1), 3)

    def test_direct_headroom_is_required(self):
        for rep in range(1, 6):
            for target in self.targets:
                self.edit(rep, target, lambda d: d.update(RequestedQPS='max'))
        self.assertEqual(self.result(), 2)
        self.assertIn('headroom', (self.parent / 'validity.txt').read_text())

    def test_max_qps_native_fortio_label_passes_with_headroom(self):
        for rep in range(1, 6):
            self.edit(rep, 'direct', lambda d: d.update(RequestedQPS='max'))
            self.edit(rep, 'litellm', lambda d: (d.update(RequestedQPS='max', ActualQPS=50),
                                                d['DurationHistogram'].update(Count=3000),
                                                d['RetCodes'].update({'200': 3000})))
        self.assertEqual(self.result(), 0)

    def test_resource_samples_must_fit_inside_fortio_window(self):
        metrics = self.parent / 'metrics.csv'
        load = self.parent / 'load.json'
        load.write_text(json.dumps({'StartTime': '1970-01-01T00:00:10Z', 'ActualDuration': 10_000_000_000}))
        metrics.write_text('timestamp,container,cpu_percent,mem_usage,sample_end\n'
                           '9,perf-mock-server,999%,1MiB / 1GiB,11\n'
                           '12,perf-mock-server,10%,512B / 1GiB,14\n'
                           '19,perf-mock-server,999%,1MiB / 1GiB,21\n')
        result = subprocess.run(['bash', str(SCRIPTS / 'summarize-metrics.sh'), str(metrics), str(load)],
                                check=True, capture_output=True, text=True)
        row = next(csv.DictReader(io.StringIO(result.stdout)))
        self.assertEqual(row['SAMPLES'], '1')
        self.assertEqual(row['AVG_CPU%'], '10.00%')
        self.assertEqual(row['AVG_MEM'], '512B')


class OrchestrationTests(unittest.TestCase):
    def test_fortio_adapter_reports_the_bytes_it_sends(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fortio = root / 'fortio'
            fortio.write_text("""#!/usr/bin/env python3
import json, sys
payload = sys.stdin.buffer.read()
path = sys.argv[sys.argv.index('-json') + 1]
with open(path, 'w') as f:
    json.dump({'RetCodes': {'200': 1}, 'ActualQPS': 1,
               'DurationHistogram': {'Percentiles': [{'Percentile': p, 'Value': .001} for p in (50,90,99)]},
               'SentBytes': len(payload)}, f)
""")
            fortio.chmod(0o755)
            env = {**os.environ, 'PATH': f'{root}:{os.environ["PATH"]}', 'RESULTS_DIR': str(root / 'output')}
            result = subprocess.run(['bash', str(SCRIPTS / 'bt'), '--csv', '--payload-content',
                                     'http://localhost:8081/v1/messages#direct'],
                                    input='{"model":"mock"}\n', env=env, capture_output=True, text=True, check=True)
            row = next(csv.DictReader(io.StringIO(result.stdout)))
            raw = json.loads((root / 'output/fortio-direct.json').read_text())
            self.assertEqual(int(row['PAYLOAD']), raw['SentBytes'])

    def test_only_variation_can_be_deferred_and_targets_rotate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scripts, bins = root / 'scripts', root / 'bin'
            scripts.mkdir()
            bins.mkdir()
            (root / 'configs').mkdir()
            for name in ['docker-compose.yml', 'docker-compose.host.yml', 'bench.env', 'anthropic-4way.env']:
                (root / name).touch()
            shutil.copy(SCRIPTS / 'run-repeated.sh', scripts)
            shutil.copy(SCRIPTS / 'benchmark-common.sh', scripts)
            for name, contents in {
                'docker': '#!/bin/sh\n[ "$1" != inspect ] || exit 1\nexit 0\n',
                'column': '#!/bin/sh\nexit 0\n',
            }.items():
                (bins / name).write_text(contents)
                (bins / name).chmod(0o755)
            (scripts / 'run-benchmark.sh').write_text(
                '#!/bin/sh\nprintf "%s\\n" "$TARGET_ORDER" >> "$ORDER_LOG"\n')
            (scripts / 'run-benchmark.sh').chmod(0o755)
            (scripts / 'summarize-runs.py').write_text(
                'import os, sys\nraise SystemExit(int(os.environ["SUMMARY_EXIT"]))\n')
            for status, enforce, expected in [(0, 'true', 0), (3, 'false', 0), (3, 'true', 3),
                                              (2, 'false', 2), (1, 'false', 1)]:
                with self.subTest(status=status, enforce=enforce):
                    log = root / f'order-{status}-{enforce}'
                    env = {**os.environ, 'PATH': f'{bins}:{os.environ["PATH"]}',
                           'RESULTS_DIR': str(root / f'results-{status}-{enforce}'),
                           'TARGETS': 'direct litellm agentgateway traefik envoy-ai-gateway',
                           'ORDER_LOG': str(log), 'SUMMARY_EXIT': str(status),
                           'ENFORCE_VARIANCE_GATE': enforce}
                    result = subprocess.run(['bash', str(scripts / 'run-repeated.sh'), '-n', '5', '--', '-a', 'anthropic'],
                                            env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode, expected, result.stderr)
                    orders = [line.split() for line in log.read_text().splitlines()]
                    self.assertEqual(len(orders), 5)
                    self.assertEqual({order[0] for order in orders}, set(env['TARGETS'].split()))


if __name__ == '__main__':
    unittest.main()
