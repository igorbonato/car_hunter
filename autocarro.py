import html
import json
import os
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
# Configuração
# ----------------------------------------------------------------------------

# Busca até o maior teto (automático); o teto do manual é aplicado no código.
URL_BUSCA = (
    "https://m.autocarro.com.br/autobusca/carros"
    "?q=etios%201.5&ano_de=2013&preco_ate=60000&estado=43&sort=1"
)
MAX_PAGINAS = 10

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

ARQUIVO_MEMORIA = "price_memory.json"

VERSOES_ACEITAS = ("XLS", "XS", "PLATINUM")

PRECO_MAX = {
    "MANUAL": 50000,
    "AUTOMATICO": 60000,
}

KM_MAX = 140000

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
}

# Códigos FIPE do Etios sedã, por versão e câmbio.
CODIGOS_FIPE = {
    ("XLS", "MANUAL"): "002127-0",
    ("XS", "MANUAL"): "002126-1",
    ("PLATINUM", "MANUAL"): "002135-0",
    ("XLS", "AUTOMATICO"): "002149-0",
    ("XS", "AUTOMATICO"): "002151-2",
    ("PLATINUM", "AUTOMATICO"): "002157-1",
}

# Reserva caso a API da FIPE esteja fora do ar (Tabela FIPE de dezembro/2026).
FIPE_RESERVA = {
    ("XLS", "MANUAL"): {2013: 40683, 2014: 42587, 2015: 44529, 2016: 49320, 2017: 60140},
    ("XS", "MANUAL"): {2013: 37336, 2014: 41279, 2015: 43368, 2016: 47261, 2017: 55492, 2018: 58189},
    ("PLATINUM", "MANUAL"): {2014: 41516, 2015: 44811, 2016: 47420},
    ("XLS", "AUTOMATICO"): {2017: 61017, 2018: 64252, 2019: 66525},
    ("XS", "AUTOMATICO"): {2017: 58947, 2018: 61783},
    ("PLATINUM", "AUTOMATICO"): {2017: 61520, 2018: 64413, 2019: 68135},
}

URL_FIPE = "https://fipe.parallelum.com.br/api/v2/cars/{codigo}/years/{ano}-5"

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
    """Sessão com novas tentativas: o Autocarro às vezes demora a aceitar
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


def para_int(valor):
    """Converte '100.500', '53.900,00' ou 53900 para int. Retorna None se não der."""
    if valor is None:
        return None
    if isinstance(valor, (int, float)):
        return int(valor)
    limpo = str(valor).replace("R$", "").strip()
    limpo = limpo.split(",")[0].replace(".", "").strip()
    return int(limpo) if limpo.isdigit() else None


def km_informado(km):
    """Anúncios usam 0, 1.000, 111.111 ou 999.999 quando não informam o km real."""
    if km is None or km < 5000 or km >= 900000:
        return False
    digitos = str(km)
    return not (len(digitos) >= 5 and len(set(digitos)) == 1)


def identificar_versao(version):
    """Retorna 'XLS', 'XS' ou 'PLATINUM' se for sedã aceito; senão None."""
    tokens = normalizar(version).split()
    if "SEDAN" not in tokens or "PLUS" in tokens:
        return None
    for v in VERSOES_ACEITAS:
        if v in tokens:
            return v
    return None


def identificar_cambio(gear):
    g = normalizar(gear)
    if g.startswith("AUTO"):
        return "AUTOMATICO"
    if g.startswith("MANUAL"):
        return "MANUAL"
    return None


def formatar_reais(valor):
    return f"R$ {valor:,.0f}".replace(",", ".")


# ----------------------------------------------------------------------------
# FIPE
# ----------------------------------------------------------------------------

_cache_fipe = {}


def obter_fipe(versao, cambio, ano):
    chave = (versao, cambio, ano)
    if chave in _cache_fipe:
        return _cache_fipe[chave]

    valor = None
    codigo = CODIGOS_FIPE.get((versao, cambio))
    if codigo and ano:
        try:
            r = requests.get(URL_FIPE.format(codigo=codigo, ano=ano), timeout=15)
            if r.ok:
                valor = para_int(r.json().get("price"))
        except Exception as e:
            print(f"Aviso: FIPE indisponível para {chave}: {e}")

    if valor is None:
        valor = FIPE_RESERVA.get((versao, cambio), {}).get(ano)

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
# Busca no Autocarro
# ----------------------------------------------------------------------------

def baixar_pagina(pagina):
    url = URL_BUSCA if pagina == 1 else f"{URL_BUSCA}&page={pagina}"
    response = SESSAO.get(url, timeout=TIMEOUT_SITE)
    response.raise_for_status()

    soup = BeautifulSoup(response.content, "html.parser")
    script_tag = soup.find("script", id="__NEXT_DATA__")
    if not script_tag or not script_tag.string:
        raise ValueError("Tag __NEXT_DATA__ não encontrada.")

    return json.loads(script_tag.string).get("props", {}).get("pageProps", {})


def buscar_anuncios():
    """Percorre todas as páginas e devolve (anúncios, mapa de cidades)."""
    page_props = baixar_pagina(1)
    offers = page_props.get("offers", {}) or {}
    itens = list(offers.get("items", []) or [])
    total_paginas = min(int(offers.get("pages", 1) or 1), MAX_PAGINAS)

    mapa_cidades = {}
    try:
        for c in page_props["search"]["filters"]["data"]["cidades"]:
            mapa_cidades[c["id_cid"]] = c["ds_cid"]
    except (KeyError, TypeError):
        print("Aviso: mapa de cidades indisponível.")

    for pagina in range(2, total_paginas + 1):
        time.sleep(1)
        try:
            props = baixar_pagina(pagina)
            itens.extend((props.get("offers", {}) or {}).get("items", []) or [])
        except Exception as e:
            print(f"Aviso: falha na página {pagina}: {e}")

    total = offers.get("total")
    print(f"Páginas: {total_paginas} | Anúncios baixados: {len(itens)} | Total no site: {total}")
    return itens, mapa_cidades


def cidade_do_anuncio(carro, mapa_cidades):
    cidade = ((carro.get("owner") or {}).get("address") or {}).get("city")
    if not cidade:
        cidade = mapa_cidades.get(carro.get("cityId"), "")
    return str(cidade or "").strip()


def processar_carro(carro, mapa_cidades, memoria, nova_memoria):
    """Aplica os filtros. Retorna dict com a mensagem ou None se for descartado."""
    versao = identificar_versao(carro.get("version"))
    if not versao:
        return None

    cambio = identificar_cambio(carro.get("gear"))
    if not cambio:
        return None

    cidade_exibicao = cidade_do_anuncio(carro, mapa_cidades)
    cidade = normalizar(cidade_exibicao)
    if cidade not in CIDADES_PERMITIDAS:
        return None

    preco = para_int(carro.get("price")) or para_int(carro.get("priceCurrency"))
    if not preco or preco > PRECO_MAX[cambio]:
        return None

    km = para_int(carro.get("km"))
    tem_km = km_informado(km)
    if tem_km and km > KM_MAX:
        return None

    link = carro.get("link") or ""
    car_id = str(carro.get("id", link))
    ano = carro.get("yearModel") or carro.get("year")
    ano_fab = carro.get("yearManufacture")

    # Memória de preço (só para carros que passaram nos filtros)
    preco_antigo = memoria.get(car_id)
    if preco_antigo is None:
        status = "🆕 <b>NOVO ANÚNCIO!</b>"
    elif preco < preco_antigo:
        status = f"📉 <b>BAIXOU!</b> (era {formatar_reais(preco_antigo)})"
    elif preco > preco_antigo:
        status = f"📈 <b>SUBIU!</b> (era {formatar_reais(preco_antigo)})"
    else:
        status = "⚪ Preço mantido"
    nova_memoria[car_id] = float(preco)

    fipe = obter_fipe(versao, cambio, ano)
    texto_fipe, dif_fipe = avaliar_fipe(preco, fipe)

    nome = html.escape(f"{carro.get('model', 'ETIOS')} {carro.get('version', '')}".strip())
    km_texto = f"{km:,} km".replace(",", ".") if tem_km else "⚠️ km não informado"
    ano_texto = f"{ano_fab}/{ano}" if ano_fab and ano_fab != ano else f"{ano}"
    cambio_texto = "Automático" if cambio == "AUTOMATICO" else "Manual"
    vendedor = html.escape(((carro.get("owner") or {}).get("name") or "").title())

    msg = (
        f"{status}\n"
        f"🚗 <b>{nome}</b> · {cambio_texto}\n"
        f"💰 {formatar_reais(preco)} | 📅 {ano_texto}\n"
        f"📊 {texto_fipe}\n"
        f"🛣️ {km_texto}\n"
        f"📍 {html.escape(cidade_exibicao.title())}" + (f" · {vendedor}" if vendedor else "") + "\n"
        f"🔗 <a href=\"{html.escape(link, quote=True)}\">Ver anúncio</a>"
    )
    return {"msg": msg, "dif_fipe": dif_fipe}


# ----------------------------------------------------------------------------
# Principal
# ----------------------------------------------------------------------------

def main():
    print("--- Iniciando Autocarro ---")

    memoria = carregar_memoria()
    nova_memoria = memoria.copy()

    try:
        anuncios, mapa_cidades = buscar_anuncios()
    except Exception as e:
        print(f"❌ Erro ao buscar anúncios: {e}")
        sys.exit(1)

    selecionados = []
    vistos = set()
    for carro in anuncios:
        chave = carro.get("link") or carro.get("offerId")
        if chave in vistos:
            continue
        vistos.add(chave)
        try:
            resultado = processar_carro(carro, mapa_cidades, memoria, nova_memoria)
            if resultado:
                selecionados.append(resultado)
        except Exception as e:
            print(f"Aviso: anúncio ignorado por erro ({carro.get('link')}): {e}")

    # Melhores negócios (mais abaixo da FIPE) primeiro
    selecionados.sort(key=lambda r: r["dif_fipe"])

    print(f"Baixados: {len(anuncios)} | Para enviar: {len(selecionados)}")

    if selecionados:
        agora = datetime.now(FUSO).strftime("%d/%m %H:%M")
        enviar_telegram(
            f"🏁 <b>Relatório Etios:</b> {agora}\n"
            f"{len(selecionados)} anúncio(s) dentro dos filtros\n{'━' * 20}"
        )
        for r in selecionados:
            enviar_telegram(r["msg"])
            time.sleep(1)
    else:
        print("Nenhum carro encontrado nos filtros.")

    salvar_memoria(nova_memoria)
    print("Memória de preços atualizada.")


if __name__ == "__main__":
    main()
