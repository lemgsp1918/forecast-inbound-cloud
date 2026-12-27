# forecast-inbound-cloud

Capacity & Delivery Forecast (previsão de capacidade e de entregas) do Inbound Cloud: prevê quando cada Épico poderá ser
entregue, pelas horas restantes e pela capacidade do time. https://lemgsp1918.github.io/forecast-inbound-cloud/

```
Azure DevOps → rotina do Claude → dados.json (este repositório) → página
```

| Arquivo | Função |
|---|---|
| `index.html` | A página. Lê `dados.json` ao abrir e em "Atualizar base", e calcula o forecast. |
| `dados.json` | Épicos, calendário, ausências e feriados. Gerado; não edite à mão. |
| `tools/gerar_dados.py` | Converte as leituras do Azure DevOps em `dados.json`. Só usa a biblioteca padrão do Python 3.9+. |
| `tools/forecast.json` | Time, atividades que contam na capacidade, feriados e quantidade de sprints projetadas. |

## Regras

- Horas das Tasks: Remaining Work das Tasks e Bugs abertos abaixo do Épico; sem Remaining Work, a Original Estimate.
- Macro: Macro Back + Macro Front do Épico, menos as horas já feitas. O campo Estimativa Macro é a de ABAP: aparece à parte e
  não consome a capacidade.
- Horas do Épico: tudo com horas, valem as Tasks (confiança Alta); parte com horas, o maior entre Macro e Tasks (Média);
  nenhuma Task com horas, a Macro (Baixa); parte com horas e sem Macro, as Tasks, com alerta (Baixa). Sem nada, sem data.
- Prioridade: Ordem de Planejamento do Épico; os que não têm vêm depois, na ordem do board.
- Capacidade: horas por dia da Capacity de cada sprint, no Azure DevOps. Sprint sem Capacity repete a última cadastrada.
- Depois da última sprint cadastrada, o calendário segue com sprints projetadas no mesmo ritmo de duas semanas.
- Previsão conservadora: mesma conta, com a capacidade reduzida ao ritmo das duas sprints mais fracas entre as cinco últimas
  encerradas (horas feitas em todas as Tasks e Bugs do time ÷ capacidade). Parâmetros em `tools/forecast.json`.
- O que mudou: compara com a leitura de sete dias antes (ou a mais antiga), tirada do histórico do git deste repositório pelo
  gerador e gravada em `anterior`. A página separa o efeito do calendário, da fila e das horas. Sem histórico, a aba avisa.
- Horas em Épicos: parte das horas feitas nessas cinco sprints em Tasks e Bugs abaixo de Épicos. Só informativo, não entra
  nas datas.
- Férias: "Days off" da Capacity. Descontam as horas da própria pessoa e são publicadas só como horas, sem nomes.
- O repositório é público: só os Épicos são publicados. E-mails são removidos, e termos a esconder vão em `ocultar`, no
  `entrada.json` (formato no início de `tools/gerar_dados.py`).
- Para testar no computador: `python -m http.server` e abra `http://localhost:8000`.
