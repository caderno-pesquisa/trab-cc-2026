# Evidências experimentais

- `fase1/`: quatro condições de taxa (500, 900, 1.000 e sem limite), 5 caminhos,
  5 repetições, totalizando 100 medições. Preserva `trials.csv`, os resumos de
  desempenho e recursos, a paridade semântica, as decisões de validade/variabilidade,
  as medidas por repetição e histogramas numéricos do Fortio selecionados.
- `fase2/`: oito campanhas, 251 medições; parâmetros experimentais, resultados
  individuais, resumos, avaliações e série de memória/latência do ensaio contínuo.
  Identificadores operacionais foram removidos; tempos de amostragem no ensaio
  contínuo são relativos ao início da admissão, não timestamps Unix.

Os arquivos públicos foram selecionados de evidências preservadas para o artigo;
não são os diretórios brutos completos. Não incluem logs integrais, configurações
de acesso, requisições, cabeçalhos, arquivos de licenciamento nem identificadores
de máquinas. As medições originais e o significado de cada métrica foram mantidos.
Veja [PROVENANCE.md](../PROVENANCE.md).
