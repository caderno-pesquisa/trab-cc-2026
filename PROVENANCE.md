# Rastreabilidade e limites da reprodução

## Versões

- Etapa comparativa: campanha `anthropic-20260911-125441`, 11 de setembro de 2026.
  Foram preservados quatro snapshots dos arquivos de execução (69 arquivos em cada),
  com conteúdo correspondente entre os quatro. A árvore de trabalho de origem tinha
  alterações locais em relação ao commit registrado. Não se afirma que um checkout do
  commit original, isoladamente, reproduz esses arquivos.
- Etapa de caracterização: oito campanhas realizadas de 29 de setembro a 14 de outubro
  de 2026. A versão principal do código publicado deriva do snapshot de 14 de outubro.
  Os arquivos arquivados integralmente para cada execução de caracterização não estavam
  no pacote de evidências disponível; a igualdade binária do código em todas as
  execuções não foi estabelecida.
- O diretório `historico/fase1/` contém uma adaptação do snapshot de execução da
  comparação, não um segundo conjunto de resultados nem uma cópia integral do
  repositório Git de origem. Scripts antigos para outros experimentos são históricos,
  não parte do protocolo final de caracterização.

## Dados publicados

Os dados derivam das campanhas preservadas para a análise acadêmica, mas não são
cópias byte a byte dos arquivos de evidência privados. Foram incluídos arquivos de
medição, tabelas de resumo e séries de interesse científico para regenerar a análise.
Foram excluídos logs integrais, requisições/cabeçalhos, chaves, credenciais, imagens de
distribuição restrita, detalhes de acesso, identificadores de máquinas e contêineres,
informações de conta/infraestrutura e metadados operacionais que não são necessários
para a análise. O arquivo original de proveniência foi substituído por uma descrição
dos fatos verificáveis. Os nomes de papéis dos contêineres foram preservados com
identificadores genéricos; os tempos absolutos da segunda etapa foram convertidos
para tempos relativos à admissão. Mensagens de erro de transporte que continham
endereços/portas foram agrupadas por categoria, preservando suas contagens.

A composição dos conjuntos é descrita em [evidencias/README.md](evidencias/README.md).
Os números de medições, percentis, contagens de falhas, vazões, métricas agregadas
de recursos e série temporal do ensaio de 24 horas foram preservados. Os arquivos
`tabelas/origem-dos-dados.json` gerados pelo script identificam os hashes dos
arquivos disponibilizados nesta publicação, não os hashes dos arquivos privados.

## Adaptações do código

- Inclusão apenas de código, configuração e documentação apropriada à distribuição
  acadêmica; exclusão de documentos de trabalho internos e resultados preliminares.
- Módulos Go da versão principal usam o namespace do repositório acadêmico.
- As configurações não fixam a imagem de distribuição restrita. O operador deve
  informar uma referência imutável para uma imagem compatível e autorizada.
- Os perfis e a documentação foram esclarecidos; a versão de composição não usa
  uma imagem comercial real como fallback silencioso.
- A coleta de proveniência foi adaptada para não registrar hostname/identificador
  de VM por padrão. Diagnóstico de falha de inicialização restringe o docker inspect.
  Mesmo assim, relatórios novos exigem revisão antes de divulgação.
- O script da análise foi adaptado para ler a seleção pública de arquivos e os
  tempos relativos. O algoritmo de cálculo dos percentis agregados, CV e demais
  métricas e as cinco repetições por condição curta foram preservados.

## Limites

A análise não requer credenciais e é reproduzível com os dados públicos. Uma nova
execução exige acesso autorizado às imagens, licenças, infraestrutura comparável e
validação funcional. As mudanças da publicação e a omissão de metadados impedem
afirmar identidade completa com o ambiente histórico. A validação operacional e
o critério interno de repetibilidade não constituem certificação científica externa.

O ambiente comparativo utilizou 16 CPUs lógicas, com conjuntos 0–3 (cliente), 4–11
(gateway) e 12–15 (backend), respeitando os irmãos SMT. O modelo de VM e os parâmetros
não identificadores de infraestrutura encontram-se na configuração e no artigo.
A versão histórica exata de acesso restrito não é distribuída.
