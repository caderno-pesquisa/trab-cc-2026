# Procedimento de execução

## Verificação sem executar campanhas

Na raiz, com Python 3.10+, Go 1.23+ e Bash:

```bash
bash scripts/check-code.sh
python3 scripts/phase2.py streaming --dry-run
python3 scripts/phase2.py failure --dry-run
```

## Ambiente Linux dedicado

A reprodução numérica exige ambiente comparável ao histórico; um notebook/macOS
serve para leitura, análise dos dados e testes de código, não como substituto direto
da VM de medição. Tenha Docker/Compose, Fortio 1.75.2, Go, Python, OpenSSL, jq, curl,
lscpu, taskset, column e uv para os experimentos aplicáveis. Revise os scripts em
`provision/` antes de executá-los (alteram o ambiente Linux).

Para cada host, confirme `lscpu -e=CPU,CORE,SOCKET` e ajuste conjuntos de CPU sem
sobreposição entre núcleos físicos. A comparação histórica exige a SKU/região do
perfil e um único gateway ativo por vez. Uma alteração desses parâmetros é um novo
experimento, não a execução histórica.

Na raiz, carregue as configurações. Antes de rodar, forneça uma imagem imutável
compatível e autorizada (referência `nome@sha256:...`) e o arquivo de licença
obtido legitimamente para o produto. Não use valores fictícios em execução real.

```bash
set -a
. ./bench.env
. ./anthropic-4way.env
set +a
export TRAEFIK_IMAGE='SUBSTITUA_POR_REFERENCIA_AUTORIZADA'
export TRAEFIK_TOKEN_FILE="$HOME/.traefik-hub-token"
```

O arquivo de licença deve ser criado fora do checkout e acessível apenas ao
operador. O estudo empregou software de distribuição restrita; essa imagem e
credencial não são fornecidas. A configuração Anthropic requer suporte ao middleware
Messages API. Se uma imagem alternativa falhar nas sondagens, não altere o contrato
funcional para forçar comparabilidade.

## Etapa 1

Na VM compatível, com as imagens já disponíveis:
```bash
bash scripts/campaigns/campaign-anthropic-4way.sh
```

O script usa a configuração de quatro gateways e controle direto, 32 conexões,
500/900/1.000 req/s e taxa ilimitada, 5 repetições de 60 s. Para consultar a
implementação histórica da etapa 1, use `historico/fase1/`, com a mesma
configuração externa. Não execute scripts históricos da caracterização para
reproduzir a etapa 2.

## Etapa 2

A partir da raiz principal e com a referência autorizada exportada, faça primeiro
uma sondagem pequena:
```bash
bash scripts/campaigns/streaming.sh --reps 1 --duration 10 --warmup 2 --streams 4 --tokens 8 --ttft-ms 25 --cadence-ms 5
```

Os ensaios curtos históricos usam 5 repetições, 60 s de admissão, 10 s de aquecimento.
Os fluxos usam 64 tokens, TTFT nominal de 250 ms e cadência de 25 ms.
Governança/consolidação são unários a 100 req/s. Forneça referências imutáveis
autorizadas em REDIS_IMAGE (governança, quando necessário) e NGINX_IMAGE
(consolidação); versões substitutas são novas condições experimentais.

```bash
bash scripts/campaigns/streaming.sh --streams 32 100
bash scripts/campaigns/governance.sh --qps 100 --streams 32
bash scripts/campaigns/guards.sh --qps 100 --streams 32 --guard-ms 50
bash scripts/campaigns/consolidation.sh --qps 100 --streams 32
bash scripts/campaigns/churn.sh --streams 32 --churn-rates 0 10 100
bash scripts/campaigns/failure-modes.sh --streams 32 --duration 60
```

Para cliente remoto, use dois hosts Linux de arquitetura compatível, relógios
sincronizados, SSH/SCP e rede privada restrita ao gerador de carga. Defina
LOAD_HOST (usuário/host SSH) e GATEWAY_ADDRESS (endereço privado alcançável).
Os seguintes comandos são os parâmetros da campanha, não uma recomendação
de executar alta carga em qualquer infraestrutura.

```bash
bash scripts/campaigns/streaming.sh --load-host "$LOAD_HOST" --gateway-address "$GATEWAY_ADDRESS" --listen-address 0.0.0.0 --load-cpus 0-3 --streams 100 1000 10000
bash scripts/campaigns/soak.sh --load-host "$LOAD_HOST" --gateway-address "$GATEWAY_ADDRESS" --listen-address 0.0.0.0 --load-cpus 0-3 --streams 10000 --hours 24 --report-interval 60
```

Restrinja as portas de benchmark ao cliente remoto; não exponha serviços de
teste à Internet. Cada execução grava resultados em diretório local ignorado
pelo Git. Revise o conteúdo antes de compartilhar: a coleta de logs e diagnósticos
pode revelar dados do ambiente do operador. Código de saída 3 registra métricas
com variabilidade superior ao limiar, não uma falha de execução; o arquivo
assessment.json informa limitações. As políticas descritas no artigo não
demonstram ativação de retry/circuit breaker sem instrumentação correspondente.
