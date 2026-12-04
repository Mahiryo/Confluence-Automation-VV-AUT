import re
import sys
import time
from collections import deque
from datetime import datetime, timezone

import comum as c
from bs4 import BeautifulSoup

RAIZES = [
    "/spaces/DIOSS/pages/88363085/"
]
# RAIZES = [
#     "/spaces/ADS/pages/697920163/"
# ]
# RAIZES = [
#     "/spaces/CCENTER/pages/700687547/",
#     "/spaces/CCENTER/pages/734852336/"
# ]
MAX_PROFUNDIDADE = 10
PAUSA_ENTRE_RAIZES = 15.0
URL_ARVORE = "/plugins/pagetree/naturalchildren.action"


def listar_filhas(page_id):
    with c.pedir(URL_ARVORE, {
        "decorator": "none", "excerpt": "false", "sort": "position", "reverse": "false",
        "disableLinks": "false", "expandCurrent": "false", "hasRoot": "true",
        "pageId": page_id, "treeId": "0", "startDepth": "0", "mobile": "false",
    }) as resp:
        sopa = BeautifulSoup(resp.text, "html.parser")
    filhas = []
    for span in sopa.find_all(id=re.compile(r"^childrenspan\d+-\d+$")):
        pid = re.match(r"childrenspan(\d+)-", span["id"]).group(1)
        if pid != page_id:
            filhas.append((pid, (span.find("a") or span).get_text(" ", strip=True)))
    com_filhas = {re.match(r"plusminus(\d+)-", el["id"]).group(1)
                  for el in sopa.find_all(id=re.compile(r"^plusminus\d+-\d+$"))}
    truncada = any(
        "showall" in re.sub(r"[-_\s]", "", " ".join(el.get("class") or []) + (el.get("href") or "")).lower()
        for el in sopa.find_all(["a", "span", "li", "div"])
    )
    return filhas, com_filhas, bool(com_filhas) or bool(sopa.select(".no-children")), truncada


def main():
    c.iniciar("explorer")
    resumo = dict.fromkeys(("raizes", "paginas", "novas", "versoes", "erros",
                            "profundidade_excedida", "arvores_incompletas"), 0)
    conhecidas = set(c.col["manutencao"].distinct("page_id"))
    visitadas = set()
    motivo = None
    try:
        for indice, texto in enumerate(RAIZES):
            achado = re.search(r"(?:/spaces/([^/]+)/pages/|pageId=|^)(\d+)", texto.strip())
            if not achado:
                c.log.error("Página-pai não reconhecida: %r", texto)
                resumo["erros"] += 1
                continue
            espaco, raiz = achado.groups()
            if raiz in visitadas:
                c.log.info("Página-pai %s já foi coberta por outra página-pai", raiz)
                continue
            if indice:
                time.sleep(PAUSA_ENTRE_RAIZES)
            info, erro = c.tentar(c.ler_pagina, raiz)
            if not erro and espaco and (info["espaco"] or "").upper() != espaco.upper():
                erro = ("http", f"está no espaço {info['espaco']!r}, esperado {espaco!r}")
            if erro:
                c.log.error("Página-pai %s ignorada: %s", raiz, erro[1])
                resumo["erros"] += 1
                continue
            c.log.info("Página-pai %s - %s (%s)", raiz, info["titulo"], info["espaco"])
            resumo["raizes"] += 1
            visitadas.add(raiz)
            espaco_raiz = info["espaco"]
            fila = deque([(raiz, info["titulo"], 0, [], [], info, True)])

            while fila:
                pid, titulo, nivel, caminho, ids, info, expandir = fila.popleft()
                if info is None and pid not in conhecidas:
                    info, erro = c.tentar(c.ler_pagina, pid)
                    if erro:
                        c.log.warning("Versão de %s não lida: %s", pid, erro[1])
                        resumo["erros"] += 1
                titulo = (info or {}).get("titulo") or titulo
                caminho, ids = caminho + [titulo], ids + [pid]
                agora = datetime.now(timezone.utc)
                gravado = c.col["paginas"].update_one({"page_id": pid}, {
                    "$set": {
                        "titulo": titulo, "espaco": espaco_raiz, "caminho": caminho, "caminho_ids": ids,
                        "pai_id": ids[-2] if len(ids) > 1 else None, "raiz_id": raiz, "profundidade": nivel,
                        "url": f"{c.http['base']}{c.URL_PAGINA}?pageId={pid}",
                        "atualizado_em": agora, "execucao": c.execucao["id"],
                    },
                    "$setOnInsert": {"permitido": True, "descoberta_em": agora},
                }, upsert=True)
                resumo["paginas"] += 1
                resumo["novas"] += gravado.upserted_id is not None
                resumo["versoes"] += bool(info and c.registrar_versao(info, "explorer"))
                if resumo["paginas"] % 5 == 0:
                    c.log.info("... %s páginas (%s requisições)", resumo["paginas"], c.http["requisicoes"])

                if not expandir:
                    continue
                if nivel >= MAX_PROFUNDIDADE:
                    resumo["profundidade_excedida"] += 1
                    continue
                arvore, erro = c.tentar(listar_filhas, pid)
                if erro:
                    c.log.error("Filhas de %s ignoradas: %s", pid, erro[1])
                    resumo["erros"] += 1
                    continue
                filhas, com_filhas, sabe_quem_tem_filhas, truncada = arvore
                if truncada:
                    c.log.warning("A árvore de %s mostrou 'mostrar todas': algumas filhas podem faltar", pid)
                    resumo["arvores_incompletas"] += 1
                for filha, titulo_filha in filhas:
                    if filha not in visitadas:
                        visitadas.add(filha)
                        fila.append((filha, titulo_filha, nivel + 1, caminho, ids, None,
                                     filha in com_filhas or not sabe_quem_tem_filhas))
    except RuntimeError as exc:
        if len(exc.args) != 2:
            raise
        motivo = exc.args[1]
    except KeyboardInterrupt:
        motivo = "interrompido pelo usuário"
    return c.encerrar(resumo, motivo)


if __name__ == "__main__":
    sys.exit(main())
