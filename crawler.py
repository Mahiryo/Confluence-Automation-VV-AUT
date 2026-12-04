import json
import os
import re
import sys
import tempfile
import time
import unicodedata
from datetime import datetime, timezone
from html import unescape
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote

import comum as c
import requests

PASTA_SAIDA = "saida"
EXTENSOES_ANEXOS = (".json", ".yaml", ".yml")
TAMANHO_MAXIMO_MB = 50
CONSULTAS_TAREFA = 10
MAX_PAGINAS_LISTAGEM = 20
CONCLUIDAS = ["ok", "sem_permissao", "nao_encontrada", "substituida"]
RESERVADOS = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def nome_seguro(texto):
    nome = unicodedata.normalize("NFC", texto).strip()
    nome = re.sub(r"\s*/+\s*", "-", re.sub(r"(^|\s)/+", r"\1", nome))
    nome = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", nome)
    nome = " ".join(nome.split())[:80].strip(" .")
    if not nome.strip("_."):
        return ""
    return "_" + nome if nome.split(".")[0].upper() in RESERVADOS else nome


def gravar(destino, conteudo):
    texto = completo = str(Path(destino).resolve())
    if os.name == "nt" and not texto.startswith("\\\\?\\"):
        texto = "\\\\?\\UNC\\" + texto[2:] if texto.startswith("\\\\") else "\\\\?\\" + texto
    try:
        Path(texto).parent.mkdir(parents=True, exist_ok=True)
        descritor, temporario = tempfile.mkstemp(dir=Path(texto).parent, suffix=".part")
        try:
            with os.fdopen(descritor, "wb") as arquivo:
                arquivo.write(conteudo)
            os.replace(temporario, texto)
        finally:
            Path(temporario).unlink(missing_ok=True)
    except OSError as exc:
        raise RuntimeError("disco", f"não foi possível gravar o arquivo "
                                    f"({exc.strerror}; caminho com {len(completo)} caracteres)") from None


def baixar(caminho):
    conteudo = bytearray()
    with c.pedir(caminho, stream=True) as resp:
        try:
            for bloco in resp.iter_content(64 * 1024):
                conteudo += bloco
                if len(conteudo) > TAMANHO_MAXIMO_MB * 1024 * 1024:
                    raise RuntimeError("http", f"arquivo maior que {TAMANHO_MAXIMO_MB} MB")
        except requests.RequestException as exc:
            raise RuntimeError("falha", f"download interrompido ({type(exc).__name__})") from None
    return bytes(conteudo)


def exportar_pdf(page_id):
    conteudo = baixar(f"/spaces/flyingpdf/pdfpageexport.action?pageId={page_id}")
    tarefa = None if conteudo.startswith(b"%PDF-") else re.search(
        rb'<meta[^>]+name=["\']ajs-taskid["\'][^>]+content=["\']([\w-]{1,128})["\']', conteudo[:256 * 1024], re.I)
    for consulta in range(CONSULTAS_TAREFA if tarefa else 0):
        time.sleep(min(3 * 2 ** consulta, 30))
        with c.pedir(f"/api/v2/pdfexporttask/progress/{quote(tarefa.group(1).decode(), safe='')}") as resp:
            try:
                progresso = resp.json()
            except ValueError:
                raise RuntimeError("http", "resposta inesperada ao consultar a geração do PDF") from None
        if "FAILED" in (str(progresso.get("state", "")).upper(), str(progresso.get("status", "")).upper()):
            raise RuntimeError("http", "o Confluence não conseguiu gerar o PDF")
        if isinstance(progresso.get("result"), str) and progresso["result"]:
            conteudo = baixar(progresso["result"])
            break
    if not (conteudo.startswith(b"%PDF-") and conteudo[-2048:].rstrip(b"\x00\t\n\x0c\r ").endswith(b"%%EOF")):
        raise RuntimeError("http", "o Confluence não devolveu um PDF completo"
                           + (f" após {CONSULTAS_TAREFA} consultas" if tarefa else ""))
    return conteudo


def listar_anexos(page_id):
    anexos, link = [], f"/rest/api/content/{page_id}/child/attachment?limit=100&expand=version"
    try:
        for _ in range(MAX_PAGINAS_LISTAGEM):
            with c.pedir(link) as resp:
                dados = resp.json()
            for item in dados.get("results", []):
                download = (item.get("_links") or {}).get("download")
                if download and item.get("title", "").lower().endswith(EXTENSOES_ANEXOS):
                    versao = item.get("version") or {}
                    anexos.append({"nome": item["title"], "id": item.get("id"), "versao": versao.get("number"),
                                   "data": versao.get("when"), "link": download})
            link = (dados.get("_links") or {}).get("next")
            if not link:
                return anexos
        c.log.warning("Anexos de %s: listagem parou em %s páginas; pode haver mais", page_id, MAX_PAGINAS_LISTAGEM)
        return anexos
    except (RuntimeError, ValueError) as exc:
        if isinstance(exc, RuntimeError) and exc.args[0] in c.FATAIS:
            raise
        c.log.warning("Anexos de %s: API REST falhou (%s); usando a página de anexos", page_id,
                      exc.args[-1] if isinstance(exc, RuntimeError) else "resposta não é JSON")

    with c.pedir(f"/pages/viewpageattachments.action?pageId={page_id}") as resp:
        texto = resp.text
    anexos, vistos = [], set()
    for link, codificado in re.findall(rf'href=["\']([^"\']*/download/attachments/{page_id}/([^?#"\']+))', texto):
        nome = unquote(unescape(codificado))
        if nome.lower().endswith(EXTENSOES_ANEXOS) and nome.casefold() not in vistos:
            vistos.add(nome.casefold())
            anexos.append({"nome": nome, "id": None, "versao": None, "data": None, "link": unescape(link)})
    return anexos


def parece_ser(conteudo):
    texto = conteudo[:200_000].decode("utf-8-sig", errors="replace")
    try:
        dados = json.loads(texto)
    except ValueError:
        dados = None
    if isinstance(dados, dict):
        info = dados.get("info") if isinstance(dados.get("info"), dict) else {}
        if "openapi" in dados:
            return f"OpenAPI {dados['openapi']} (JSON)"
        if "swagger" in dados:
            return f"Swagger {dados['swagger']} (JSON)"
        if "postman" in str(info.get("schema", "")).lower():
            return "coleção do Postman (JSON)"
        return "JSON"
    versao = re.search(r"^(openapi|swagger)\s*:\s*['\"]?([\w.]+)", texto, re.M)
    if versao:
        return f"{'OpenAPI' if versao.group(1) == 'openapi' else 'Swagger'} {versao.group(2)} (YAML)"
    if texto.lstrip().lower().startswith(("<!doctype html", "<html")):
        return "HTML (provavelmente não é o anexo)"
    return "texto/YAML"


def exportar(doc):
    page_id = doc["page_id"]
    relativo = PurePosixPath(page_id, f"v{doc['versao']}")
    nome_pdf = f"{nome_seguro(doc.get('titulo') or '') or page_id}.pdf"
    gravar(Path(PASTA_SAIDA, relativo, nome_pdf), exportar_pdf(page_id))

    anexos, erro = c.tentar(listar_anexos, page_id)
    if erro:
        c.log.warning("Anexos de %s não listados: %s", page_id, erro[1])
    for anexo in anexos or []:
        conteudo, erro_anexo = c.tentar(baixar, anexo.pop("link"))
        if erro_anexo:
            anexo["erro"] = erro_anexo[1]
            c.log.warning("Anexo %s de %s não baixado: %s", anexo["nome"], page_id, erro_anexo[1])
            continue
        nome = PurePosixPath(anexo["nome"])
        arquivo = relativo / "anexos" / f"{nome_seguro(nome.stem) or 'anexo'}{nome.suffix}"
        gravar(Path(PASTA_SAIDA, arquivo), conteudo)
        anexo.update(arquivo=str(arquivo), tamanho=len(conteudo), tipo=parece_ser(conteudo))
    return {"status": "ok", "pdf": str(relativo / nome_pdf), "anexos": anexos or [],
            "erro_anexos": erro[1] if erro else None}


def main():
    c.iniciar("crawler")
    resumo = dict.fromkeys(("exportadas", "anexos", "substituidas", "sem_permissao", "nao_encontrada", "erros"), 0)
    bloqueadas = set(c.col["paginas"].distinct("page_id", {"permitido": False}))
    ultimas = {grupo["_id"]: grupo["versao"] for grupo in c.col["manutencao"].aggregate(
        [{"$group": {"_id": "$page_id", "versao": {"$max": "$versao"}}}])}
    pendentes = [doc for doc in c.col["manutencao"].find(
        {"exportacao.status": {"$nin": CONCLUIDAS}}, {"page_id": 1, "versao": 1, "titulo": 1}
    ).sort("detectado_em", 1) if doc["page_id"] not in bloqueadas]
    c.log.info("%s versões aguardando exportação", len(pendentes))
    motivo = None
    try:
        for numero, doc in enumerate(pendentes, 1):
            rotulo = f"[{numero}/{len(pendentes)}] {doc['page_id']} v{doc['versao']}"
            if doc["versao"] < ultimas[doc["page_id"]]:
                exportacao = {"status": "substituida"}
                resumo["substituidas"] += 1
            else:
                exportacao, erro = c.tentar(exportar, doc)
                if erro:
                    situacao = erro[0] if erro[0] in ("sem_permissao", "nao_encontrada") else "erro"
                    exportacao = {"status": situacao, "erro": erro[1]}
                    resumo[situacao if situacao in resumo else "erros"] += 1
                    c.log.warning("%s falhou: %s", rotulo, erro[1],
                                  extra={"dados": {"page_id": doc["page_id"], "versao": doc["versao"], **exportacao}})
                else:
                    baixados = sum("arquivo" in anexo for anexo in exportacao["anexos"])
                    resumo["exportadas"] += 1
                    resumo["anexos"] += baixados
                    c.log.info("%s exportada: %s (+%s anexos)", rotulo, exportacao["pdf"], baixados,
                               extra={"dados": {"page_id": doc["page_id"], "versao": doc["versao"],
                                                "pdf": exportacao["pdf"], "anexos": baixados}})
            exportacao.update(em=datetime.now(timezone.utc), execucao=c.execucao["id"])
            c.col["manutencao"].update_one({"_id": doc["_id"]}, {"$set": {"exportacao": exportacao}})
    except RuntimeError as exc:
        if len(exc.args) != 2:
            raise
        motivo = exc.args[1]
    except KeyboardInterrupt:
        motivo = "interrompido pelo usuário. Rode de novo para continuar"
    return c.encerrar(resumo, motivo)


if __name__ == "__main__":
    sys.exit(main())
