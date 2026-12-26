"""
Retomazera - servidor local.

Uma vez por dia, ao ligar o PC, a extensão Retomazera Coletor (em cada perfil do Chrome) manda
as conversas desde a coleta anterior (WhatsApp Web, Marketplace do Facebook, chat da OLX) para
POST /api/coleta. Quando as 3 fontes chegam (ou 20 min depois da primeira), este servidor chama o
Claude Code de linha de comando (claude -p, instruções em analise_prompt.md), que lê os arquivos e
grava coletas/AAAA-MM-DD/resultado.json — daí sai a lista de quem chamar hoje.

Este servidor:
- guarda a lista em lembretes/AAAA-MM-DD.json (no PC);
- publica os últimos dias em lembretes.json num Gist secreto (o app do celular lê dali);
- envia Web Push (VAPID, pywebpush em .vendor/) aos aparelhos inscritos em push.json do Gist.

Mesmo esquema do Ofertazera / Rastreazera. Sem console (pythonw.exe, atalho
"Retomazera (servidor)" na pasta Inicializar): mensagens e erros vão para server.log.

Rode:  python server.py      (iniciar.bat abre com janela; parar.bat para)
"""
import base64
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("RETOMAZERA_PORT", "8797"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DADOS = os.path.join(BASE_DIR, "dados.json")          # token/gist/inscrição do PC (fora do git)
PASTA_DIAS = os.path.join(BASE_DIR, "lembretes")      # histórico local (fora do git)
PASTA_COLETAS = os.path.join(BASE_DIR, "coletas")     # mensagens copiadas pela extensão (fora do git)
PASTA_SEMANAS = os.path.join(BASE_DIR, "semanas")     # resumos semanais (fora do git)
PASTA_NOITES = os.path.join(BASE_DIR, "noites")       # análises da noite: preparar as vendas de amanhã (fora do git)
ESPERA = os.path.join(BASE_DIR, "espera.json")        # fila de espera: cliente aguardando um modelo sem estoque (fora do git)
GESTAO_DB = "file:D:/Loja/Programa/Gestao/dist/GestaoVendas/gestao_vendas.db?mode=ro"
GESTAO_DB_RW = r"D:\Loja\Programa\Gestao\dist\GestaoVendas\gestao_vendas.db"  # só para lançar a venda (botão Vendido)
LANCADAS = os.path.join(BASE_DIR, "gestao_lancadas.json")  # vendas que o Retomazera lançou na Gestão (fora do git)
ORIGENS_GESTAO = ["OlxPay", "OLX", "Facebook", "Tráfego pago", "Marketplace (grátis)", "Instagram / WhatsApp",
                  "Indicação", "Cliente antigo", "Troca", "Outro"]  # igual ao ORIGENS do gestao_vendas.py
RETORNOS = os.path.join(BASE_DIR, "retornos.json")    # "me chama mês que vem": guardado sem prazo (fora do git)
ACOES = os.path.join(BASE_DIR, "acoes.json")          # Fixar/Já chamei/Vendido/Excluir por cliente (fora do git; cópia no Gist)
NOMES_FONTES = {"whatsapp": "WhatsApp", "facebook": "Facebook", "olx": "OLX", "instagram": "Instagram"}
SITE_PUBLICO = "https://drakezera1337.github.io/retomazera/"
PUSH_PEM = os.path.join(BASE_DIR, "push_vapid.pem")
PUSH_CONTATO = "mailto:276884055+Drakezera1337@users.noreply.github.com"
GIST_API = "https://api.github.com/gists"
GIST_DESCRICAO = "Retomazera – clientes para chamar de novo"
DIAS_NO_GIST = 14
GIST_LER_S = 30

_lock = threading.Lock()
_push = {"inscricoes": [], "testes": {}}
_webpush = None


# --------------------------------------------------------------------------- dados locais
def ler_dados():
    try:
        with open(DADOS, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def gravar_dados(**mudancas):
    with _lock:
        d = ler_dados()
        d.update(mudancas)
        tmp = DADOS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, DADOS)


def dias_locais(limite=DIAS_NO_GIST):
    if not os.path.isdir(PASTA_DIAS):
        return []
    nomes = sorted((n for n in os.listdir(PASTA_DIAS) if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", n)), reverse=True)
    saida = []
    for n in nomes[:limite]:
        try:
            with open(os.path.join(PASTA_DIAS, n), encoding="utf-8") as f:
                saida.append(json.load(f))
        except (OSError, ValueError):
            pass
    return saida


def semanas_locais(limite=8):
    if not os.path.isdir(PASTA_SEMANAS):
        return []
    nomes = sorted((n for n in os.listdir(PASTA_SEMANAS) if re.fullmatch(r"\d{4}-S\d{2}\.json", n)), reverse=True)
    saida = []
    for n in nomes[:limite]:
        try:
            with open(os.path.join(PASTA_SEMANAS, n), encoding="utf-8") as f:
                saida.append(json.load(f))
        except (OSError, ValueError):
            pass
    return saida


def noites_locais(limite=3):
    if not os.path.isdir(PASTA_NOITES):
        return []
    nomes = sorted((n for n in os.listdir(PASTA_NOITES) if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", n)), reverse=True)
    saida = []
    for n in nomes[:limite]:
        try:
            with open(os.path.join(PASTA_NOITES, n), encoding="utf-8") as f:
                saida.append(json.load(f))
        except (OSError, ValueError):
            pass
    return saida


# --------------------------------------------------------------------------- retornos combinados
def chave_cliente(x):
    canal = str(x.get("canal") or "").lower()
    dig = re.sub(r"\D", "", str(x.get("contato") or ""))
    if canal == "whatsapp" and len(dig) >= 8:
        return f"whatsapp:{dig[-8:]}"
    if canal in ("olx", "instagram") and str(x.get("contato") or "").startswith("http"):
        return f"{canal}:{x['contato']}"
    return f"{canal}:{str(x.get('nome') or '').strip().lower()}"


def ler_retornos():
    try:
        with open(RETORNOS, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def registrar_retornos(lista, origem_data):
    """Guarda/atualiza os retornos por cliente (o pedido mais novo vale) e devolve o registro todo."""
    reg = ler_retornos()
    for x in lista or []:
        if not isinstance(x, dict) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(x.get("data") or "")):
            continue
        k = chave_cliente(x)
        reg[k] = {"nome": str(x.get("nome") or "")[:80], "canal": str(x.get("canal") or "")[:20],
                  "contato": str(x.get("contato") or "")[:200], "produto": str(x.get("produto") or "")[:80],
                  "data": x["data"], "pedido": str(x.get("pedido") or "")[:300], "motivo": str(x.get("motivo") or "")[:400],
                  "mensagem": str(x.get("mensagem") or "")[:600], "combinadoEm": origem_data, "ts": int(time.time() * 1000)}
    # limpa retornos vencidos há mais de 30 dias
    limite = (date.today() - timedelta(days=30)).isoformat()
    reg = {k: v for k, v in reg.items() if v.get("data", "") >= limite}
    tmp = RETORNOS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(reg, f, ensure_ascii=False, indent=1)
    os.replace(tmp, RETORNOS)
    return reg


# --------------------------------------------------------------------------- ofertas (gente querendo VENDER ao João)
OFERTAS = os.path.join(BASE_DIR, "ofertas.json")  # só WhatsApp; fora do git


def ler_ofertas():
    try:
        with open(OFERTAS, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def registrar_ofertas(lista, origem_data):
    """Oferta = alguém no WhatsApp querendo vender um videogame ao João. Chave: cliente + modelo.
    A mais nova vale; some 30 dias depois da última conversa."""
    reg = ler_ofertas()
    agora = int(time.time() * 1000)
    for x in lista or []:
        if not isinstance(x, dict) or str(x.get("canal") or "whatsapp").lower() != "whatsapp":
            continue
        x = {**x, "canal": "whatsapp"}
        produto = str(x.get("produto") or "")[:80]
        if not produto:
            continue
        k = chave_cliente(x) + "|" + (familia(produto) or produto.lower())
        antigo = reg.get(k, {})
        txt = lambda c, n: str(x.get(c) or "")[:n]
        try:
            preco = float(x["preco"]) if x.get("preco") not in (None, "") else None
        except (TypeError, ValueError):
            preco = None
        try:
            ofertado = float(x["ofertado"]) if x.get("ofertado") not in (None, "") else antigo.get("ofertado")
        except (TypeError, ValueError):
            ofertado = antigo.get("ofertado")
        reg[k] = {**antigo, "chave": k, "nome": txt("nome", 80), "canal": "whatsapp", "contato": txt("contato", 40),
                  "ofertado": ofertado, "ofertadoTexto": txt("ofertadoTexto", 160) or antigo.get("ofertadoTexto", ""),
                  "produto": produto, "familia": familia(produto), "detalhes": txt("detalhes", 400),
                  "preco": preco, "precoTexto": txt("precoTexto", 120), "situacao": txt("situacao", 400),
                  "mensagem": txt("mensagem", 600), "ultimaMsg": txt("ultimaMsg", 300), "quando": txt("quando", 20),
                  "desde": antigo.get("desde") or origem_data, "atualizado": origem_data, "ts": agora}
        guardar_fotos_oferta(reg[k], fotos_whatsapp_do_contato(reg[k]["contato"], sorted({origem_data, date.today().isoformat()})))
    limite = (date.today() - timedelta(days=30)).isoformat()
    for k in [k for k, v in reg.items() if (v.get("atualizado") or "") < limite]:
        for rel in reg[k].get("fotos") or []:
            try:
                os.remove(os.path.join(PASTA_FOTOS_OFERTAS, rel))
            except OSError:
                pass
    reg = {k: v for k, v in reg.items() if (v.get("atualizado") or "") >= limite}
    with _lock:
        tmp = OFERTAS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(reg, f, ensure_ascii=False, indent=1)
        os.replace(tmp, OFERTAS)
    return reg


PASTA_FOTOS_OFERTAS = os.path.join(BASE_DIR, "fotos_ofertas")  # fotos que o cliente mandou (fora do git)
FOTOS_POR_OFERTA = 4


def fotos_whatsapp_do_contato(contato, datas):
    """Fotos (data URL JPEG) que o contato mandou, nas coletas do WhatsApp dessas datas (dia, noite e rondas)."""
    dig = re.sub(r"\D", "", str(contato or ""))[-8:]
    if len(dig) < 8:
        return []
    achadas = []
    for data in datas:
        base = os.path.join(PASTA_COLETAS, data)
        arquivos = [os.path.join(base, "whatsapp.json"), os.path.join(base, "noite", "whatsapp.json")]
        rondas = os.path.join(base, "rondas")
        if os.path.isdir(rondas):
            arquivos += [os.path.join(rondas, r, "whatsapp.json") for r in sorted(os.listdir(rondas))]
        for arq in arquivos:
            try:
                with open(arq, encoding="utf-8") as f:
                    c = json.load(f)
            except (OSError, ValueError):
                continue
            for cv in c.get("conversas") or []:
                if re.sub(r"\D", "", str(cv.get("contato") or ""))[-8:] != dig:
                    continue
                for m in cv.get("mensagens") or []:
                    if m.get("foto") and not m.get("eu") and str(m["foto"]).startswith("data:image/jpeg;base64,"):
                        achadas.append((f"{m.get('data') or ''} {m.get('hora') or ''}", m["foto"]))
    return achadas


def guardar_fotos_oferta(o, achadas):
    """Grava as fotos novas em fotos_ofertas/<id da oferta>/ e mantém as 4 mais recentes. True se mudou."""
    import base64
    import hashlib
    if not achadas:
        return False
    pasta = os.path.join(PASTA_FOTOS_OFERTAS, hashlib.sha1(o["chave"].encode()).hexdigest()[:12])
    os.makedirs(pasta, exist_ok=True)
    atuais = list(o.get("fotos") or [])
    mudou = False
    for quando, url in sorted(achadas):
        bruto = base64.b64decode(url.split(",", 1)[1])
        nome = hashlib.sha1(bruto).hexdigest()[:12] + ".jpg"
        rel = os.path.basename(pasta) + "/" + nome
        if rel in atuais:
            continue
        with open(os.path.join(pasta, nome), "wb") as f:
            f.write(bruto)
        atuais.append(rel)
        mudou = True
    if mudou:
        for velho in atuais[:-FOTOS_POR_OFERTA]:
            try:
                os.remove(os.path.join(PASTA_FOTOS_OFERTAS, velho))
            except OSError:
                pass
        o["fotos"] = atuais[-FOTOS_POR_OFERTA:]
    return mudou


def anexar_fotos_ofertas(data):
    """Depois de cada coleta do WhatsApp: junta às ofertas em aberto as fotos que o vendedor mandou."""
    reg = ler_ofertas()
    mudou = False
    for o in reg.values():
        if guardar_fotos_oferta(o, fotos_whatsapp_do_contato(o.get("contato"), [data])):
            mudou = True
    if mudou:
        with _lock:
            tmp = OFERTAS + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(reg, f, ensure_ascii=False, indent=1)
            os.replace(tmp, OFERTAS)
    return mudou


def fotos_ofertas_publicas():
    """{chave da oferta: [data URL, ...]} para o celular (arquivo separado no Gist: fotos_ofertas.json)."""
    import base64
    saida = {}
    for k, o in ler_ofertas().items():
        urls = []
        for rel in o.get("fotos") or []:
            try:
                with open(os.path.join(PASTA_FOTOS_OFERTAS, rel), "rb") as f:
                    urls.append("data:image/jpeg;base64," + base64.b64encode(f.read()).decode())
            except OSError:
                pass
        if urls:
            saida[k] = urls
    return saida


def ofertas_publicas():
    return sorted(ler_ofertas().values(), key=lambda v: v.get("ts") or 0, reverse=True)


def precos_referencia():
    """Por modelo, da Gestão: quanto o João costuma PAGAR (últimas 10 compras, sem defeito/peça) e por quanto VENDE
    (vendas dos últimos 120 dias). Ajuda a decidir a oferta."""
    try:
        c = sqlite3.connect(GESTAO_DB, uri=True, timeout=10)
        linhas = c.execute("select coalesce(nullif(trim(console_nome),''),nome), nome, preco_compra, custo_reparo, reparo, "
                           "preco_venda, data_venda, data_compra from produtos order by data_compra desc").fetchall()
        c.close()
    except sqlite3.Error as exc:
        print(f"[ofertas] não consegui ler a Gestão: {exc}")
        return {}
    nao = re.compile(r"\b(controle|jogo|cabo|fonte|capa|headset|pe[cç]a|placa|sucata|defeito|feira do rolo)\b", re.I)
    limite = (date.today() - timedelta(days=120)).isoformat()
    compras, vendas = {}, {}
    for console, nome, pc, cr, reparo, pv, dv, dc in linhas:
        fam = familia(f"{console} {nome}")
        if not fam or nao.search(str(nome).split("|")[0]):
            continue
        custo = float(pc or 0) + float(cr or 0)
        if custo > 0 and not reparo and len(compras.setdefault(fam, [])) < 10:
            compras[fam].append(custo)
        if dv and dv >= limite and pv:
            vendas.setdefault(fam, []).append(float(pv))
    media = lambda l: round(sum(l) / len(l)) if l else None
    return {f: {"compra": media(compras.get(f, [])), "venda": media(vendas.get(f, [])),
                "nCompra": len(compras.get(f, [])), "nVenda": len(vendas.get(f, []))}
            for f in set(compras) | set(vendas)}


def retornos_publicos():
    return sorted(ler_retornos().values(), key=lambda v: v.get("data", ""))


# --------------------------------------------------------------------------- garantias (queixas de quem já comprou)
# As análises devolvem "garantias"; aqui ficam registradas. A venda, o prazo de 90 dias e a situação vêm da
# Gestão pelas regras de Gestao/garantia_casos.py (um lugar só para os dois programas). Banco: só leitura.
GARANTIAS = os.path.join(BASE_DIR, "garantias.json")  # fora do git
_gc = {"mod": None}


def garantia_casos():
    if _gc["mod"] is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("garantia_casos", r"D:\Loja\Programa\Gestao\garantia_casos.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        _gc["mod"] = m
    return _gc["mod"]


def ler_garantias():
    try:
        with open(GARANTIAS, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def garantias_todas():
    """Queixas das conversas + as anotadas na Gestão, com a venda, o prazo e a situação que vale:
    a marcação mais recente entre a conversa, o botão do app (acoes["garantia:<chave>"]) e a Gestão."""
    gc = garantia_casos()
    reg, acoes = ler_garantias(), ler_acoes()
    con = sqlite3.connect(GESTAO_DB, uri=True, timeout=10)
    try:
        na_gestao, vendas = {c["chave"]: c for c in gc.ler(con)}, gc.vendas(con)
    finally:
        con.close()
    saida = []
    for k in {**reg, **na_gestao}:
        r, g = reg.get(k) or {}, na_gestao.get(k) or {}
        c = {**g, **{x: v for x, v in r.items() if v not in (None, "") or x not in g}}
        if g:  # o que foi corrigido na Gestão vale
            c.update({x: g[x] for x in ("produto_id", "vinculo", "venda_data", "venda_nome", "venda_comprador", "data_queixa", "obs")})
        a = acoes.get("garantia:" + k) or {}
        marcas = [(int(x.get("status_ts") or 0), x["status"]) for x in (r, g) if x.get("status")]
        if a.get("status"):
            marcas.append((int(a.get("ts") or 0), a["status"]))
        c["status_ts"], c["status"] = max(marcas, key=lambda m: m[0]) if marcas else (0, "aberto")
        c["chave"] = k
        c.pop("id", None)
        saida.append(gc.montar(c, vendas))
    saida.sort(key=lambda c: c.get("data_queixa") or "", reverse=True)
    return saida


def garantias_publicas():
    """Para o app: sem as excluídas; as encerradas somem depois de 60 dias."""
    try:
        limite = (date.today() - timedelta(days=60)).isoformat()
        fora = ("compras", "venda_comprador", "venda_preco", "serie", "origem")
        return [{x: v for x, v in c.items() if x not in fora} for c in garantias_todas()
                if c["status"] != "excluido" and (c["status"] in ("aberto", "analise") or (c.get("ultima_data") or c.get("data_queixa") or "") >= limite)]
    except Exception as exc:  # noqa: BLE001
        print(f"[garantias] {exc}")
        return []


def registrar_garantias(lista, origem_data):
    """Guarda as queixas novas e atualiza as que continuam abertas. Um caso aberto por cliente e tipo (aparelho ou
    controle). Queixa já encerrada só vira caso novo se o cliente reclamar de novo depois do encerramento.
    Devolve quantas são novas."""
    lista = [x for x in lista or [] if isinstance(x, dict) and str(x.get("problema") or "").strip()]
    if not lista:
        return 0
    gc, reg, agora, novas = garantia_casos(), ler_garantias(), int(time.time() * 1000), 0
    atuais = {c["chave"]: c for c in garantias_todas()}
    for x in lista:
        txt = lambda c, n: str(x.get(c) or "").strip()[:n]
        dia = lambda c: txt(c, 10) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", txt(c, 10)) else origem_data
        cli, tipo = chave_cliente(x), gc.tipo_queixa(txt("produto", 80))
        ultima = dia("ultima_data")
        meus = [k for k in reg if k.startswith(f"{cli}|{tipo}|")]
        k = next((m for m in meus if atuais[m]["status"] not in gc.FECHADOS), None)
        if k is None and any(ultima <= time.strftime("%Y-%m-%d", time.localtime((atuais[m]["status_ts"] or 0) / 1000)) for m in meus):
            continue  # é a mesma queixa que já foi encerrada
        antigo, inicio = reg.get(k) or {}, dia("data_queixa")
        if k is None:
            if f"{cli}|{tipo}|{inicio}" in reg:  # voltou a reclamar do que já tinha sido encerrado
                inicio = ultima
            k = f"{cli}|{tipo}|{inicio}"
            novas += 1
        novo = {"chave": k, "nome": txt("nome", 80), "canal": txt("canal", 20).lower(), "contato": txt("contato", 200),
                "produto": txt("produto", 80), "problema": txt("problema", 300), "detalhes": txt("detalhes", 500),
                "ultima_msg": txt("ultima_msg", 300), "mensagem": txt("mensagem", 600)}
        caso = {"status": "aberto", "status_ts": 0, "data_queixa": inicio, **antigo, **{c: v for c, v in novo.items() if v}}
        caso["ultima_data"] = max(ultima, antigo.get("ultima_data") or "")
        if x.get("resolvido") is True and caso["status"] != "resolvido":  # o cliente disse que deu certo / o João trocou
            caso.update(status="resolvido", status_ts=agora)
        reg[k] = caso
        atuais[k] = {**atuais.get(k, {}), **caso}
    with _lock:
        tmp = GARANTIAS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(reg, f, ensure_ascii=False, indent=1)
        os.replace(tmp, GARANTIAS)
    return novas


def registrar_garantias_da_analise(corpo, data):
    try:
        return registrar_garantias(corpo.get("garantias") or [], data)
    except Exception as exc:  # noqa: BLE001
        print(f"[garantias] {exc}")
        return 0


# --------------------------------------------------------------------------- fila de espera
FAMILIAS = [  # (família, regex) — a ordem importa: o mais específico primeiro
    ("PS5", r"\bps ?5\b|playstation ?5"), ("PS4 Pro", r"\bps ?4 ?pro\b"), ("PS4", r"\bps ?4\b|playstation ?4"),
    ("PS3", r"\bps ?3\b|playstation ?3"), ("PS2", r"\bps ?2\b|playstation ?2"),
    ("Xbox Series X", r"series ?x\b"), ("Xbox Series S", r"series ?s\b"), ("Xbox One", r"xbox ?one"), ("Xbox 360", r"xbox ?360"),
    ("Nintendo Switch", r"switch"), ("PS Vita", r"vita"), ("PSP", r"\bpsp\b"),
]


def familia(texto):
    t = unicodedata_sem_acento(str(texto or "")).lower().replace("séries", "series")
    m = re.search(r"iphone ?(\d{1,2})( ?pro ?max| ?pro| ?plus| ?mini)?", t)
    if m:
        return ("iPhone " + m.group(1) + (m.group(2) or "").title()).replace("  ", " ").strip()
    for nome, rx in FAMILIAS:
        if re.search(rx, t):
            return nome
    return ""


def unicodedata_sem_acento(s):
    import unicodedata
    return "".join(ch for ch in unicodedata.normalize("NFD", s) if not unicodedata.combining(ch))


def ler_espera():
    try:
        with open(ESPERA, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def gravar_espera(reg):
    with _lock:
        tmp = ESPERA + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(reg, f, ensure_ascii=False, indent=1)
        os.replace(tmp, ESPERA)


def valor_reais(v):
    try:
        n = float(re.sub(r"[^\d,.]", "", str(v)).replace(".", "").replace(",", ".")) if isinstance(v, str) else float(v or 0)
    except ValueError:
        return 0
    return round(n, 2) if 50 <= n <= 100000 else 0


def orcamento_aprovado(acoes, k, e):
    """Valor do orçamento que o cliente APROVOU (o do João no app vale mais que o da análise); 0 se não aprovou."""
    m = acoes.get("orc:" + k) or {}
    if "valor" in m:
        return float(m.get("valor") or 0)
    return float(e.get("orcamento") or 0) if e.get("aprovado") else 0


def posicao_fila(acoes, k, e):
    """Ordem da fila: orçamento aprovado mais alto primeiro; depois a ordem do João (▲▼); depois quem entrou antes."""
    lista = acoes.get("ordem:" + (e.get("familia") or ""), {}).get("lista") or []
    return (0 if e.get("prioridade") else 1, -orcamento_aprovado(acoes, k, e),
            lista.index(k) if k in lista else 10 ** 6, e.get("desde") or "")


def ordenar_fila(acoes, itens):
    """[(chave, espera)] na ordem da fila, por família. Quem tem "posicao" (posição fixa pedida pelo João, 1 = primeiro)
    é encaixado nessa posição dentro da fila do modelo; os demais seguem posicao_fila."""
    por_fam = {}
    for k, e in sorted(itens, key=lambda x: posicao_fila(acoes, x[0], x[1])):
        por_fam.setdefault(e.get("familia") or "", []).append((k, e))
    saida = []
    for lista in por_fam.values():
        fixos = sorted((x for x in lista if x[1].get("posicao")), key=lambda x: int(x[1]["posicao"]))
        resto = [x for x in lista if not x[1].get("posicao")]
        for x in fixos:
            resto.insert(max(0, int(x[1]["posicao"]) - 1), x)
        saida += resto
    return saida


# Prioridade pedida pelo João para um cliente que ainda não apareceu nas coletas: fica pendente aqui (nome +
# família) e é aplicada quando a análise registrar esse cliente na fila. Cliente com "prioridade" vai para o topo.
PRIO_PENDENTE = os.path.join(BASE_DIR, "espera_prioridade.json")


def _norm_nome(t):
    t = unicodedata_sem_acento(str(t or "")).lower()
    return re.findall(r"[a-z]+", t)


def aplicar_prioridade_pendente(reg):
    try:
        with open(PRIO_PENDENTE, encoding="utf-8") as f:
            pend = json.load(f)
    except (OSError, ValueError):
        return False
    resta, mudou = [], False
    for p in pend:
        alvo = _norm_nome(p.get("nome"))
        desde = time.strftime("%Y-%m-%d", time.localtime((p.get("ts") or 0) / 1000))
        # nome completo bate; ou só o primeiro nome, em quem entrou na fila a partir do dia do pedido
        achou = [k for k, v in reg.items() if v.get("familia") == p.get("familia") and alvo
                 and (all(w in _norm_nome(v.get("nome")) for w in alvo)
                      or (_norm_nome(v.get("nome"))[:1] == alvo[:1] and (v.get("desde") or "") >= desde))]
        if achou:
            for k in achou:
                reg[k]["prioridade"] = p.get("ts") or int(time.time() * 1000)
            print(f"[espera] prioridade aplicada: {p.get('nome')} -> {achou}")
            mudou = True
        else:
            resta.append(p)
    if mudou:
        with open(PRIO_PENDENTE, "w", encoding="utf-8") as f:
            json.dump(resta, f, ensure_ascii=False, indent=1)
    return mudou


def registrar_espera(lista, origem_data):
    """Cliente esperando um modelo: chave = cliente + família. Fica até 120 dias (ou até vender/excluir)."""
    reg = ler_espera()
    for x in lista or []:
        if not isinstance(x, dict):
            continue
        fam = familia(x.get("produto"))
        if not fam:
            continue
        k = chave_cliente(x) + "|" + fam
        antigo = reg.get(k, {})
        reg[k] = {**antigo, "nome": str(x.get("nome") or "")[:80], "canal": str(x.get("canal") or "")[:20],
                  "contato": str(x.get("contato") or "")[:200], "produto": str(x.get("produto") or "")[:80], "familia": fam,
                  "detalhes": str(x.get("detalhes") or "")[:300], "pedido": str(x.get("pedido") or "")[:300],
                  "mensagem": str(x.get("mensagem") or "")[:600],
                  "desde": antigo.get("desde") or origem_data, "ts": int(time.time() * 1000)}
        # orçamento passado ao cliente e se ele aprovou (a ronda que não fala nisso mantém o que já sabia)
        orc = valor_reais(x.get("orcamento"))
        if orc:
            reg[k]["orcamento"] = orc
            reg[k]["aprovado"] = bool(x.get("aprovado"))
    aplicar_prioridade_pendente(reg)
    limite = (date.today() - timedelta(days=120)).isoformat()
    reg = {k: v for k, v in reg.items() if (v.get("desde") or "") >= limite}
    gravar_espera(reg)
    verificar_espera()
    return reg


def estoque_disponivel():
    """Itens 'Aguardando venda' na Gestão (só leitura), com a família de cada um."""
    try:
        c = sqlite3.connect(GESTAO_DB, uri=True, timeout=10)
        linhas = c.execute("select uid, coalesce(nullif(console_nome,''),nome), nome, preco_previsto, data_compra from produtos "
                           "where (data_venda is null or data_venda='') and status_item='Aguardando venda'").fetchall()
        c.close()
    except sqlite3.Error as exc:
        print(f"[espera] não consegui ler a Gestão: {exc}")
        return []
    saida = []
    # acessórios não contam como "chegou o videogame"; aparelho com preço muito abaixo do normal é defeito/peça
    acessorio = re.compile(r"\b(controle|jogo|cabo|fonte|capa|case|headset|fone|carregador|skin|suporte|base|pe[cç]a|placa|sucata|defeito|feira do rolo)\b", re.I)
    minimo = {"PS5": 2500, "Xbox Series X": 2500, "Xbox Series S": 1500, "PS4 Pro": 1200, "PS4": 800, "Xbox One": 700,
              "Nintendo Switch": 1000, "PS3": 300}
    for uid, console, nome, prev, dc in linhas:
        texto = f"{console} {nome}"
        fam = familia(texto)
        if not fam or acessorio.search(texto):
            continue
        if prev and fam in minimo and float(prev) < minimo[fam]:
            continue
        if fam:
            saida.append({"uid": uid, "item": (console or nome or "")[:120], "familia": fam, "preco": prev, "compra": dc})
    return saida


def atende(espera, item):
    """O item do estoque atende o que o cliente pediu? Além da família, confere armazenamento e leitor/digital."""
    desejo = unicodedata_sem_acento(f"{espera.get('produto') or ''} {espera.get('detalhes') or ''}").lower()
    t = unicodedata_sem_acento(str(item.get("item") or "")).lower()
    # armazenamento: "1TB" pedido (e não "não quer 1TB") → item precisa ser 1TB; PS5 Fat/original e "825" são 825GB
    if re.search(r"\b1 ?tb\b", desejo) and not re.search(r"nao quer[^.]{0,20}1 ?tb", desejo):
        tem_1tb = re.search(r"\b1 ?tb\b", t) or ("slim" in t and "825" not in t)
        if not tem_1tb:
            return False
    if re.search(r"\b2 ?tb\b", desejo) and not re.search(r"\b2 ?tb\b", t):
        return False
    if re.search(r"\b512 ?gb?\b", desejo) and re.search(r"\b1 ?tb\b", t):
        pass  # quem pede 512 aceita maior
    # leitor x digital
    quer_digital = "digital" in desejo and not re.search(r"leitor|disco|midia fisica", desejo)
    quer_leitor = bool(re.search(r"com leitor|leitor de disco|midia fisica|com disco", desejo))
    if quer_digital and "digital" not in t:
        return False
    if quer_leitor and "digital" in t:
        return False
    return True


STATUS_FILA = {"Aguardando venda": "disponivel", "Chegando": "chegando"}  # "Aguardando envio" (vendedor ainda não mandou) fica de fora
_miniaturas = {}


def foto_grande(caminho):
    """Foto em tamanho de tela (JPEG ~1080px) para ampliar no app; cacheada pelo arquivo."""
    if not caminho or not os.path.exists(caminho):
        return ""
    chave = ("g", caminho, os.path.getmtime(caminho))
    if chave not in _miniaturas:
        try:
            from PIL import Image, ImageOps
            import base64
            import io
            with Image.open(caminho) as im:
                im = ImageOps.exif_transpose(im).convert("RGB")
                im.thumbnail((1080, 1080))
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=70, optimize=True)
            _miniaturas[chave] = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
        except Exception as exc:  # noqa: BLE001
            print(f"[vendas] foto grande {caminho}: {exc}")
            _miniaturas[chave] = ""
    return _miniaturas[chave]


def fotos_estoque_grandes():
    """{uid: [fotos grandes]} só dos videogames que atendem alguma venda marcada (aba Vendas), até 4 fotos cada.
    Vai num arquivo separado do Gist (fotos_estoque.json), só quando muda."""
    uids = [u["uid"] for u in estoque_fila() if any(k.startswith("venda:") for k in u.get("atende") or [])]
    if not uids:
        return {}
    try:
        c = sqlite3.connect(GESTAO_DB, uri=True, timeout=10)
        linhas = c.execute(f"select uid, fotos from produtos where uid in ({','.join('?' * len(uids))})", uids).fetchall()
        c.close()
    except sqlite3.Error:
        return {}
    saida = {}
    for uid, fotos in linhas:
        try:
            lista = json.loads(fotos) if fotos else []
        except ValueError:
            lista = []
        grandes = [g for g in (foto_grande(p) for p in lista[:4]) if g]
        if grandes:
            saida[uid] = grandes
    return saida


def miniatura(caminho):
    """Primeira foto do item reduzida (JPEG ~240px em data URI) para ir no Gist sem pesar."""
    if not caminho or not os.path.exists(caminho):
        return ""
    chave = (caminho, os.path.getmtime(caminho))
    if chave not in _miniaturas:
        try:
            from PIL import Image, ImageOps
            import base64
            import io
            with Image.open(caminho) as im:
                im = ImageOps.exif_transpose(im).convert("RGB")
                im.thumbnail((240, 240))
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=68, optimize=True)
            _miniaturas[chave] = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
        except Exception as exc:  # noqa: BLE001
            print(f"[espera] miniatura {caminho}: {exc}")
            _miniaturas[chave] = ""
    return _miniaturas[chave]


# serviço (limpeza, manutenção, conserto...) não usa videogame do estoque
SERVICO = re.compile(r"servi[cç]o|limpeza|manuten[cç][aã]o|conserto|reparo|troca de pasta", re.I)


def itens_de_vendas(acoes):
    """Videogames das vendas marcadas (a lista mais nova de cada cliente vale), de 3 dias atrás em diante:
    [(chave do item 'venda:<cliente>:<data>#<i>', família, descrição)]. Acessório/taxa não entra."""
    por_cliente = {}
    for dia in sorted(dias_locais() + noites_locais(), key=lambda d: d.get("geradoEm") or 0):
        for v in dia.get("agendadas") or []:
            if isinstance(v, dict):
                por_cliente[chave_cliente(v)] = v
    limite = (date.today() - timedelta(days=3)).isoformat()
    nao_console = re.compile(r"^\W*(\d+\s*x?\s*)?(controle|jogo|cabo|fonte|capa|case|headset|fone|carregador|skin|suporte|base|taxa|frete|entrega|garantia)", re.I)
    saida = []
    for ck, v in por_cliente.items():
        if (v.get("data") or "") < limite:
            continue
        vk = f"venda:{ck}:{v.get('data')}"
        if acoes.get(vk, {}).get("cancelada") or acoes.get(vk, {}).get("concluida"):
            continue
        for i, it in enumerate(v.get("itens") or []):
            desc = str((it or {}).get("descricao") or "")
            fam = familia(desc)
            if fam and not nao_console.search(desc) and not SERVICO.search(desc):
                saida.append((f"{vk}#{i}", fam, desc))
    return saida


def estoque_fila(reg=None):
    """Unidades na Gestão (disponíveis e a caminho) dos modelos que alguém da fila espera, com foto, custo e
    para qual cliente cada uma vai: o primeiro da fila fica com a primeira unidade que atende (disponível antes
    de chegando; dentro disso, a comprada há mais tempo)."""
    reg = ler_espera() if reg is None else reg
    acoes = ler_acoes()
    fila = [(k, e) for k, e in reg.items()
            if not acoes.get(k.split("|")[0], {}).get("excluido") and not acoes.get(k.split("|")[0], {}).get("vendido")]
    familias = {e.get("familia") for _, e in fila}
    # videogames das vendas marcadas também entram (a aba Vendas mostra qual unidade vai ser entregue)
    itens_venda = itens_de_vendas(acoes)
    familias |= {fam for _, fam, _ in itens_venda}
    if not familias:
        return []
    try:
        c = sqlite3.connect(GESTAO_DB, uri=True, timeout=10)
        linhas = c.execute(
            "select uid, coalesce(nullif(trim(console_nome),''),nome), nome, status_item, preco_compra, custo_reparo, "
            "preco_previsto, reparo, data_compra, fotos from produtos where (data_venda is null or data_venda='') "
            "and status_item in ('Aguardando venda','Chegando')").fetchall()
        c.close()
    except sqlite3.Error as exc:
        print(f"[espera] não consegui ler a Gestão: {exc}")
        return []
    acessorio = re.compile(r"\b(controle|jogo|cabo|fonte|capa|case|headset|fone|carregador|skin|suporte|base|pe[cç]a|placa|sucata|defeito|feira do rolo)\b", re.I)
    minimo = {"PS5": 2500, "Xbox Series X": 2500, "Xbox Series S": 1500, "PS4 Pro": 1200, "PS4": 800, "Xbox One": 700,
              "Nintendo Switch": 1000, "PS3": 300}
    unidades = []
    for uid, console, nome, status, compra, reparo_v, prev, reparo, dc, fotos in linhas:
        texto = f"{console} {nome}"
        fam = familia(texto)
        if fam not in familias or acessorio.search(texto.split("|")[0]):
            continue
        if prev and fam in minimo and float(prev) < minimo[fam]:
            continue  # preço muito abaixo do normal: defeito/peça
        try:
            lista_fotos = json.loads(fotos) if fotos else []
        except ValueError:
            lista_fotos = []
        unidades.append({"uid": uid, "item": (console or nome or "").strip()[:120], "nome": (nome or "").strip()[:200],
                         "familia": fam, "status": status, "situacao": STATUS_FILA[status],
                         "custo": round(float(compra or 0) + float(reparo_v or 0), 2), "preco": prev, "compra": dc,
                         "foto": miniatura(lista_fotos[0]) if lista_fotos else "", "para": "", "paraNome": ""})
    unidades.sort(key=lambda u: (u["familia"], u["situacao"] != "disponivel", u["compra"] or ""))
    for u in unidades:  # quem (fila e itens de venda) essa unidade atende — o app faz a divisão na hora
        u["atende"] = [k for k, e in fila if e.get("familia") == u["familia"] and atende(e, u)] +                       [k for k, fam, desc in itens_venda if fam == u["familia"] and atende({"produto": desc}, u)]
    usadas = set()
    for k, e in ordenar_fila(acoes, fila):
        fora = set(acoes.get(k.split("|")[0], {}).get("semUnidade") or [])  # unidades que o João desvinculou dele
        u = next((u for u in unidades if u["uid"] not in usadas and u["uid"] not in fora and k in u["atende"]), None)
        if u:
            usadas.add(u["uid"])
            u["para"], u["paraNome"] = k, e.get("nome") or ""
    return unidades


def cliente_fora_da_fila(acoes, k, e):
    a = acoes.get(k.split("|")[0], {})
    if a.get("excluido"):
        return True
    # vendido DEPOIS de entrar na fila = comprou (sai da fila); vendido antes = cliente antigo esperando outro
    if a.get("vendido"):
        vend = time.strftime("%Y-%m-%d", time.localtime((a.get("vendidoEm") or a.get("ts") or 0) / 1000))
        return vend >= (e.get("desde") or "")
    return False


def alocar_disponiveis(reg, unidades, acoes):
    """Igual ao app: venda marcada reserva primeiro; depois vínculo manual; depois a ordem da fila
    (acoes['ordem:<modelo>']), pulando o que o João desvinculou. Só unidades DISPONÍVEIS. Devolve {chave: unidade}."""
    disp = [u for u in unidades if u.get("situacao") == "disponivel"]
    reservadas = set()
    itens = sorted({k for u in disp for k in u.get("atende") or [] if k.startswith("venda:")})
    for k in itens:  # manual primeiro
        uid = acoes.get(k, {}).get("uid")
        if uid and uid not in reservadas and any(u["uid"] == uid for u in disp):
            reservadas.add(uid)
    for k in itens:
        if acoes.get(k, {}).get("uid") in reservadas:
            continue
        cand = [u for u in disp if u["uid"] not in reservadas and k in (u.get("atende") or [])]
        if cand:
            reservadas.add(cand[0]["uid"])
    # quem tem venda marcada do modelo (videogame reservado) não pega outro da fila
    com_venda = {k[len("venda:"):].rsplit(":", 1)[0] + "|" + u["familia"]
                 for u in unidades for k in u.get("atende") or [] if k.startswith("venda:")}
    ativos = [(k, e) for k, e in reg.items() if not cliente_fora_da_fila(acoes, k, e) and k not in com_venda]
    ativos = ordenar_fila(acoes, ativos)
    dono, usados = {}, set(reservadas)
    manuais = []
    for k, e in ativos:
        v = (acoes.get(k.split("|")[0], {}).get("vinculos") or {}).get(e.get("familia"))
        if v and v.get("uid") not in usados and any(u["uid"] == v.get("uid") for u in disp):
            manuais.append((v.get("em") or 0, k, v["uid"]))
    for _, k, uid in sorted(manuais, reverse=True):
        if k not in dono and uid not in usados:
            dono[k] = next(u for u in disp if u["uid"] == uid)
            usados.add(uid)
    for k, e in ativos:
        if k in dono:
            continue
        fora = set(acoes.get(k.split("|")[0], {}).get("semUnidade") or [])
        u = next((u for u in disp if u["uid"] not in usados and u["uid"] not in fora and k in (u.get("atende") or [])), None)
        if u:
            dono[k] = u
            usados.add(u["uid"])
    return dono


def verificar_espera(notificar=True):
    """Videogame que ficou DISPONÍVEL vai para o primeiro da fila (ordem do João); só esse cliente ganha
    'chegou' e a notificação (1x por unidade)."""
    reg = ler_espera()
    if not reg:
        return []
    acoes = ler_acoes()
    dono = alocar_disponiveis(reg, estoque_fila(reg), acoes)
    novos = []
    for k, e in reg.items():
        u = dono.get(k)
        if not u:
            if e.get("chegou"):
                e["chegou"] = None  # a unidade foi para outro (venda, ordem da fila) ou saiu do estoque
            continue
        avisados = set(e.get("avisados") or [])
        opcoes = [{"item": u["item"], "preco": u["preco"]}]
        if not e.get("chegou") or e["chegou"].get("uid") != u["uid"]:
            e["chegou"] = {"uid": u["uid"], "item": u["item"], "preco": u["preco"], "em": int(time.time() * 1000), "opcoes": opcoes}
        if u["uid"] not in avisados:
            e["avisados"] = sorted(avisados | {u["uid"]})
            novos.append(e)
    gravar_espera(reg)
    if novos and notificar:
        por_familia = {}
        for e in novos:
            por_familia.setdefault(e["familia"], []).append(e)
        for fam, lista in por_familia.items():
            nomes = ", ".join(x.get("nome") or "?" for x in lista[:4]) + (f" e mais {len(lista) - 4}" if len(lista) > 4 else "")
            enviar_push({"title": f"🔔 Chegou {fam}! Vez de {nomes}"[:90],
                         "body": f"{lista[0]['chegou']['item']} — o primeiro da fila", "tag": "retomazera-espera-" + fam, "data": "espera"})
        try:
            publicar_gist()
        except Exception as exc:  # noqa: BLE001
            print(f"[gist] publicar: {exc}")
        print(f"[espera] chegou: {', '.join(e['familia'] + ' → ' + (e.get('nome') or '?') for e in novos)}")
    return novos


def espera_publica():
    return sorted(({**v, "chave": k} for k, v in ler_espera().items()), key=lambda v: v.get("desde") or "")


# --------------------------------------------------------------------------- acordar o perfil do Chrome
# A extensão só roda com o perfil do Chrome dela carregado. Se o João fecha a janela desse perfil, o Chrome
# descarrega o perfil e as rondas param. Quando uma coleta está atrasada, o servidor abre o perfil em segundo
# plano (--no-startup-window: sem janela; a extensão acorda e faz a coleta sozinha).
EXT_ID = "gelgeedohiaddohndapaekejjogjgpja"
RONDAS_H = [8, 10, 12, 14, 16, 18, 20, 22]
CHROME_EXE = next((c for c in (os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
                               os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
                               os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"))
                   if os.path.exists(c)), "")
_acordar = {"tentativas": {}, "ultimo": 0, "ping": 0, "modo": {}}


def perfil_da_extensao():
    """Pasta do perfil do Chrome em que a extensão está configurada para coletar o WhatsApp."""
    ud = os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\User Data")
    try:
        perfis = [n for n in os.listdir(ud) if n == "Default" or n.startswith("Profile ")]
    except OSError:
        return ""
    for n in perfis:
        pasta = os.path.join(ud, n, "Local Extension Settings", EXT_ID)
        try:
            dados = b"".join(open(os.path.join(pasta, a), "rb").read() for a in os.listdir(pasta)
                             if a.endswith((".log", ".ldb")))
        except OSError:
            continue
        if b'"whatsapp":true' in dados and b'"fontes"' in dados:
            return n
    return ""


def coleta_atrasada():
    """Qual coleta deveria ter chegado e não chegou ('' = nenhuma)."""
    agora = time.localtime()
    h, hoje = agora.tm_hour, time.strftime("%Y-%m-%d", agora)
    if h < 6:
        return ""
    pasta = os.path.join(PASTA_COLETAS, hoje)
    tem = lambda *p: os.path.isdir(os.path.join(pasta, *p)) and any(
        a.endswith(".json") for a in os.listdir(os.path.join(pasta, *p)))
    if not os.path.exists(os.path.join(pasta, "whatsapp.json")):
        return f"{hoje}:dia"
    if h >= 21:
        return "" if tem("noite") else f"{hoje}:noite"
    slot = max([x for x in RONDAS_H if x <= h], default=None)
    if slot is None or agora.tm_min < 10 and h == slot:  # dá 10 min para a extensão fazer sozinha
        return ""
    inicio_slot = time.mktime((agora.tm_year, agora.tm_mon, agora.tm_mday, slot, 0, 0, 0, 0, -1))
    if os.path.getmtime(os.path.join(pasta, "whatsapp.json")) > inicio_slot - 45 * 60:
        return ""  # a coleta do dia acabou de cobrir esse horário (a extensão pula essa ronda)
    return "" if tem("rondas", f"{slot:02d}") else f"{hoje}:ronda{slot}"


def extensao_ativa():
    """A extensão deu sinal nos últimos 3 min? (ping, gravação no armazenamento dela ou coleta chegando)."""
    agora = time.time()
    if agora - _acordar["ping"] < 3 * 60:
        return True
    perfil = perfil_da_extensao()
    pasta = os.path.join(os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\User Data"), perfil, "Local Extension Settings", EXT_ID)
    try:
        if perfil and any(agora - os.path.getmtime(os.path.join(pasta, a)) < 3 * 60 for a in os.listdir(pasta)):
            return True
    except OSError:
        pass
    hoje = os.path.join(PASTA_COLETAS, time.strftime("%Y-%m-%d"))
    for raiz, _, nomes in os.walk(hoje):
        if any(n.endswith(".json") and agora - os.path.getmtime(os.path.join(raiz, n)) < 8 * 60 for n in nomes):
            return True  # uma coleta está chegando agora
    return False


def acordar_perfil():
    """Coleta atrasada e a extensão sem dar sinal (ping) há 3 min: carrega o perfil dela. 1ª vez sem janela
    (--no-startup-window); se mesmo assim ela não der sinal, abre o perfil numa janela minimizada."""
    falta = coleta_atrasada()
    if not falta or not CHROME_EXE or extensao_ativa():
        return
    n = _acordar["tentativas"].get(falta) or 0
    if n >= 4 or time.time() - _acordar["ultimo"] < (4 * 60 if n == 1 else 20 * 60):
        return
    perfil = perfil_da_extensao()
    if not perfil:
        print(f"[chrome] {time.strftime('%H:%M')} coleta atrasada ({falta}), mas não achei o perfil da extensão")
        return
    _acordar["ultimo"] = time.time()
    _acordar["tentativas"][falta] = n + 1
    com_janela = n >= 1  # a tentativa sem janela não fez a extensão acordar
    # a página /acordar avisa o que é; a extensão (3.6+) fecha essa janela assim que acorda
    args = [CHROME_EXE, f"--profile-directory={perfil}"] + (["--new-window", f"http://127.0.0.1:{PORT}/acordar"] if com_janela else ["--no-startup-window"])
    try:
        subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                         creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        print(f"[chrome] {time.strftime('%H:%M')} coleta atrasada ({falta}): abri o perfil '{perfil}' "
              + ("numa janela (sem janela não acordou)" if com_janela else "em segundo plano"))
    except OSError as exc:
        print(f"[chrome] não consegui abrir o perfil: {exc}")


def laco_acordar():
    time.sleep(4 * 60)  # depois de ligar o PC, o Chrome abre sozinho e a extensão tenta primeiro
    while True:
        try:
            acordar_perfil()
        except Exception as exc:  # noqa: BLE001
            print(f"[chrome] {exc}")
        time.sleep(60)


# --------------------------------------------------------------------------- venda lançada direto na Gestão
# O João às vezes lança a venda direto na Gestão (troca, venda mais detalhada). Se o telefone do comprador é
# de um cliente que o Retomazera conhece (lista, vendas, retornos, fila), o cliente vira "vendido" (sai das
# sugestões e dos retornos) e a venda aparece concluída na aba Vendas (com custo e lucro da Gestão).
def clientes_conhecidos():
    """Últimos 8 dígitos do telefone → cliente do WhatsApp (o registro mais novo vale)."""
    conh = {}
    def pega(x):
        if isinstance(x, dict) and str(x.get("canal") or "").lower() == "whatsapp":
            dig = re.sub(r"\D", "", str(x.get("contato") or ""))
            if len(dig) >= 10:
                conh[dig[-8:]] = {"nome": x.get("nome") or "", "canal": "whatsapp", "contato": x.get("contato")}
    for x in list(ler_espera().values()) + list(ler_retornos().values()):
        pega(x)
    for dia in sorted(dias_locais(30) + noites_locais(10), key=lambda d: d.get("geradoEm") or 0):
        for x in (dia.get("itens") or []) + (dia.get("agendadas") or []) + (dia.get("confirmar") or []):
            pega(x)
    return conh


def vendas_direto_gestao():
    desde = (date.today() - timedelta(days=3)).isoformat()
    try:
        c = sqlite3.connect(GESTAO_DB, uri=True, timeout=10)
        vendas = c.execute("select uid, nome, preco_venda, data_venda, tel_comprador, nome_comprador from produtos "
                           "where data_venda>=? and coalesce(preco_venda,0)>0 and coalesce(tel_comprador,'')<>''", (desde,)).fetchall()
        trocas = {}
        for nome, de in c.execute("select nome, troca_de from produtos where coalesce(troca_de,'')<>''"):
            trocas.setdefault(de, []).append((nome or "").strip())
        c.close()
    except sqlite3.Error as exc:
        print(f"[gestão] vendas diretas: {exc}")
        return 0
    if not vendas:
        return 0
    acoes, conh = ler_acoes(), clientes_conhecidos()
    # vendas que o PRÓPRIO Retomazera lançou na Gestão não são "vendas diretas": remarcá-las aqui
    # sobrescrevia a ação sem o formulário da venda, e em 22/11/2026 isso fez 4 vendas serem desfeitas
    lancados = {it.get("uid") for r in ler_lancadas().values() if isinstance(r, dict)
                for it in (r.get("itens") or []) if isinstance(it, dict)}
    novas, agora = {}, int(time.time() * 1000)
    por_cliente = {}
    for uid, nome, pv, dv, tel, comp in vendas:
        dig = re.sub(r"\D", "", tel or "")[-8:]
        if len(dig) != 8 or dig not in conh or uid in lancados or (acoes.get(f"gestao:{uid}") or {}).get("cliente"):
            continue
        por_cliente.setdefault((dig, dv), []).append((uid, (nome or "").strip(), float(pv), comp or ""))
    for (dig, dv), itens in por_cliente.items():
        cli = conh[dig]
        k = f"whatsapp:{dig}"
        # já existe venda marcada desse cliente perto da data? conclui ela em vez de criar outra
        existente = None
        # a lista mais nova vale (igual ao app): a última venda marcada desse cliente perto da data
        for dia in sorted(dias_locais(30) + noites_locais(10), key=lambda d: d.get("geradoEm") or 0):
            for a in dia.get("agendadas") or []:
                if isinstance(a, dict) and chave_cliente(a) == k and a.get("data") and \
                        (date.fromisoformat(dv) - timedelta(days=7)).isoformat() <= a["data"] <= (date.fromisoformat(dv) + timedelta(days=3)).isoformat():
                    existente = a
        if existente:
            vk = f"venda:{k}:{existente['data']}"
        else:
            vk = f"venda:{k}:{dv}"
            entrada = ", ".join(n for uid, *_ in itens for n in trocas.get(uid, []))
            nova = {"nome": cli["nome"] or itens[0][3], "canal": "whatsapp", "contato": cli["contato"], "data": dv, "hora": "",
                    "local": "", "entrega": "", "itens": [{"descricao": n, "valor": v} for _, n, v, _ in itens],
                    "total": round(sum(v for _, _, v, _ in itens), 2), "pagamento": "", "entrada": entrada,
                    "status": "confirmada", "observacoes": "Venda lançada direto na Gestão.", "resumo": ""}
            arq = os.path.join(PASTA_DIAS, dv + ".json")
            try:
                with open(arq, encoding="utf-8") as f:
                    dia = json.load(f)
            except (OSError, ValueError):
                dia = {"data": dv, "geradoEm": agora, "resumo": "", "fontes": {}, "itens": [], "agendadas": []}
            ag = {chave_cliente(a): a for a in dia.get("agendadas") or [] if isinstance(a, dict)}
            ag[k] = nova
            dia["agendadas"] = list(ag.values())
            with open(arq + ".tmp", "w", encoding="utf-8") as f:
                json.dump(dia, f, ensure_ascii=False, indent=1)
            os.replace(arq + ".tmp", arq)
        if not (acoes.get(vk) or {}).get("concluida"):
            novas[vk] = {**(acoes.get(vk) or {}), "nome": cli["nome"], "canal": "whatsapp", "data": vk.rsplit(":", 1)[1],
                         "concluida": True, "obs": (acoes.get(vk) or {}).get("obs") or "Lançada direto na Gestão", "ts": agora}
        a = acoes.get(k) or {}
        inicio_dv = int(time.mktime(time.strptime(dv, "%Y-%m-%d")) * 1000)
        if not a.get("vendido") or (a.get("vendidoEm") or 0) < inicio_dv:
            novas[k] = {**a, "nome": cli["nome"], "canal": "whatsapp", "contato": cli["contato"], "vendido": True,
                        "vendidoEm": agora, "ts": agora}
        for uid, *_ in itens:
            novas[f"gestao:{uid}"] = {"cliente": k, "ts": agora}
        print(f"[gestão] venda lançada direto na Gestão: {cli['nome']} ({dv}) → marcada no Retomazera")
    if novas:
        gravar_acoes(novas)
    return len(novas)


def laco_espera():
    assinatura = None
    while True:
        try:
            verificar_espera()
            if vendas_direto_gestao():
                publicar_gist()
            verificar_semana_desatualizada()
            # estoque mudou na Gestão (chegou, vendeu, mudou custo/foto)? republica para a aba Fila do celular
            atual = json.dumps([[u["uid"], u["status"], u["custo"], u["preco"], u["para"], bool(u["foto"])] for u in estoque_fila()])
            if assinatura is not None and atual != assinatura:
                publicar_gist()
            assinatura = atual
        except Exception as exc:  # noqa: BLE001
            print(f"[espera] {exc}")
        time.sleep(600)


# --------------------------------------------------------------------------- ações dos cards
def ler_acoes():
    try:
        with open(ACOES, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def juntar_acoes(a, b):
    """Por cliente, vale a ação mais recente (ts)."""
    r = dict(a)
    for k, v in (b or {}).items():
        if isinstance(v, dict) and (k not in r or (v.get("ts") or 0) >= (r[k].get("ts") or 0)):
            r[k] = v
    return r


def gravar_acoes(novas):
    """Junta no arquivo local e devolve o mapa completo."""
    with _lock:
        tudo = juntar_acoes(ler_acoes(), novas)
        tmp = ACOES + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(tudo, f, ensure_ascii=False, indent=1)
        os.replace(tmp, ACOES)
    return tudo


# --------------------------------------------------------------------------- lançar a venda na Gestão
# O app manda, junto com o "✅ Vendido" (acoes[venda:...].gestao), os mesmos campos do formulário de venda
# da Gestão: preço, data, comprador, origem, formas de pagamento com valor e recebedor, parcelas do fiado.
# Aqui isso vira o UPDATE no produto (a unidade da venda) — os gatilhos da Gestão marcam atualizado_em,
# então o programa do PC recarrega sozinho e o celular da Gestão recebe pela sincronização.
CAMPOS_VENDA = ["preco_venda", "data_venda", "nome_comprador", "tel_comprador", "origem_venda",
                "pag_cartao", "pag_pix", "pag_dinheiro", "pag_fiado", "val_cartao", "val_pix", "val_dinheiro", "val_fiado",
                "rec_cartao_tipo", "rec_cartao_nome", "rec_pix_tipo", "rec_pix_nome", "rec_fiado_tipo", "rec_fiado_nome",
                "observacoes"]


def ler_lancadas():
    try:
        with open(LANCADAS, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def gravar_lancadas(d):
    tmp = LANCADAS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, LANCADAS)


def lancadas_publicas():
    return {k: {"ok": bool(v.get("ok")), "em": v.get("em"), "ts": v.get("tentou"), "erro": v.get("erro") or "",
                "itens": [i.get("nome") or "" for i in v.get("itens") or []]} for k, v in ler_lancadas().items()}


def opcoes_gestao():
    """Opções do formulário de venda: origens e os recebedores já usados em cada forma (mais usados primeiro)."""
    rec, vendas = {}, []
    try:
        c = sqlite3.connect(GESTAO_DB, uri=True, timeout=10)
        for k in ("cartao", "pix", "fiado"):
            rec[k] = [{"tipo": t, "nome": n} for t, n, _ in c.execute(
                f"select rec_{k}_tipo, trim(rec_{k}_nome), count(*) from produtos where pag_{k}=1 and coalesce(rec_{k}_tipo,'')!='' "
                f"group by 1, 2 order by 3 desc, max(data_venda) desc limit 6")]
        # vendas dos últimos dias: venda lançada direto na Gestão aparece no card (achada pelo telefone ou,
        # sem telefone na conversa, pela origem + produto)
        desde = time.strftime("%Y-%m-%d", time.localtime(time.time() - 15 * 86400))
        for uid, nome, compra, reparo, pv, dv, tel, comp, orig in c.execute(
                "select uid, nome, preco_compra, custo_reparo, preco_venda, data_venda, tel_comprador, nome_comprador, "
                "origem_venda from produtos where data_venda>=? and coalesce(preco_venda,0)>0", (desde,)):
            dig = re.sub(r"\D", "", tel or "")[-8:]
            vendas.append({"uid": uid, "nome": (nome or "").strip()[:200], "familia": familia(nome or ""),
                           "custo": round(float(compra or 0) + float(reparo or 0), 2),
                           "preco_venda": float(pv), "data_venda": dv, "tel": dig if len(dig) == 8 else "",
                           "comprador": (comp or "").strip()[:80], "origem": orig or ""})
        c.close()
    except sqlite3.Error as exc:
        print(f"[gestão] opções: {exc}")
    return {"origens": ORIGENS_GESTAO, "recebedores": rec, "vendas": vendas}


def _num(v):
    try:
        return round(float(str(v).replace(",", ".")), 2) if v not in (None, "") else 0.0
    except ValueError:
        return 0.0


def _campos_do_item(it):
    """Payload do app → colunas da Gestão (mesmas regras do _salvar do FormProduto). Erro → ValueError."""
    pv = _num(it.get("preco_venda"))
    dv = str(it.get("data_venda") or "")
    if pv <= 0:
        raise ValueError("preço de venda vazio")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", dv):
        raise ValueError("data da venda inválida")
    pag, val, rec = it.get("pag") or {}, it.get("val") or {}, it.get("rec") or {}
    d = {"preco_venda": pv, "data_venda": dv,
         "nome_comprador": str(it.get("nome_comprador") or "").strip()[:120],
         "tel_comprador": str(it.get("tel_comprador") or "").strip()[:40],
         "origem_venda": it.get("origem_venda") if it.get("origem_venda") in ORIGENS_GESTAO else ""}
    if not any(pag.get(k) for k in ("cartao", "pix", "dinheiro", "fiado")):
        raise ValueError("marque a forma de pagamento")
    for k in ("cartao", "pix", "dinheiro", "fiado"):
        d[f"pag_{k}"] = 1 if pag.get(k) else 0
        d[f"val_{k}"] = _num(val.get(k)) if pag.get(k) else 0.0
    for k in ("cartao", "pix", "fiado"):
        r = rec.get(k) or {}
        tipo = r.get("tipo") if pag.get(k) and r.get("tipo") in ("CPF", "CNPJ", "Dinheiro") else ""
        if pag.get(k) and not tipo:
            raise ValueError(f"escolha quem recebeu o {'cartão' if k == 'cartao' else k}")
        d[f"rec_{k}_tipo"] = tipo
        d[f"rec_{k}_nome"] = str(r.get("nome") or "").strip()[:60] if tipo and tipo != "Dinheiro" else ""
    parcelas = []
    if pag.get("fiado"):
        for i, p in enumerate(it.get("parcelas") or [], start=1):
            venc, v = str(p.get("venc") or ""), _num(p.get("valor"))
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", venc):
                raise ValueError(f"data da {i}ª parcela do fiado inválida")
            if v <= 0:
                raise ValueError(f"valor da {i}ª parcela do fiado vazio")
            parcelas.append((venc, v))
        if not parcelas:
            raise ValueError("adicione as parcelas do fiado")
        soma = round(sum(v for _, v in parcelas), 2)
        if not d["val_fiado"]:
            d["val_fiado"] = soma
        elif abs(soma - d["val_fiado"]) > 0.01:
            raise ValueError(f"soma das parcelas ({soma:.2f}) diferente do valor do fiado ({d['val_fiado']:.2f})")
        parcelas.sort()
    return d, parcelas


def _lancar(con, g):
    """Grava a venda (uma unidade por item) numa transação. Devolve a entrada de gestao_lancadas."""
    itens, antes = [], {}
    for it in g.get("itens") or []:
        uid = str(it.get("uid") or "")
        row = con.execute("select id, nome, " + ", ".join(CAMPOS_VENDA) + " from produtos where uid=?", (uid,)).fetchone()
        if not row:
            raise ValueError("produto não encontrado na Gestão (foi apagado?)")
        atual = dict(zip(CAMPOS_VENDA, row[2:]))
        if atual["data_venda"] or "":
            raise ValueError(f"{row[1][:50]} já está vendido na Gestão ({atual['data_venda']})")
        d, parcelas = _campos_do_item(it)
        # observação da venda vai junto das Observações do produto (o desfazer volta o texto de antes)
        obs_ant = (atual.get("observacoes") or "").strip()
        obs = str(it.get("obs") or "").strip()[:500]
        d["observacoes"] = (obs_ant + "\n" if obs_ant else "") + f"Venda: {obs}" if obs else (atual.get("observacoes") or "")
        antes[uid] = atual
        con.execute("update produtos set " + ", ".join(f"{c}=:{c}" for c in CAMPOS_VENDA) + " where id=:id", {**d, "id": row[0]})
        con.execute("delete from parcelas_fiado where produto_id=?", (row[0],))
        for n, (venc, v) in enumerate(parcelas, start=1):
            con.execute("insert into parcelas_fiado (produto_id, numero, valor, vencimento) values (?,?,?,?)", (row[0], n, v, venc))
        itens.append({"uid": uid, "nome": row[1], "preco_venda": d["preco_venda"], "data_venda": d["data_venda"]})
    if not itens:
        raise ValueError("nenhum videogame da Gestão nessa venda")
    return {"ok": True, "ts": g.get("ts"), "tentou": g.get("ts"), "em": int(time.time() * 1000), "itens": itens, "antes": antes}


def _desfazer(con, reg):
    """Venda desmarcada no app: volta o produto como estava — só se ninguém mexeu na venda pela Gestão."""
    for it in reg.get("itens") or []:
        row = con.execute("select id, preco_venda, data_venda from produtos where uid=?", (it["uid"],)).fetchone()
        if not row:
            continue
        if (row[2] or "") != it["data_venda"] or abs(float(row[1] or 0) - float(it["preco_venda"])) > 0.01:
            raise ValueError(f"{it['nome'][:50]} foi alterado na Gestão depois — desfaça por lá")
        a = (reg.get("antes") or {}).get(it["uid"]) or {}
        # lançamentos antigos não guardaram as Observações: nesses, não mexe nelas
        cols = [c for c in CAMPOS_VENDA if c != "observacoes" or "observacoes" in a]
        vazio = {c: (0 if c.startswith(("pag_", "val_", "preco_")) else "") for c in cols}
        con.execute("update produtos set " + ", ".join(f"{c}=:{c}" for c in cols) + " where id=:id",
                    {**vazio, **{k: v for k, v in a.items() if k in CAMPOS_VENDA}, "id": row[0]})
        con.execute("delete from parcelas_fiado where produto_id=?", (row[0],))


_lock_gestao = threading.Lock()


def lancar_vendas_gestao(acoes):
    """Aplica na Gestão as vendas concluídas com formulário (e desfaz as desmarcadas). Idempotente:
    cada formulário tem um ts; o que já foi lançado com esse ts não é gravado de novo."""
    mudou = False
    with _lock_gestao:
        reg = ler_lancadas()
        for k, a in acoes.items():
            if not k.startswith("venda:") or not isinstance(a, dict):
                continue
            g, feito = a.get("gestao"), reg.get(k)
            quer = bool(a.get("concluida")) and isinstance(g, dict) and g.get("itens")
            if quer and feito and feito.get("tentou") == g.get("ts"):
                continue  # esse formulário já foi lançado (ou já deu erro — só tenta de novo se ele for reenviado)
            if not quer and feito and feito.get("naoDesfez"):
                continue  # já avisei que não dá para desfazer automaticamente
            if not quer and not (feito and feito.get("ok")):
                if feito and not feito.get("ok"):
                    reg.pop(k, None); mudou = True
                continue
            con = sqlite3.connect(GESTAO_DB_RW, timeout=15)
            try:
                with con:
                    if quer:
                        if feito and feito.get("ok") and not feito.get("naoDesfez"):
                            _desfazer(con, feito)  # formulário editado: refaz com os dados novos
                        reg[k] = _lancar(con, g)
                        print(f"[gestão] venda lançada: {', '.join(i['nome'][:40] for i in reg[k]['itens'])}")
                        _abrir_gestao("Retomazera: venda lançada")
                    else:
                        # NUNCA desfaz uma venda na Gestão automaticamente. Em 22/11/2026 uma lista de ações
                        # incompleta (internet caindo + análise da ronda) fez o Retomazera "desfazer" 4 vendas
                        # verdadeiras. Venda desmarcada no app agora só é anotada; desfazer é pela Gestão.
                        reg[k] = {**feito, "naoDesfez": True, "erro": "desmarcada no Retomazera — a venda continua na Gestão"}
                        print(f"[gestão] venda desmarcada no app, NÃO desfeita na Gestão: {k}")
            except (ValueError, sqlite3.Error) as exc:
                print(f"[gestão] {k}: {exc}")
                if quer:  # a transação voltou atrás: se já tinha um lançamento, ele continua valendo
                    base = feito if feito and feito.get("ok") else {"ok": False}
                    reg[k] = {**base, "erro": str(exc)[:200], "tentou": g.get("ts"), "em": int(time.time() * 1000)}
                else:
                    reg[k] = {**feito, "erro": f"não desfiz: {exc}"[:200], "naoDesfez": True}
            finally:
                con.close()
            mudou = True
        if mudou:
            gravar_lancadas(reg)
    if mudou:
        threading.Thread(target=publicar_gist, daemon=True).start()
    return mudou


def _abrir_gestao(motivo):
    """Gravou no banco com a Gestão fechada → abre a Gestão para enviar ao celular (Gestao/abrir_gestao.py)."""
    def _rodar():
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location("abrir_gestao", r"D:\Loja\Programa\Gestao\abrir_gestao.py")
            m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
            if m.abrir_se_fechada(motivo):
                print(f"[gestão] {time.strftime('%H:%M:%S')} Gestão aberta para enviar ao celular ({motivo})")
        except Exception as ex:  # noqa: BLE001
            print(f"[gestão] não consegui abrir a Gestão: {ex}")
    threading.Thread(target=_rodar, daemon=True).start()


# --------------------------------------------------------------------------- Gist
def gist_cfg():
    d = ler_dados()
    return {"token": d["gist_token"], "gistId": d["gist_id"]} if d.get("gist_token") and d.get("gist_id") else None


def github(url, token, method="GET", corpo=None):
    req = urllib.request.Request(
        url, method=method, data=json.dumps(corpo).encode() if corpo is not None else None,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json", "User-Agent": "Retomazera"})
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.loads(res.read())


def gist_request(method="GET", corpo=None):
    cfg = gist_cfg()
    return github(f"{GIST_API}/{cfg['gistId']}", cfg["token"], method, corpo)


def conectar_gist(token):
    """Usa o Gist do Retomazera que já existe na conta; senão cria um (secreto)."""
    lista = github(f"{GIST_API}?per_page=100", token)
    existente = next((g for g in lista if g.get("description") == GIST_DESCRICAO), None)
    if existente:
        gid, criado = existente["id"], False
    else:
        gid = github(GIST_API, token, "POST", {
            "description": GIST_DESCRICAO, "public": False,
            "files": {"lembretes.json": {"content": '{"dias": []}'}, "push.json": {"content": "[]"}}})["id"]
        criado = True
    gravar_dados(gist_token=token, gist_id=gid)
    publicar_gist()
    return gid, criado


def json_do_arquivo(arquivos, nome, padrao):
    arq = arquivos.get(nome)
    if not arq:
        return padrao
    conteudo = arq.get("content") or ""
    if arq.get("truncated") and arq.get("raw_url"):
        with urllib.request.urlopen(arq["raw_url"], timeout=30) as r:
            conteudo = r.read().decode("utf-8")
    try:
        return json.loads(conteudo) if conteudo else padrao
    except ValueError:
        return padrao


# O GitHub aceita 100 atualizações de Gist por hora na CONTA toda (todos os apps). Bloqueado (403/429):
# guarda a publicação como pendente e o laco_gist tenta de novo quando o limite zerar.
_gist_pendente = {"ate": 0, "pendente": False}


def publicar_gist():
    if not gist_cfg():
        return False
    if _gist_pendente["pendente"] and time.time() < _gist_pendente["ate"]:
        return False  # ainda bloqueado: o laço publica a versão mais nova quando liberar
    try:
        return _publicar_gist()
    except urllib.error.HTTPError as exc:
        if exc.code not in (403, 429):
            raise
        reset = exc.headers.get("X-RateLimit-Reset") or ""
        espera = exc.headers.get("Retry-After") or ""
        ate = float(reset) if reset.isdigit() else time.time() + (int(espera) if espera.isdigit() else 300)
        _gist_pendente.update(pendente=True, ate=ate + 5)
        print(f"[gist] GitHub limitou ({exc.headers.get('X-RateLimit-Resource') or exc.code}); publico de novo às {time.strftime('%H:%M', time.localtime(ate + 5))}")
        return False


def _publicar_gist():
    corpo = {"dias": dias_locais(), "semanas": semanas_locais(), "noites": noites_locais(), "retornos": retornos_publicos(),
             "espera": espera_publica(), "estoque": estoque_fila(), "ofertas": ofertas_publicas(), "precos": precos_referencia(),
             "garantias": garantias_publicas(), "gestao": opcoes_gestao(), "lancadas": lancadas_publicas(), "ts": int(time.time() * 1000)}
    arquivos = {"lembretes.json": {"content": json.dumps(corpo, ensure_ascii=False)}}
    fotos = json.dumps(fotos_ofertas_publicas())
    if fotos != _gist_pendente.get("fotos"):  # fotos pesam: só vão quando mudam (no mesmo PATCH)
        arquivos["fotos_ofertas.json"] = {"content": fotos}
    fotos_est = json.dumps(fotos_estoque_grandes())
    if fotos_est != _gist_pendente.get("fotosEstoque"):
        arquivos["fotos_estoque.json"] = {"content": fotos_est}
    gist_request("PATCH", {"files": arquivos})
    _gist_pendente.update(pendente=False, ate=0, fotos=fotos, fotosEstoque=fotos_est)
    return True


# --------------------------------------------------------------------------- Web Push
def carregar_webpush():
    global _webpush
    if _webpush is None:
        vendor = os.path.join(BASE_DIR, ".vendor")
        if vendor not in sys.path:
            sys.path.insert(0, vendor)
        try:
            from pywebpush import WebPushException, webpush
            _webpush = (webpush, WebPushException)
        except ImportError as exc:
            print(f"[push] desligado: pywebpush não encontrado em .vendor ({exc})")
            _webpush = False
    return _webpush or None


def inscricoes_pc():
    return [i for i in ler_dados().get("push_pc", []) if i.get("endpoint") and i.get("keys")]


def enviar_push(payload, inscricoes=None):
    """Envia aos aparelhos inscritos (celulares do Gist + Chrome deste PC); tira os que não existem mais."""
    lib = carregar_webpush()
    if inscricoes is None:
        with _lock:
            inscricoes = list(_push["inscricoes"])
        inscricoes += inscricoes_pc()
    if not lib or not inscricoes or not os.path.exists(PUSH_PEM):
        return 0
    webpush, WebPushException = lib
    mortos, ok = [], 0
    for insc in inscricoes:
        try:
            webpush(subscription_info={"endpoint": insc["endpoint"], "keys": insc["keys"]},
                    data=json.dumps(payload, ensure_ascii=False), vapid_private_key=PUSH_PEM,
                    vapid_claims={"sub": PUSH_CONTATO}, ttl=12 * 3600, timeout=15,
                    headers={"Urgency": "high"})
            ok += 1
        except WebPushException as exc:
            if getattr(exc.response, "status_code", None) in (404, 410):
                mortos.append(insc["endpoint"])
            print(f"[push] {insc.get('aparelho', '?')}: {exc}")
        except (KeyError, TypeError) as exc:
            print(f"[push] inscrição inválida: {exc}")
    if mortos:
        pc = inscricoes_pc()
        if any(i["endpoint"] in mortos for i in pc):
            gravar_dados(push_pc=[i for i in pc if i["endpoint"] not in mortos])
        if gist_cfg():
            with _lock:
                _push["inscricoes"] = [i for i in _push["inscricoes"] if i["endpoint"] not in mortos]
                vivos = list(_push["inscricoes"])
            try:
                gist_request("PATCH", {"files": {"push.json": {"content": json.dumps(vivos, indent=1)}}})
            except Exception as exc:  # noqa: BLE001
                print(f"[push] não consegui limpar push.json: {exc}")
    return ok


def payload_dia(dia):
    itens = dia.get("itens") or []
    data_br = "/".join(reversed(dia.get("data", "").split("-"))) if dia.get("data") else ""
    hoje = [a for a in dia.get("agendadas") or [] if a.get("data") == dia.get("data")]
    ret = [r for r in ler_retornos().values() if r.get("data") == dia.get("data")]
    if ret:
        itens = itens + [{"nome": r.get("nome"), "produto": "📅 combinado", "prioridade": "alta"} for r in ret]
    if hoje:
        n_v = len(hoje)
        quem = " · ".join(f"{a.get('hora') or ''} {a.get('nome') or '?'}".strip() for a in hoje[:3])
        extra = f" | +{len(itens)} para chamar" if itens else ""
        return {"title": f"📦 {n_v} venda{'s' if n_v > 1 else ''} marcada{'s' if n_v > 1 else ''} para hoje",
                "body": quem + extra, "tag": "retomazera-" + dia.get("data", ""), "data": dia.get("data", "")}
    if not itens:
        return {"title": "Retomazera", "body": f"Conversas de {data_br}: ninguém para retomar hoje.",
                "tag": "retomazera-" + dia.get("data", ""), "data": dia.get("data", "")}
    ordem = {"alta": 0, "media": 1, "média": 1, "baixa": 2}
    top = sorted(itens, key=lambda x: ordem.get(str(x.get("prioridade", "")).lower(), 3))[:3]
    nomes = " · ".join(f"{x.get('nome') or '?'} ({x.get('produto') or x.get('canal') or ''})".replace(" ()", "") for x in top)
    resto = f" e mais {len(itens) - 3}" if len(itens) > 3 else ""
    n = len(itens)
    return {"title": f"📲 {n} cliente{'s' if n > 1 else ''} para chamar hoje",
            "body": nomes + resto, "tag": "retomazera-" + dia.get("data", ""), "data": dia.get("data", "")}


# --------------------------------------------------------------------------- lembretes
def salvar_dia(corpo):
    data = str(corpo.get("data") or "")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", data):
        raise ValueError("campo 'data' deve ser AAAA-MM-DD")
    itens = corpo.get("itens") or []
    if not isinstance(itens, list):
        raise ValueError("campo 'itens' deve ser uma lista")
    limpos = salvar_dia_itens(itens, data)
    agendadas = limpar_agendadas(corpo.get("agendadas") or [])
    registrar_retornos(corpo.get("retornos") or [], data)
    registrar_ofertas(corpo.get("ofertas") or [], data)
    registrar_garantias_da_analise(corpo, data)
    try:
        registrar_espera(corpo.get("espera") or [], data)
    except Exception as exc:  # noqa: BLE001
        print(f"[espera] {exc}")
    dia = {"data": data, "geradoEm": int(time.time() * 1000), "resumo": str(corpo.get("resumo") or "")[:1500],
           "fontes": corpo.get("fontes") if isinstance(corpo.get("fontes"), dict) else {}, "itens": limpos,
           "agendadas": agendadas}
    os.makedirs(PASTA_DIAS, exist_ok=True)
    with open(os.path.join(PASTA_DIAS, data + ".json"), "w", encoding="utf-8") as f:
        json.dump(dia, f, ensure_ascii=False, indent=1)
    return dia


def salvar_dia_itens(itens, prefixo):
    limpos = []
    for i, x in enumerate(itens if isinstance(itens, list) else []):
        if not isinstance(x, dict):
            continue
        limpos.append({
            "id": str(x.get("id") or f"{prefixo}-{i}"),
            "nome": str(x.get("nome") or "")[:80],
            "canal": str(x.get("canal") or "")[:20],
            "contato": str(x.get("contato") or "")[:200],
            "produto": str(x.get("produto") or "")[:80],
            "prioridade": str(x.get("prioridade") or "media").lower()[:10],
            "situacao": str(x.get("situacao") or "")[:400],
            "motivo": str(x.get("motivo") or "")[:400],
            "mensagem": str(x.get("mensagem") or "")[:600],
            "ultimaMsg": str(x.get("ultimaMsg") or "")[:300],
            "quando": str(x.get("quando") or "")[:20],
        })
    return limpos


def limpar_agendadas(lista):
    agendadas = []
    for x in lista or []:
        if not isinstance(x, dict) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(x.get("data") or "")):
            continue
        txt = lambda k, n=200: str(x.get(k) or "")[:n]
        itens_v = [{"descricao": str(i.get("descricao") or "")[:120], "valor": i.get("valor")}
                   for i in (x.get("itens") or []) if isinstance(i, dict)][:10]
        agendadas.append({
            "nome": txt("nome", 80), "canal": txt("canal", 20), "contato": txt("contato"),
            "data": txt("data", 10), "hora": txt("hora", 30), "local": txt("local", 200), "entrega": txt("entrega", 60),
            "itens": itens_v, "total": x.get("total"), "pagamento": txt("pagamento", 200),
            "entrada": txt("entrada", 200), "status": txt("status", 20) or "confirmada",
            "observacoes": txt("observacoes", 400), "resumo": txt("resumo", 400),
        })
    return agendadas


# --------------------------------------------------------------------------- coletas da extensão
def pasta_coleta(data, turno=""):
    if turno == "noite":
        return os.path.join(PASTA_COLETAS, data, "noite")
    if turno.startswith("ronda:"):  # rondas de 2 em 2 h: coletas/<data>/rondas/<HH>
        return os.path.join(PASTA_COLETAS, data, "rondas", turno.split(":", 1)[1])
    return os.path.join(PASTA_COLETAS, data)


def turno_de(corpo):
    t = str(corpo.get("turno") or "")
    if t == "noite":
        return "noite"
    if t == "ronda" and re.fullmatch(r"\d{2}", str(corpo.get("rodada") or "")):
        return "ronda:" + str(corpo["rodada"])
    return ""


# --------------------------------------------------------------------------- mesma pessoa em dois canais
# Cliente do Facebook/OLX/Instagram que passa o número no chat e continua no WhatsApp: o servidor guarda
# o número → conversa de origem (vinculos.json, fora do git) e marca as duas conversas no conversas.txt.
ARQ_VINCULOS = os.path.join(BASE_DIR, "vinculos.json")
_vinc_lock = threading.Lock()
RE_FONE = re.compile(r"(?<!\d)(?:\+?55[\s.-]*)?\(?\s*([1-9]{2})\s*\)?[\s.-]*(9?)[\s.-]*(\d{4})[\s.-]*(\d{4})(?!\d)")


def numeros_no_texto(texto):
    """Números de celular/fixo brasileiros escritos numa mensagem → últimos 8 dígitos + número com DDD."""
    saida = []
    for ddd, nove, a, b in RE_FONE.findall(str(texto or "")):
        if int(ddd) < 11:
            continue
        saida.append((a + b, ddd + nove + a + b))
    return saida


def ler_vinculos():
    try:
        with open(ARQ_VINCULOS, encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def atualizar_vinculos(corpo):
    """Acha números que o cliente passou no chat do marketplace e marca quando o número aparece no WhatsApp."""
    fonte, data = corpo.get("fonte"), str(corpo.get("data") or "")
    with _vinc_lock:
        vinc, mudou = ler_vinculos(), False
        for cv in corpo.get("conversas") or []:
            if fonte == "whatsapp":
                k = re.sub(r"\D", "", str(cv.get("contato") or ""))[-8:]
                if len(k) == 8 and k in vinc and not vinc[k].get("whatsapp"):
                    vinc[k]["whatsapp"] = {"nome": str(cv.get("nome") or "")[:80], "desde": data}
                    mudou = True
                continue
            for m in cv.get("mensagens") or []:
                if m.get("eu"):
                    continue
                for k, num in numeros_no_texto(m.get("texto")):
                    if k in vinc and vinc[k].get("canal") == fonte:
                        continue
                    vinc[k] = {**vinc.get(k, {}), "canal": fonte, "nome": str(cv.get("nome") or "")[:80],
                               "anuncio": str(cv.get("anuncio") or "")[:120], "numero": num,
                               "em": m.get("data") or data}
                    mudou = True
        if mudou:
            tmp = ARQ_VINCULOS + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(vinc, f, ensure_ascii=False, indent=1)
            os.replace(tmp, ARQ_VINCULOS)


def preencher_vinculos_antigos():
    """Na primeira vez, varre as coletas já guardadas (marketplaces antes do WhatsApp)."""
    if os.path.exists(ARQ_VINCULOS):
        return
    arquivos = []
    for raiz, _, nomes in os.walk(PASTA_COLETAS):
        arquivos += [os.path.join(raiz, n) for n in nomes if n[:-5] in NOMES_FONTES and n.endswith(".json")]
    arquivos.sort(key=lambda a: (os.path.basename(a) == "whatsapp.json", a))
    for a in arquivos:
        try:
            with open(a, encoding="utf-8") as f:
                atualizar_vinculos(json.load(f))
        except (OSError, ValueError):
            pass
    if not os.path.exists(ARQ_VINCULOS):
        with open(ARQ_VINCULOS, "w", encoding="utf-8") as f:
            f.write("{}")
    print(f"[vínculos] {len(ler_vinculos())} número(s) passado(s) em marketplace")


def nota_vinculo(fonte, cv, vinc):
    """Texto que vai no cabeçalho da conversa quando ela é da mesma pessoa de outro canal."""
    if fonte == "whatsapp":
        k = re.sub(r"\D", "", str(cv.get("contato") or ""))[-8:]
        v = vinc.get(k) if len(k) == 8 else None
        if v:
            return (f" | MESMA PESSOA do {NOMES_FONTES.get(v['canal'], v['canal'])} (lá: \"{v.get('nome')}\""
                    + (f", anúncio {v['anuncio']}" if v.get("anuncio") else "") + f"; passou o número em {v.get('em')})")
        return ""
    notas = []
    for m in cv.get("mensagens") or []:
        if m.get("eu"):
            continue
        for k, num in numeros_no_texto(m.get("texto")):
            w = (vinc.get(k) or {}).get("whatsapp")
            notas.append(f" | PASSOU O NÚMERO {num}: continua no WhatsApp"
                         + (f" (já tem conversa lá como \"{w['nome']}\")" if w else " (ainda sem conversa no WhatsApp: 1º contato lá)"))
    return notas[-1] if notas else ""


def juntar_com_anterior(arq, corpo):
    """A mesma ronda coletada de novo (extensão recarregada, nova tentativa) não apaga o que já tinha chegado:
    junta as conversas (pelo contato/nome) e as mensagens sem repetir."""
    try:
        with open(arq, encoding="utf-8") as f:
            ant = json.load(f)
    except (OSError, ValueError):
        return corpo
    chave = lambda cv: str(cv.get("contato") or "") if re.search(r"\d{8}", str(cv.get("contato") or "")) else str(cv.get("nome") or "")
    convs = {chave(cv): cv for cv in ant.get("conversas") or []}
    for cv in corpo.get("conversas") or []:
        k = chave(cv)
        if k not in convs:
            convs[k] = cv
            continue
        vistas, msgs = set(), []
        for m in (convs[k].get("mensagens") or []) + (cv.get("mensagens") or []):
            mk = (m.get("data"), m.get("hora"), bool(m.get("eu")), m.get("texto"))
            if mk not in vistas:
                vistas.add(mk)
                msgs.append(m)
        convs[k] = {**convs[k], **cv, "mensagens": msgs}
    novo = {**corpo, "conversas": list(convs.values())}
    if ant.get("desde") and corpo.get("desde"):
        novo["desde"] = min(ant["desde"], corpo["desde"])
    if corpo.get("erro") and ant.get("conversas") and not ant.get("erro"):
        novo.pop("erro", None)
    return novo


def salvar_coleta(corpo):
    """Grava coletas/AAAA-MM-DD[/noite]/<fonte>.json e refaz o conversas.txt (todas as fontes juntas, para o Claude ler)."""
    data, fonte = str(corpo.get("data") or ""), str(corpo.get("fonte") or "")
    turno = turno_de(corpo)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", data) or fonte not in NOMES_FONTES:
        raise ValueError("data ou fonte inválida")
    pasta = pasta_coleta(data, turno)
    os.makedirs(pasta, exist_ok=True)
    if turno.startswith("ronda:"):
        corpo = juntar_com_anterior(os.path.join(pasta, fonte + ".json"), corpo)
    with open(os.path.join(pasta, fonte + ".json"), "w", encoding="utf-8") as f:
        json.dump(corpo, f, ensure_ascii=False, indent=1)
    # cada perfil do Chrome diz quais fontes coleta: a análise espera a soma de todos
    if isinstance(corpo.get("lote"), list):
        lotes = ler_dados().get("fontes_perfis", {})
        lotes[str(corpo.get("perfil") or "?")] = [f for f in corpo["lote"] if f in NOMES_FONTES]
        gravar_dados(fontes_perfis=lotes)
    try:
        atualizar_vinculos(corpo)
    except Exception as exc:  # noqa: BLE001
        print(f"[vínculos] {exc}")
    gerar_texto(data, turno)
    if fonte == "whatsapp":
        try:
            anexar_fotos_ofertas(data)
        except Exception as exc:  # noqa: BLE001
            print(f"[ofertas] fotos: {exc}")
    return len(corpo.get("conversas") or [])


def coletas_do_dia(data, turno=""):
    pasta = pasta_coleta(data, turno)
    saida = {}
    for fonte in NOMES_FONTES:
        try:
            with open(os.path.join(pasta, fonte + ".json"), encoding="utf-8") as f:
                saida[fonte] = json.load(f)
        except (OSError, ValueError):
            pass
    return saida


def gerar_texto(data, turno=""):
    """Texto compacto: cabeçalho por conversa e uma linha por mensagem (J = João, C = cliente)."""
    rotulo = " (NOITE)" if turno == "noite" else f" (RONDA DAS {turno.split(':')[1]}H)" if turno else ""
    linhas = [f"CONVERSAS DE {data}{rotulo} (J = João/loja, C = cliente)", ""]
    vinc = ler_vinculos()
    for fonte, c in coletas_do_dia(data, turno).items():
        quando = time.strftime("%d/%m %H:%M", time.localtime((c.get("coletadoEm") or 0) / 1000))
        convs = c.get("conversas") or []
        linhas.append(f"======== {NOMES_FONTES[fonte]} — {len(convs)} conversa(s) — coletado {quando}"
                      + (f" — perfil {c['perfil']}" if c.get("perfil") else ""))
        if c.get("desde"):
            fmt = lambda ms: time.strftime("%d/%m %H:%M", time.localtime(ms / 1000))
            linhas.append(f"período: mensagens desde {fmt(c['desde'])} até {fmt(c.get('ate') or c.get('coletadoEm') or 0)}")
        if c.get("erro"):
            linhas.append(f"ERRO NA COLETA: {c['erro']}")
        if c.get("aviso"):
            linhas.append(f"aviso: {c['aviso']}")
        for i, cv in enumerate(convs, 1):
            linhas.append("")
            cab = f"### {NOMES_FONTES[fonte]} #{i} | {cv.get('nome') or '?'}"
            if cv.get("anuncio"):
                cab += f" | anúncio: {cv['anuncio']}"
            cab += f" | contato: {cv.get('contato') or '—'}"
            cab += nota_vinculo(fonte, cv, vinc)
            if cv.get("rotulo"):
                cab += f" | última atividade: {cv['rotulo']}"
            linhas.append(cab)
            if cv.get("aviso"):
                linhas.append(f"(aviso: {cv['aviso']})")
            dia_atual = None
            for m in cv.get("mensagens") or []:
                if m.get("data") and m["data"] != dia_atual:
                    dia_atual = m["data"]
                    linhas.append(f"[{'/'.join(reversed(dia_atual.split('-')))}]")
                texto = " ".join(str(m.get("texto") or "").split())
                linhas.append(f"{m.get('hora') or '--:--'} {'J' if m.get('eu') else 'C'}: {texto}")
        linhas.append("")
    with open(os.path.join(pasta_coleta(data, turno), "conversas.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(linhas))


# --------------------------------------------------------------------------- análise pelo Claude Code
ESPERA_FONTES_S = 20 * 60      # espera as outras fontes até 20 min depois da primeira
ANALISE_TIMEOUT_S = 20 * 60
_analise = {"rodando": False, "timer": None, "timer_noite": None, "timer_ronda": None, "lock": threading.Lock()}


def claude_exe():
    return shutil.which("claude") or os.path.expanduser(r"~\.local\bin\claude.exe")


def chamar_claude(prompt, arquivo_log, modelo=None):
    """Roda `claude -p` na pasta do Retomazera, só com leitura/gravação de arquivos e python.
    Grava no log a resposta e o uso de tokens (e soma em uso_claude.json, por dia)."""
    cmd = [claude_exe(), "-p", "--allowedTools", "Read", "Write", "Grep", "Glob", "Bash(python:*)", "Bash(python -X utf8:*)",
           "--output-format", "json"] + (["--model", modelo] if modelo else [])
    inicio = time.time()
    r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       cwd=BASE_DIR, timeout=ANALISE_TIMEOUT_S, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    texto, uso = r.stdout, ""
    try:
        j = json.loads(r.stdout)
        texto = str(j.get("result") or "")
        u = j.get("usage") or {}
        uso = (f"modelo {modelo or 'padrão'} · {j.get('num_turns')} passos · tokens: novos {u.get('input_tokens', 0) + u.get('cache_creation_input_tokens', 0)}"
               f", do cache {u.get('cache_read_input_tokens', 0)}, resposta {u.get('output_tokens', 0)}")
        registrar_uso(os.path.basename(os.path.dirname(arquivo_log)) or "?", modelo or "padrão", u, time.time() - inicio)
    except (ValueError, AttributeError):
        pass
    os.makedirs(os.path.dirname(arquivo_log), exist_ok=True)
    with open(arquivo_log, "w", encoding="utf-8") as f:
        f.write(f"código {r.returncode} em {time.time() - inicio:.0f} s\n{uso}\n\n--- saída ---\n{texto}\n--- erros ---\n{r.stderr}")
    r.stdout = texto
    # login do Claude Code expirado: não adianta tentar de novo, o João precisa entrar de novo
    if r.returncode and re.search(r"authenticat|oauth|session expired|not logged|please run /login", (r.stdout or "") + (r.stderr or ""), re.I):
        raise RuntimeError("o login do Claude no PC expirou: abra o terminal, rode 'claude' e digite /login")
    return r


USO_CLAUDE = os.path.join(BASE_DIR, "uso_claude.json")  # tokens por dia e por tipo de análise (fora do git)


def registrar_uso(tipo, modelo, u, segundos):
    try:
        with _lock:
            try:
                with open(USO_CLAUDE, encoding="utf-8") as f:
                    reg = json.load(f)
            except (OSError, ValueError):
                reg = {}
            dia = reg.setdefault(time.strftime("%Y-%m-%d"), [])
            dia.append({"hora": time.strftime("%H:%M"), "tipo": tipo, "modelo": modelo, "segundos": round(segundos),
                        "novos": (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0),
                        "cache": u.get("cache_read_input_tokens") or 0, "resposta": u.get("output_tokens") or 0})
            limite = (date.today() - timedelta(days=60)).isoformat()
            reg = {k: v for k, v in reg.items() if k >= limite}
            with open(USO_CLAUDE, "w", encoding="utf-8") as f:
                json.dump(reg, f, ensure_ascii=False, indent=1)
    except Exception as exc:  # noqa: BLE001
        print(f"[uso] {exc}")


def fontes_esperadas():
    lotes = ler_dados().get("fontes_perfis") or {}
    esperadas = {f for lista in lotes.values() for f in lista}
    return esperadas or {"whatsapp", "facebook", "olx"}


def ja_analisada(data):
    # True se o resultado do dia é mais novo que a última coleta recebida.
    coletas = coletas_do_dia(data)
    if not coletas:
        return True
    ultima = max((c.get("coletadoEm") or 0) for c in coletas.values())
    try:
        with open(os.path.join(PASTA_DIAS, data + ".json"), encoding="utf-8") as f:
            return (json.load(f).get("geradoEm") or 0) >= ultima
    except (OSError, ValueError):
        return False


_estado = {}  # "data|turno" → {estado, ...}: a extensão consulta para avisar no PC quando a análise ficar pronta


def marcar_estado(data, turno, estado, **extra):
    _estado[f"{data}|{turno}"] = {"estado": estado, "em": int(time.time() * 1000), **extra}


def agendar_analise(data, turno=""):
    # Chamado a cada coleta recebida: analisa já se todas as fontes chegaram; senão, em até 20 min.
    coletas = coletas_do_dia(data, turno)
    completas = all(f in coletas for f in fontes_esperadas())
    primeira = min((c.get("coletadoEm") or 0) for c in coletas.values()) / 1000
    atraso = 30 if completas else max(30, ESPERA_FONTES_S - (time.time() - primeira))
    chave_timer = "timer_noite" if turno == "noite" else "timer_ronda" if turno.startswith("ronda:") else "timer"
    funcao, args = (analisar_noite, (data,)) if turno == "noite" else \
        (analisar_ronda, (data, turno.split(":")[1])) if turno.startswith("ronda:") else (analisar, (data,))
    with _analise["lock"]:
        if _analise[chave_timer]:
            _analise[chave_timer].cancel()
        faltam = sorted(f for f in fontes_esperadas() if f not in coletas)
        marcar_estado(data, turno, "esperando", rodaEm=int((time.time() + atraso) * 1000),
                      faltam=[NOMES_FONTES.get(f, f) for f in faltam])
        t = threading.Timer(atraso, funcao, args=args)
        t.daemon = True
        _analise[chave_timer] = t
        t.start()
    rot = " noite" if turno == "noite" else f" ronda {turno.split(':')[1]}h" if turno else ""
    print(f"[análise{rot}] {data}: {'todas as fontes chegaram' if completas else 'esperando as outras fontes'}; roda em {int(atraso)} s")


def analisar(data, notificar=True, forcar=False):
    # Roda `claude -p` com analise_prompt.md, lê o resultado.json e publica (Gist + push).
    with _analise["lock"]:
        if _analise["rodando"]:
            print("[análise] já tem uma rodando; tento de novo em 2 min")
            t = threading.Timer(120, analisar, args=(data, notificar, forcar)); t.daemon = True; t.start()
            return False
        if not forcar and ja_analisada(data):
            print(f"[análise] {data} já analisada")
            if _estado.get(f"{data}|", {}).get("estado") in ("esperando", "rodando"):
                marcar_estado(data, "", "pronta", resumo="já estava analisada")
            return False
        _analise["rodando"] = True
        marcar_estado(data, "", "rodando")
    pasta = os.path.join(PASTA_COLETAS, data)
    saida = os.path.join(pasta, "resultado.json")
    try:
        with open(os.path.join(BASE_DIR, "analise_prompt.md"), encoding="utf-8") as f:
            prompt = f.read().replace("{DATA}", data)
        if os.path.exists(saida):
            os.remove(saida)
        print(f"[análise] {data}: chamando o Claude Code…")
        inicio = time.time()
        r = chamar_claude(prompt, os.path.join(pasta, "analise.log"))
        if not os.path.exists(saida):
            raise RuntimeError(f"o Claude não gravou resultado.json (código {r.returncode}; veja coletas/{data}/analise.log)")
        with open(saida, encoding="utf-8") as f:
            corpo = json.load(f)
        corpo["data"] = data
        dia = salvar_dia(corpo)
        try:
            publicar_gist()
        except Exception as exc:  # noqa: BLE001
            print(f"[gist] publicar: {exc}")
        enviados = enviar_push(payload_dia(dia)) if notificar else 0
        print(f"[análise] {data}: {len(dia['itens'])} cliente(s), push={enviados}, {time.time() - inicio:.0f} s")
        hoje_v = [a for a in dia.get("agendadas") or [] if a.get("data") == data]
        marcar_estado(data, "", "pronta", push=enviados,
                      resumo=f"{len(dia['itens'])} cliente(s) para chamar" + (f" · {len(hoje_v)} venda(s) hoje" if hoje_v else ""))
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[análise] {data}: FALHOU — {exc}")
        marcar_estado(data, "", "falhou", erro=str(exc)[:200])
        enviar_push({"title": "Retomazera ⚠️", "body": f"A análise de hoje falhou: {str(exc)[:150]}", "tag": "retomazera-erro"}) if notificar else None
        return False
    finally:
        _analise["rodando"] = False
        # primeira análise de uma semana nova: faz o resumo da semana que passou
        try:
            ini, _fim, chave = semana_anterior()
            if notificar and not os.path.exists(os.path.join(PASTA_SEMANAS, chave + ".json")):
                analisar_semana()
        except Exception as exc:  # noqa: BLE001
            print(f"[semana] {exc}")


MODELO_RONDA = "sonnet"


def analisar_ronda(data, rodada, notificar=True, forcar=False):
    """Ronda de 2 em 2 h: só as conversas novas desde a coleta anterior. O Claude (Sonnet) devolve só o que MUDOU
    na lista do dia (novos/atualizados/remover, vendas, fila, retornos); o servidor junta em dias/<data>.json."""
    turno = "ronda:" + rodada
    pasta = pasta_coleta(data, turno)
    saida = os.path.join(pasta, "resultado.json")
    with _analise["lock"]:
        if _analise["rodando"]:
            print(f"[ronda {rodada}h] já tem uma análise rodando; tento de novo em 2 min")
            t = threading.Timer(120, analisar_ronda, args=(data, rodada, notificar, forcar)); t.daemon = True; t.start()
            return False
        coletas = coletas_do_dia(data, turno)
        ultima = max([c.get("coletadoEm") or 0 for c in coletas.values()] or [0])
        if not coletas or (not forcar and os.path.exists(saida) and os.path.getmtime(saida) * 1000 >= ultima):
            return False
        _analise["rodando"] = True
        marcar_estado(data, turno, "rodando")
    try:
        n_conv = sum(len(c.get("conversas") or []) for c in coletas.values())
        if not n_conv:  # nada novo: nem chama o Claude
            print(f"[ronda {rodada}h] {data}: nenhuma conversa nova — sem análise")
            marcar_estado(data, turno, "pronta", push=0, resumo="nenhuma conversa nova")
            with open(saida, "w", encoding="utf-8") as f:
                json.dump({"vazia": True}, f)
            return True
        with open(os.path.join(BASE_DIR, "ronda_prompt.md"), encoding="utf-8") as f:
            prompt = f.read().replace("{DATA}", data).replace("{RODADA}", rodada)
        print(f"[ronda {rodada}h] {data}: {n_conv} conversa(s) nova(s); chamando o Claude ({MODELO_RONDA})…")
        inicio = time.time()
        r = chamar_claude(prompt, os.path.join(pasta, "analise.log"), modelo=MODELO_RONDA)
        if not os.path.exists(saida):
            raise RuntimeError(f"o Claude não gravou resultado.json (código {r.returncode}; veja coletas/{data}/rondas/{rodada}/analise.log)")
        with open(saida, encoding="utf-8") as f:
            corpo = json.load(f)
        dia, mudou = juntar_ronda(data, rodada, corpo)
        try:
            publicar_gist()
        except Exception as exc:  # noqa: BLE001
            print(f"[gist] publicar: {exc}")
        enviados = 0
        if notificar and corpo.get("avisar") and mudou:
            enviados = enviar_push({"title": f"🔄 {rodada}h: {str(corpo.get('titulo') or 'novidades na lista')[:80]}",
                                    "body": str(corpo.get("resumo") or "")[:220], "tag": f"retomazera-ronda-{data}", "data": data})
        print(f"[ronda {rodada}h] {data}: {mudou} mudança(s), push={enviados}, {time.time() - inicio:.0f} s")
        marcar_estado(data, turno, "pronta", push=enviados, resumo=str(corpo.get("resumo") or f"{mudou} mudança(s)")[:200])
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[ronda {rodada}h] {data}: FALHOU — {exc}")
        marcar_estado(data, turno, "falhou", erro=str(exc)[:200])
        return False  # ronda falhando não incomoda no celular: a próxima (ou a da noite) cobre
    finally:
        _analise["rodando"] = False


def juntar_ronda(data, rodada, corpo):
    """Aplica as mudanças da ronda na lista do dia. Item novo/atualizado ganha 'listaEm' (agora), para que um
    'Já chamei' de antes não esconda o cliente que voltou a precisar de atenção."""
    arq = os.path.join(PASTA_DIAS, data + ".json")
    try:
        with open(arq, encoding="utf-8") as f:
            dia = json.load(f)
    except (OSError, ValueError):
        dia = {"data": data, "geradoEm": int(time.time() * 1000), "resumo": "", "fontes": {}, "itens": [], "agendadas": []}
    agora = int(time.time() * 1000)
    mudou = 0
    por_chave = {chave_cliente(x): x for x in dia.get("itens") or []}
    for x in corpo.get("remover") or []:
        if isinstance(x, dict) and por_chave.pop(chave_cliente(x), None) is not None:
            mudou += 1
    novos = salvar_dia_itens(corpo.get("itens") or [], f"{data}-r{rodada}")
    for x in novos:
        x.update({"listaEm": agora, "ronda": rodada + "h"})
        por_chave[chave_cliente(x)] = x
        mudou += 1
    dia["itens"] = list(por_chave.values())
    ag = {chave_cliente(a): a for a in dia.get("agendadas") or []}
    for a in corpo.get("cancelar_agendadas") or []:
        if isinstance(a, dict) and ag.pop(chave_cliente(a), None) is not None:
            mudou += 1
    for a in limpar_agendadas(corpo.get("agendadas") or []):
        ag[chave_cliente(a)] = a
        mudou += 1
    dia["agendadas"] = list(ag.values())
    if corpo.get("resumo"):
        dia.setdefault("rondas", []).append({"hora": rodada + "h", "resumo": str(corpo["resumo"])[:600], "em": agora})
        dia["rondas"] = dia["rondas"][-8:]
    registrar_retornos(corpo.get("retornos") or [], data)
    mudou += len([x for x in corpo.get("ofertas") or [] if isinstance(x, dict)])
    registrar_ofertas(corpo.get("ofertas") or [], data)
    mudou += registrar_garantias_da_analise(corpo, data)
    try:
        registrar_espera(corpo.get("espera") or [], data)
    except Exception as exc:  # noqa: BLE001
        print(f"[espera] {exc}")
    os.makedirs(PASTA_DIAS, exist_ok=True)
    with open(arq, "w", encoding="utf-8") as f:
        json.dump(dia, f, ensure_ascii=False, indent=1)
    return dia, mudou


def retomar_pendentes():
    """Ao iniciar: a espera pelas outras fontes (até 20 min) vive só na memória — se o servidor reiniciou
    nesse meio tempo, a análise se perdia. Reagenda as coletas de hoje/ontem que ficaram sem análise
    (dia, noite e rondas). As de ontem rodam sem notificar."""
    hoje = date.today()
    for dias_atras in (1, 0):
        data = (hoje - timedelta(days=dias_atras)).isoformat()
        notificar = dias_atras == 0
        try:
            if coletas_do_dia(data) and not ja_analisada(data):
                print(f"[pendente] {data}: análise do dia")
                threading.Thread(target=analisar, args=(data, notificar), daemon=True).start()
                time.sleep(5)
            noite = coletas_do_dia(data, "noite")
            arq = os.path.join(PASTA_NOITES, data + ".json")
            ultima = max([c.get("coletadoEm") or 0 for c in noite.values()] or [0])
            if noite and not (os.path.exists(arq) and os.path.getmtime(arq) * 1000 >= ultima):
                print(f"[pendente] {data}: análise da noite")
                analisar_noite(data, notificar=notificar)
            pasta_r = os.path.join(PASTA_COLETAS, data, "rondas")
            for hh in sorted(os.listdir(pasta_r)) if os.path.isdir(pasta_r) else []:
                if re.fullmatch(r"\d{2}", hh) and not os.path.exists(os.path.join(pasta_r, hh, "resultado.json")):
                    print(f"[pendente] {data}: ronda {hh}h")
                    analisar_ronda(data, hh, notificar=False)
        except Exception as exc:  # noqa: BLE001
            print(f"[pendente] {data}: {exc}")


def payload_noite(n):
    vendas = [a for a in n.get("agendadas") or [] if a.get("data") == n.get("amanha")]
    prep = n.get("preparar") or []
    conf = n.get("confirmar") or []
    if vendas:
        titulo = f"🌙 Amanhã: {len(vendas)} venda{'s' if len(vendas) > 1 else ''} marcada{'s' if len(vendas) > 1 else ''}"
        corpo = " · ".join(f"{a.get('hora') or ''} {a.get('nome') or '?'}".strip() for a in vendas[:3])
        if prep:
            corpo += f" | Preparar: {prep[0]}" + (f" (+{len(prep) - 1})" if len(prep) > 1 else "")
    else:
        titulo = "🌙 Amanhã: nenhuma venda marcada"
        corpo = str(n.get("resumo") or "")[:150]
    if conf:
        corpo += f" | Confirmar hoje: {len(conf)}"
    return {"title": titulo, "body": corpo[:220], "tag": "retomazera-noite-" + n.get("data", ""), "data": "noite"}


def analisar_noite(data, notificar=True, forcar=False):
    # Análise da noite: lê coletas/<data>/noite e grava noites/<data>.json (vendas de amanhã + preparo + confirmar hoje).
    pasta = pasta_coleta(data, "noite")
    saida = os.path.join(pasta, "resultado.json")
    arquivo = os.path.join(PASTA_NOITES, data + ".json")
    with _analise["lock"]:
        if _analise["rodando"]:
            print("[noite] já tem uma análise rodando; tento de novo em 2 min")
            t = threading.Timer(120, analisar_noite, args=(data, notificar, forcar)); t.daemon = True; t.start()
            return False
        coletas = coletas_do_dia(data, "noite")
        ultima = max([c.get("coletadoEm") or 0 for c in coletas.values()] or [0])
        if not coletas or (not forcar and os.path.exists(arquivo) and os.path.getmtime(arquivo) * 1000 >= ultima):
            return False
        _analise["rodando"] = True
        marcar_estado(data, "noite", "rodando")
    try:
        amanha = (date.fromisoformat(data) + timedelta(days=1)).isoformat()
        with open(os.path.join(BASE_DIR, "noite_prompt.md"), encoding="utf-8") as f:
            prompt = f.read().replace("{DATA}", data).replace("{AMANHA}", amanha)
        if os.path.exists(saida):
            os.remove(saida)
        print(f"[noite] {data}: chamando o Claude Code…")
        inicio = time.time()
        r = chamar_claude(prompt, os.path.join(pasta, "analise.log"))
        if not os.path.exists(saida):
            raise RuntimeError(f"o Claude não gravou resultado.json (código {r.returncode}; veja coletas/{data}/noite/analise.log)")
        with open(saida, encoding="utf-8") as f:
            corpo = json.load(f)
        # reaproveita a limpeza da análise do dia para as vendas marcadas
        limpas = limpar_agendadas(corpo.get("agendadas") or [])
        registrar_retornos(corpo.get("retornos") or [], data)
        registrar_ofertas(corpo.get("ofertas") or [], data)
        registrar_garantias_da_analise(corpo, data)
        try:
            registrar_espera(corpo.get("espera") or [], data)
        except Exception as exc:  # noqa: BLE001
            print(f"[espera] {exc}")
        confirmar = [x for x in (corpo.get("confirmar") or []) if isinstance(x, dict)][:15]
        noite = {"data": data, "amanha": amanha, "geradoEm": int(time.time() * 1000),
                 "resumo": str(corpo.get("resumo") or "")[:1500], "agendadas": limpas,
                 "preparar": [str(x)[:300] for x in (corpo.get("preparar") or [])][:20],
                 "confirmar": [{k: str(x.get(k) or "")[:600] for k in ("nome", "canal", "contato", "produto", "situacao", "motivo", "mensagem")}
                               | {"prioridade": "alta"} for x in confirmar]}
        os.makedirs(PASTA_NOITES, exist_ok=True)
        with open(arquivo, "w", encoding="utf-8") as f:
            json.dump(noite, f, ensure_ascii=False, indent=1)
        try:
            publicar_gist()
        except Exception as exc:  # noqa: BLE001
            print(f"[gist] publicar: {exc}")
        n = enviar_push(payload_noite(noite)) if notificar else 0
        print(f"[noite] {data}: {len(limpas)} venda(s) marcada(s), {len(noite['preparar'])} preparo(s), push={n}, {time.time() - inicio:.0f} s")
        marcar_estado(data, "noite", "pronta", push=n, resumo=f"{len(limpas)} venda(s) marcada(s) · {len(noite['preparar'])} item(ns) para preparar")
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[noite] {data}: FALHOU — {exc}")
        marcar_estado(data, "noite", "falhou", erro=str(exc)[:200])
        if notificar:
            enviar_push({"title": "Retomazera ⚠️", "body": f"A análise da noite falhou: {str(exc)[:150]}", "tag": "retomazera-erro"})
        return False
    finally:
        _analise["rodando"] = False


def semana_anterior(hoje=None):
    """(início, fim, chave) da semana anterior (segunda a domingo). Chave: AAAA-Snn (semana ISO)."""
    hoje = hoje or date.today()
    ini = hoje - timedelta(days=hoje.weekday() + 7)
    fim = ini + timedelta(days=6)
    ano, sem, _ = ini.isocalendar()
    return ini.isoformat(), fim.isoformat(), f"{ano}-S{sem:02d}"


def numeros_gestao_semana(ini, fim):
    """Vendas, faturamento e lucro da semana direto da Gestão (para saber se o resumo ficou velho)."""
    try:
        c = sqlite3.connect(GESTAO_DB, uri=True, timeout=10)
        n, fat, luc = c.execute("select count(*), coalesce(sum(preco_venda),0), coalesce(sum(coalesce(preco_venda,0)-coalesce(preco_compra,0)"
                                "-coalesce(custo_reparo,0)),0) from produtos where data_venda between ? and ? and coalesce(preco_venda,0)>0",
                                (ini, fim)).fetchone()
        c.close()
    except sqlite3.Error:
        return None
    return {"vendas": n, "faturamento": round(fat), "lucro": round(luc)}


# Vendas lançadas na Gestão depois do resumo (ex.: a do celular que ficou pendente, a lançada à tarde) deixavam o
# resumo com números velhos. Até 7 dias depois do fim da semana, se as vendas/lucro da semana na Gestão mudarem e
# ficarem paradas por 20 min, o resumo é refeito (no máximo 3 vezes por semana).
_semana_mud = {"assin": None, "desde": 0}


def verificar_semana_desatualizada():
    ini, fim, chave = semana_anterior()
    arquivo = os.path.join(PASTA_SEMANAS, chave + ".json")
    if _analise["rodando"] or not os.path.exists(arquivo) or date.today() > date.fromisoformat(fim) + timedelta(days=7):
        return
    try:
        with open(arquivo, encoding="utf-8") as f:
            rel = json.load(f)
    except (OSError, ValueError):
        return
    atual = numeros_gestao_semana(ini, fim)
    if not atual:
        return
    num = rel.get("numeros") or {}
    base = rel.get("gestao") or {"vendas": num.get("vendas"), "lucro": round(float(num.get("lucro") or 0))}
    if atual["vendas"] == base.get("vendas") and abs(atual["lucro"] - (base.get("lucro") or 0)) < 1:
        _semana_mud["assin"] = None
        return
    if (rel.get("refeito") or 0) >= 3:
        return
    if _semana_mud["assin"] != atual:  # mudou agora: espera parar de mexer
        _semana_mud.update(assin=atual, desde=time.time())
        return
    if time.time() - _semana_mud["desde"] < 20 * 60:
        return
    print(f"[semana] {chave}: Gestão mudou ({base.get('vendas')} → {atual['vendas']} vendas, lucro {base.get('lucro')} → {atual['lucro']}); refazendo o resumo")
    _semana_mud["assin"] = None
    threading.Thread(target=analisar_semana, kwargs={"forcar": True, "refeito": (rel.get("refeito") or 0) + 1}, daemon=True).start()


def analisar_semana(notificar=True, forcar=False, refeito=0):
    ini, fim, chave = semana_anterior()
    arquivo = os.path.join(PASTA_SEMANAS, chave + ".json")
    with _analise["lock"]:
        if _analise["rodando"] or (os.path.exists(arquivo) and not forcar):
            return False
        _analise["rodando"] = True
    try:
        os.makedirs(PASTA_SEMANAS, exist_ok=True)
        d0 = date.fromisoformat(ini)
        dias = [(d0 + timedelta(days=i)).isoformat() for i in range(7)]
        com_lista = [d for d in dias if os.path.exists(os.path.join(PASTA_DIAS, d + ".json"))]
        with open(os.path.join(BASE_DIR, "semanal_prompt.md"), encoding="utf-8") as f:
            prompt = (f.read().replace("{INICIO}", ini).replace("{FIM}", fim).replace("{CHAVE}", chave)
                      .replace("{DIAS}", ", ".join(com_lista) or "nenhuma lista diária nessa semana"))
        if os.path.exists(arquivo):
            os.remove(arquivo)
        print(f"[semana] {chave} ({ini} a {fim}): chamando o Claude Code…")
        inicio = time.time()
        r = chamar_claude(prompt, os.path.join(PASTA_SEMANAS, chave + ".log"))
        if not os.path.exists(arquivo):
            raise RuntimeError(f"o Claude não gravou semanas/{chave}.json (código {r.returncode})")
        with open(arquivo, encoding="utf-8") as f:
            rel = json.load(f)
        rel.update({"semana": chave, "inicio": ini, "fim": fim, "geradoEm": int(time.time() * 1000),
                    "gestao": numeros_gestao_semana(ini, fim), "refeito": refeito})
        with open(arquivo, "w", encoding="utf-8") as f:
            json.dump(rel, f, ensure_ascii=False, indent=1)
        try:
            publicar_gist()
        except Exception as exc:  # noqa: BLE001
            print(f"[gist] publicar: {exc}")
        n = 0
        if notificar:
            br = lambda iso: "/".join(reversed(iso.split("-")[1:]))
            n = enviar_push({"title": f"📊 Resumo da semana {br(ini)} a {br(fim)}" + (" (atualizado)" if refeito else ""),
                             "body": str(rel.get("titulo") or "Toque para ver como foi a semana.")[:180],
                             "tag": "retomazera-" + chave, "data": "semana/" + chave})
        print(f"[semana] {chave}: pronto em {time.time() - inicio:.0f} s, push={n}")
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[semana] {chave}: FALHOU — {exc}")
        return False
    finally:
        _analise["rodando"] = False


# --------------------------------------------------------------------------- laço do Gist
def processar_gist():
    """Lê push.json (aparelhos inscritos) e responde aos pedidos de teste do celular."""
    g = gist_request()
    remotas = json_do_arquivo(g.get("files") or {}, "acoes.json", {})
    if isinstance(remotas, dict) and remotas:
        try:
            lancar_vendas_gestao(gravar_acoes(remotas))
        except Exception as exc:  # noqa: BLE001
            print(f"[gestão] {exc}")
    lista = json_do_arquivo(g.get("files") or {}, "push.json", [])
    lista = [i for i in lista if isinstance(i, dict) and i.get("endpoint") and i.get("keys")]
    with _lock:
        _push["inscricoes"] = lista
    for insc in lista:
        t = insc.get("testeEm") or 0
        if t and _push["testes"].get(insc["endpoint"], 0) < t:
            _push["testes"][insc["endpoint"]] = t
            if time.time() * 1000 - t < 10 * 60 * 1000:  # pedido recente (não reenvia ao reiniciar)
                enviar_push({"title": "Retomazera ✅", "body": "Notificações funcionando neste aparelho.",
                             "tag": "retomazera-teste"}, [insc])


def laco_gist():
    primeira = True
    while True:
        if gist_cfg():
            try:
                if primeira:  # ao iniciar: marca os testes antigos como já vistos
                    g = gist_request()
                    for i in json_do_arquivo(g.get("files") or {}, "push.json", []):
                        if isinstance(i, dict) and i.get("endpoint"):
                            _push["testes"][i["endpoint"]] = i.get("testeEm") or 0
                    primeira = False
                processar_gist()
                if _gist_pendente["pendente"] and time.time() >= _gist_pendente["ate"] and publicar_gist():
                    print("[gist] publicação pendente enviada")
            except Exception as exc:  # noqa: BLE001
                print(f"[gist] {exc}")
        time.sleep(GIST_LER_S)


# --------------------------------------------------------------------------- HTTP
class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=BASE_DIR, **kw)

    # --- Segurança dos arquivos (auditoria de 20/12/2026) ---
    # A decisão é tomada no caminho JÁ decodificado: antes o filtro olhava a URL crua e
    # "dados.%6Ason" ou "push_vapid.%70em" passavam. Barra também truques do Windows
    # ("arq.json." e "arq.json::$DATA"), qualquer nome que comece com ponto e a listagem de pastas.
    BLOQUEAR_SUFIXOS = (".json", ".pem", ".db", ".tmp", ".py", ".pyw", ".bat", ".ps1", ".md", ".txt",
                        ".log", ".1", ".lock", ".spec")
    BLOQUEAR_PASTAS = ("lembretes/", "coletas/", "semanas/", "noites/", "extension/")
    LIBERAR = ("manifest.webmanifest",)

    def translate_path(self, path):
        real = super().translate_path(path)
        # confere o nome pedido e o nome real no disco (nome curto 8.3, atalhos/links)
        for alvo in (real, os.path.realpath(real)):
            rel = os.path.relpath(alvo, os.path.realpath(BASE_DIR) if alvo != real else BASE_DIR).replace("\\", "/")
            if rel == ".":
                continue
            partes = rel.lower().split("/")
            nome = partes[-1]
            if (partes[0] == ".." or any(p.startswith(".") or ":" in p or p != p.rstrip(". ") for p in partes)
                    or rel.lower().startswith(self.BLOQUEAR_PASTAS) or ".bak" in nome
                    or (nome.endswith(self.BLOQUEAR_SUFIXOS) and nome not in self.LIBERAR)):
                return os.path.join(BASE_DIR, "__bloqueado__", "nao-existe")
        return real

    def list_directory(self, path):  # nunca lista o conteúdo das pastas
        self.send_error(404)
        return None

    def log_message(self, fmt, *args):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _json(self, obj, status=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    # só aceita POST da própria página (localhost) ou de scripts locais sem Origin
    def _origem_ok(self):
        origem = self.headers.get("Origin")
        return (origem is None or origem in (f"http://localhost:{PORT}", f"http://127.0.0.1:{PORT}")
                or origem.startswith("chrome-extension://"))

    PRIVADOS = (".pem", ".tmp", ".py", ".bat", ".md", ".log", ".txt")

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/ping":  # a extensão avisa a cada minuto que o perfil dela está carregado
            _acordar["ping"] = time.time()
            return self._json({"ok": True})
        if path == "/acordar":  # janela aberta pelo servidor para carregar o perfil da extensão
            corpo = ("<!doctype html><meta charset=utf-8><title>Retomazera</title><body style='font:16px sans-serif;"
                     "padding:40px;background:#111;color:#eee'><h2>Retomazera: abrindo a coleta</h2><p>Esta janela foi aberta "
                     "para a extensão acordar e fazer a coleta. Ela fecha sozinha; se não fechar, pode fechar.</p>").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)
            return
        if path == "/api/status":
            return self._json(self.status_json())
        if path == "/api/lembretes":
            return self._json({"dias": dias_locais(), "semanas": semanas_locais(), "noites": noites_locais(), "acoes": ler_acoes(),
                               "retornos": retornos_publicos(), "garantias": garantias_publicas(),
                               "espera": espera_publica(), "estoque": estoque_fila(), "ofertas": ofertas_publicas(), "precos": precos_referencia(),
                               "fotosOfertas": fotos_ofertas_publicas(), "fotosEstoque": fotos_estoque_grandes(), "gestao": opcoes_gestao(), "lancadas": lancadas_publicas(),
                               "ts": int(time.time() * 1000)})
        if path == "/api/garantias":  # a Gestão busca aqui as queixas (tela Garantias)
            try:
                return self._json({"garantias": garantias_todas()})
            except Exception as exc:  # noqa: BLE001
                return self._json({"erro": str(exc)}, 500)
        if path == "/api/analise":  # a extensão pergunta: a análise dessa coleta já ficou pronta?
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            data, turno = q.get("data", [""])[0], q.get("turno", [""])[0]
            return self._json(_estado.get(f"{data}|{turno}") or {"estado": "desconhecido"})
        if path == "/api/coletas":
            data = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("data", [""])[0]
            return self._json({f: {"conversas": len(c.get("conversas") or []), "erro": c.get("erro"), "coletadoEm": c.get("coletadoEm")}
                               for f, c in coletas_do_dia(data).items()})
        if path == "/api/celular":
            cfg = gist_cfg()
            if not cfg:
                return self._json({"erro": "Conecte o Gist primeiro"}, 400)
            dados = json.dumps(cfg, separators=(",", ":")).encode()
            b64 = urllib.parse.quote(base64.urlsafe_b64encode(dados).decode().rstrip("="))
            return self._json({"url": f"{SITE_PUBLICO}#config={b64}"})
        if (path.lower().endswith(self.PRIVADOS) or "/." in path or path.startswith("/lembretes/")
                or path.startswith("/coletas/") or path.startswith("/semanas/") or path.startswith("/noites/") or path in ("/dados.json",)):
            return self._json({"erro": "não encontrado"}, 404)
        return super().do_GET()

    def status_json(self):
        cfg = gist_cfg()
        with _lock:
            aparelhos = [i.get("aparelho", "?") for i in _push["inscricoes"]]
        pc = inscricoes_pc()
        return {
            "gist": {"id": cfg["gistId"], "tokenFim": cfg["token"][-4:]} if cfg else None,
            "aparelhos": aparelhos + [i.get("aparelho", "PC") for i in pc],
            "pcEndpoints": [i["endpoint"] for i in pc],
            "pushPronto": os.path.exists(PUSH_PEM) and bool(carregar_webpush()),
            "server_time": int(time.time() * 1000),
        }

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if not self._origem_ok():
            return self._json({"erro": "origem não permitida"}, 403)
        corpo = self._body()
        if path == "/api/lembretes":
            try:
                dia = salvar_dia(corpo)
            except ValueError as exc:
                return self._json({"ok": False, "erro": str(exc)}, 400)
            publicado = False
            try:
                publicado = publicar_gist()
            except Exception as exc:  # noqa: BLE001
                print(f"[gist] publicar: {exc}")
            enviados = enviar_push(payload_dia(dia)) if corpo.get("notificar", True) else 0
            print(f"[lembretes] {dia['data']}: {len(dia['itens'])} cliente(s), gist={publicado}, push={enviados}")
            return self._json({"ok": True, "itens": len(dia["itens"]), "gist": publicado, "push": enviados})
        if path == "/api/teste_coleta":  # teste da coleta minimizada (não vai para a análise)
            with open(os.path.join(BASE_DIR, "teste_coleta.json"), "w", encoding="utf-8") as f:
                json.dump(corpo, f, ensure_ascii=False, indent=1)
            for k, r in (corpo.get("fontes") or {}).items():
                m, n = r.get("minimizada") or {}, r.get("normal") or {}
                print(f"[teste minimizado] {k}: minimizada {m.get('conversas')} conv/{m.get('mensagens')} msg/{m.get('naoAbriu')} falha"
                      f" {m.get('segundos')}s {m.get('erro') or ''} · normal {n.get('conversas')} conv/{n.get('mensagens')} msg/{n.get('naoAbriu')} falha {n.get('segundos')}s {n.get('erro') or ''}")
            return self._json({"ok": True})
        if path == "/api/coleta":
            try:
                n = salvar_coleta(corpo)
            except (ValueError, OSError) as exc:
                return self._json({"ok": False, "erro": str(exc)}, 400)
            print(f"[coleta] {corpo.get('data')} {corpo.get('fonte')}: {n} conversa(s)" + (f" — ERRO {corpo['erro']}" if corpo.get("erro") else ""))
            agendar_analise(corpo["data"], turno_de(corpo))
            return self._json({"ok": True, "conversas": n})
        if path == "/api/acoes":
            novas = {k: v for k, v in corpo.items() if isinstance(v, dict)}
            tudo = gravar_acoes(novas)
            if gist_cfg():
                try:
                    g = gist_request()
                    tudo = gravar_acoes(json_do_arquivo(g.get("files") or {}, "acoes.json", {}) or {})
                    gist_request("PATCH", {"files": {"acoes.json": {"content": json.dumps(tudo, ensure_ascii=False)}}})
                except Exception as exc:  # noqa: BLE001
                    print(f"[gist] ações: {exc}")
            try:
                lancar_vendas_gestao(tudo)
            except Exception as exc:  # noqa: BLE001
                print(f"[gestão] {exc}")
            lanc = ler_lancadas()
            return self._json({"ok": True, "lancadas": {k: {"ok": bool(lanc[k].get("ok")), "erro": lanc[k].get("erro") or "", "ts": lanc[k].get("tentou")}
                                                        for k in novas if k in lanc}})
        if path == "/api/noite":
            data = str(corpo.get("data") or time.strftime("%Y-%m-%d"))
            if not coletas_do_dia(data, "noite"):
                return self._json({"ok": False, "erro": "sem coleta da noite nesse dia"}, 400)
            threading.Thread(target=analisar_noite, args=(data, corpo.get("notificar", True), True), daemon=True).start()
            return self._json({"ok": True, "iniciada": data})
        if path == "/api/espera":
            # adicionar à fila manualmente pelo app: {nome, canal, contato, produto, detalhes}
            if corpo.get("produto") and familia(corpo.get("produto")):
                registrar_espera([corpo], time.strftime("%Y-%m-%d"))
                return self._json({"ok": True})
            return self._json({"ok": False, "erro": "modelo não reconhecido"}, 400)
        if path == "/api/semanal":
            threading.Thread(target=analisar_semana, args=(corpo.get("notificar", True), True), daemon=True).start()
            return self._json({"ok": True, "semana": semana_anterior()[2]})
        if path == "/api/analisar":
            data = str(corpo.get("data") or time.strftime("%Y-%m-%d"))
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", data) or not coletas_do_dia(data):
                return self._json({"ok": False, "erro": "sem coleta nesse dia"}, 400)
            threading.Thread(target=analisar, args=(data, corpo.get("notificar", True), True), daemon=True).start()
            return self._json({"ok": True, "iniciada": data})
        if path == "/api/gist":
            token = str(corpo.get("token") or "").strip()
            if not token:
                return self._json({"ok": False, "erro": "cole o token"}, 400)
            try:
                gid, criado = conectar_gist(token)
            except urllib.error.HTTPError as exc:
                return self._json({"ok": False, "erro": "token inválido" if exc.code == 401 else f"GitHub: erro {exc.code}"}, 400)
            except Exception as exc:  # noqa: BLE001
                return self._json({"ok": False, "erro": str(exc)}, 400)
            return self._json({"ok": True, "gistId": gid, "criado": criado})
        if path == "/api/push-pc":
            ep, keys = corpo.get("endpoint"), corpo.get("keys")
            if not ep or not keys:
                return self._json({"ok": False, "erro": "inscrição incompleta"}, 400)
            fora = set([ep] + list(corpo.get("remover") or []))
            pc = [i for i in inscricoes_pc() if i["endpoint"] not in fora]
            pc.append({"endpoint": ep, "keys": keys, "aparelho": "Chrome deste PC", "criadoEm": int(time.time() * 1000)})
            gravar_dados(push_pc=pc)
            return self._json({"ok": True})
        if path == "/api/push-pc-remover":
            ep = corpo.get("endpoint")
            gravar_dados(push_pc=[i for i in inscricoes_pc() if i["endpoint"] != ep])
            return self._json({"ok": True})
        if path == "/api/push-teste":
            ep = corpo.get("endpoint")
            alvo = [i for i in inscricoes_pc() if i["endpoint"] == ep] if ep else None
            dias = dias_locais(1)
            payload = payload_dia(dias[0]) if dias and corpo.get("exemplo") else \
                {"title": "Retomazera ✅", "body": "Notificações funcionando.", "tag": "retomazera-teste"}
            n = enviar_push(payload, alvo)
            return self._json({"ok": n > 0, "enviados": n})
        if path == "/api/republicar":
            try:
                return self._json({"ok": publicar_gist()})
            except Exception as exc:  # noqa: BLE001
                return self._json({"ok": False, "erro": str(exc)}, 500)
        return self._json({"erro": "rota desconhecida"}, 404)


class Servidor(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)

    # No Windows, SO_REUSEADDR deixaria um segundo server.py escutar a mesma porta junto com o primeiro
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True


def log_sem_janela():
    """Com pythonw.exe não há console: as mensagens vão para server.log (máx. ~1 MB + o anterior)."""
    if sys.stdout is not None:
        return
    caminho = os.path.join(BASE_DIR, "server.log")
    if os.path.exists(caminho) and os.path.getsize(caminho) > 1_000_000:
        os.replace(caminho, caminho + ".1")
    arquivo = open(caminho, "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = arquivo
    print(f"\n--- iniciado em {time.strftime('%d/%m/%Y %H:%M:%S')} ---")


def main():
    log_sem_janela()
    try:
        server = Servidor(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"O Retomazera já está rodando (porta {PORT} ocupada).")
        return
    threading.Thread(target=laco_gist, daemon=True).start()
    threading.Thread(target=laco_espera, daemon=True).start()
    threading.Timer(60, retomar_pendentes).start()
    threading.Thread(target=preencher_vinculos_antigos, daemon=True).start()
    threading.Thread(target=laco_acordar, daemon=True).start()
    cfg = gist_cfg()
    print("=" * 60)
    print(" RETOMAZERA rodando!")
    print(f"   No PC:    http://localhost:{PORT}/")
    print(f"   Celular:  {SITE_PUBLICO}  ({'Gist conectado' if cfg else 'conecte o Gist em Ajustes'})")
    print(f"   Push:     {'pronto' if os.path.exists(PUSH_PEM) and carregar_webpush() else 'FALTA push_vapid.pem ou .vendor'}")
    print("=" * 60)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
