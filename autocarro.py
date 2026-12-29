import html
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ----------------------------------------------------------------------------
# Configuração geral
# ----------------------------------------------------------------------------

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

ARQUIVO_MEMORIA = "price_memory.json"

URL_AUTOCARRO = "https://m.autocarro.com.br/autobusca/carros?q={q}&ano_de={ano}&preco_ate={preco}&estado=43&sort=1"
BASE_CARROSNASERRA = "https://www.carrosnaserra.com.br"
URL_CARROSNASERRA = BASE_CARROSNASERRA + "/busca/{termo}"

MAX_PAGINAS = 30
KM_MAX = 150000

# Diferença em relação à FIPE para marcar como abaixo/acima.
FIPE_MARGEM = 0.05

# Sem acento, em maiúsculas (a comparação normaliza o nome da cidade).
CIDADES_PERMITIDAS = {
    "PORTO ALEGRE",
    "CANOAS",
    "SAO LEOPOLDO",
    "ESTEIO",
    "NOVO HAMBURGO",
    "CAMPO BOM",
    "VIAMAO",
    "CAXIAS DO SUL",
}

URL_FIPE = "https://fipe.parallelum.com.br/api/v2/cars/{codigo}/years/{ano}-5"

# ----------------------------------------------------------------------------
# Nota de 0 a 10 de cada anúncio (média ponderada dos critérios abaixo).
# Os pesos não precisam somar 1; o cálculo normaliza.
# ----------------------------------------------------------------------------

PESOS_NOTA = {
    "preco": 0.40,    # preço em relação à FIPE
    "km_ano": 0.25,   # km rodado por ano de uso (indica como o carro foi usado)
    "ano": 0.15,      # quanto mais novo dentro da faixa buscada, melhor
    "km": 0.10,       # km total
    "versao": 0.10,   # versão mais completa
}

# Nota usada quando o anúncio não informa o km (penaliza anúncio incompleto)
NOTA_SEM_KM = 3.0

# ----------------------------------------------------------------------------
# Modelos monitorados
#
#   versoes:      versões aceitas (procuradas como palavra inteira no nome)
#   so_sedan:     exige "SEDAN"/"SED" no nome (Etios tem hatch com as mesmas versões)
#   excluir:      palavras que descartam o anúncio
#   preco_max:    teto por câmbio; câmbio que não aparece aqui é descartado
#   couro:        None = não exige; "exigir" = só passa se for de fábrica
#                 (versões em couro_de_fabrica) ou se o anúncio listar banco de couro
# ----------------------------------------------------------------------------

MODELOS = {
    "ETIOS": {
        "marca": "TOYOTA",
        "busca_autocarro": "etios%201.5",
        "busca_carrosnaserra": "etios",
        "ano_min": 2013,
        "versoes": ("XLS", "XS", "PLATINUM"),
        "so_sedan": True,
        "excluir": ("PLUS", "CROSS"),
        "preco_max": {"MANUAL": 50000, "AUTOMATICO": 60000},
        "couro": None,
        "couro_de_fabrica": (),
        "nota_versao": {"PLATINUM": 10, "XLS": 8, "XS": 5},
        "codigos_fipe": {
            ("XLS", "MANUAL"): "002127-0",
            ("XS", "MANUAL"): "002126-1",
            ("PLATINUM", "MANUAL"): "002135-0",
            ("XLS", "AUTOMATICO"): "002149-0",
            ("XS", "AUTOMATICO"): "002151-2",
            ("PLATINUM", "AUTOMATICO"): "002157-1",
        },
        # Reserva caso a API da FIPE esteja fora do ar (FIPE de dezembro/2026)
        "fipe_reserva": {
            ("XLS", "MANUAL"): {2013: 40683, 2014: 42587, 2015: 44529, 2016: 49320, 2017: 60140},
            ("XS", "MANUAL"): {2013: 37336, 2014: 41279, 2015: 43368, 2016: 47261, 2017: 55492, 2018: 58189},
            ("PLATINUM", "MANUAL"): {2014: 41516, 2015: 44811, 2016: 47420},
            ("XLS", "AUTOMATICO"): {2017: 61017, 2018: 64252, 2019: 66525},
            ("XS", "AUTOMATICO"): {2017: 58947, 2018: 61783},
            ("PLATINUM", "AUTOMATICO"): {2017: 61520, 2018: 64413, 2019: 68135},
        },
    },
    "CITY": {
        "marca": "HONDA",
        "busca_autocarro": "city",
        "busca_carrosnaserra": "city",
        "ano_min": 2012,  # troque para 2012 para incluir o City EXL 2012
        "versoes": ("EXL", "EX"),
        "so_sedan": False,
        "excluir": ("HATCHBACK", "HATCH"),
        "preco_max": {"AUTOMATICO": 60000},
        "couro": "exigir",
        "couro_de_fabrica": ("EXL",),
        "nota_versao": {"EXL": 10, "EX": 8},
        "codigos_fipe": {
            ("EXL", "AUTOMATICO"): "014063-5",
            ("EX", "AUTOMATICO"): "014061-9",
        },
        "fipe_reserva": {
            ("EXL", "AUTOMATICO"): {2010: 46965, 2011: 49021, 2012: 55116, 2015: 66036, 2016: 69858},
            ("EX", "AUTOMATICO"): {2010: 46877, 2011: 48885, 2012: 50614, 2013: 54169, 2014: 58150, 2015: 64748},
        },
    },
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Referer": "https://www.google.com/",
}

FUSO = ZoneInfo("America/Sao_Paulo")

# (tempo para conectar, tempo para ler) em segundos
TIMEOUT_SITE = (20, 40)


def criar_sessao():
    """Sessão com novas tentativas: os sites às vezes demoram a aceitar
    conexões vindas dos servidores do GitHub Actions."""
    retry = Retry(
        total=5,
        connect=5,
        read=3,
        backoff_factor=5,  # espera 5s, 10s, 20s, 40s... entre as tentativas
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
    )
    sessao = requests.Session()
    sessao.mount("https://", HTTPAdapter(max_retries=retry))
    sessao.headers.update(HEADERS)
    return sessao


SESSAO = criar_sessao()


# ----------------------------------------------------------------------------
# Utilitários
# ----------------------------------------------------------------------------

def normalizar(texto):
    """Maiúsculas e sem acento: 'São Leopoldo' -> 'SAO LEOPOLDO'."""
    texto = unicodedata.normalize("NFKD", str(texto or ""))
    return "".join(c for c in texto if not unicodedata.combining(c)).upper().strip()


def tokens(texto):
    """'ETIOS X SEDAN 1.5 FLEX 16V 4P MEC.' -> ['ETIOS', 'X', 'SEDAN', '1', '5', ...]"""
    return re.findall(r"[A-Z0-9]+", normalizar(texto))


def para_int(valor):
    """Converte '100.500', 'R$ 53.900,00', '129.000 km' ou 53900 para int. None se não der."""
    if valor is None:
        return None
    if isinstance(valor, (int, float)):
        return int(valor)
    limpo = re.sub(r"[^0-9]", "", str(valor).split(",")[0])
    return int(limpo) if limpo else None


def km_informado(km):
    """Anúncios usam 0, 1.000, 99.999, 111.111 ou 999.999 quando não informam o km real."""
    if km is None or km < 5000 or km >= 900000:
        return False
    digitos = str(km)
    return not (len(digitos) >= 5 and len(set(digitos)) == 1)


def identificar_versao(texto_versao, cfg):
    """Retorna a versão aceita (ex.: 'XLS', 'EX') ou None."""
    t = tokens(texto_versao)
    if cfg["so_sedan"] and not ("SEDAN" in t or "SED" in t):
        return None
    if any(x in t for x in cfg["excluir"]):
        return None
    for v in cfg["versoes"]:
        if v in t:
            return v
    return None


def identificar_cambio(texto):
    t = tokens(texto)
    if any(x in t for x in ("AUTOMATICO", "AUT", "AUTO", "CVT")):
        return "AUTOMATICO"
    if any(x in t for x in ("MANUAL", "MEC", "MECANICO")):
        return "MANUAL"
    return None


def formatar_cidade(cidade):
    """'CAXIAS DO SUL' -> 'Caxias do Sul'."""
    palavras = str(cidade or "").strip().lower().split()
    return " ".join(p if p in ("do", "da", "de", "dos", "das") else p.capitalize() for p in palavras)


def formatar_reais(valor):
    return f"R$ {valor:,.0f}".replace(",", ".")


# ----------------------------------------------------------------------------
# FIPE
# ----------------------------------------------------------------------------

_cache_fipe = {}


def obter_fipe(cfg, versao, cambio, ano):
    codigo = cfg["codigos_fipe"].get((versao, cambio))
    chave = (codigo, ano)
    if chave in _cache_fipe:
        return _cache_fipe[chave]

    valor = None
    if codigo and ano:
        try:
            r = requests.get(URL_FIPE.format(codigo=codigo, ano=ano), timeout=15)
            if r.ok:
                valor = para_int(r.json().get("price"))
        except Exception as e:
            print(f"Aviso: FIPE indisponível para {codigo}/{ano}: {e}")

    if valor is None:
        valor = cfg["fipe_reserva"].get((versao, cambio), {}).get(ano)

    _cache_fipe[chave] = valor
    return valor


def avaliar_fipe(preco, fipe):
    """Retorna (texto, diferença percentual) para ordenar e exibir."""
    if not fipe:
        return "❔ FIPE não encontrada", 0.0
    dif = (preco - fipe) / fipe
    pct = f"{abs(dif) * 100:.0f}%"
    if dif <= -FIPE_MARGEM:
        texto = f"🔥 {pct} abaixo da FIPE ({formatar_reais(fipe)})"
    elif dif >= FIPE_MARGEM:
        texto = f"⚠️ {pct} acima da FIPE ({formatar_reais(fipe)})"
    else:
        texto = f"✅ Na FIPE ({formatar_reais(fipe)})"
    return texto, dif


# ----------------------------------------------------------------------------
# Nota do anúncio
# ----------------------------------------------------------------------------

def _interpolar(valor, pontos):
    """Nota por faixas: pontos = [(valor, nota), ...] em ordem crescente de valor.
    Entre dois pontos a nota é proporcional; fora da faixa, fica no extremo."""
    if valor <= pontos[0][0]:
        return float(pontos[0][1])
    for (x0, n0), (x1, n1) in zip(pontos, pontos[1:]):
        if valor <= x1:
            return n0 + (n1 - n0) * (valor - x0) / (x1 - x0)
    return float(pontos[-1][1])


def calcular_nota(cfg, versao, preco, fipe, ano, km, tem_km):
    """Retorna (nota final de 0 a 10, dict com a nota de cada critério)."""
    partes = {}

    # Preço: 15% abaixo da FIPE = 10 | na FIPE = 6 | 15% acima = 0
    if fipe:
        dif = (preco - fipe) / fipe
        partes["preco"] = _interpolar(dif, [(-0.15, 10), (0.0, 6), (0.15, 0)])
    else:
        partes["preco"] = 5.0

    # Ano: ano mínimo da busca = 4 | 4 anos mais novo ou mais = 10
    partes["ano"] = _interpolar(ano, [(cfg["ano_min"], 4), (cfg["ano_min"] + 4, 10)])

    if tem_km:
        idade = max(1, datetime.now(FUSO).year - ano)
        # Km por ano: até 8 mil = 10 | 12 mil = 6 | 20 mil ou mais = 0
        partes["km_ano"] = _interpolar(km / idade, [(8000, 10), (12000, 6), (20000, 0)])
        # Km total: até 60 mil = 10 | no limite (KM_MAX) = 0
        partes["km"] = _interpolar(km, [(60000, 10), (KM_MAX, 0)])
    else:
        partes["km_ano"] = NOTA_SEM_KM
        partes["km"] = NOTA_SEM_KM

    partes["versao"] = float(cfg.get("nota_versao", {}).get(versao, 5))

    soma_pesos = sum(PESOS_NOTA.values())
    nota = sum(partes[k] * PESOS_NOTA[k] for k in PESOS_NOTA) / soma_pesos
    return round(nota, 1), partes


def formatar_nota(nota, partes):
    if nota >= 8:
        selo = "🏆"
    elif nota >= 6.5:
        selo = "⭐"
    elif nota >= 5:
        selo = "🔸"
    else:
        selo = "🔻"
    detalhe = " · ".join(
        f"{rotulo} {partes[chave]:.0f}"
        for chave, rotulo in (("preco", "preço"), ("km_ano", "km/ano"), ("ano", "ano"), ("km", "km"), ("versao", "versão"))
    )
    return f"{selo} <b>Nota {nota:.1f}/10</b> ({detalhe})"


# ----------------------------------------------------------------------------
# Telegram e memória
# ----------------------------------------------------------------------------

def enviar_telegram(msg):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print(f" [!] Sem config de Telegram. Msg seria:\n{msg}\n")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": msg,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        r = requests.post(url, data=payload, timeout=15)
        if not r.ok:
            print(f"Erro Telegram {r.status_code}: {r.text[:200]}")
    except Exception as e:
        print(f"Erro Telegram: {e}")


def carregar_memoria():
    if os.path.exists(ARQUIVO_MEMORIA):
        try:
            with open(ARQUIVO_MEMORIA, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def salvar_memoria(dados):
    with open(ARQUIVO_MEMORIA, "w", encoding="utf-8") as f:
        json.dump(dados, f, indent=4, ensure_ascii=False)


# ----------------------------------------------------------------------------
# Fonte 1: Autocarro (JSON do Next.js)
# ----------------------------------------------------------------------------

def baixar_pagina_autocarro(url_busca, pagina):
    url = url_busca if pagina == 1 else f"{url_busca}&page={pagina}"
    response = SESSAO.get(url, timeout=TIMEOUT_SITE)
    response.raise_for_status()

    soup = BeautifulSoup(response.content, "html.parser")
    script_tag = soup.find("script", id="__NEXT_DATA__")
    if not script_tag or not script_tag.string:
        raise ValueError("Tag __NEXT_DATA__ não encontrada.")

    return json.loads(script_tag.string).get("props", {}).get("pageProps", {})


def buscar_autocarro(nome_modelo, cfg):
    """Percorre todas as páginas e devolve anúncios no formato comum."""
    url_busca = URL_AUTOCARRO.format(
        q=cfg["busca_autocarro"], ano=cfg["ano_min"], preco=max(cfg["preco_max"].values())
    )
    page_props = baixar_pagina_autocarro(url_busca, 1)
    offers = page_props.get("offers", {}) or {}
    itens = list(offers.get("items", []) or [])
    total_paginas = min(int(offers.get("pages", 1) or 1), MAX_PAGINAS)

    mapa_cidades = {}
    try:
        for c in page_props["search"]["filters"]["data"]["cidades"]:
            mapa_cidades[c["id_cid"]] = c["ds_cid"]
    except (KeyError, TypeError):
        pass

    for pagina in range(2, total_paginas + 1):
        time.sleep(1)
        try:
            props = baixar_pagina_autocarro(url_busca, pagina)
            itens.extend((props.get("offers", {}) or {}).get("items", []) or [])
        except Exception as e:
            print(f"Aviso: Autocarro/{nome_modelo}, falha na página {pagina}: {e}")

    anuncios = []
    for carro in itens:
        try:
            if normalizar(carro.get("brand")) != cfg["marca"] or normalizar(carro.get("model")) != nome_modelo:
                continue
            owner = carro.get("owner") or {}
            cidade = (owner.get("address") or {}).get("city") or mapa_cidades.get(carro.get("cityId"), "")
            link = carro.get("link") or ""
            opcionais = [normalizar(o.get("label")) for o in (carro.get("options") or [])]
            anuncios.append({
                "modelo": nome_modelo,
                "fonte": "Autocarro",
                "chave": str(carro.get("id", link)),  # mantém compatível com a memória antiga
                "link": link,
                "titulo": f"{carro.get('model', nome_modelo)} {carro.get('version', '')}".strip(),
                "texto_versao": carro.get("version"),
                "texto_cambio": carro.get("gear"),
                "cidade": str(cidade or "").strip(),
                "preco": para_int(carro.get("price")) or para_int(carro.get("priceCurrency")),
                "km": para_int(carro.get("km")),
                "ano": carro.get("yearModel") or carro.get("year"),
                "ano_fab": carro.get("yearManufacture"),
                "vendedor": owner.get("name") or "",
                "couro": any("COURO" in o for o in opcionais),
            })
        except Exception as e:
            print(f"Aviso: Autocarro, anúncio ignorado ({carro.get('link')}): {e}")

    print(f"Autocarro/{nome_modelo}: {total_paginas} página(s), {len(anuncios)} anúncio(s) do modelo")
    return anuncios


# ----------------------------------------------------------------------------
# Fonte 2: Carros na Serra (HTML)
# ----------------------------------------------------------------------------

def baixar_html(url):
    response = SESSAO.get(url, timeout=TIMEOUT_SITE)
    response.raise_for_status()
    return BeautifulSoup(response.content, "html.parser")


def ler_card_carrosnaserra(card, nome_modelo, cfg):
    """Extrai os dados de um <article class="veiculo-card">."""
    marca_el = card.select_one(".veiculo-card__marca")
    if marca_el and normalizar(marca_el.get_text()) != cfg["marca"]:
        return None

    titulo_el = card.select_one(".veiculo-card__titulo")
    titulo = titulo_el.get_text(" ", strip=True) if titulo_el else ""
    if nome_modelo not in tokens(titulo):
        return None

    a = card.select_one("a.veiculo-card__link") or card.find("a", href=True)
    href = (a.get("href") if a else "") or ""
    # href relativo: ../porto-alegre/etios-1.5-xls-sedan-.../38E97CD772
    partes = [p for p in href.split("/") if p and p != ".."]
    if len(partes) < 3:
        return None
    cidade_slug, slug, codigo = partes[-3], partes[-2], partes[-1]
    link = f"{BASE_CARROSNASERRA}/{cidade_slug}/{slug}/{codigo}"

    km, ano = None, None
    for item in card.select(".veiculo-card__dados-item"):
        texto = item.get_text(" ", strip=True)
        if item.select_one(".fa-road") or "KM" in texto.upper():
            km = para_int(texto)  # "Sem Km" vira None
        elif item.select_one(".fa-calendar-o, .fa-calendar") or re.fullmatch(r"\d{4}", texto):
            ano = para_int(texto)
    if ano is None:
        m = re.search(r"-(\d{4})$", slug)
        ano = int(m.group(1)) if m else None

    # Preço: quando há promoção vem "De R$ 124.900,00 R$ 118.900,00" -> usa o último
    preco = None
    preco_el = card.select_one(".veiculo-card__preco")
    if preco_el:
        valores = re.findall(r"R\$\s*([\d.]+)", preco_el.get_text(" ", strip=True))
        if valores:
            preco = para_int(valores[-1])

    return {
        "modelo": nome_modelo,
        "fonte": "Carros na Serra",
        "chave": link,
        "link": link,
        "titulo": titulo,
        "texto_versao": titulo,
        "texto_cambio": titulo,
        "cidade": cidade_slug.strip("-").replace("-", " "),
        "preco": preco,
        "km": km,
        "ano": ano,
        "ano_fab": None,
        "vendedor": "",
        "couro": None,  # só aparece na página do anúncio; conferido depois, se precisar
    }


def couro_carrosnaserra(link):
    """Abre a página do anúncio e procura 'couro' na lista de opcionais."""
    try:
        soup = baixar_html(link)
        return any("COURO" in normalizar(li.get_text()) for li in soup.find_all("li"))
    except Exception as e:
        print(f"Aviso: não consegui abrir {link} para ver o couro: {e}")
        return False


def buscar_carrosnaserra(nome_modelo, cfg):
    url_busca = URL_CARROSNASERRA.format(termo=cfg["busca_carrosnaserra"])
    anuncios, vistos, cards_vistos = [], set(), set()
    pagina = 1
    for pagina in range(1, MAX_PAGINAS + 1):
        if pagina > 1:
            time.sleep(1)
        try:
            soup = baixar_html(url_busca if pagina == 1 else f"{url_busca}/{pagina}")
        except Exception as e:
            if pagina == 1:
                raise
            print(f"Aviso: Carros na Serra/{nome_modelo}, falha na página {pagina}: {e}")
            break

        cards = soup.select("article.veiculo-card")
        novos = 0
        for card in cards:
            # Conta cards inéditos (de qualquer modelo) para detectar página repetida
            link_card = card.select_one("a.veiculo-card__link")
            id_card = link_card.get("href") if link_card else str(card)[:200]
            if id_card not in cards_vistos:
                cards_vistos.add(id_card)
                novos += 1
            try:
                anuncio = ler_card_carrosnaserra(card, nome_modelo, cfg)
            except Exception as e:
                print(f"Aviso: Carros na Serra, card ignorado: {e}")
                continue
            if anuncio and anuncio["chave"] not in vistos:
                vistos.add(anuncio["chave"])
                anuncios.append(anuncio)

        tem_proxima = any(a.get_text(strip=True) == "Próxima" for a in soup.find_all("a"))
        if not cards or not novos or not tem_proxima:
            break

    print(f"Carros na Serra/{nome_modelo}: {pagina} página(s), {len(anuncios)} anúncio(s) do modelo")
    return anuncios


FONTES = [
    ("Autocarro", buscar_autocarro),
    ("Carros na Serra", buscar_carrosnaserra),
]


# ----------------------------------------------------------------------------
# Filtros e mensagem
# ----------------------------------------------------------------------------

def processar_anuncio(anuncio, memoria, nova_memoria):
    """Aplica os filtros. Retorna dict com a mensagem ou None se for descartado."""
    cfg = MODELOS[anuncio["modelo"]]

    versao = identificar_versao(anuncio["texto_versao"], cfg)
    if not versao:
        return None

    cambio = identificar_cambio(anuncio["texto_cambio"])
    if cambio not in cfg["preco_max"]:
        return None

    cidade = normalizar(anuncio["cidade"])
    if cidade not in CIDADES_PERMITIDAS:
        return None

    ano = anuncio["ano"]
    if not ano or ano < cfg["ano_min"]:
        return None

    preco = anuncio["preco"]
    if not preco or preco > cfg["preco_max"][cambio]:
        return None

    km = anuncio["km"]
    tem_km = km_informado(km)
    if tem_km and km > KM_MAX:
        return None

    # Couro: por último, porque no Carros na Serra exige abrir a página do anúncio
    texto_couro = ""
    if cfg["couro"] == "exigir":
        if versao in cfg["couro_de_fabrica"]:
            texto_couro = f"🪑 Couro de fábrica ({versao})"
        else:
            if anuncio["couro"] is None and anuncio["fonte"] == "Carros na Serra":
                anuncio["couro"] = couro_carrosnaserra(anuncio["link"])
            if not anuncio["couro"]:
                return None
            texto_couro = "🪑 Couro informado no anúncio (confirme se é original)"

    # Memória de preço (só para carros que passaram nos filtros)
    chave = anuncio["chave"]
    preco_antigo = memoria.get(chave)
    if preco_antigo is None:
        status = "🆕 <b>NOVO ANÚNCIO!</b>"
    elif preco < preco_antigo:
        status = f"📉 <b>BAIXOU!</b> (era {formatar_reais(preco_antigo)})"
    elif preco > preco_antigo:
        status = f"📈 <b>SUBIU!</b> (era {formatar_reais(preco_antigo)})"
    else:
        status = "⚪ Preço mantido"
    nova_memoria[chave] = float(preco)

    fipe = obter_fipe(cfg, versao, cambio, ano)
    texto_fipe, dif_fipe = avaliar_fipe(preco, fipe)
    nota, partes_nota = calcular_nota(cfg, versao, preco, fipe, ano, km, tem_km)

    ano_fab = anuncio["ano_fab"]
    ano_texto = f"{ano_fab}/{ano}" if ano_fab and ano_fab != ano else f"{ano}"
    km_texto = f"{km:,} km".replace(",", ".") if tem_km else "⚠️ km não informado"
    cambio_texto = "Automático" if cambio == "AUTOMATICO" else "Manual"
    titulo = anuncio["titulo"]
    # O Carros na Serra já traz o câmbio no nome; evita "MANUAL · Manual"
    sufixo_cambio = "" if identificar_cambio(titulo) else f" · {cambio_texto}"
    vendedor = html.escape(anuncio["vendedor"].title()) if anuncio["vendedor"] else ""
    local = html.escape(formatar_cidade(anuncio["cidade"])) + (f" · {vendedor}" if vendedor else "")

    linhas = [
        status,
        formatar_nota(nota, partes_nota),
        f"🚗 <b>{html.escape(titulo)}</b>{sufixo_cambio}",
        f"💰 {formatar_reais(preco)} | 📅 {ano_texto}",
        f"📊 {texto_fipe}",
        f"🛣️ {km_texto}",
    ]
    if texto_couro:
        linhas.append(texto_couro)
    linhas += [
        f"📍 {local}",
        f"🔗 <a href=\"{html.escape(anuncio['link'], quote=True)}\">Ver no {anuncio['fonte']}</a>",
    ]

    # Assinatura para não mandar o mesmo carro duas vezes (anunciado nos dois sites)
    assinatura = (anuncio["modelo"], versao, cambio, ano, preco, km if tem_km else None, cidade)
    return {"msg": "\n".join(linhas), "nota": nota, "dif_fipe": dif_fipe,
            "assinatura": assinatura, "modelo": anuncio["modelo"]}


# ----------------------------------------------------------------------------
# Principal
# ----------------------------------------------------------------------------

def main():
    print("--- Iniciando CarHunter ---")

    memoria = carregar_memoria()
    nova_memoria = memoria.copy()

    anuncios, buscas_ok, buscas_com_erro = [], 0, []
    for nome_fonte, buscar in FONTES:
        for nome_modelo, cfg in MODELOS.items():
            try:
                anuncios.extend(buscar(nome_modelo, cfg))
                buscas_ok += 1
            except Exception as e:
                print(f"❌ Erro ao buscar {nome_modelo} no {nome_fonte}: {e}")
                buscas_com_erro.append(f"{nome_fonte} ({nome_modelo.title()})")

    if not buscas_ok:
        print("❌ Nenhuma fonte respondeu.")
        sys.exit(1)

    selecionados, vistos, assinaturas = [], set(), set()
    for anuncio in anuncios:
        if anuncio["chave"] in vistos:
            continue
        vistos.add(anuncio["chave"])
        try:
            resultado = processar_anuncio(anuncio, memoria, nova_memoria)
        except Exception as e:
            print(f"Aviso: anúncio ignorado por erro ({anuncio.get('link')}): {e}")
            continue
        if not resultado:
            continue
        if resultado["assinatura"] in assinaturas:
            continue  # mesmo carro já veio da outra fonte
        assinaturas.add(resultado["assinatura"])
        selecionados.append(resultado)

    # Maior nota primeiro (empate: mais abaixo da FIPE)
    selecionados.sort(key=lambda r: (-r["nota"], r["dif_fipe"]))

    print(f"Baixados: {len(anuncios)} | Para enviar: {len(selecionados)}")

    if selecionados or buscas_com_erro:
        agora = datetime.now(FUSO).strftime("%d/%m %H:%M")
        por_modelo = ", ".join(
            f"{nome.title()}: {sum(1 for r in selecionados if r['modelo'] == nome)}" for nome in MODELOS
        )
        cabecalho = (
            f"🏁 <b>Relatório CarHunter:</b> {agora}\n"
            f"{len(selecionados)} anúncio(s) dentro dos filtros ({por_modelo})"
        )
        if buscas_com_erro:
            cabecalho += f"\n⚠️ Sem resposta hoje: {', '.join(buscas_com_erro)}"
        enviar_telegram(f"{cabecalho}\n{'━' * 20}")
        for r in selecionados:
            enviar_telegram(r["msg"])
            time.sleep(1)
    else:
        print("Nenhum carro encontrado nos filtros.")

    salvar_memoria(nova_memoria)
    print("Memória de preços atualizada.")


if __name__ == "__main__":
    main()
