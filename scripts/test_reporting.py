"""Offline reports and diagnostic configuration generation, without Docker."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import subprocess


def module(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), Path(__file__).with_name(name + '.py'))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


report = module('report-memory')
study = module('traefik-runtime-study')


class ReportingTests(unittest.TestCase):
    def record(self, rep=1, **kwargs):
        return dict(campaign='campaign', family='governance', scenario='L2/c32', component='gateway',
                    rep=rep, expected_reps=5, invalid=False, mean_mib=10 + rep, peak_mib=20 + rep,
                    limit_bytes=None, source='resources.csv', **kwargs)

    def test_unknown_limits_and_repetition_variation(self):
        row = report.aggregate([self.record(i) for i in range(1, 6)])[0]
        self.assertFalse(row['limit_evidence_complete'])
        self.assertEqual(row['configured_limits_bytes'], [])
        self.assertEqual(row['mean_mib']['median'], 13)
        self.assertGreater(row['mean_mib']['cv_percent'], 0)

    def test_invalid_trials_retained_and_missing_reps_marked(self):
        records = [self.record(i) for i in range(1, 5)]
        self.assertEqual(report.aggregate(records)[0]['status'], 'incomplete')
        records[0]['invalid'] = True
        row = report.aggregate(records)[0]
        self.assertEqual(row['N'], 4)
        self.assertEqual(row['status'], 'invalid')
        with self.assertRaises(ValueError): report.aggregate([self.record(), self.record()])

    def test_zero_limit_is_not_unknown(self):
        record = self.record(); record['limit_bytes'] = 0
        row = report.aggregate([record])[0]
        self.assertTrue(row['limit_evidence_complete'])
        self.assertEqual(row['configured_limits_bytes'], [0])
        self.assertIsNone(row['mean_mib']['sd'])

    def test_tuning_changes_only_runtime_variable(self):
        base = {'services': {'traefik': {'cpuset': '4-11', 'image': 'sha256:test',
                'environment': {'OTHER': 'same', 'GOMAXPROCS': '4'}}, 'mock-server': {'image': 'mock'}}}
        auto = study.variant_config(base, 'auto')
        explicit = study.variant_config(base, '8')
        self.assertNotIn('GOMAXPROCS', auto['services']['traefik']['environment'])
        self.assertEqual(explicit['services']['traefik']['environment']['GOMAXPROCS'], '8')
        del explicit['services']['traefik']['environment']['GOMAXPROCS']
        self.assertEqual(auto, explicit)
        self.assertEqual(base['services']['traefik']['environment']['GOMAXPROCS'], '4')

    def test_workload_mismatch_refuses_comparison(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            header = 'API,DEST,QPS,CONS,DUR,PAYLOAD,METRIC,UNIT,MEDIAN,CV%\n'
            (root / 'old.csv').write_text(header + 'anthropic,traefik,500,32,60,1024,P99,ms,1,1\n')
            (root / 'new.csv').write_text(header + 'anthropic,traefik,1000,32,60,1024,P99,ms,1,1\n')
            result = subprocess.run(['python3', str(Path(__file__).with_name('compare-baseline.py')),
                str(root / 'new.csv'), str(root / 'old.csv'), str(root / 'out.csv')], capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((root / 'out.csv').exists())

    def test_phase1_memory_metadata(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); run = root / 'rep-1/run'; run.mkdir(parents=True)
            (run / 'run-status.txt').write_text('exit_status=0\n')
            (run / 'resources.csv').write_text('PHASE,CONTAINER,PAYLOAD,AVG_MEM,PEAK_MEM\ntraefik,perf-traefik,1024,1GiB,2GiB\n')
            (run / 'fortio-traefik.json').write_text(json.dumps({'RequestedQPS': 'max', 'NumThreads': 32}))
            (run / 'runtime-traefik-resources.json').write_text(json.dumps({'name': 'perf-traefik', 'memory_limit_bytes': 0}))
            record = list(report.phase1(root))[0]
            self.assertEqual(record['mean_mib'], 1024)
            self.assertEqual(record['limit_bytes'], 0)

    def test_nested_shell_lock_and_independent_contender(self):
        import shlex
        common = shlex.quote(str(Path(__file__).with_name('benchmark-common.sh')))
        with tempfile.TemporaryDirectory() as d:
            prefix = f'ROOT={shlex.quote(d)}; . {common}; acquire_benchmark_lock || exit 1; '
            owner = subprocess.Popen(['bash', '-c', prefix + f'bash -c {shlex.quote(prefix + "true")} || exit 2; echo locked; read -r line'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertEqual(owner.stdout.readline().strip(), 'locked')
                contender = subprocess.run(['bash', '-c', prefix + 'true'], capture_output=True)
                self.assertNotEqual(contender.returncode, 0)
            finally:
                owner.communicate('done\n', timeout=5)
            self.assertEqual(owner.returncode, 0)


if __name__ == '__main__':
    unittest.main()
