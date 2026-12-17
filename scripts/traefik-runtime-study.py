#!/usr/bin/env python3
"""Diagnostic: interleave Traefik's unset GOMAXPROCS with an explicit CPU-budget value.

Not a claim that explicit GOMAXPROCS is better. Same digest, cpuset, request, backend,
concurrency, and logging. Run only on an otherwise idle benchmark VM after the
four-way semantic preflight. This does not tune competitors or establish qmax.
"""
import argparse
import copy
import fcntl
import json
import os
from pathlib import Path
import subprocess
import tempfile

import phase2

ROOT = Path(__file__).resolve().parents[1]


def variant_config(base, value):
    config = copy.deepcopy(base)
    if 'traefik' not in config.get('services', {}):
        raise RuntimeError(
            'Traefik is absent from the resolved Compose configuration; '
            'the traefik profile must be enabled'
        )
    env = config['services']['traefik'].setdefault('environment', {})
    env.pop('GOMAXPROCS', None)
    if value != 'auto':
        env['GOMAXPROCS'] = value
    return config


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--out', type=Path, required=True, help='new study directory')
    p.add_argument('--reps', type=int, default=5)
    p.add_argument('--duration', type=int, default=60)
    p.add_argument('--connections', type=int, default=32)
    p.add_argument('--qps', type=int, default=0)
    p.add_argument('--dry-run', action='store_true')
    a = p.parse_args()
    if min(a.reps, a.duration, a.connections) < 1 or a.qps < 0:
        p.error('invalid run parameters')
    groups = {role: os.environ[key] for role, key in [('gateway', 'GATEWAY_CPUSET'),
              ('mock', 'MOCK_CPUSET'), ('loadgen', 'FORTIO_CPUSET')]}
    variants = ['auto', str(len(phase2.cpus(groups['gateway'])))]
    if a.dry_run:
        print(json.dumps({'variants': variants, 'settings': vars(a) | {'out': str(a.out)},
                          'cpusets': groups, 'interpretation': 'diagnostic, not a vendor comparison'}, indent=2))
        return 0
    # Share the shell runners' lock through descriptor 9 for nested calls.
    with (ROOT / '.benchmark.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.dup2(lock.fileno(), 9, inheritable=True)
        try:
            phase2.validate_cores(groups, phase2.command(['lscpu', '-p=CPU,CORE,SOCKET,ONLINE']))
            image = os.environ.get('TRAEFIK_IMAGE', '')
            if '@sha256:' not in image and not image.startswith('sha256:'):
                p.error('set immutable TRAEFIK_IMAGE first')
            a.out = a.out.resolve()
            a.out.mkdir(parents=True, exist_ok=False)
            env = dict(os.environ, TARGETS='direct traefik', API_FORMAT='anthropic',
                       PAYLOAD_SIZES='1024', REUSE_PAYLOADS='true',
                       COMPOSE_PROFILES='traefik')
            env.pop('TARGET_ORDER', None)
            with tempfile.TemporaryDirectory(prefix='perf-study-') as tmp:
                mock_env = Path(tmp) / 'mock.env'
                mock_env.write_text('PORT=8081\nPAYLOAD={}\n')
                compose_env = dict(env, MOCK_SERVER_ENV_FILE=str(mock_env))
                base = json.loads(phase2.command([
                    'docker', 'compose', '-f', ROOT / 'docker-compose.host.yml',
                    '--profile', 'traefik', 'config', '--format', 'json',
                ], env=compose_env))
                # Runtime env-file path must be replaceable for each measured run.
                base['services']['mock-server'].pop('environment', None)
                configs = {}
                for variant in variants:
                    config = variant_config(base, variant)
                    config['services']['mock-server']['env_file'] = ['${MOCK_SERVER_ENV_FILE:?set mock env}']
                    path = a.out / f'compose-{variant}.json'
                    phase2.dump(path, config)
                    configs[variant] = path
                phase2.dump(a.out / 'study.json', {'variable': 'GOMAXPROCS', 'variants': variants,
                    'reps': a.reps, 'duration': a.duration, 'qps': a.qps, 'connections': a.connections,
                    'cpusets': groups, 'claim': 'runtime sensitivity only; no improvement assumed'})
                for rep in range(1, a.reps + 1):
                    order = variants if rep % 2 else list(reversed(variants))
                    for variant in order:
                        parent = a.out / variant
                        mock_path = a.out / f'mock-{variant}-{rep}.env'
                        run_env = dict(env, COMPOSE_FILE=str(configs[variant]), MOCK_SERVER_ENV_FILE=str(mock_path),
                            RESULTS_DIR=str(parent / f'rep-{rep}'),
                            TARGET_ORDER='direct traefik' if rep % 2 else 'traefik direct')
                        subprocess.run(['bash', str(ROOT / 'scripts/run-benchmark.sh'), '-a', 'anthropic',
                            '-d', str(a.duration), '-q', str(a.qps), '-c', str(a.connections)],
                            env=run_env, cwd=ROOT, pass_fds=(9,), check=True)
                statuses = {v: phase2.summary.summarize(a.out / v, a.reps, 'anthropic', ['direct', 'traefik']) for v in variants}
                phase2.dump(a.out / 'study-status.json', statuses)
                return 2 if 2 in statuses.values() else 3 if 3 in statuses.values() else 0
        finally:
            os.close(9)


if __name__ == '__main__':
    raise SystemExit(main())
