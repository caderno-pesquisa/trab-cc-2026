#!/usr/bin/env python3
"""Phase 2 campaigns. Uses the existing resource collector and distribution helpers.

Each invocation owns only its labelled containers and unique result directory. No old
results are read or removed. Run --help or --dry-run before starting a campaign.
"""
import argparse
import base64
import csv
import hashlib
import hmac
import importlib.util
import json
import math
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import tarfile
import threading
import time
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('run_summary', ROOT / 'scripts/summarize-runs.py')
summary = importlib.util.module_from_spec(spec)
spec.loader.exec_module(summary)


def dump(path, data):
    path = Path(path)
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(json.dumps(data, indent=2, allow_nan=False) + '\n')
    temp.replace(path)


def command(args, **kwargs):
    kwargs.setdefault('timeout', 300)
    return subprocess.run([str(x) for x in args], check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs).stdout.strip()


def cpus(text):
    found = set()
    for part in text.split(','):
        bounds = part.split('-')
        lo, hi = int(bounds[0]), int(bounds[-1])
        if lo < 0 or hi < lo or len(bounds) > 2:
            raise ValueError('invalid cpuset')
        found.update(range(lo, hi + 1))
    return found


def validate_cores(groups, topology):
    rows = [r for r in csv.reader(topology.splitlines()) if r and not r[0].startswith('#')]
    siblings = {}
    for cpu, core, sock, online in rows:
        if online.strip().lower() in ('y', 'yes'):
            siblings.setdefault((sock, core), set()).add(int(cpu))
    online = set().union(*siblings.values())
    used = set()
    for name, text in groups.items():
        selected = cpus(text)
        if not selected or not selected <= online or used & selected:
            raise ValueError(f'{name}: CPUs missing, offline, or overlapping')
        for sibling in siblings.values():
            if sibling & selected and not sibling <= selected:
                raise ValueError(f'{name}: split physical core {sorted(sibling)}')
        used |= selected
    return {name: sum(bool(cpus(text) & s) for s in siblings.values()) for name, text in groups.items()}


def mock_config(tokens=64, ttft=250, cadence=25, fault='none', rate=0, text=''):
    return dict(TTFT=int(ttft * 1e6), Cadence=int(cadence * 1e6), Tokens=tokens,
                BodyBytes=0, Fault=fault, FaultRate=rate, FaultMs=5000, Status=503,
                Model='benchmark-model', FixedText=text)


def api(path, data=None, port=8083):
    raw = None if data is None else json.dumps(data).encode()
    req = urllib.request.Request(f'http://127.0.0.1:{port}{path}', data=raw,
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=5) as response:
        text = response.read().decode()
        return json.loads(text) if text.startswith('{') else text


def reset_stats(port=8083):
    # The final backend handler may be returning just after the client has drained.
    for _ in range(50):
        try:
            return api('/stats/reset', {}, port=port)
        except urllib.error.HTTPError as error:
            if error.code != 409:
                raise
            error.close()
            time.sleep(.1)
    raise RuntimeError('backend requests did not quiesce before measurement')


def token():
    def enc(x):
        return base64.urlsafe_b64encode(json.dumps(x, separators=(',', ':')).encode()).rstrip(b'=')
    body = enc({'alg': 'HS256', 'typ': 'JWT'}) + b'.' + enc({'sub': 'benchmark', 'exp': int(time.time()) + 172800})
    signature = hmac.new(b'benchsecret0123456789benchsecret01', body, hashlib.sha256).digest()
    return (body + b'.' + base64.urlsafe_b64encode(signature).rstrip(b'=')).decode()


def client_reasons(data, family, case):
    """Expected injected errors never excuse broken healthy controls or accounting."""
    reasons = []
    if data['streams_started'] != data['streams_ok'] + data['streams_failed'] + data['streams_cancelled']:
        reasons.append('request accounting mismatch')
    if data['streams_cancelled'] or data.get('active', 0):
        reasons.append('requests cancelled or not drained')
    if data['scheduled_dropped']:
        reasons.append('load generator missed scheduled requests')
    faulted = family == 'failure' and case.get('fault') != 'none' and case.get('rate', 0) > 0
    if not data['streams_ok'] or (data['streams_failed'] and not faulted):
        reasons.append('client errors or no complete responses')
    return reasons


def runtime_metadata(item):
    """Allowlist inspect fields; never archive environment variables or credentials."""
    host, state = item['HostConfig'], item['State']
    return {'name': item['Name'].lstrip('/'), 'id': item['Id'], 'image': item['Image'],
            'cpuset': host['CpusetCpus'], 'memory_limit_bytes': host['Memory'],
            'memory_swap_bytes': host.get('MemorySwap'), 'nano_cpus': host.get('NanoCpus'),
            'cpu_quota': host.get('CpuQuota'), 'cpu_period': host.get('CpuPeriod'),
            'running': state['Running'], 'oom_killed': state.get('OOMKilled', False),
            'restart_count': item.get('RestartCount', 0), 'started_at': state.get('StartedAt'),
            'memory_limit_semantics': '0 means no explicit Docker memory limit; ancestor/host limits may still apply'}


def resource_coverage(path, begin, end, tracked, interval):
    spans = {name: [] for name in tracked}
    with path.open() as handle:
        for row in csv.DictReader(handle):
            start, stop = float(row['timestamp']), float(row['sample_end'])
            if row['container'] in spans and begin <= start <= stop <= end:
                spans[row['container']].append((start, stop))
    evidence, reasons = {}, []
    # docker stats --no-stream itself takes time; interval is the sleep AFTER that call.
    allowance = max(10, 3 * interval + 6)
    for name, samples in spans.items():
        samples.sort()
        gaps = ([samples[0][0] - begin, end - samples[-1][1]] +
                [right[0] - left[1] for left, right in zip(samples, samples[1:])]) if samples else [end - begin]
        evidence[name] = {'samples': len(samples), 'max_unsampled_gap_sec': max(gaps),
                          'gap_allowance_sec': allowance}
        if not samples or (end - begin >= 60 and (len(samples) < 5 or max(gaps) > allowance)):
            reasons.append(f'{name}: insufficient resource sampling coverage')
    return evidence, reasons


def cases(a):
    if a.streams is None:
        a.streams = [32, 100] if a.family == 'streaming' else [32]
    direct = dict(name='direct', config=None, tls=False)
    plain = dict(name='plain-tls', config='configs/streaming/plain.yaml', tls=True)
    ai = dict(name='ai-tls', config='configs/streaming/aigw.yaml', tls=True)
    if a.family == 'streaming':
        return [dict(c, streams=s) for s in a.streams for c in (direct, plain, ai)]
    if a.family == 'governance':
        rows = [direct]
        for name in ('L0-passthrough', 'L1-tls', 'L2-jwt', 'L3-ratelimit'):
            rows.append(dict(name=name, config=f'configs/governance/{name}.yaml', tls=name != 'L0-passthrough', auth=name in ('L2-jwt', 'L3-ratelimit')))
        return rows
    if a.family == 'guards':
        return [direct] + [dict(name=name, config=f'configs/governance/{config}.yaml', tls=True, auth=True)
                for name, config in [('no-guard', 'G0-noguard'), ('serial', 'G1-guards-serial'), ('parallel', 'G2-guards-parallel')]]
    if a.family == 'failure':
        rows = []
        for fault in ('none', 'status', 'latency', 'truncate', 'reset', 'reset-before-headers', 'slowloris'):
            for c in (direct, plain, dict(name='retry-breaker-tls', config='configs/failure/resilient.yaml', tls=True)):
                rows.append(dict(c, name=f'{c["name"]}-{fault}', fault=fault, rate=0 if fault == 'none' else a.fault_rate))
        return rows
    if a.family == 'churn':
        return [dict(plain, name=f'file-churn-{rate}', churn=rate) for rate in a.churn_rates]
    if a.family == 'soak':
        return [dict(plain, name='plain-tls-soak')]
    if a.family == 'consolidation':
        return [dict(name='composed', config='composed', tls=True, auth=True),
                dict(name='consolidated', config='configs/consolidation/B-consolidated.yaml', tls=True, auth=True)]
    raise ValueError(a.family)


class Campaign:
    def __init__(self, a):
        self.a = a
        self.out = Path(a.out).resolve() if a.out else ROOT / 'results' / f'{a.family}-{time.strftime("%Y%m%d-%H%M%S", time.gmtime())}-{uuid.uuid4().hex[:6]}'
        self.out.mkdir(parents=True, exist_ok=False)
        self.tmp = Path(tempfile.mkdtemp(prefix='perf-phase2-'))
        self.tag = uuid.uuid4().hex[:10]
        self.containers = []
        self.gateway = []
        self.children = []
        self.rows = []
        self.images = {}
        self.trial = None
        self.remote = None
        self.lock = None
        self.binary = ROOT / 'loadgen' / 'streamload'
        self.jwt = token()
        dump(self.out / 'campaign.json', vars(a))
        dump(self.out / 'status.json', {'state': 'running'})

    def run_container(self, role, image, group, args=(), mounts=(), env=()):
        name = f'perf-p2-{self.tag}-{role}'
        cmd = ['docker', 'run', '-d', '--name', name, '--label', f'perf.phase2={self.tag}',
               '--network', 'host', '--cpuset-cpus', group, '--ulimit', 'nofile=1048576:1048576',
               '--no-healthcheck']
        for src, dst in mounts:
            cmd += ['--mount', f'type=bind,src={src},dst={dst},readonly']
        for key, value in env:
            cmd += ['-e', f'{key}={value}']
        cmd += [image, *args]
        # A failed start may still leave a created container. Cleanup checks our label.
        self.containers.append(name)
        command(cmd)
        return name

    def remove_container(self, name):
        result = subprocess.run(['docker', 'inspect', name], capture_output=True, text=True, timeout=30)
        if result.returncode:
            return
        item = json.loads(result.stdout)[0]
        if item.get('Config', {}).get('Labels', {}).get('perf.phase2') != self.tag:
            raise RuntimeError(f'refusing to remove container not owned by this campaign: {name}')
        command(['docker', 'rm', '-f', name])

    def inspect_containers(self, names):
        return [runtime_metadata(x) for x in json.loads(command(['docker', 'inspect', *names]))]

    def resolve(self, key, value):
        if not value or ('@sha256:' not in value and not value.startswith('sha256:')):
            raise ValueError(f'{key} must be an immutable digest or local image ID; set {key} explicitly')
        data = json.loads(command(['docker', 'image', 'inspect', value]))[0]
        self.images[key] = {'reference': value, 'id': data['Id'], 'repo_digests': data.get('RepoDigests', [])}
        return data['Id']

    def setup(self):
        a = self.a
        for exe in ('docker', 'go', 'openssl', 'lscpu', 'taskset', 'python3', 'curl', 'jq'):
            if not shutil.which(exe):
                raise ValueError(f'missing {exe}')
        if platform.system() != 'Linux':
            raise ValueError('run on the Linux benchmark VM (Docker host networking and physical-core checks required)')
        import fcntl
        self.lock = (ROOT / '.benchmark.lock').open('a')
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError('another benchmark is running in this checkout') from error
        ports = [8081, 8083, 4002, 4443, 8082, 8084, 6379, 4102, 4103, 23500, 23501, 23502, 4444]
        for port in ports:
            with socket.socket() as s:
                try:
                    s.bind(('127.0.0.1', port))
                except OSError as e:
                    raise ValueError(f'port {port} is occupied; stop its owner before the campaign') from e
        topology = command(['lscpu', '-p=CPU,CORE,SOCKET,ONLINE'])
        self.core_counts = validate_cores(dict(gateway=a.gateway_cpus, mock=a.mock_cpus,
                                              **({} if a.load_host else {'loadgen': a.load_cpus})), topology)
        (self.out / 'cpu-topology.csv').write_text(topology + '\n')
        self.hub = self.resolve('TRAEFIK_IMAGE', os.environ.get('TRAEFIK_IMAGE'))
        hub_token = Path(a.hub_token).expanduser().resolve()
        if not hub_token.is_file():
            raise ValueError(f'Hub token file missing: {hub_token}')
        self.hub_token = hub_token
        if a.family == 'governance' and (not a.selected_cases or 'L3-ratelimit' in a.selected_cases):
            self.redis = self.resolve('REDIS_IMAGE', os.environ.get('REDIS_IMAGE'))
        if a.family == 'consolidation':
            self.nginx = self.resolve('NGINX_IMAGE', os.environ.get('NGINX_IMAGE'))
        # Archive executable sources and record binary hashes. Scratch images have no
        # floating runtime base. Keep generated binaries out of source artifacts.
        buildenv = dict(os.environ, CGO_ENABLED='0', GOOS='linux')
        binaries = {}
        for directory, binary in [('mock', 'llmmock'), ('loadgen', 'streamload')]:
            command(['go', 'build', '-trimpath', '-o', binary, '.'], cwd=ROOT / directory, env=buildenv)
            binaries[directory] = hashlib.sha256((ROOT / directory / binary).read_bytes()).hexdigest()
            (self.out / f'{directory}-tests.txt').write_text(command(['go', 'test', './...'], cwd=ROOT / directory) + '\n')
            if directory == 'mock':
                context = self.tmp / 'mock-image'; context.mkdir()
                shutil.copy2(ROOT / directory / binary, context / binary)
                (context / 'Dockerfile').write_text('FROM scratch\nCOPY llmmock /llmmock\nUSER 65532:65532\nENTRYPOINT ["/llmmock"]\n')
                self.mock_image = command(['docker', 'build', '-q', str(context)])
                self.images['MOCK_SOURCE_IMAGE'] = {'id': self.mock_image}
        hosts = {'127.0.0.1', 'localhost'}
        if a.gateway_address:
            hosts.add(a.gateway_address)
        sans = []
        import ipaddress
        for host in sorted(hosts):
            try:
                ipaddress.ip_address(host); sans.append('IP:' + host)
            except ValueError:
                sans.append('DNS:' + host)
        command(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-sha256', '-nodes', '-days', '7',
                 '-subj', '/CN=benchmark', '-addext', 'subjectAltName=' + ','.join(sans),
                 '-keyout', self.tmp / 'key.pem', '-out', self.tmp / 'cert.pem'])
        os.chmod(self.tmp / 'key.pem', 0o644)  # readable by the non-root container; parent remains 0700
        shutil.copy2(self.tmp / 'cert.pem', self.out / 'cert.pem')
        if a.load_host:
            if not a.gateway_address:
                raise ValueError('--load-host requires --gateway-address reachable from that host')
            local_start = time.time()
            remote_clock = float(command(['ssh', a.load_host, 'date +%s.%N']))
            local_end = time.time()
            if not local_start - .1 <= remote_clock <= local_end + .1:
                raise ValueError('load-host clock differs by >100 ms; synchronize clocks before resource/fault correlation')
            dump(self.out / 'clock-check.json', {'controller_start': local_start, 'remote': remote_clock, 'controller_end': local_end, 'uncertainty_sec': local_end-local_start})
            remote_top = command(['ssh', a.load_host, 'lscpu -p=CPU,CORE,SOCKET,ONLINE'])
            validate_cores({'loadgen': a.load_cpus}, remote_top)
            (self.out / 'load-host-topology.csv').write_text(remote_top + '\n')
            if command(['ssh', a.load_host, 'uname -m']) != platform.machine():
                raise ValueError('load host architecture differs; native binary cannot be copied')
            self.remote = command(['ssh', a.load_host, 'mktemp -d /tmp/perf-phase2.XXXXXXXX'])
            if not re.fullmatch(r'/tmp/perf-phase2\.[A-Za-z0-9]+', self.remote):
                self.remote = None
                raise ValueError('unexpected remote temporary path')
            command(['scp', str(self.binary), str(self.tmp / 'cert.pem'), f'{a.load_host}:{self.remote}/'])
        dump(self.out / 'images.json', self.images)
        sources = {}
        for directory in ('scripts', 'mock', 'loadgen', 'configs'):
            for f in sorted((ROOT / directory).rglob('*')):
                if f.is_file() and f.suffix in ('.py', '.sh', '.go', '.mod', '.yaml', '.conf'):
                    sources[str(f.relative_to(ROOT))] = hashlib.sha256(f.read_bytes()).hexdigest()
        dump(self.out / 'input-sha256.json', sources)
        dump(self.out / 'binary-sha256.json', binaries)
        with tarfile.open(self.out / 'harness-source.tar.gz', 'w:gz') as archive:
            for source in sources:
                archive.add(ROOT / source, arcname=source)
        env = dict(os.environ, COMPOSE_FILE='docker-compose.host.yml', GATEWAY_CPUSET=a.gateway_cpus,
                   MOCK_CPUSET=a.mock_cpus, FORTIO_CPUSET=a.load_cpus)
        command(['bash', ROOT / 'scripts/capture-provenance.sh', self.out / 'provenance.txt'], env=env)
        (self.out / 'go-version.txt').write_text(command(['go', 'version']) + '\n')
        self.mock = self.run_container('mock', self.mock_image, a.mock_cpus,
                                       env=[('MOCK_LISTEN_ADDR', a.listen_address + ':8081')])
        self.wait_admin()
        if a.family == 'guards':
            self.guard = self.run_container('guard', self.mock_image, a.mock_cpus,
                env=[('PORT', '8082'), ('MOCK_ADMIN_ADDR', '127.0.0.1:8084'), ('MOCK_TOKENS', '1'),
                     ('MOCK_TTFT_MS', a.guard_ms), ('MOCK_CADENCE_MS', '0'), ('MOCK_TEXT', 'safe')])
            self.wait_admin(8084)

    def wait_admin(self, port=8083):
        for _ in range(60):
            try:
                api('/stats', port=port); return
            except (OSError, ValueError):
                time.sleep(.5)
        raise RuntimeError(f'mock admin {port} not ready')

    def stop_gateway(self):
        for name in reversed(self.gateway):
            if self.trial:
                with (self.trial / f'{name}.log').open('w') as logfile:
                    subprocess.run(['docker', 'logs', name], stdout=logfile, stderr=subprocess.STDOUT)
            self.remove_container(name)
            self.containers.remove(name)
        self.gateway.clear()

    def configuration(self, case, trial):
        text = (ROOT / case['config']).read_text().replace('gpt-3.5-turbo', 'benchmark-model')
        # Failure and churn use the same TLS transport as the matched proxy control.
        if self.a.family == 'failure' and 'resilient' in case['config']:
            text = 'tls:\n  certificates:\n    - certFile: /etc/traefik/cert.pem\n      keyFile: /etc/traefik/key.pem\n' + text
            text = text.replace('entryPoints: [llm]', 'entryPoints: [llmtls]\n      tls: {}')
        path = trial / 'dynamic.yaml'
        path.write_text(text)
        return path

    def start_gateway(self, case, trial):
        self.stop_gateway()
        if case['config'] is None:
            return
        mounts = [(self.tmp / 'cert.pem', '/etc/traefik/cert.pem'), (self.tmp / 'key.pem', '/etc/traefik/key.pem'),
                  (self.hub_token, '/etc/traefik/hub-token')]
        static = trial / 'static.yaml'
        static.write_text((ROOT / 'configs/governance/static.yaml').read_text().replace('address: ":', f'address: "{self.a.listen_address}:'))
        if case.get('name') == 'L3-ratelimit':
            self.gateway.append(self.run_container(
                'redis', self.redis, self.a.mock_cpus,
                args=['--bind', '127.0.0.1', '--protected-mode', 'yes',
                      '--save', '', '--appendonly', 'no'],
            ))
        if case['config'] == 'composed':
            # Same Hub AI middleware in both topologies: isolate layering before introducing
            # cross-product tuning and feature-parity differences.
            ai_static = trial / 'ai-static.yaml'
            ai_static.write_text(static.read_text().replace(self.a.listen_address + ':', '127.0.0.1:').replace(':4002', ':4103').replace(':4443', ':4444'))
            ai_dynamic = ROOT / 'configs/consolidation/A-aiproxy.yaml'
            self.gateway.append(self.run_container('ai-proxy', self.hub, self.a.gateway_cpus,
                ['--configFile=/etc/traefik/traefik.yaml'], [*mounts, (ai_static, '/etc/traefik/traefik.yaml'), (ai_dynamic, '/etc/traefik/dynamic.yaml')]))
            apistatic = trial / 'api-static.yaml'
            apistatic.write_text((ROOT / 'configs/consolidation/A-static.yaml').read_text().replace('address: ":', 'address: "127.0.0.1:'))
            apidynamic = ROOT / 'configs/consolidation/A-apigw.yaml'
            self.gateway.append(self.run_container('api-proxy', self.hub, self.a.gateway_cpus,
                ['--configFile=/etc/traefik/traefik.yaml'], [*mounts, (apistatic, '/etc/traefik/traefik.yaml'), (apidynamic, '/etc/traefik/dynamic.yaml')]))
            nginx_config = trial / 'nginx.conf'
            nginx_config.write_text((ROOT / 'configs/consolidation/A-nginx.conf').read_text().replace('listen 4443', f'listen {self.a.listen_address}:4443'))
            self.gateway.append(self.run_container('ingress', self.nginx, self.a.gateway_cpus, mounts=[
                (nginx_config, '/etc/nginx/nginx.conf'),
                (self.tmp / 'cert.pem', '/etc/nginx/cert.pem'), (self.tmp / 'key.pem', '/etc/nginx/key.pem')]))
        else:
            dynamic = self.configuration(case, trial)
            if 'churn' in case:
                static.write_text(static.read_text().replace('filename: /etc/traefik/dynamic.yaml', 'directory: /etc/traefik/dyn').replace('watch: false', 'watch: true'))
                # Default throttle is preserved. Written and observed revisions are distinct.
                self.dynamic = self.tmp / 'dyn'; self.dynamic.mkdir(exist_ok=True)
                self.write_revision(0)
                mounts.append((self.dynamic, '/etc/traefik/dyn'))
            else:
                mounts.append((dynamic, '/etc/traefik/dynamic.yaml'))
            self.gateway.append(self.run_container('gateway', self.hub, self.a.gateway_cpus,
                                                   ['--configFile=/etc/traefik/traefik.yaml'], [*mounts, (static, '/etc/traefik/traefik.yaml')]))
        dump(trial / 'container-layout.json', self.inspect_containers(self.gateway))
        last_error = 'containers did not become ready'
        for _ in range(60):
            if all(json.loads(command(['docker', 'inspect', x]))[0]['State']['Running'] for x in self.gateway):
                try:
                    self.http_probe(case, auth=bool(case.get('auth')), expect=200)
                    return
                except (OSError, ValueError, RuntimeError) as error:
                    last_error = str(error)
            time.sleep(1)
        raise RuntimeError(
            f'target failed readiness: {last_error}; container logs retained'
        )

    def url(self, case):
        host = self.a.gateway_address if self.a.load_host else '127.0.0.1'
        port = 8081 if case['config'] is None else 4443 if case['tls'] else 4002
        return f'{"https" if case["tls"] else "http"}://{host}:{port}/v1/chat/completions'

    def http_probe(self, case, auth=True, expect=200, model='benchmark-model'):
        import ssl
        url = self.url(case)
        # Controller-side probes use the same listener locally; measured traffic uses load host.
        if self.a.load_host:
            url = url.replace(self.a.gateway_address, '127.0.0.1')
        req = urllib.request.Request(url, data=json.dumps({'model': model, 'stream': False, 'messages': [{'role': 'user', 'content': 'benchmark'}]}).encode(), headers={'Content-Type': 'application/json'})
        if auth:
            req.add_header('Authorization', 'Bearer ' + self.jwt)
        context = ssl.create_default_context(cafile=str(self.tmp / 'cert.pem'))
        try:
            with urllib.request.urlopen(req, timeout=10, context=context) as response:
                status = response.status
                response.read()
        except urllib.error.HTTPError as error:
            status = error.code
            error.read()
            error.close()
        if status != expect:
            raise RuntimeError(f'probe expected HTTP {expect}, got {status}')
        return status

    def load(self, case, trial, filename, duration, tokens, ttft, cadence, qps, timeout=None, allow_errors=False, interval=0):
        a = self.a
        local_json = trial / filename
        output = f'{self.remote}/{filename}' if self.remote else str(local_json)
        executable = f'{self.remote}/streamload' if self.remote else str(self.binary)
        ca = f'{self.remote}/cert.pem' if self.remote else str(self.tmp / 'cert.pem')
        argv = ['taskset', '-c', a.load_cpus, executable, '-url', self.url(case), '-model', 'benchmark-model',
                '-streams', str(case.get('streams', a.streams[0])), '-duration', f'{duration}s',
                '-tokens', str(tokens), '-ttft-ms', str(ttft), '-cadence-ms', str(cadence),
                '-timeout', f'{timeout or a.timeout}s', '-stream=' + str(self.streaming()).lower(),
                '-qps', str(qps), '-ca', ca, '-json', output, '-label', case['name']]
        if case.get('auth'):
            argv += ['-header', 'Authorization: Bearer ' + self.jwt]
        if interval:
            argv += ['-report-interval', f'{interval}s']
        if self.remote:
            command(['ssh', a.load_host, 'rm -f ' + shlex.quote(output) + ' ' + shlex.quote(output + '.windows.jsonl')])
            trap = shlex.quote('kill "$child" 2>/dev/null; wait "$child"')
            remote_command = shlex.join(argv) + ' & child=$!; trap ' + trap + ' HUP INT TERM; wait "$child"'
            argv = ['ssh', a.load_host, remote_command]
        with (trial / (filename + '.console.txt')).open('w') as console:
            p = subprocess.Popen(argv, stdout=console, stderr=subprocess.STDOUT, start_new_session=True)
            self.children.append(p)
            code = p.wait(timeout=duration + (timeout or a.timeout) + 30)
            self.children.remove(p)
        if self.remote:
            command(['scp', f'{a.load_host}:{output}', local_json])
            if interval:
                command(['scp', f'{a.load_host}:{output}.windows.jsonl', str(local_json) + '.windows.jsonl'])
        data = json.loads(local_json.read_text())
        if code and not (allow_errors and code == 1 and data['streams_started'] > 0):
            raise RuntimeError(f'load client exit {code}: {trial / (filename + ".console.txt")}')
        return data

    def streaming(self):
        return self.a.family not in ('governance', 'guards', 'consolidation') or self.a.stream_governance

    def write_revision(self, revision):
        content = {'tls': {'certificates': [{'certFile': '/etc/traefik/cert.pem', 'keyFile': '/etc/traefik/key.pem'}]},
                   'http': {'routers': {'r': {'rule': 'PathPrefix(`/`)', 'entryPoints': ['llmtls'], 'tls': {}, 'service': 'backend', 'middlewares': ['revision']}},
                            'services': {'backend': {'loadBalancer': {'servers': [{'url': 'http://127.0.0.1:8081'}]}}},
                            'middlewares': {'revision': {'headers': {'customResponseHeaders': {'X-Config-Revision': str(revision)}}}}}}
        # Temporary file does not end in .yaml; file provider cannot read the half-written revision.
        p = self.dynamic / 'revision.tmp'
        p.write_text(json.dumps(content)); p.replace(self.dynamic / 'revision.yaml')

    def churn(self, rate, stop, path, duration):
        import ssl
        context = ssl.create_default_context(cafile=str(self.tmp / 'cert.pem'))
        revision = 0
        period = 60 / rate if rate else None
        next_write = time.monotonic()
        deadline = next_write + duration
        last_seen = None
        with path.open('w') as out:
            while not stop.is_set() and time.monotonic() < deadline:
                now = time.monotonic()
                if period and now >= next_write:
                    revision += 1; self.write_revision(revision)
                    out.write(json.dumps({'kind': 'written', 'time': time.time(), 'revision': revision}) + '\n'); out.flush()
                    next_write = now + period
                try:
                    # Unknown route still proxies; this control request does not consume a full stream.
                    req = urllib.request.Request('https://127.0.0.1:4443/v1/chat/completions', method='HEAD')
                    try:
                        response = urllib.request.urlopen(req, context=context, timeout=2)
                    except urllib.error.HTTPError as response_error:
                        response = response_error
                    with response:
                        seen = response.headers.get('X-Config-Revision')
                    if seen != last_seen:
                        out.write(json.dumps({'kind': 'observed', 'time': time.time(), 'revision': seen}) + '\n'); out.flush(); last_seen = seen
                except OSError as e:
                    out.write(json.dumps({'kind': 'probe_error', 'time': time.time(), 'error': str(e)}) + '\n');out.flush()
                stop.wait(.05)

    def run_trial(self, case, rep):
        trial = self.out / f'rep-{rep}' / f'{case["name"]}-c{case.get("streams", self.a.streams[0])}'
        trial.mkdir(parents=True)
        self.trial = trial
        dump(trial / 'status.json', {'state': 'running'})
        dump(trial / 'case.json', case)
        api('/config', mock_config(tokens=1, ttft=0, cadence=0))
        self.start_gateway(case, trial)
        probes = {'ready': self.http_probe(case, auth=bool(case.get('auth')))}
        if case.get('auth'):
            before = api('/stats')['requests']
            probes['missing_auth'] = self.http_probe(case, auth=False, expect=401)
            if api('/stats')['requests'] != before:
                raise RuntimeError('unauthorized request reached backend')
        if self.a.family == 'consolidation':
            # Both use a single provider with model override, not an allowlist/model router.
            probes['model_override'] = self.http_probe(case, model='alternate-mock-model')
        if self.a.family == 'guards' and case['name'] not in ('direct', 'no-guard'):
            api('/config', mock_config(1, self.a.guard_ms, 0, text='unsafe'), port=8084)
            before = api('/stats')['requests']
            try:
                probes['guard_block'] = self.http_probe(case, expect=403)
                if api('/stats')['requests'] != before:
                    raise RuntimeError('guard-denied request reached backend')
            finally:
                api('/config', mock_config(1, self.a.guard_ms, 0, text='safe'), port=8084)
        if case['name'] == 'L3-ratelimit':
            # Lower only the limit for the negative probe, then restart with the measured config.
            dynamic = trial / 'dynamic.yaml'
            measured = dynamic.read_text()
            self.stop_gateway()
            # Startup helper uses the case config, so create a dedicated runtime variant and keep it.
            probe_file = trial / 'quota-probe.yaml'
            probe_file.write_text(measured.replace('limit: 1000000000', 'limit: 1'))
            probe_case = dict(case, config=str(probe_file))
            self.start_gateway(probe_case, trial)
            try:
                # The readiness request consumes the quota; subsequent requests must be denied.
                probes['quota_block'] = self.http_probe(probe_case, expect=429)
            finally:
                self.stop_gateway()
                self.start_gateway(case, trial)
        dump(trial / 'probes.json', probes)
        # Semantic smoke uses the same load client, including terminator and content checks.
        self.load(dict(case, streams=1), trial, 'smoke.json', .01, 1, 0, 0, 0, timeout=10)
        a = self.a
        tokens = a.tokens if self.streaming() else 64
        ttft, cadence = (a.ttft_ms, a.cadence_ms) if self.streaming() else (0, 0)
        conf = mock_config(tokens, ttft, cadence)
        api('/config', conf)
        qps = 0 if self.streaming() else a.qps
        if a.warmup:
            self.load(case, trial, 'warmup.json', a.warmup, tokens, ttft, cadence, qps)
        # Fresh limiter state after warmup; private Redis container only.
        if case['name'] == 'L3-ratelimit':
            command(['docker', 'exec', self.gateway[0], 'redis-cli', 'FLUSHDB'])
        reset_stats()
        if a.family == 'guards':
            reset_stats(port=8084)
        dump(trial / 'mock-config.json', api('/config'))
        duration = a.hours * 3600 if a.family == 'soak' else a.duration
        tracked = [self.mock, *self.gateway]
        if a.family == 'guards':
            tracked += [self.guard]
        before_runtime = self.inspect_containers(tracked)
        dump(trial / 'runtime-before.json', before_runtime)
        # Retain sample bounds and later restrict summaries to fully contained samples.
        collector_log = (trial / 'collector.log').open('w')
        collector = subprocess.Popen(['bash', str(ROOT / 'scripts/collect-metrics.sh'), str(math.ceil(duration + a.timeout + 3)),
            str(trial / 'resources.csv'), str(a.sample_interval), ','.join(tracked)], stdout=collector_log, stderr=subprocess.STDOUT, start_new_session=True)
        self.children.append(collector)
        stop = threading.Event(); churn = None
        churn_errors = []
        if 'churn' in case:
            def churn_schedule():
                try:
                    self.churn(case['churn'], stop, trial / 'revisions.jsonl', duration)
                except Exception as error:
                    churn_errors.append(str(error))
            churn = threading.Thread(target=churn_schedule, daemon=True); churn.start()
        fault_thread = None
        fault_errors = []
        if a.family == 'failure':
            def fault_schedule():
                try:
                    with (trial / 'fault-timeline.jsonl').open('w') as f:
                        for phase, fault, rate in [('healthy', 'none', 0), ('fault', case['fault'], case['rate']), ('recovery', 'none', 0)]:
                            api('/config', mock_config(tokens, ttft, cadence, fault, rate))
                            f.write(json.dumps({'phase': phase, 'time': time.time(), 'fault': fault, 'rate': rate, 'backend': api('/stats')}) + '\n'); f.flush()
                            if stop.wait(duration / 3):
                                break
                except Exception as e:
                    fault_errors.append(str(e))
            fault_thread = threading.Thread(target=fault_schedule, daemon=True); fault_thread.start()
        logs_since = time.time()
        begin = time.time()
        try:
            data = self.load(case, trial, 'client.json', duration, tokens, ttft, cadence, qps,
                             allow_errors=True, interval=a.report_interval if a.family == 'soak' else max(.1, duration / 12) if a.family == 'failure' else 0)
        finally:
            finish = time.time()
            stop.set()
            if churn:
                churn.join(timeout=5)
            if fault_thread:
                fault_thread.join(timeout=6)
            collector_code = collector.poll()
            if collector_code is None:
                os.killpg(collector.pid, signal.SIGTERM)
            collector.wait(timeout=10); collector_log.close(); self.children.remove(collector)
        dump(trial / 'window.json', {'controller_start': begin, 'controller_admission_end_estimate': begin + duration,
                                    'drain_end': finish, 'collector_exit_before_stop': collector_code})
        stats = api('/stats'); dump(trial / 'backend-stats.json', stats)
        reasons = fault_errors + churn_errors + client_reasons(data, a.family, case)
        if collector_code is not None:
            reasons.append('resource collector exited before measurement/drain finished')
        after_runtime = self.inspect_containers(tracked)
        dump(trial / 'runtime-after.json', after_runtime)
        for before, after in zip(before_runtime, after_runtime):
            if (not after['running'] or after['oom_killed'] or
                    any(before[k] != after[k] for k in ('id', 'restart_count', 'started_at'))):
                reasons.append(f'{after["name"]}: container stopped, restarted, replaced, or OOM-killed')
        coverage, missing = resource_coverage(trial / 'resources.csv', data['admission_start_unix'],
                                               data['admission_end_unix'], tracked, a.sample_interval)
        dump(trial / 'resource-coverage.json', coverage)
        reasons.extend(missing)
        if a.family == 'failure':
            phases = [json.loads(line) for line in (trial / 'fault-timeline.jsonl').read_text().splitlines()]
            if [x['phase'] for x in phases] != ['healthy', 'fault', 'recovery']:
                reasons.append('incomplete fault schedule')
            if case['rate'] > 0 and not stats['faults']:
                reasons.append('requested fault was never injected')
            dump(trial / 'resilience-evidence.json', {
                'retry_observed': stats['tracked_attempts'] > stats['unique_request_ids'],
                'request_id_tracking_complete': not stats['tracking_overflow'],
                'circuit_breaker_activation': 'not directly instrumented; no activation claim',
                'scope': 'successful-completion latency excludes failed responses; inspect phase windows and errors'})
        resource = self.resources(trial, data['admission_start_unix'], data['admission_end_unix'], tracked)
        if len(resource) != len(tracked):
            reasons.append('missing in-window resource samples')
        self.total_resources(trial, data['admission_start_unix'], data['admission_end_unix'])
        log_bytes = 0
        for name in self.gateway:
            raw = subprocess.run(['docker', 'logs', '--since', str(logs_since), name], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=True).stdout
            (trial / f'{name}-measured.log').write_bytes(raw)
            log_bytes += len(raw)
        if log_bytes / max(data['streams_started'], 1) > a.max_log_bytes:
            reasons.append('logging budget exceeded')
        # Request-ID loss is explicit; aggregate backend requests alone cannot prove retry count.
        if a.family == 'failure' and (stats['tracking_overflow'] or stats['unique_request_ids'] != data['streams_started']):
            dump(trial / 'request-id-qualification.json', {'reason': 'request IDs lost, rejected before backend, or tracking overflow; ratio is aggregate only'})
        row = {'trial': str(trial.relative_to(self.out)), 'case': case['name'], 'streams': case.get('streams', a.streams[0]),
               'rep': rep, 'invalid': reasons, 'client': data, 'resources': resource,
               'backend_attempts_per_client_request': stats['requests'] / max(data['streams_started'], 1),
               'injected_attempt_fraction': stats['faults'] / max(stats['requests'], 1),
               'log_bytes_per_request': log_bytes / max(data['streams_started'], 1),
               'admitted_successes_per_sec': data['streams_ok'] / data['duration_sec'],
               'successes_per_sec_including_drain': data['streams_ok'] / (data['duration_sec'] + data['drain_sec']),
               'admitted_successes_per_sec_per_gateway_core': data['streams_ok'] / data['duration_sec'] / self.core_counts['gateway'] if self.gateway else None}
        if a.family == 'guards':
            guard = api('/stats', port=8084); dump(trial / 'guard-stats.json', guard)
            expected = 0 if case['name'] in ('direct', 'no-guard') else 3 * data['streams_started']
            if guard['requests'] != expected:
                reasons.append('guard call count mismatch')
        if 'churn' in case:
            events = [json.loads(x) for x in (trial / 'revisions.jsonl').read_text().splitlines()]
            writes = {x['revision']: x['time'] for x in events if x['kind'] == 'written'}
            observations = [x for x in events if x['kind'] == 'observed' and x['revision'] is not None and int(x['revision']) in writes]
            row['churn'] = {'written': len(writes), 'distinct_observed': len({x['revision'] for x in observations}),
                            'observed_delay_ms': [(x['time'] - writes[int(x['revision'])]) * 1000 for x in observations],
                            'meaning': 'sampled observation delay includes polling; missed/coalesced revisions are not counted as applied'}
            if case['churn'] and not observations:
                reasons.append('no configuration change observed')
        if a.family in ('soak', 'failure'):
            self.window_table(trial)
        if a.family == 'soak':
            self.soak_analysis(trial)
        self.rows.append(row)
        dump(trial / 'status.json', {'state': 'invalid' if reasons else 'complete', 'reasons': reasons})
        dump(self.out / 'trials.json', self.rows)
        self.stop_gateway()

    def resources(self, trial, begin, end, tracked):
        found = {}
        with (trial / 'resources.csv').open() as f:
            for row in csv.DictReader(f):
                if float(row['timestamp']) < begin or float(row['sample_end']) > end:
                    continue
                name = row['container']
                values = found.setdefault(name, {'cpu': [], 'memory': []})
                values['cpu'].append(summary.number(row['cpu_percent']))
                values['memory'].append(summary.memory_bytes(row['mem_usage'].split('/')[0].strip()))
        return {name: {'samples': len(v['cpu']), 'cpu_percent_mean': statistics.mean(v['cpu']),
                       'cpu_percent_peak': max(v['cpu']), 'memory_bytes_mean': statistics.mean(v['memory']),
                       'memory_bytes_peak': max(v['memory'])} for name, v in found.items() if name in tracked}

    def window_table(self, trial):
        rows = []
        previous = {'streams_started': 0, 'streams_ok': 0, 'streams_failed': 0}
        path = trial / 'client.json.windows.jsonl'
        for line in path.read_text().splitlines():
            snapshot = json.loads(line)
            current = snapshot['cumulative']
            d = snapshot['interval']
            rows.append([snapshot['elapsed_sec'], *[current[k]-previous[k] for k in previous],
                         current['active'], d['observed_ttft_ms']['count'], d['observed_ttft_ms']['p50'],
                         d['observed_ttft_ms']['p99'], d['latency_ms']['p99'], d['jitter_abs_ms']['p99']])
            previous = {k: current[k] for k in previous}
        summary.write_csv(trial / 'windows.csv', ['elapsed_sec', 'admitted_in_window', 'completed_in_window',
                         'failed_in_window', 'active_at_snapshot', 'ttft_observations', 'ttft_p50_ms', 'ttft_p99_ms',
                         'completion_latency_p99_ms', 'jitter_p99_ms'], rows)

    def soak_analysis(self, trial):
        series = {}
        with (trial / 'resources.csv').open() as f:
            for row in csv.DictReader(f):
                series.setdefault(row['container'], []).append((float(row['sample_end']), summary.memory_bytes(row['mem_usage'].split('/')[0].strip())))
        slopes = {}
        for name, values in series.items():
            if len(values) < 3:
                continue
            start = values[0][0]
            xs = [(t-start)/3600 for t,_ in values]
            ys = [y for _,y in values]
            mx,my = statistics.mean(xs),statistics.mean(ys)
            denom = sum((x-mx)**2 for x in xs)
            slopes[name] = {'samples': len(values), 'memory_bytes_per_hour_ols': sum((x-mx)*(y-my) for x,y in zip(xs,ys))/denom if denom else None,
                            'first_memory_bytes': ys[0], 'last_memory_bytes': ys[-1]}
        dump(trial / 'soak-memory.json', {'containers': slopes, 'interpretation': 'descriptive Docker memory trend, not proof of a leak; inspect raw time series and warmup effects'})

    def total_resources(self, trial, begin, end):
        groups = {}
        names = set(self.gateway)
        # Stack includes Redis on the backend cpuset; per-container rows keep this explicit.
        with (trial / 'resources.csv').open() as f:
            for row in csv.DictReader(f):
                if row['container'] not in names or not begin <= float(row['timestamp']) <= float(row['sample_end']) <= end:
                    continue
                key = (row['timestamp'], row['sample_end'])
                groups.setdefault(key, {})[row['container']] = (summary.number(row['cpu_percent']), summary.memory_bytes(row['mem_usage'].split('/')[0].strip()))
        complete = [v for v in groups.values() if set(v) == names and names]
        if not complete:
            dump(trial / 'stack-resources.json', {'samples': 0}); return
        cpu = [sum(x[0] for x in row.values()) for row in complete]
        mem = [sum(x[1] for x in row.values()) for row in complete]
        dump(trial / 'stack-resources.json', {'samples': len(cpu), 'cpu_percent_mean': statistics.mean(cpu),
             'cpu_percent_peak_simultaneous': max(cpu), 'memory_bytes_mean': statistics.mean(mem),
             'memory_bytes_peak_simultaneous': max(mem), 'gateway_physical_cores': self.core_counts['gateway'],
             'memory_kind': 'Docker working-set-style memory; not process RSS'})

    def summarize(self):
        a = self.a
        rows = []
        for key in sorted({(r['case'], r['streams']) for r in self.rows}):
            group = [r for r in self.rows if (r['case'], r['streams']) == key]
            for metric in ('observed_ttft_ms', 'latency_ms', 'inter_token_ms', 'jitter_abs_ms'):
                for percentile in ('p50', 'p90', 'p99', 'p99_9'):
                    values = [r['client'][metric][percentile] for r in group]
                    available = [v for v in values if v is not None]
                    if not available:
                        continue
                    med, mean, sd, low, high, cv = summary.distribution(available)
                    status = 'stable'
                    if any(r['invalid'] for r in group) or len(available) != len(group):
                        status = 'invalid_or_missing'
                    elif a.family == 'soak':
                        status = 'descriptive_single_soak'
                    elif len(group) < 5:
                        status = 'insufficient_repetitions'
                    elif a.family == 'failure' or metric in ('inter_token_ms', 'jitter_abs_ms'):
                        status = 'descriptive_nonstationary'
                    elif cv > a.max_cv:
                        status = 'variable'
                    rows.append([*key, metric, percentile, len(available), med, mean, sd, cv, status])
        summary.write_csv(self.out / 'summary.csv', ['case', 'streams', 'metric', 'percentile', 'N', 'median_ms', 'mean_ms', 'stdev_ms', 'cv_percent', 'status'], rows)
        # No automatic capacity/publication claim: local topology and absent ceiling controls
        # are limitations even when measurements are valid and repeatable.
        reasons = ['descriptive experiment; no load-generator core-scaling or backend-capacity proof']
        reasons.append('gateway/backend warmup uses a separate client process; measured connections start cold')
        if a.family == 'failure':
            reasons.append('fault diagnostics do not alone establish retry or circuit-breaker effectiveness')
        if a.duration < 60 and a.family != 'soak':
            reasons.append('measurement shorter than 60 seconds')
        if not a.load_host and a.family in ('streaming', 'churn', 'soak', 'failure'):
            reasons.append('same-host diagnostic; concurrency/durability claims require separate load host')
        if a.family == 'consolidation':
            reasons.append('same-product layering: TLS/JWT/AI formatting and single-provider model override only; no competitor, quota, audit, or MCP claim')
        if a.family == 'soak':
            reasons.append('one continuous soak; cumulative client windows are not independent repetitions')
        dump(self.out / 'assessment.json', {'publication': 'NOT ESTABLISHED', 'limitations': reasons,
            'invalid_trials': sum(bool(r['invalid']) for r in self.rows),
            'variable_metrics': [r[:4] for r in rows if r[-1] == 'variable'],
            'insufficient_repetition_metrics': [r[:4] for r in rows if r[-1] == 'insufficient_repetitions'],
            'repeatability_gate_scope': 'latency percentiles only; cadence/jitter and nonstationary families descriptive; throughput/resources not gated',
            'repeatability_policy': 'per metric; failed repetitions retained; no retry-until-pass',
            'scope': 'synthetic fixed traffic; CPU affinity is not exclusive host ownership; Docker memory is not process RSS'})
        return 2 if any(r['invalid'] for r in self.rows) else 3 if any(r[-1] == 'variable' for r in rows) else 0

    def close(self):
        for p in self.children:
            try:
                if p.poll() is None:
                    os.killpg(p.pid, signal.SIGTERM)
                    try:
                        p.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        os.killpg(p.pid, signal.SIGKILL)
                    p.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired) as error:
                print(f'Child cleanup warning: {error}', file=sys.stderr)
        for name in reversed(self.containers):
            try:
                with ((self.trial or self.out) / f'{name}-final.log').open('w') as f:
                    subprocess.run(['docker', 'logs', name], stdout=f, stderr=subprocess.STDOUT, timeout=30)
            except (OSError, subprocess.TimeoutExpired) as error:
                print(f'Log cleanup warning: {error}', file=sys.stderr)
            try:
                self.remove_container(name)
            except Exception as error:
                print(f'Cleanup warning for {name}: {error}', file=sys.stderr)
        if self.remote:
            try:
                subprocess.run(['ssh', self.a.load_host, 'rm -rf -- ' + shlex.quote(self.remote)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=True)
            except (OSError, subprocess.SubprocessError) as error:
                print(f'Remote cleanup warning: {error}', file=sys.stderr)
        try:
            shutil.rmtree(self.tmp)
        finally:
            if self.lock:
                self.lock.close()


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('family', choices=['streaming', 'governance', 'guards', 'failure', 'churn', 'soak', 'consolidation'])
    p.add_argument('--case', dest='selected_cases', action='append', help='run only this named case (repeatable; exact matrix name)')
    p.add_argument('--dry-run', action='store_true', help='print the matrix without Docker or file mutations')
    p.add_argument('--out', help='new output directory; existing paths refused')
    p.add_argument('--reps', type=int, default=5)
    p.add_argument('--duration', type=float, default=60)
    p.add_argument('--warmup', type=float, default=10, help='separate discarded warmup; 0 explicitly selects cold/spike start')
    p.add_argument('--streams', nargs='+', type=int, help='streaming defaults to 32/100; other families accept one value, default 32')
    p.add_argument('--tokens', type=int, default=64)
    p.add_argument('--ttft-ms', type=int, default=250)
    p.add_argument('--cadence-ms', type=int, default=25)
    p.add_argument('--timeout', type=float, default=120)
    p.add_argument('--qps', type=float, default=100)
    p.add_argument('--stream-governance', action='store_true')
    p.add_argument('--fault-rate', type=float, default=.1)
    p.add_argument('--guard-ms', type=int, default=50)
    p.add_argument('--churn-rates', nargs='+', type=int, default=[0, 10, 100])
    p.add_argument('--hours', type=float, default=24)
    p.add_argument('--report-interval', type=float, default=60)
    p.add_argument('--sample-interval', type=int, default=1)
    p.add_argument('--max-cv', type=float, default=5)
    p.add_argument('--max-log-bytes', type=float, default=1)
    p.add_argument('--gateway-cpus', default=os.environ.get('GATEWAY_CPUSET', '4-11'))
    p.add_argument('--mock-cpus', default=os.environ.get('MOCK_CPUSET', '12-15'))
    p.add_argument('--load-cpus', default=os.environ.get('FORTIO_CPUSET', '0-3'))
    p.add_argument('--load-host', help='SSH user@host for a separate Linux load-generator host')
    p.add_argument('--gateway-address', help='benchmark VM address reachable from the load host')
    p.add_argument('--listen-address', default='127.0.0.1', help='IPv4 listener; use 0.0.0.0 explicitly for remote load on a private/firewalled VM')
    p.add_argument('--hub-token', default='~/.traefik-hub-token')
    return p


def main():
    p = parser(); a = p.parse_args()
    if a.streams is None:
        a.streams = [32, 100] if a.family == 'streaming' else [32]
    if a.family != 'streaming' and len(a.streams) != 1:
        p.error('only streaming accepts multiple --streams values; run other families separately')
    numbers = (a.duration, a.timeout, a.qps, a.hours, a.report_interval, a.max_cv, a.max_log_bytes)
    if any(not math.isfinite(x) or x <= 0 for x in numbers) or a.reps < 1 or a.warmup < 0 or not math.isfinite(a.warmup) or min(a.streams) < 1 or min(a.churn_rates) < 0 or a.tokens < 1 or a.ttft_ms < 0 or a.cadence_ms < 0 or a.guard_ms < 0 or a.sample_interval < 1 or not 0 <= a.fault_rate <= 1:
        p.error('invalid non-positive/out-of-range campaign option')
    if a.timeout <= (a.ttft_ms + (a.tokens - 1) * a.cadence_ms) / 1000:
        p.error('--timeout must exceed the configured healthy stream duration')
    matrix = cases(a)
    import ipaddress
    try:
        ipaddress.IPv4Address(a.listen_address)
    except ValueError:
        p.error('--listen-address must be an IPv4 address')
    if a.load_host and (not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.@-]*', a.load_host) or not a.gateway_address):
        p.error('--load-host requires a plain SSH user@host/alias and --gateway-address')
    if a.load_host and a.listen_address != '0.0.0.0':
        p.error('remote load requires --listen-address 0.0.0.0; restrict VM inbound access to the load host')
    if len(set(a.streams)) != len(a.streams) or len(set(a.churn_rates)) != len(a.churn_rates):
        p.error('duplicate stream counts or churn rates')
    if a.selected_cases:
        unknown = set(a.selected_cases) - {c['name'] for c in matrix}
        if unknown:
            p.error(f'unknown case names: {sorted(unknown)}')
        matrix = [c for c in matrix if c['name'] in a.selected_cases]
    if a.stream_governance and any(c['name'] == 'L3-ratelimit' for c in matrix):
        p.error('streaming token metering is not verified; use unary L3 or select other cases')
    if a.dry_run:
        print(json.dumps({'settings': vars(a), 'matrix': matrix}, indent=2)); return 0
    campaign = Campaign(a)
    def interrupt(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)
    try:
        campaign.setup()
        repeats = 1 if a.family == 'soak' else a.reps
        for rep in range(1, repeats + 1):
            order = matrix[(rep - 1) % len(matrix):] + matrix[:(rep - 1) % len(matrix)]
            for case in order:
                print(f'rep {rep}/{repeats}: {case["name"]}', flush=True)
                campaign.run_trial(case, rep)
        code = campaign.summarize()
        dump(campaign.out / 'status.json', {'state': 'complete', 'exit_status': code})
        print(campaign.out)
        return code
    except (Exception, KeyboardInterrupt) as e:
        dump(campaign.out / 'status.json', {'state': 'failed', 'error': str(e) or 'interrupted'})
        if campaign.trial:
            dump(campaign.trial / 'status.json', {'state': 'failed', 'error': str(e) or 'interrupted'})
        print(f'Campaign stopped: {e}\nEvidence retained: {campaign.out}', file=sys.stderr)
        if isinstance(e, subprocess.CalledProcessError):
            print(e.stderr, file=sys.stderr)
        return 1
    finally:
        campaign.close()


if __name__ == '__main__':
    sys.exit(main())
