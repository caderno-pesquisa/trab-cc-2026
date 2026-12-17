# Artefato experimental — TCC 2026

Material complementar de um trabalho de conclusão de curso em Ciência da Computação.
O ambiente experimental avalia o desempenho e o comportamento de gateways de APIs para IA
com cargas sintéticas controladas. Este repositório é um artefato acadêmico independente,
não uma distribuição oficial dos produtos avaliados.

## Escopo

| Etapa | Experimentos | Condições | Medições |
|---|---|---:|---:|
| Comparação | Traefik Hub, agentgateway, Envoy AI Gateway, LiteLLM e controle direto | 20 | 100 |
| Caracterização | Streaming local/remoto, governança, verificações externas, consolidação, alterações, falhas e ensaio de 24 h | 51 | 251 |
| Total | | 71 | 351 |

Os resultados descrevem as cargas, topologias e configurações avaliadas; não constituem
um ranking geral dos produtos. O critério de repetibilidade do estudo foi CV ≤ 5% para
métricas aplicáveis; valores acima do limiar foram preservados. O ensaio contínuo é uma
única execução descritiva.

## Organização

- `configs/` e `scripts/`: configuração e automação das campanhas.
- `loadgen/` e `mock/`: gerador de carga e backend sintético em Go.
- `provision/`: preparação opcional de um ambiente Linux dedicado.
- `historico/fase1/`: cópia revisada do snapshot preservado durante a campanha comparativa.
- `evidencias/`: dados experimentais selecionados, revisados para publicação.
- [Procedimento de execução](docs/reproducao.md).
- [Rastreabilidade e limitações](PROVENANCE.md).
- [Origem e atribuições](NOTICE.md).

## Reproduzir a análise sem executar novos benchmarks

Na raiz deste repositório, com Python 3.10+:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-analysis.txt
python scripts/gerar_figuras_tabelas.py
```

O script lê os dados publicados e cria `tabelas/` e `figuras/`. Não executa
carga nem requer credenciais de produtos. As pastas geradas são ignoradas pelo Git.
O arquivo `tabelas/origem-dos-dados.json` registra hashes individuais das evidências públicas.

## Executar novos experimentos

Consulte [docs/reproducao.md](docs/reproducao.md). São necessárias duas coisas distintas:
um ambiente Linux adequado e acesso autorizado às imagens/credenciais dos produtos.
A imagem histórica de distribuição restrita não é fornecida aqui. Configurar outra imagem
pode permitir novos ensaios, mas não demonstra reprodução exata dos números históricos.

As credenciais usadas para acesso às imagens e licenças devem permanecer fora do repositório.
Os valores de autenticação presentes no backend sintético são fixtures descartáveis,
não credenciais de serviços reais. Não use essas configurações em produção.

## Licença e citação

Para atribuições, consulte [NOTICE.md](NOTICE.md) e [LICENSE](LICENSE).
Cite o trabalho acadêmico que acompanha este artefato e a versão (tag) consultada.
