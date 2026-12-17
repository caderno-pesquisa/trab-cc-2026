# Adaptado para distribuição acadêmica: endereço de teste da faixa TEST-NET.
"""Phase 2 statistical/scheduling regression tests; no Docker required."""
import csv
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('phase2', Path(__file__).with_name('phase2.py'))
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)

class Tests(unittest.TestCase):
    def test_failure_controls_do_not_excuse_errors(self):
        data = dict(streams_started=10, streams_ok=9, streams_failed=1,
                    streams_cancelled=0, scheduled_dropped=0, active=0)
        self.assertTrue(p.client_reasons(data, 'failure', {'fault': 'none', 'rate': 0}))
        self.assertTrue(p.client_reasons(data, 'failure', {'fault': 'status', 'rate': 0}))
        self.assertFalse(p.client_reasons(data, 'failure', {'fault': 'status', 'rate': .1}))
        data.update(streams_ok=0, streams_failed=10)
        self.assertTrue(p.client_reasons(data, 'failure', {'fault': 'status', 'rate': .1}))

    def test_runtime_allowlist_excludes_secrets(self):
        item = {'Name': '/test', 'Id': 'one', 'Image': 'sha256:image',
                'HostConfig': {'CpusetCpus': '4-11', 'Memory': 0},
                'State': {'Running': True}, 'Config': {'Env': ['TOKEN=secret']}}
        metadata = p.runtime_metadata(item)
        self.assertEqual(metadata['memory_limit_bytes'], 0)
        self.assertNotIn('secret', json.dumps(metadata))

    def test_partial_resource_capture_cannot_pass(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'resources.csv'
            path.write_text('timestamp,container,cpu_percent,mem_usage,sample_end\n' +
                            ''.join(f'{t},a,1%,1MiB / 2GiB,{t+1}\n' for t in range(2, 60, 3)))
            evidence, reasons = p.resource_coverage(path, 0, 60, ['a'], 1)
            self.assertFalse(reasons)
            self.assertTrue(p.resource_coverage(path, 0, 120, ['a'], 1)[1])
            self.assertTrue(p.resource_coverage(path, 0, 60, ['b'], 1)[1])

    def test_cleanup_refuses_unowned_container(self):
        c = p.Campaign.__new__(p.Campaign); c.tag = 'ours'
        inspected = subprocess.CompletedProcess([], 0, stdout=json.dumps([{'Config': {'Labels': {'perf.phase2': 'other'}}}]))
        with patch.object(p.subprocess, 'run', return_value=inspected), patch.object(p, 'command') as cmd:
            with self.assertRaises(RuntimeError): c.remove_container('test')
            cmd.assert_not_called()

    def test_single_soak_is_not_failed_repeatability(self):
        with tempfile.TemporaryDirectory() as d:
            c = p.Campaign.__new__(p.Campaign); c.a = p.parser().parse_args(['soak']); c.out = Path(d)
            c.rows = [{'case': 'plain-tls-soak', 'streams': 1000, 'invalid': [],
                       'client': {k: {'p50': 1, 'p90': 1, 'p99': 1, 'p99_9': None}
                                  for k in ('observed_ttft_ms', 'latency_ms', 'inter_token_ms', 'jitter_abs_ms')}}]
            self.assertEqual(c.summarize(), 0)
            with (c.out / 'summary.csv').open() as handle:
                self.assertEqual({r['status'] for r in csv.DictReader(handle)}, {'descriptive_single_soak'})

    def test_remote_and_duplicate_arguments_rejected_before_execution(self):
        for args in (['--load-host', '-oProxyCommand=bad'], ['--streams', '32', '32'],
                     ['--load-host', 'host', '--gateway-address', '192.0.2.1']):
            result = subprocess.run(['python3', str(p.ROOT / 'scripts/phase2.py'), 'streaming', '--dry-run', *args], capture_output=True)
            self.assertEqual(result.returncode, 2)

    def test_cpu_isolation(self):
        top = '0,0,0,Y\n1,0,0,Y\n2,1,0,Y\n3,1,0,Y\n'
        self.assertEqual(p.validate_cores({'a': '0-1', 'b': '2-3'}, top), {'a': 1, 'b': 1})
        for groups in ({'a': '0', 'b': '1'}, {'a': '0-1', 'b': '1-2'}, {'a': '4-5'}):
            with self.assertRaises(ValueError): p.validate_cores(groups, top)

    def test_existing_results_refused(self):
        with tempfile.TemporaryDirectory() as d:
            a = p.parser().parse_args(['streaming', '--out', d])
            with self.assertRaises(FileExistsError): p.Campaign(a)

    def test_resources(self):
        with tempfile.TemporaryDirectory() as d:
            trial = Path(d)
            (trial / 'resources.csv').write_text('timestamp,container,cpu_percent,mem_usage,sample_end\n'
                '0,a,900%,9GiB / 10GiB,2\n'
                '2,a,90%,1MiB / 10GiB,3\n2,b,10%,2MiB / 10GiB,3\n'
                '3,a,10%,2MiB / 10GiB,4\n3,b,90%,1MiB / 10GiB,4\n'
                '4,a,900%,9GiB / 10GiB,6\n')
            c = p.Campaign.__new__(p.Campaign); c.gateway = ['a', 'b']; c.core_counts = {'gateway': 4}
            self.assertEqual(c.resources(trial, 1, 5, ['a', 'b'])['a']['cpu_percent_mean'], 50)
            c.total_resources(trial, 1, 5)
            r = json.loads((trial / 'stack-resources.json').read_text())
            self.assertEqual(r['cpu_percent_peak_simultaneous'], 100)
            self.assertEqual(r['memory_bytes_peak_simultaneous'], 3 * 1024**2)

    def test_variance_per_metric_and_failed_trials_retained(self):
        with tempfile.TemporaryDirectory() as d:
            c = p.Campaign.__new__(p.Campaign); c.a = p.parser().parse_args(['streaming']); c.out = Path(d); c.rows = []
            for case in ('stable', 'variable', 'invalid'):
                for i in range(5):
                    v = i + 1 if case == 'variable' else 1
                    c.rows.append({'case': case, 'streams': 32, 'invalid': ['failed'] if case == 'invalid' and i == 0 else [],
                        'client': {k: {'p50': v, 'p90': v, 'p99': v, 'p99_9': None} for k in
                                   ('observed_ttft_ms', 'latency_ms', 'inter_token_ms', 'jitter_abs_ms')}})
            self.assertEqual(c.summarize(), 2)
            with (c.out / 'summary.csv').open() as f: rows = list(csv.DictReader(f))
            for r in rows:
                expected = {'stable': 'stable', 'variable': 'variable', 'invalid': 'invalid_or_missing'}[r['case']]
                if r['metric'] in ('inter_token_ms', 'jitter_abs_ms') and r['case'] != 'invalid':
                    expected = 'descriptive_nonstationary'
                self.assertEqual(r['status'], expected)
                self.assertEqual(r['N'], '5')
            self.assertTrue(all(r['percentile'] != 'p99_9' for r in rows))

    def test_wrappers_and_matrix(self):
        for file in ('streaming', 'streaming-resources', 'governance', 'guards', 'failure-modes', 'failure-modes-tls', 'failure-modes-resilient', 'churn', 'soak', 'consolidation'):
            r = subprocess.run(['bash', str(p.ROOT / f'scripts/campaigns/{file}.sh'), '--dry-run'], cwd='/tmp', capture_output=True, text=True, check=True)
            matrix = json.loads(r.stdout)['matrix']; self.assertTrue(matrix)
            self.assertEqual(len({(c['name'], c.get('streams')) for c in matrix}), len(matrix))
            for c in matrix:
                if c.get('config') not in (None, 'composed'): self.assertTrue((p.ROOT / c['config']).is_file())

if __name__ == '__main__': unittest.main()
