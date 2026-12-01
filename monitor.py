import sys
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import comum as c
import requests    

CICLO_HORAS = 6
LOTE = 50
ESPERA_SEM_PAGINAS = 600
MAX_TENTATIVAS_ALERTA = 5
FUSO = ZoneInfo("America/Sao_Paulo")
NUNCA = datetime.min.replace(tzinfo=timezone.utc)


def cartao(doc):
    data = doc.get("data_modificacao")
    fatos = {
        "Página": doc.get("titulo") or "—",
        "Page ID": doc["page_id"],
        "Versão anterior": str(doc.get("versao_anterior") or "—"),
        "Nova versão": str(doc["versao"]),
        "Autor": doc.get("autor") or "—",
        "Alteração": data.astimezone(FUSO).strftime("%d/%m/%Y %H:%M") if data else "—",
    }
    return {"type": "message", "attachments": [{
        "contentType": "application/vnd.microsoft.card.adaptive",
        "contentUrl": None,
        "content": {
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "type": "AdaptiveCard",
            "version": "1.4",
            "body": [
                {"type": "TextBlock", "text": "Confluence Automation", "size": "Small", "isSubtle": True},
                {"type": "TextBlock", "text": "Modificação detectada", "size": "Large", "weight": "Bolder"},
                {"type": "TextBlock", "text": "Uma página monitorada do Confluence possui uma nova versão.",
                 "wrap": True},
                {"type": "FactSet", "facts": [{"title": titulo, "value": valor} for titulo, valor in fatos.items()]},
            ],
            "actions": [{"type": "Action.OpenUrl", "title": "Acessar página no Confluence", "url": doc["url"]}],
        },
    }]}


def enviar_alertas(webhook):
    enviados = 0
    pendentes = c.col["manutencao"].find({
        "alerta.status": {"$in": ["pendente", "falha"]},
        "alerta.tentativas": {"$lt": MAX_TENTATIVAS_ALERTA},
    }).sort("detectado_em", 1)
    for doc in pendentes:
        try:
            resp = requests.post(webhook, json=cartao(doc), timeout=c.TIMEOUT)
            erro = None if resp.status_code < 300 else f"HTTP {resp.status_code}: {resp.text[:200]}"
        except requests.RequestException as exc:
            erro = f"falha de conexão com o Teams ({type(exc).__name__})"
        c.col["manutencao"].update_one({"_id": doc["_id"]}, {
            "$set": {"alerta.status": "falha" if erro else "enviado", "alerta.erro": erro,
                     "alerta.em": datetime.now(timezone.utc)},
            "$inc": {"alerta.tentativas": 1},
        })
        dados = {"page_id": doc["page_id"], "versao": doc["versao"], "erro": erro}
        if erro:
            c.log.warning("Alerta de %s v%s não entregue: %s", doc["page_id"], doc["versao"], erro,
                          extra={"dados": dados})
        else:
            c.log.info("Alerta de %s v%s entregue ao Teams", doc["page_id"], doc["versao"], extra={"dados": dados})
            enviados += 1
        time.sleep(1)
    return enviados


def main():
    valores = c.iniciar("monitor")
    webhook = (valores.get("TEAMS_WEBHOOK_URL") or "").strip()
    if not webhook:
        c.log.warning("TEAMS_WEBHOOK_URL não definido no .env: os alertas ficam pendentes no MongoDB")
    resumo = dict.fromkeys(("ciclos", "verificadas", "alteradas", "alertas", "erros"), 0)
    motivo = None
    try:
        while True:
            resumo["ciclos"] += 1
            c.execucao["ciclo"] = resumo["ciclos"]
            inicio = time.monotonic()
            verificadas_em = {grupo["_id"]: grupo["em"] for grupo in c.col["manutencao"].aggregate(
                [{"$group": {"_id": "$page_id", "em": {"$max": "$verificado_em"}}}])}
            ids = sorted(c.col["paginas"].distinct("page_id", {"permitido": {"$ne": False}}),
                         key=lambda pid: verificadas_em.get(pid) or NUNCA)
            lotes = [ids[i:i + LOTE] for i in range(0, len(ids), LOTE)]
            intervalo = CICLO_HORAS * 3600 / max(1, len(lotes))
            ciclo = dict.fromkeys(("verificadas", "alteradas", "alertas", "erros"), 0)
            c.log.info("Ciclo %s: %s páginas em %s lotes, 1 lote a cada %.1f min",
                       resumo["ciclos"], len(ids), len(lotes), intervalo / 60)
            if webhook:
                ciclo["alertas"] += enviar_alertas(webhook)

            for indice, lote in enumerate(lotes):
                time.sleep(max(0.0, inicio + indice * intervalo - time.monotonic()))
                for pid in lote:
                    info, erro = c.tentar(c.ler_pagina, pid)
                    if erro:
                        c.log.warning("Página %s não verificada: %s", pid, erro[1])
                        ciclo["erros"] += 1
                        continue
                    ciclo["verificadas"] += 1
                    novo = c.registrar_versao(info, "monitor")
                    ciclo["alteradas"] += bool(novo and novo["versao_anterior"] is not None)
                if webhook:
                    ciclo["alertas"] += enviar_alertas(webhook)
                c.log.info("Lote %s/%s concluído: %s verificadas, %s alteradas, %s erros",
                           indice + 1, len(lotes), ciclo["verificadas"], ciclo["alteradas"], ciclo["erros"])

            for chave, valor in ciclo.items():
                resumo[chave] += valor
            espera = inicio + (CICLO_HORAS * 3600 if ids else ESPERA_SEM_PAGINAS) - time.monotonic()
            c.log.info("Ciclo %s encerrado; próximo em %.0f min", resumo["ciclos"], max(0.0, espera) / 60,
                       extra={"dados": ciclo})
            time.sleep(max(0.0, espera))
    except RuntimeError as exc:
        if len(exc.args) != 2:
            raise
        motivo = exc.args[1]
    except KeyboardInterrupt:
        c.log.info("Monitor encerrado pelo usuário")
    return c.encerrar(resumo, motivo)


if __name__ == "__main__":
    sys.exit(main())
