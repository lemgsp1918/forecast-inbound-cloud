#!/usr/bin/env python3
"""Gera o dados.json do Forecast do Inbound Cloud a partir de leituras do Azure DevOps.

Uso: python tools/gerar_dados.py entrada.json [--dados dados.json] [--saida dados.json]

As horas de cada Épico são as horas restantes das Tasks e Bugs abertos abaixo dele. Enquanto houver algo sem horas, vale a
Estimativa Macro (Back + Front) menos as horas feitas, se for maior. Só os Épicos são publicados:
Features, PBIs e Tasks entram apenas nos totais. O cálculo do forecast é feito pela página. Nada é gravado se alguma
validação falhar.

entrada.json (caminhos relativos à pasta do próprio entrada.json):
{
  "agora": "2026-12-22T20:10:00-03:00",
  "arvore": "arvore.txt",                  saída bruta de wit_query wiql (Épicos e tudo abaixo deles)
  "itens": ["lote1.txt", ...],             saídas brutas de wit_work_item get_batch; IDs repetidos entre lotes são aceitos
  "iteracoes": "iteracoes.txt",            JSON de work list_team_iterations, a partir de inicio_calendario
  "capacidades": {"<id da sprint>": "cap1.txt"},  saídas brutas de work get_team_capacity; sprint sem capacity fica de fora
  "horas_por_sprint": {"<nome da sprint>": 57},  horas feitas pelo time nas últimas sprints encerradas (opcional)
  "horas_em_epicos": {"<nome da sprint>": 33},  parte dessas horas em Tasks e Bugs abaixo de Épicos (opcional)
  "ocultar": ["Nome de cliente"]           termos trocados por [cliente] nos textos (opcional)
}
"""
import argparse
import json
import os
import re
import subprocess
import sys
import unicodedata
from datetime import date, datetime, timedelta, timezone

BRT = timezone(timedelta(hours=-3))
PASTA = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(PASTA, "forecast.json"), encoding="utf-8"))
FERIADOS = {date.fromisoformat(d) for d in CFG["feriados"]}
AGENDA, COMUM = "Microsoft.VSTS.Scheduling.", "Microsoft.VSTS.Common."
TAREFAS = {"Task", "Bug"}
FECHADOS = {"concluido", "concluida", "done", "closed", "removed", "removido", "reprovado"}
COLUNAS = ["ID", "Work Item Type", "Title", "State", "Ordem de Planejamento", "Fonte da ordem", "Horas", "Fonte das horas",
           "Horas das Tasks", "Horas feitas", "Macro Back", "Macro Front", "Macro ABAP", "Tasks abertas", "Tasks sem horas",
           "Itens sem Tasks", "Start Date", "Decisão Produto",
           "Impedimento", "Motivo do Impedimento", "Closed Date"]
COLUNAS_ANTERIOR = ["ID", "Work Item Type", "Title", "State", "Ordem de Planejamento", "Fonte da ordem", "Horas", "Start Date",
                    "Decisão Produto"]
FONTES = ("Tasks", "Macro e Tasks", "Tasks incompletas", "Estimativa Macro")
ORIGENS = ("Azure DevOps", "Datas do Azure DevOps, última Capacity", "Sprint projetada")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


class Erro(Exception):
    pass


def norm(s):
    s = unicodedata.normalize("NFD", str(s or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", s).strip()


def ler_json(caminho, abre):
    """Lê a saída bruta de uma ferramenta MCP, ignorando as linhas de aviso antes e depois do JSON."""
    texto = open(caminho, encoding="utf-8").read()
    if re.match(r'\s*\[\s*\{\s*"type":\s*"text"', texto):  # na nuvem a saída vem embrulhada em blocos de texto
        texto = "\n".join(p.get("text", "") for p in json.loads(texto))
    m = re.search("^" + re.escape(abre), texto, re.M)
    if not m:
        raise Erro(f"{caminho}: formato inesperado")
    return json.JSONDecoder().raw_decode(texto[m.start():])[0]


def data_br(iso):
    """Data no fuso de São Paulo, como aparece na tela do Azure DevOps."""
    if not iso:
        return ""
    return datetime.fromisoformat(re.sub(r"\.\d+", "", iso).replace("Z", "+00:00")).astimezone(BRT).strftime("%d/%m/%Y")


def dia(iso):
    return date.fromisoformat(iso[:10])


def semana(ini, fim):
    """Dias de segunda a sexta, inclusive feriados."""
    return [d for d in (ini + timedelta(days=n) for n in range((fim - ini).days + 1)) if d.weekday() < 5]


def ocultador(termos):
    termos = sorted({t for t in termos if t}, key=len, reverse=True)
    if not termos:
        return lambda s: s
    padrao = re.compile(r"(?<![^\W_])(?:" + "|".join(re.escape(t) for t in termos) + r")(?![^\W_])", re.I)
    return lambda s: padrao.sub("[cliente]", s)


def numero(v):
    """Número maior que zero, ou None."""
    try:
        n = float(str(v).replace(",", "."))
    except ValueError:
        return None
    return n if n > 0 else None


def arvore(bruto):
    """{id: id do pai}; Épico tem pai None."""
    return {r["target"]["id"]: (r.get("source") or {}).get("id") for r in bruto["workItemRelations"]}


def horas_do_epico(descendentes, itens, filhos):
    """Horas das Tasks e Bugs abertos, horas já feitas e o que ainda falta estimar."""
    r = {"restantes": 0, "feitas": 0, "tasks": 0, "tasks_sem_horas": 0, "itens_sem_tasks": 0}
    for i in descendentes:
        f = itens[i]
        aberto = norm(f["System.State"]) not in FECHADOS
        if f["System.WorkItemType"] in TAREFAS:
            feitas, resta, estimativa = (f.get(AGENDA + c) for c in ("CompletedWork", "RemainingWork", "OriginalEstimate"))
            r["feitas"] += feitas or 0
            if not aberto:
                continue
            r["tasks"] += 1
            r["restantes"] += (estimativa if resta is None else resta) or 0  # sem apontamento, vale a estimativa
            r["tasks_sem_horas"] += not (feitas or resta or estimativa)
        elif aberto and not filhos.get(i):  # PBI ou Feature ainda não detalhado
            r["itens_sem_tasks"] += 1
    return r


def horas_do_forecast(h, macro):
    """(horas restantes ou None, fonte). A Estimativa Macro só deixa de valer quando tudo abaixo do Épico tem horas."""
    completo = not h["tasks_sem_horas"] and not h["itens_sem_tasks"]
    tem_horas = h["tasks"] > h["tasks_sem_horas"]
    if completo and (tem_horas or h["feitas"]):
        return h["restantes"], FONTES[0]
    saldo = macro - h["feitas"] if macro else 0
    horas = max(h["restantes"], saldo)
    if horas <= 0:  # ainda há trabalho, mas nenhuma hora para prever
        return None, ""
    return horas, FONTES[3] if not tem_horas else FONTES[1] if macro else FONTES[2]


def epicos(pais, itens, ocultar):
    limpar = ocultador(ocultar)
    filhos = {}
    for i, p in pais.items():
        filhos.setdefault(p, []).append(i)

    def descendentes(i):
        for c in filhos.get(i, []):
            yield c
            yield from descendentes(c)

    abertos, linhas = [], {}
    for e in filhos[None]:
        f = itens[e]
        h = horas_do_epico(list(descendentes(e)), itens, filhos)
        back, front, abap = (numero(f.get(c)) for c in ("Custom.MacroBack", "Custom.MacroFront", "Custom.EstimativaMacro"))
        macro = (back or 0) + (front or 0)
        horas, fonte = horas_do_forecast(h, macro)
        num = lambda v: f"{round(v, 2):g}" if v else ""
        texto = lambda c: EMAIL.sub("[e-mail]", limpar(re.sub(r"\s+", " ", str(f.get(c) or "")).strip()))
        linhas[e] = {
            "ID": str(e), "Work Item Type": "Epic", "Title": texto("System.Title"), "State": f["System.State"],
            "Ordem de Planejamento": "", "Fonte da ordem": "", "Horas": "" if horas is None else f"{round(horas, 2):g}", "Fonte das horas": fonte,
            "Horas das Tasks": f"{round(h['restantes'], 2):g}", "Horas feitas": f"{round(h['feitas'], 2):g}",
            "Macro Back": num(back), "Macro Front": num(front), "Macro ABAP": num(abap),
            "Tasks abertas": str(h["tasks"]), "Tasks sem horas": str(h["tasks_sem_horas"]),
            "Itens sem Tasks": str(h["itens_sem_tasks"]), "Start Date": data_br(f.get(AGENDA + "StartDate")),
            "Decisão Produto": texto("Custom.d9cae60e-f507-4ff7-bb70-429dcf2e6b5d"),
            "Impedimento": "1" if f.get("Custom.Impedimento") else "0",
            "Motivo do Impedimento": texto("Custom.MotivodoImpediento"), "Closed Date": data_br(f.get(COMUM + "ClosedDate"))}
        if norm(f["System.State"]) not in FECHADOS:
            ordem, posicao = numero(f.get("Custom.OrdemdePlanejamento")), f.get(COMUM + "BacklogPriority")
            abertos.append((ordem is None, ordem or 0, posicao is None, posicao or 0, e))
    # Ordem de Planejamento primeiro; sem ela, a posição no board (sem posição vai para o fim, como no Azure DevOps)
    for n, (sem_ordem, *_, e) in enumerate(sorted(abertos), 1):
        linhas[e]["Ordem de Planejamento"] = str(n)
        linhas[e]["Fonte da ordem"] = "Posição no board" if sem_ordem else "Ordem de Planejamento"
    return [linhas[e] for e in sorted(linhas)]


def ler_capacity(bruto, ignoradas):
    """Horas por dia de cada pessoa que desenvolve. Atividade em branco conta."""
    contam = {norm(a) for a in CFG["atividades"]} | {""}
    pessoas = []
    for p in bruto["teamMembers"]:
        horas = 0
        for a in p.get("activities") or []:
            if norm(a.get("name")) in contam:
                horas += a.get("capacityPerDay") or 0
            elif a.get("capacityPerDay"):
                ignoradas.add(a["name"])
        if horas:
            pessoas.append((horas, p.get("daysOff") or []))
    return pessoas


def calendario(iteracoes, capacidades, antes, hoje):
    """Sprints do Azure DevOps e, depois da última, sprints projetadas no mesmo ritmo."""
    ignoradas, sem_capacity, linhas, folgas = set(), [], [], {}
    trimestre = lambda d: d.year * 4 + (d.month - 1) // 3
    faixa = lambda d: ("Agora", "Próximo", "Futuro")[min(2, max(0, trimestre(d) - trimestre(hoje)))]

    def linha(nome, ini, fim, por_dia, origem):
        # a página divide o total pelos dias de semana e tira os feriados: o total vai com eles
        linhas.append({"Sprint": nome, "Data início": ini.strftime("%d/%m/%Y"), "Data fim": fim.strftime("%d/%m/%Y"),
                       "Roadmap": faixa(ini), "Capacidade (h)": f"{round(por_dia * len(semana(ini, fim)), 4):g}",
                       "Horas por dia": f"{round(por_dia, 4):g}", "Origem": origem})

    ado = []
    for s in iteracoes:
        at = s.get("attributes") or {}
        if at.get("startDate") and at.get("finishDate") and at["startDate"][:10] >= CFG["inicio_calendario"]:
            ado.append((dia(at["startDate"]), dia(at["finishDate"]), s["name"].strip(), s["id"]))
    ado.sort()
    if not ado:
        raise Erro("nenhuma sprint com datas no Azure DevOps")
    # leitura anterior: serve para sprints já encerradas, que a rotina não relê
    velhas = {s["Sprint"]: float(s["Horas por dia"]) for s in (antes or {}).get("calendario", []) if s["Origem"] == ORIGENS[0]}
    ultima = CFG["horas_por_dia_reserva"]
    for ini, fim, nome, sid in ado:
        pessoas = ler_capacity(capacidades[sid], ignoradas) if sid in capacidades else []
        por_dia, origem = sum(h for h, _ in pessoas), ORIGENS[0]
        if not pessoas and fim < hoje and nome in velhas:
            por_dia = velhas[nome]
        if por_dia:
            ultima = por_dia
        else:
            por_dia, origem = ultima, ORIGENS[1]
            if fim >= hoje:
                sem_capacity.append(nome)
        linha(nome, ini, fim, por_dia, origem)
        for horas, periodos in pessoas:
            for d in {d for o in periodos for d in semana(dia(o["start"]), dia(o["end"]))}:
                if ini <= d <= fim and d not in FERIADOS:
                    folgas[d] = folgas.get(d, 0) + horas
    ini, fim = ado[-1][:2]
    for _ in range(CFG["sprints_projetadas"]):
        ini, fim = ini + timedelta(days=14), fim + timedelta(days=14)
        linha(f"Projetada {ini:%d/%m/%y}", ini, fim, ultima, ORIGENS[2])
    return linhas, folgas, sem_capacity, sorted(ignoradas)


def ritmo(horas_por_sprint, cal, em_epicos=None):
    """Parte da capacidade que o time realizou nas sprints encerradas mais fracas; dá a previsão conservadora."""
    capacidade = {s["Sprint"]: float(s["Capacidade (h)"]) for s in cal}
    sprints = [{"Sprint": n, "Horas": round(h, 2), "Capacidade": capacidade[n]} for n, h in horas_por_sprint.items() if n in capacidade]
    fracas = sorted(sprints, key=lambda s: s["Horas"] / s["Capacidade"])[:CFG["sprints_mais_fracas"]]
    fator = sum(s["Horas"] for s in fracas) / sum(s["Capacidade"] for s in fracas) if fracas else 0
    if not fator:
        return None  # sem histórico, a página mostra só a previsão normal
    r = {"fator": min(1, round(fator, 4)), "sprints": sprints, "mais_fracas": [s["Sprint"] for s in fracas]}
    if em_epicos is not None:  # só informativo: não entra no cálculo das datas
        for s in sprints:
            s["Horas em Épicos"] = round(em_epicos.get(s["Sprint"], 0), 2)
        r["em_epicos"] = round(sum(s["Horas em Épicos"] for s in sprints) / sum(s["Horas"] for s in sprints), 4)
    return r


def ausencias(folgas):
    """Horas ausentes por dia, em períodos, sem identificar pessoas."""
    linhas = []
    for d in sorted(folgas):
        ult = linhas[-1] if linhas else None
        if ult and ult["Horas"] == folgas[d] and not [x for x in semana(date.fromisoformat(ult["Fim"]), d)[1:-1] if x not in FERIADOS]:
            ult["Fim"] = d.isoformat()
        else:
            linhas.append({"Início": d.isoformat(), "Fim": d.isoformat(), "Horas": folgas[d]})
    return linhas


def data_pt(s):
    return datetime.strptime(s, "%d/%m/%Y").date()


def leitura_anterior(agora, dias=7):
    """Última leitura publicada com pelo menos `dias` dias; sem ela, a última do dia mais antigo. None sem histórico."""
    def git(*args):
        return subprocess.run(["git", "-C", os.path.dirname(PASTA), *args], capture_output=True, text=True, encoding="utf-8",
                              timeout=30, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    try:
        achada, limite = None, agora.date() - timedelta(days=dias)
        for commit in git("log", "--format=%H", "--", "dados.json").split():
            d = json.loads(git("show", f"{commit}:dados.json"))
            dia = datetime.fromisoformat(d["atualizado_em"]).astimezone(BRT).date()
            if dia < agora.date() and (achada is None or dia < achada[0]):
                achada = (dia, d)
            if dia <= limite:
                break
        if not achada:
            return None
        dia, d = achada
        return {
            "atualizado_em": d["atualizado_em"],
            "demandas": [{c: x.get(c, "") for c in COLUNAS_ANTERIOR} for x in d["demandas"]],
            "calendario": [{c: s[c] for c in ("Sprint", "Data início", "Data fim", "Capacidade (h)")}
                           for s in d["calendario"] if data_pt(s["Data fim"]) >= dia],
            "ausencias": d["ausencias"],
            "feriados": d["feriados"],
        }
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as e:
        print(f"AVISO: sem comparação com a semana anterior: {type(e).__name__}", file=sys.stderr)
        return None


def validar(novo, antes=None):
    """Usada aqui e pela tarefa que publica no GitHub."""
    if EMAIL.search(json.dumps(novo, ensure_ascii=False)):
        raise Erro("há e-mail em dados.json")
    quando = datetime.fromisoformat(novo["atualizado_em"])
    ds, cal = novo["demandas"], novo["calendario"]
    if not ds or any(set(d) != set(COLUNAS) or d["Work Item Type"] != "Epic" for d in ds):
        raise Erro("Épicos vazios ou com colunas diferentes do esperado")
    if len({d["ID"] for d in ds}) != len(ds):
        raise Erro("Épico repetido")
    fim_anterior, nomes = None, set()
    for s in cal:
        ini, fim = data_pt(s["Data início"]), data_pt(s["Data fim"])
        if fim < ini or s["Sprint"] in nomes or (fim_anterior and ini <= fim_anterior):
            raise Erro(f"calendário: sprint repetida, inválida ou sobreposta: {s['Sprint']}")
        if s["Origem"] not in ORIGENS or not 0 < float(s["Capacidade (h)"]) < 2000 or not semana(ini, fim):
            raise Erro(f"calendário: capacidade ou origem inesperada em {s['Sprint']}")
        fim_anterior = fim
        nomes.add(s["Sprint"])
    if not cal or fim_anterior < quando.date():
        raise Erro("o calendário não cobre a data de hoje")
    for a in novo["ausencias"]:
        if set(a) != {"Início", "Fim", "Horas"} or not a["Horas"] > 0:
            raise Erro("ausência em formato inesperado")
    if novo.get("ritmo") and not 0 < novo["ritmo"]["fator"] <= 1:
        raise Erro("ritmo das sprints fora do esperado")
    if novo.get("ritmo") and not 0 <= novo["ritmo"].get("em_epicos", 0) <= 1:
        raise Erro("horas em Épicos fora do esperado")
    ant = novo.get("anterior")
    if ant and (not ant["demandas"] or not ant["calendario"] or datetime.fromisoformat(ant["atualizado_em"]) >= quando):
        raise Erro("leitura anterior fora do esperado")
    if antes and len(ds) < 0.7 * len(antes["demandas"]):
        raise Erro(f"só {len(ds)} Épicos; antes eram {len(antes['demandas'])}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("entrada")
    ap.add_argument("--dados", default=os.path.join(PASTA, "..", "dados.json"))
    ap.add_argument("--saida")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    ent = json.load(open(a.entrada, encoding="utf-8"))
    base = os.path.dirname(os.path.abspath(a.entrada))
    antes = json.load(open(a.dados, encoding="utf-8")) if os.path.exists(a.dados) else None
    agora = datetime.fromisoformat(ent["agora"]).astimezone(BRT)

    pais, itens = arvore(ler_json(os.path.join(base, ent["arvore"]), "{")), {}
    for n in ent["itens"]:
        itens.update({w["id"]: w["fields"] for w in ler_json(os.path.join(base, n), "[")})
    if set(itens) != set(pais):
        raise Erro(f"IDs que faltam ou sobram nos lotes: {sorted(set(itens) ^ set(pais))[:20]}")
    for i, p in pais.items():
        if (p is None) != (itens[i]["System.WorkItemType"] == "Epic") or (p and itens[i].get("System.Parent") != p):
            raise Erro(f"hierarquia inesperada no item {i}")

    iteracoes = ler_json(os.path.join(base, ent["iteracoes"]), "[")
    capacidades = {k: ler_json(os.path.join(base, n), "{") for k, n in ent["capacidades"].items()}
    if set(capacidades) - {s["id"] for s in iteracoes}:
        raise Erro("há capacity de sprint que não está em iteracoes")
    cal, folgas, sem_capacity, ignoradas = calendario(iteracoes, capacidades, antes, agora.date())
    novo = {
        "atualizado_em": agora.isoformat(timespec="seconds"),
        "demandas": epicos(pais, itens, ent.get("ocultar", [])),
        "calendario": cal,
        "ausencias": ausencias(folgas),
        "feriados": CFG["feriados"],
        "ritmo": ritmo(ent.get("horas_por_sprint", {}), cal, ent.get("horas_em_epicos")),
    }
    novo["anterior"] = leitura_anterior(agora)
    validar(novo, antes)
    saida = a.saida or a.dados
    with open(saida + ".tmp", "w", encoding="utf-8", newline="\n") as f:
        json.dump(novo, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(saida + ".tmp", saida)

    velhos = {d["ID"]: d for d in antes["demandas"]} if antes else {}
    abertos = sorted((d for d in novo["demandas"] if d["Ordem de Planejamento"]), key=lambda d: int(d["Ordem de Planejamento"]))
    mudou = lambda c: {d["ID"]: [velhos[d["ID"]][c], d[c]] for d in novo["demandas"] if d["ID"] in velhos and velhos[d["ID"]][c] != d[c]}
    ids = {d["ID"] for d in novo["demandas"]}
    print(json.dumps({
        "atualizado_em": novo["atualizado_em"], "epicos": len(ids), "itens_lidos": len(itens),
        "novos": sorted(ids - set(velhos), key=int) if antes else "primeira execução",
        "sairam": sorted(set(velhos) - ids, key=int),
        "mudaram_de_estado": mudou("State"), "mudaram_as_horas": mudou("Horas"),
        "na_fila": [f"{d['Ordem de Planejamento']}. #{d['ID']} {d['Horas'] or 'sem'} h ({d['Fonte das horas'] or 'sem fonte'}; {d['Tasks sem horas']} de {d['Tasks abertas']} Tasks sem horas)" for d in abertos],
        "sem_horas": [d["ID"] for d in abertos if not d["Horas"]],
        "sprints_sem_capacity": sem_capacity, "atividades_ignoradas": ignoradas,
        "ultima_sprint_do_azure": [s["Sprint"] for s in cal if s["Origem"] != ORIGENS[2]][-1],
        "ausencias": novo["ausencias"], "ritmo": novo["ritmo"],
        "comparado_com": novo["anterior"] and novo["anterior"]["atualizado_em"]}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    try:
        main()
    except Erro as e:
        sys.exit(f"ERRO: {e}")
