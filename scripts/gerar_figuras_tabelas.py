#!/usr/bin/env python3
# Adaptado para distribuição acadêmica em dezembro de 2026; ver PROVENANCE.md.
"""Recria quadros e figuras a partir das duas campanhas preservadas.

Requer Python >= 3.10 e matplotlib. Não executa benchmarks nem modifica dados.
As barras das figuras representam mínimo e máximo das cinco repetições, não IC.
"""
from pathlib import Path
from collections import defaultdict
from io import StringIO
import csv
import hashlib
import json
import re
import statistics as st

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.ticker import FuncFormatter

ROOT = Path(__file__).resolve().parents[1]
T = ROOT / 'tabelas'
F = ROOT / 'figuras'
T.mkdir(exist_ok=True)
F.mkdir(exist_ok=True)
P1 = ROOT / 'evidencias/fase1'
P2 = ROOT / 'evidencias/fase2'
NAMES = {'direct': 'Direto', 'agentgateway': 'agentgateway', 'traefik': 'Traefik Hub',
         'envoy-ai-gateway': 'Envoy AI Gateway', 'litellm': 'LiteLLM',
         'plain-tls': 'TLS simples', 'ai-tls': 'TLS com IA'}


def fmt(x, places=2):
    return f'{x:,.{places}f}'.replace(',', '#').replace('.', ',').replace('#', '.')


def save_tab(name, spec, headers, rows):
    s = '\\begin{tabular}{@{}' + spec + '@{}}\n\\toprule\n'
    s += ' & '.join(headers) + r' \\' + '\n\\midrule\n'
    s += '\n'.join(' & '.join(map(str, row)) + r' \\' for row in rows)
    s += '\n\\bottomrule\n\\end{tabular}\n'
    (T / (name + '.tex')).write_text(s)


class EvidenceDirectory:
    # Same reader interface for the curated public directory instead of raw archives.
    def __init__(self, path):
        self.path = path
    def __enter__(self):
        return self
    def __exit__(self, *args):
        pass
    def namelist(self):
        return sorted(f.relative_to(self.path).as_posix() for f in self.path.rglob('*') if f.is_file())
    def getnames(self):
        return self.namelist()
    def read(self, member):
        return (self.path / member).read_bytes()

def read_tar(t, member):
    return t.read(member).decode()


summary1 = {}
resources1 = {}
with EvidenceDirectory(P1) as tar:
    members = tar.getnames()
    for scenario in ('q500', 'q900', 'q1000', 'qmax-c32'):
        member = next(n for n in members if f'/{scenario}/' in n and n.endswith('/summary.csv'))
        rows = list(csv.DictReader(StringIO(read_tar(tar, member))))
        assert len(rows) == 20 and all(int(r['N']) == 5 for r in rows)
        summary1[scenario] = {(r['DEST'], r['METRIC']): r for r in rows}
        res = member.removesuffix('summary.csv') + 'resources-summary.csv'
        resources1[scenario] = list(csv.DictReader(StringIO(read_tar(tar, res))))
        valid = read_tar(tar, member.removesuffix('summary.csv') + 'validity.txt')
        assert valid.startswith('PASS'), valid
    assert all(r['CHECK'] == 'PASS' for r in summary1['qmax-c32'].values())
    source = json.loads(read_tar(tar, next(n for n in members if n.endswith('/provenance-publica.json'))))
    assert source['working_tree_modified'] and source['source_snapshot_count'] == 4


def val1(scenario, dest, metric, field='MEDIAN'):
    return float(summary1[scenario][dest, metric][field])


rows = []
for dest in ('direct', 'agentgateway', 'traefik', 'envoy-ai-gateway', 'litellm'):
    rows.append([NAMES[dest], fmt(val1('qmax-c32', dest, 'THROUGHPUT'), 0),
                 fmt(val1('qmax-c32', dest, 'THROUGHPUT', 'CV%')),
                 *[fmt(val1('qmax-c32', dest, m), 3) for m in ('P50', 'P90', 'P99')]])
save_tab('comparacao-qmax', 'lrrrrr',
         ['Caminho', 'Vazão (req/s)', r'CV da vazão (\%)', 'p50 (ms)', 'p90 (ms)', 'p99 (ms)'], rows)

rows = []
for dest in ('agentgateway', 'traefik', 'envoy-ai-gateway', 'litellm'):
    rr = {r['METRIC']: float(r['MEDIAN']) for r in resources1['q1000']
          if r['PHASE'] == dest and r['CONTAINER'] == 'perf-' + dest}
    rows.append([NAMES[dest], *[fmt(val1('q1000', dest, m), 3) for m in ('P50','P90','P99')],
                 fmt(val1('q1000', dest, 'P99', 'CV%')),
                 fmt(rr['AVG_CPU%']), fmt(rr['AVG_MEM'] / 2**20, 1)])
save_tab('comparacao-q1000', 'lrrrrrr',
         ['Gateway', 'p50 (ms)', 'p90 (ms)', 'p99 (ms)', r'CV p99 (\%)', r'CPU (\%)', 'Memória (MiB)'], rows)

with EvidenceDirectory(P2) as z:
    prefixes = sorted({n.rsplit('/', 1)[0] for n in z.namelist()
                       if n.startswith('results/') and n.count('/') == 2 and n.endswith('/campaign.json')})
    trials = {}
    campaigns = {}
    for prefix in prefixes:
        key = prefix.split('/')[-1]
        trials[key] = json.loads(z.read(prefix + '/trials.json'))
        campaigns[key] = json.loads(z.read(prefix + '/campaign.json'))
        assert all(not t['invalid'] for t in trials[key]), key
    assert sum(map(len, trials.values())) == 251
    assert sum(len(v) for k, v in trials.items() if not k.startswith(('soak-', 'streaming-20261014'))) == 205
    def family(prefix):
        return next(v for k, v in trials.items() if k.startswith(prefix))
    def metric(ts, case, metric_name='latency_ms', percentile='p50', streams=None):
        a = [t['client'][metric_name][percentile] for t in ts
             if t['case'] == case and (streams is None or t['streams'] == streams)]
        assert len(a) == 5
        return st.median(a)

    local = family('streaming-20260929')
    assert sum(t['client']['streams_ok'] for t in local) == 65340
    save_tab('streaming-local', 'lrrr', ['Caminho', 'TTFT p50', 'TTFT p99', 'Jitter p99'],
             [[NAMES[c], *[fmt(metric(local,c,m,p,100)) for m,p in
                           [('observed_ttft_ms','p50'),('observed_ttft_ms','p99'),('jitter_abs_ms','p99')]]]
              for c in ['direct','plain-tls','ai-tls']])

    remote = family('streaming-20261014')
    assert len(remote) == 45
    assert sum(t['client']['streams_ok'] for t in remote) == 4498083
    assert sum(t['client']['streams_failed'] for t in remote) == 0
    assess = json.loads(z.read('results/streaming-20261014-163735-14584a/assessment.json'))
    assert len(assess['variable_metrics']) == 16
    remote_rows = []
    for n in (100,1000,10000):
        for case in ('direct','plain-tls','ai-tls'):
            subset = [t for t in remote if t['case'] == case and t['streams'] == n]
            cells = []
            for m in ('observed_ttft_ms','latency_ms'):
                a = [t['client'][m]['p99'] for t in subset]
                cv = st.stdev(a) / st.mean(a) * 100
                cells.append(fmt(st.median(a)) + ' (' + fmt(cv) + r'\%)' + (r'$^{*}$' if cv>5 else ''))
            remote_rows.append([NAMES[case],fmt(n,0),fmt(metric(remote,case,'observed_ttft_ms','p50',n)),
                                *cells,fmt(st.median(t['admitted_successes_per_sec'] for t in subset))])
    save_tab('streaming-remoto','lrrrrr',
             ['Caminho','Fluxos','TTFT p50 (ms)','TTFT p99 (ms, CV)','Conclusão p99 (ms, CV)','Completos/s'],remote_rows)

    gov=family('governance-')
    print('Governance cases:',sorted({t['case'] for t in gov}))
    govcases=sorted({t['case'] for t in gov if t['case']!='direct'})
    govlabels = {
        'L0-passthrough': 'L0 Encaminhamento',
        'L1-tls': 'L1 TLS',
        'L2-jwt': 'L2 JWT',
        'L3-ratelimit': 'L3 Limite de tokens',
    }
    save_tab('governanca','lrr',['Caminho','p50 (ms)','p99 (ms)'],
             [['Direto',fmt(metric(gov,'direct'),3),fmt(metric(gov,'direct','latency_ms','p99'),3)]] +
             [[govlabels.get(c, c),fmt(metric(gov,c),3),fmt(metric(gov,c,'latency_ms','p99'),3)] for c in govcases])
    guards=family('guards-')
    print('Guard cases:',sorted({t['case'] for t in guards}))
    # The labels encode the policy; preserve source labels if they ever change.
    guardlabels={'no-guard':'Sem verificação','serial':'Três em série','parallel':'Três em paralelo'}
    guardcases=['no-guard','serial','parallel']
    save_tab('guards','lrr',['Verificações','p50 (ms)','p99 (ms)'],
             [[guardlabels.get(c,c),fmt(metric(guards,c)),fmt(metric(guards,c,'latency_ms','p99'))] for c in guardcases])

    cons=family('consolidation-')
    rows=[]
    for case,label in [('composed','Composto'),('consolidated','Consolidado')]:
        subset=[t for t in cons if t['case']==case]
        stackmeans=[]
        for t in subset:
            rr=[r for name,r in t['resources'].items() if not name.endswith('-mock')]
            stackmeans.append((sum(r['cpu_percent_mean'] for r in rr),sum(r['memory_bytes_mean'] for r in rr)))
        rows.append([label,fmt(metric(cons,case),3),fmt(metric(cons,case,'latency_ms','p99'),3),
                     fmt(st.median(a[0] for a in stackmeans)),fmt(st.median(a[1] for a in stackmeans)/2**20,1)])
    save_tab('consolidacao','lrrrr',['Caminho','p50 (ms)','p99 (ms)',r'CPU (\%)','Memória (MiB)'],rows)

    churn=family('churn-')
    assert sum(t['client']['streams_ok'] for t in churn)==15840
    rows=[]
    for c in sorted({t['case'] for t in churn},key=lambda c:int(c.rsplit('-',1)[1])):
        sub=[t for t in churn if t['case']==c]
        w=sorted({t['churn']['written'] for t in sub})
        o=sorted({t['churn']['distinct_observed'] for t in sub})
        assert len(w)==len(o)==1
        rows.append([c.rsplit('-',1)[1],w[0],o[0],sum(t['client']['streams_failed'] for t in sub)])
    save_tab('churn','rrrr',['Taxa/min','Escritas','Observadas','Falhas'],rows)

    failure=family('failure-')
    print('Failure cases:',sorted({t['case'] for t in failure}))
    frows=[]
    for c in sorted({t['case'] for t in failure}):
        sub=[t for t in failure if t['case']==c]
        frows.append([c,sum(t['client']['streams_ok'] for t in sub),sum(t['client']['streams_failed'] for t in sub),
                      fmt(metric(failure,c,'latency_ms','p99')/1000,3)])
    (T/'falhas-todas.json').write_text(json.dumps(frows,indent=2))
    fault_conditions = {
        'none': 'Saudável',
        'status': 'HTTP 503',
        'latency': 'Atraso adicional',
        'truncate': 'Resposta truncada',
        'reset-before-headers': 'Conexão encerrada antes dos cabeçalhos',
        'reset': 'Conexão encerrada durante o fluxo',
        'slowloris': 'Entrega lenta',
    }
    fault_paths = ('direct', 'plain-tls', 'retry-breaker-tls')
    by_case = {row[0]: row for row in frows}
    fault_rows = []
    for condition, label in fault_conditions.items():
        paths = [by_case[f'{path}-{condition}'] for path in fault_paths]
        counts = {(completed, failed) for _, completed, failed, _ in paths}
        assert len(counts) == 1, f'Contagens diferentes entre caminhos: {condition}'
        completed, failed = counts.pop()
        fault_rows.append([label, fmt(completed, 0), fmt(failed, 0),
                           *[row[3] for row in paths]])
    assert len(by_case) == len(fault_conditions) * len(fault_paths)
    assert all(t['backend_attempts_per_client_request'] == 1.0 for t in failure)
    save_tab('falhas', 'lrrrrr',
             ['Condição do backend', 'Completos', 'Falhas',
              'p99 direto (s)', 'p99 TLS simples (s)', 'p99 TLS com políticas (s)'],
             fault_rows)

    soak=family('soak-')[0]
    assert soak['client']['streams_ok']==368726554
    assert soak['client']['streams_failed']==0
    assert soak['client']['duration_sec']==86400
    sp='results/soak-20261013-114943-858ef7/rep-1/plain-tls-soak-c10000/'
    windows=list(csv.DictReader(StringIO(z.read(sp+'windows.csv').decode())))
    rawres=list(csv.DictReader(StringIO(z.read(sp+'resources.csv').decode())))

plt.rcParams.update({'font.family':'DejaVu Sans','font.size':9,'axes.spines.top':False,
                     'axes.spines.right':False,'axes.labelsize':9,'legend.fontsize':8,
                     'pdf.fonttype':42,'ps.fonttype':42})
colors={'direct':'#333333','plain-tls':'#237a89','ai-tls':'#a34d20'}
markers={'direct':'o','plain-tls':'s','ai-tls':'^'}
fig,axs=plt.subplots(1,2,figsize=(7,2.6))
for ax,m,title in zip(axs,('observed_ttft_ms','latency_ms'),('TTFT p99','Conclusão p99')):
    for j,c in enumerate(('direct','plain-tls','ai-tls')):
        xs=[];ys=[];lo=[];hi=[]
        for n in (100,1000,10000):
            a=[t['client'][m]['p99']/1000 for t in remote if t['case']==c and t['streams']==n]
            xs.append(n*1.07**(j-1));med=st.median(a);ys.append(med);lo.append(med-min(a));hi.append(max(a)-med)
        ax.errorbar(xs,ys,yerr=[lo,hi],marker=markers[c],ms=4,color=colors[c],lw=1,
                    capsize=3,label=NAMES[c])
    ax.set_xscale('log');ax.set_xticks([100,1000,10000],['100','1.000','10.000'])
    ax.set_xlabel('Fluxos configurados');ax.set_ylabel('Segundos');ax.set_title(title,fontsize=10)
    ax.set_ylim(bottom=0);ax.grid(axis='y',alpha=.25)
axs[0].legend(loc='upper left',frameon=False)
fig.tight_layout(pad=.6,w_pad=1.8)
fig.savefig(F/'streaming-remoto.pdf',bbox_inches='tight');fig.savefig(F/'streaming-remoto.png',dpi=200,bbox_inches='tight')
plt.close(fig)

fig,axs=plt.subplots(1,2,figsize=(7,2.6))
xs=[float(r['elapsed_sec'])/3600 for r in windows]
ys=[float(r['ttft_p99_ms'])/1000 for r in windows]
axs[0].plot(xs,ys,color='#237a89',lw=.55)
axs[0].set_ylabel('TTFT p99 da janela (s)');axs[0].set_ylim(0,3)
axs[0].yaxis.set_major_formatter(FuncFormatter(lambda value, _: fmt(value, 1)))
start=soak['client']['admission_start_sec']
end=soak['client']['admission_end_sec']
rr=[r for r in rawres if r['container'].endswith('-gateway') and start<=float(r['sample_end_sec'])<=end]
def mem_gib(v):
    n,u=re.match(r'([\d.]+)([KMGT]?i?B)',v.split('/')[0].strip()).groups()
    return float(n)*{'B':1,'KiB':2**10,'MiB':2**20,'GiB':2**30,'TiB':2**40}[u]/2**30
axs[1].plot([(float(r['sample_end_sec'])-start)/3600 for r in rr],
            [mem_gib(r['mem_usage']) for r in rr],color='#a34d20',lw=.5)
axs[1].set_ylabel('Memória Docker do gateway (GiB)');axs[1].set_ylim(0,5)
for ax in axs:
    ax.set_xlabel('Tempo de admissão (h)');ax.set_xlim(0,24);ax.set_xticks([0,6,12,18,24]);ax.grid(axis='y',alpha=.25)
fig.tight_layout(pad=.6,w_pad=2)
fig.savefig(F/'soak-24h.pdf',bbox_inches='tight');fig.savefig(F/'soak-24h.png',dpi=200,bbox_inches='tight')
plt.close(fig)

# Hash each public data file, not the omitted original archives.
manifest={f.relative_to(ROOT).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
          for p in (P1,P2) for f in sorted(p.rglob('*')) if f.is_file()}
(T/'origem-dos-dados.json').write_text(json.dumps({'sha256':manifest,
 'fase1_campaign':'anthropic-20260911-125441','fase1_medicoes':100,
 'fase2_campaigns':list(trials),'fase2_medicoes':251,
 'streaming_remoto_completos':4498083,'soak_completos':368726554,
 'figuras':'medianas e mínimos/máximos entre repetições; séries originais no soak'},indent=2,ensure_ascii=False))
print('Verificação concluída: 100 medições comparativas; 251 de caracterização; nenhuma medição inválida nos arquivos avaliados.')
