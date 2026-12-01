import logging
import os
import random
import re
import sys
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urljoin, urlsplit

try:
    import dateparser
    import requests
    import truststore
    from bs4 import BeautifulSoup
    from bson import ObjectId
    from dateparser.search import search_dates
    from dotenv import dotenv_values
    from pymongo import ASCENDING, DESCENDING, MongoClient
    from pymongo.errors import DuplicateKeyError, PyMongoError
except ImportError:
    sys.exit("Esqueceu das dependências. Instale com: python -m pip install -r requirements.txt")

ARQUIVO_ENV = ".env"
COLECOES = {"paginas": "unique_pages", "manutencao": "maintenance_pages", "logs": "logs"}

PAUSA = 5.0
VARIACAO_PAUSA = 0.963
MAX_INTERVALO = 60.0
TENTATIVAS = 5
MAX_BACKOFF = 120
MAX_RETRY_AFTER = 300
FALHAS_SEGUIDAS = 3
TIMEOUT = (10, 60)

URL_INFO = "/pages/viewinfo.action"
URL_PAGINA = "/pages/viewpage.action"
FATAIS = {"autenticacao", "fora_do_confluence", "limite", "rede", "tls"}
IDIOMAS = ["pt", "en"]
CONFIG_DATAS = {"TIMEZONE": "America/Sao_Paulo", "TO_TIMEZONE": "UTC",
                "RETURN_AS_TIMEZONE_AWARE": True, "DATE_ORDER": "DMY"}

log = logging.getLogger("confluence")
col = {}
execucao = {"id": None, "script": "", "ciclo": None, "inicio": time.monotonic()}
http = {"sessao": None, "base": "", "host": "", "proxima": 0.0, "intervalo": PAUSA,
        "requisicoes": 0, "respostas_429": 0, "falhas_seguidas": 0}


def gravar_log(registro):
    if registro.levelno >= logging.INFO and "logs" in col:
        try:
            col["logs"].insert_one({
                "execucao": execucao["id"], "script": execucao["script"], "ciclo": execucao["ciclo"],
                "em": datetime.now(timezone.utc), "nivel": registro.levelname,
                "mensagem": registro.getMessage(), "dados": getattr(registro, "dados", None),
            })
        except PyMongoError:
            pass
    return True


def iniciar(script):
    valores = {**dotenv_values(ARQUIVO_ENV, interpolate=False), **os.environ}
    base = (valores.get("CONFLUENCE_BASE_URL") or "").strip().rstrip("/")
    pat = (valores.get("CONFLUENCE_PAT") or "").strip()
    ca_bundle = (valores.get("CONFLUENCE_CA_BUNDLE") or "").strip()

    print("base: " + base)
    print("pat: " + pat)
    print("ca_bundle: " + ca_bundle)

    if not base.startswith("https://"):
        sys.exit(f"Defina CONFLUENCE_BASE_URL (https://...) em {ARQUIVO_ENV}.")
    if not pat or any(ch.isspace() for ch in pat):
        sys.exit(f"Defina CONFLUENCE_PAT em {ARQUIVO_ENV}.")
    if ca_bundle and not os.path.isfile(ca_bundle):
        sys.exit(f"CONFLUENCE_CA_BUNDLE não encontrado: {ca_bundle}")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    nome_banco = (valores.get("MONGO_DB") or "").strip() or "confluence"
    try:
        banco = MongoClient((valores.get("MONGO_URI") or "").strip() or "mongodb://localhost:27017",
                            serverSelectionTimeoutMS=5000, tz_aware=True)[nome_banco]
        col.update({chave: banco[nome] for chave, nome in COLECOES.items()})
        col["paginas"].create_index("page_id", unique=True)
        col["manutencao"].create_index([("page_id", ASCENDING), ("versao", DESCENDING)], unique=True)
        col["manutencao"].create_index("alerta.status")
        col["logs"].create_index([("execucao", ASCENDING), ("em", ASCENDING)])
    except PyMongoError as exc:
        sys.exit(f"Não foi possível conectar ao MongoDB: {exc}")

    execucao.update(id=ObjectId(), script=script, inicio=time.monotonic())
    log.addFilter(gravar_log)

    truststore.inject_into_ssl()
    sessao = requests.Session()
    sessao.trust_env = False
    sessao.max_redirects = 3
    sessao.verify = ca_bundle or True
    sessao.headers.update({
        "Authorization": f"Bearer {pat}",
        "X-Atlassian-Token": "no-check",
        "Accept": "text/html, application/json, application/pdf, */*;q=0.8",
    })
    http.update(sessao=sessao, base=base, host=urlsplit(base).netloc.lower())
    log.info("Início de %s (execução %s)", script, execucao["id"],
             extra={"dados": {"confluence": base, "banco": nome_banco}})
    return valores


def agendar(segundos=0.0):
    http["proxima"] = time.monotonic() + max(http["intervalo"] * (1 + random.uniform(0, VARIACAO_PAUSA)), segundos)


def segundos_retry_after(resp):
    valor = resp.headers.get("Retry-After", "").strip()
    try:
        return max(0.0, float(valor))
    except ValueError:
        pass
    try:
        return max(0.0, parsedate_to_datetime(valor).timestamp() - time.time())
    except (TypeError, ValueError):
        pass
    try:
        return float(resp.headers["X-RateLimit-Interval-Seconds"]) / float(resp.headers["X-RateLimit-FillRate"])
    except (KeyError, ValueError, ZeroDivisionError):
        return None


def url_absoluta(link):
    contexto = urlsplit(http["base"]).path.rstrip("/")
    if link.startswith("/") and contexto and not link.startswith(contexto + "/"):
        link = contexto + link
    return urljoin(http["base"] + "/", link)


def pedir(caminho, params=None, stream=False):
    url = url_absoluta(caminho)
    if not url.startswith("https://") or urlsplit(url).netloc.lower() != http["host"]:
        raise RuntimeError("http", f"link fora do Confluence: {url}")
    problema = ""
    for tentativa in range(1, TENTATIVAS + 1):
        time.sleep(max(0.0, http["proxima"] - time.monotonic()))
        backoff = min(max(http["intervalo"], 1.0) * 2 ** tentativa, MAX_BACKOFF)
        try:
            resp = http["sessao"].get(url, params=params, stream=stream, timeout=TIMEOUT)
        except requests.exceptions.SSLError as exc:
            texto = str(exc).lower()
            if "hostname" in texto or "match" in texto or "not valid for" in texto:
                motivo = "o certificado do servidor é de outro endereço. Confira CONFLUENCE_BASE_URL."
            elif "expired" in texto:
                motivo = "o certificado do servidor está vencido. Avise a equipe que mantém o Confluence."
            else:
                motivo = ("o certificado do servidor não é confiável neste computador. Se o navegador abre o "
                          "Confluence sem aviso, exporte a CA da empresa em PEM (Base-64) e informe o arquivo "
                          "em CONFLUENCE_CA_BUNDLE.")
            raise RuntimeError("tls", f"certificado TLS recusado: {motivo}") from None
        except requests.TooManyRedirects:
            agendar()
            raise RuntimeError("http", f"o Confluence redirecionou mais de {http['sessao'].max_redirects} vezes") from None
        except (requests.ConnectionError, requests.Timeout) as exc:
            http["requisicoes"] += 1
            problema = "tempo esgotado" if isinstance(exc, requests.Timeout) else "falha de conexão"
            log.warning("%s em %s (tentativa %d/%d); nova tentativa em %.0fs",
                        problema, caminho, tentativa, TENTATIVAS, backoff)
            agendar(backoff)
            continue

        http["requisicoes"] += 1 + len(resp.history)
        codigo = resp.status_code
        if codigo in (408, 429) or codigo >= 500:
            resp.close()
            pedido = segundos_retry_after(resp)
            if pedido and pedido > MAX_RETRY_AFTER:
                raise RuntimeError("limite", f"o Confluence pediu {pedido:.0f}s de espera (HTTP {codigo})")
            if codigo == 429:
                http["respostas_429"] += 1
                http["intervalo"] = min(http["intervalo"] * 2, MAX_INTERVALO)
            problema = f"HTTP {codigo}"
            log.warning("%s em %s (tentativa %d/%d); nova tentativa em %.0fs, ritmo de 1 requisição a cada %.1fs",
                        problema, caminho, tentativa, TENTATIVAS, max(pedido or 0.0, backoff), http["intervalo"])
            agendar(max(pedido or 0.0, backoff))
            continue

        http["falhas_seguidas"] = 0
        restantes = resp.headers.get("X-RateLimit-Remaining", "")
        agendar((segundos_retry_after(resp) or 0.0) if restantes.isdigit() and int(restantes) <= 2 else 0.0)
        destino = urlsplit(resp.url)
        if codigo == 401 or destino.path.lower().rstrip("/").endswith(("/login.action", "/dologin.action", "/login.jsp")):
            resp.close()
            raise RuntimeError("autenticacao", "PAT recusado (HTTP 401 ou tela de login). Gere um novo PAT e atualize o .env")
        if destino.netloc.lower() != http["host"]:
            resp.close()
            raise RuntimeError("fora_do_confluence",
                               f"redirecionado para {destino.netloc} (confira CONFLUENCE_BASE_URL e o PAT)")
        if codigo >= 300:
            resp.close()
            raise RuntimeError({403: "sem_permissao", 404: "nao_encontrada"}.get(codigo, "http"),
                               f"HTTP {codigo} em {resp.url}")
        if ("html" in resp.headers.get("Content-Type", "").lower()
                and re.search(r'type=["\']?password', resp.text, re.I)
                and re.search(r"os_username|login", resp.text, re.I)):
            resp.close()
            raise RuntimeError("autenticacao",
                               "PAT recusado (o Confluence devolveu a tela de login). Gere um novo PAT e atualize o .env")
        return resp

    if problema == "HTTP 429":
        raise RuntimeError("limite", f"HTTP 429 persistente após {TENTATIVAS} tentativas. "
                                     "Espere alguns minutos e aumente PAUSA em comum.py")
    http["falhas_seguidas"] += 1
    if http["falhas_seguidas"] >= FALHAS_SEGUIDAS:
        raise RuntimeError("rede", f"{http['falhas_seguidas']} requisições seguidas sem resposta válida. "
                                   "Confira a VPN, a URL e se o servidor está no ar")
    raise RuntimeError("falha", f"sem resposta válida após {TENTATIVAS} tentativas ({problema}) em {caminho}")


def tentar(funcao, *args):
    try:
        return funcao(*args), None
    except RuntimeError as exc:
        if len(exc.args) != 2 or exc.args[0] in FATAIS:
            raise
        return None, exc.args


def _ler_data(textos):
    for texto in textos:
        try:
            data = datetime.fromisoformat(texto.replace("Z", "+00:00"))
        except ValueError:
            data = dateparser.parse(texto, languages=IDIOMAS, settings=CONFIG_DATAS)
            achadas = None if data else search_dates(texto, languages=IDIOMAS, settings=CONFIG_DATAS)
            data = data or (max(achadas, key=lambda achada: len(achada[0]))[1] if achadas else None)
        if data:
            return (data if data.tzinfo else data.replace(tzinfo=timezone.utc)).astimezone(timezone.utc), texto
    return None, None


def ler_pagina(page_id):


    with pedir(URL_INFO, {"pageId": page_id}) as resp:


        if "html" not in resp.headers.get("Content-Type", "").lower():


            raise RuntimeError("http", f"a tela de informações de {page_id} não devolveu HTML")


        sopa = BeautifulSoup(resp.text, "html.parser")


    meta = {m["name"][4:]: m.get("content") or ""


            for m in sopa.find_all("meta", attrs={"name": re.compile(r"^ajs-")})}


    if meta.get("page-id") != page_id:


        raise RuntimeError("http", f"a tela de informações de {page_id} mostrou a página {meta.get('page-id')!r}")





    versao, link = None, None


    for a in sopa.find_all("a", href=re.compile("diffpagesbyversion", re.I)):


        consulta = parse_qs(urlsplit(a["href"].replace("&amp;", "&")).query)


        numeros = [int(n) for chave in ("selectedPageVersions", "originalVersion", "revisedVersion")


                   for n in consulta.get(chave, []) if n.isdigit()]


        if numeros and consulta.get("pageId", [page_id])[0] == page_id and max(numeros) > (versao or 0):


            versao, link = max(numeros), a


    numero_meta = meta.get("page-version") or meta.get("version-number") or ""


    if versao is None and numero_meta.isdigit():


        versao = int(numero_meta)





    caixa = (link.find_parent(["tr", "li"]) or link.parent) if link else None


    ultima_modificacao = sopa.select_one(".page-metadata-modification-info .last-modified") or sopa.select_one(
        ".last-modified"
    )
    if ultima_modificacao:
        textos = [
            ultima_modificacao.get("datetime") or "",
            ultima_modificacao.get_text(" ", strip=True),
            ultima_modificacao.get("aria-label") or "",
        ]
    else:
        textos = []


    textos = [t.strip() for t in textos if t and t.strip()]


    data, texto_data = _ler_data(textos)


    usuario = sopa.select_one(
        ".page-metadata-modification-info .author [data-username], "
        ".page-metadata-modification-info .author .confluence-userlink"
    )
    if not usuario and caixa:
        usuario = caixa.select_one("[data-username], .confluence-userlink")

    if data is None or usuario is None or link is None:
        try:
            with pedir(URL_PAGINA, {"pageId": page_id}) as resp:
                if "html" not in resp.headers.get("Content-Type", "").lower():
                    raise RuntimeError("http", f"a página {page_id} não devolveu HTML")
                pagina = BeautifulSoup(resp.text, "html.parser")
        except RuntimeError as exc:
            if len(exc.args) != 2 or exc.args[0] in FATAIS:
                raise
            log.warning("Metadados complementares da página %s não lidos: %s", page_id, exc.args[1])
        else:
            if data is None:
                modificacao_pagina = pagina.select_one(".page-metadata-modification-info .last-modified")
                if modificacao_pagina is None:
                    modificacao_pagina = pagina.select_one(".last-modified")
                if modificacao_pagina:
                    candidatos = [
                        modificacao_pagina.get("datetime") or "",
                        modificacao_pagina.get_text(" ", strip=True),
                        modificacao_pagina.get("aria-label") or "",
                    ]
                    candidatos = [texto for texto in candidatos if texto]
                    data, texto_data = _ler_data(candidatos)
            if usuario is None:
                usuario = pagina.select_one(
                    ".page-metadata-modification-info .author [data-username], "
                    ".page-metadata-modification-info .author .confluence-userlink"
                )
                if usuario is None:
                    usuario = pagina.select_one("[data-username], .confluence-userlink")
            if link is None:
                versao_link_atual = 0
                for a in pagina.find_all("a", href=re.compile("diffpagesbyversion", re.I)):
                    consulta = parse_qs(urlsplit(a["href"].replace("&amp;", "&")).query)
                    numeros = [int(n) for chave in ("selectedPageVersions", "originalVersion", "revisedVersion")
                               for n in consulta.get(chave, []) if n.isdigit()]
                    if numeros and consulta.get("pageId", [page_id])[0] == page_id:
                        versao_link = max(numeros)
                        if versao_link > versao_link_atual:
                            link = a
                            versao_link_atual = versao_link
                        if versao_link > (versao or 0):
                            versao = versao_link
                if link is None:
                    modificacao_pagina = pagina.select_one(".last-modified[href*='diffpagesbyversion']")
                    if modificacao_pagina:
                        consulta = parse_qs(urlsplit(modificacao_pagina["href"].replace("&amp;", "&")).query)
                        if consulta.get("pageId", [page_id])[0] == page_id:
                            link = modificacao_pagina
                            numeros = [int(n) for chave in ("selectedPageVersions", "originalVersion", "revisedVersion")
                                       for n in consulta.get(chave, []) if n.isdigit()]
                            if numeros and versao is None:
                                versao = max(numeros)

    if data is None:
        log.warning("Página %s sem data no link .last-modified", page_id)
    if usuario is None:
        log.warning("Página %s sem autor no bloco de metadados", page_id)

    return {
        "page_id": page_id,
        "titulo": (meta.get("page-title") or "").strip(),
        "espaco": meta.get("space-key") or None,
        "versao": versao,
        "data_modificacao": data,
        "data_modificacao_texto": texto_data or (textos[0] if textos else None),
        "autor": usuario.get_text(" ", strip=True) if usuario else None,
        "href_versao": url_absoluta(link["href"]) if link else None,
        "url": f"{http['base']}{URL_PAGINA}?pageId={page_id}",
    }
#{
#   "_id": {
#     "$oid": "6b0d8ed28d29c36ec7ccb4fd"
#   },
#   "page_id": "700687547",
#   "titulo": "PTI7364 - 1. Features e APIs",
#   "espaco": "CCENTER",
#   "versao": 6,
#   "data_modificacao": null,
#   "data_modificacao_texto": null,
#   "autor": null,
#   "href_versao": null,
#   "url": "https://wikicorp.telefonica.com.br/pages/viewpage.action?pageId=700687547",
#   "versao_anterior": null,
#   "detectado_em": {
#     "$date": {
#       "$numberLong": "1796050642893"
#     }
#   },
#   "verificado_em": {
#     "$date": {
#       "$numberLong": "1796050642893"
#     }
#   },
#   "detectado_por": "explorer",
#   "execucao": {
#     "$oid": "6b0d8ed28d29c36ec7ccb4fa"
#   },
#   "ciclo": null,
#   "alerta": null
# } 
#


def registrar_versao(info, origem):
    if info["versao"] is None:
        log.warning("Página %s sem número de versão na tela de informações", info["page_id"])
        return None
    agora = datetime.now(timezone.utc)
    ultima = col["manutencao"].find_one({"page_id": info["page_id"]}, sort=[("versao", DESCENDING)])
    if ultima and ultima["versao"] >= info["versao"]:
        atualizacao = {"verificado_em": agora}
        if ultima["versao"] == info["versao"]:
            campos = ("titulo", "espaco", "data_modificacao", "data_modificacao_texto", "autor", "href_versao")
            for campo in campos:
                valor = info.get(campo)
                if valor not in (None, "") and ultima.get(campo) in (None, ""):
                    atualizacao[campo] = valor
        col["manutencao"].update_one({"_id": ultima["_id"]}, {"$set": atualizacao})
        if len(atualizacao) > 1:
            log.info("Metadados da versão atualizados para %s v%s: %s", info["page_id"], ultima["versao"],
                     ", ".join(campo for campo in atualizacao if campo != "verificado_em"))
        return None
    anterior = ultima["versao"] if ultima else None
    doc = {**info, "versao_anterior": anterior, "detectado_em": agora, "verificado_em": agora,
           "detectado_por": origem, "execucao": execucao["id"], "ciclo": execucao["ciclo"],
           "alerta": {"status": "pendente", "tentativas": 0} if ultima else None}
    try:
        col["manutencao"].insert_one(doc)
    except DuplicateKeyError:
        return None
    if ultima:
        log.info("Alteração em %s (%s): v%s -> v%s", info["page_id"], info["titulo"], anterior, info["versao"],
                 extra={"dados": {"page_id": info["page_id"], "versao_anterior": anterior, "versao": info["versao"]}})
    return doc


def encerrar(resumo, motivo=None):
    resumo = {**resumo, "requisicoes": http["requisicoes"], "respostas_429": http["respostas_429"],
              "ritmo_final_s": round(http["intervalo"], 1),
              "duracao_min": round((time.monotonic() - execucao["inicio"]) / 60, 1)}
    texto = ", ".join(f"{chave}={valor}" for chave, valor in resumo.items())
    if motivo:
        log.error("Fim de %s com interrupção (%s): %s", execucao["script"], motivo, texto,
                  extra={"dados": {**resumo, "motivo": motivo}})
        return 1
    log.info("Fim de %s: %s", execucao["script"], texto, extra={"dados": resumo})
    return 1 if resumo.get("erros") else 0
