"""
vv_runner.py — Via Verde movement scraper

Corre diariamente (chamado por run.py às 19h30 Lisboa).
Para cada reserva activa (checkin-1 a checkout+3 dias):
  1. Acede ao portal viaverde.pt (empresas)
  2. Filtra movimentos por matrícula + período da reserva
  3. Carrega todos os resultados ("Ver mais")
  4. Faz upsert de cada passagem em VV_Passagens (uma linha por passagem)
  5. Recalcula vv_real_confirmado em Cauções com base nas passagens com incluir=TRUE

O staff pode excluir passagens individualmente na App (manutenções, passagens pós-checkout).

Env vars:
  VV_EMAIL              (obrigatório)
  VV_PASSWORD           (obrigatório)
  GOOGLE_CREDENTIALS_JSON
  GOOGLE_SHEET_NAME     (default: "Reservas Yescapa")
  APP_SHEET_NAME        (default: "Haven Nordis · App (Tarefas e Manutenções)")
"""

import base64
import json
import os
import re
import time
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime, timedelta, date, timezone
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from html import escape as _html_escape
from zoneinfo import ZoneInfo

import gspread
import requests
from html.parser import HTMLParser
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials as UserCredentials
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from playwright.sync_api import sync_playwright

LISBON_TZ = ZoneInfo("Europe/Lisbon")

# --- Alerta de portagens tardias (email interno ops@) ---
# Reutiliza as MESMAS env vars do whatsapp_notification.py (Gmail API já
# configurada no Railway). Se faltarem, o alerta é ignorado sem partir o scraper.
OPS_NOTIFICATION_EMAIL = os.environ.get("OPS_NOTIFICATION_EMAIL", "ops@havennordis.com")
SENDER_EMAIL = os.environ.get("SENDER_EMAIL", "ops@havennordis.com")
SENDER_NAME = os.environ.get("SENDER_NAME", "Haven Nordis")
GMAIL_CLIENT_ID = os.environ.get("GMAIL_CLIENT_ID")
GMAIL_CLIENT_SECRET = os.environ.get("GMAIL_CLIENT_SECRET")
GMAIL_REFRESH_TOKEN = os.environ.get("GMAIL_REFRESH_TOKEN")

VV_EMAIL = os.environ.get("VV_EMAIL", "")
VV_PASSWORD = os.environ.get("VV_PASSWORD", "")
VV_URL = "https://www.viaverde.pt/empresas/minha-via-verde/extratos-movimentos"

GOOGLE_SHEET_NAME = os.environ.get("GOOGLE_SHEET_NAME", "Reservas Yescapa")
APP_SHEET_NAME = os.environ.get("APP_SHEET_NAME", "Haven Nordis · App (Tarefas e Manutenções)")
TAB_RESERVAS = "Reservas"
TAB_CAUCOES = "Caucoes"
TAB_VV_PASS = "VV_Passagens"

VEHICLES = {
    "Celta": "CE-60-LH",
    "Runa": "CH-61-GD",
    "Fjord": "CF-68-JJ",
    # Multivans (aluguer turismo, Yescapa conta João): tenta recolher Via Verde delas.
    # Se não tiverem transponder nesta conta Via Verde, simplesmente não devolve passagens.
    "Gaia":  "CE-07-JV",   # azul 8 lugares
    "Freya": "BC-06-NP",   # prata 7 lugares
}


def log(msg):
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"[{ts}] [vv-runner] {msg}", flush=True)


# ── Google Sheets ──────────────────────────────────────────────────────────────

def get_gc():
    raw = os.environ.get("GOOGLE_CREDENTIALS_JSON") or ""
    if not raw:
        raise RuntimeError("GOOGLE_CREDENTIALS_JSON não definida.")
    info = json.loads(raw)
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_info(info, scopes=scopes)
    return gspread.authorize(creds)


def parse_date(s):
    if not s:
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(str(s).strip(), fmt).date()
        except ValueError:
            continue
    return None


def normalize_plate(plate):
    return re.sub(r"[-\s]", "", str(plate)).upper()


_MONEY_RE = re.compile(r"\d+(?:[.,]\d+)?")

# Marcadores de portagens estrangeiras (Espanha/Galiza/França/roaming) — usado só
# para o log de diagnóstico das divergências Movimentos vs Extrato.
FOREIGN = re.compile(
    r"puxeiros|nigran|porrino|carballo|arteixo|\btui\b|vedra|barrera|audasa|"
    r"barque|saint\s+martin|irun|etxabarri|roaming|desconhecido",
    re.I,
)

def parse_eur(text):
    """Texto da célula de valor → float com 2 casas (cêntimos), arredondado HALF_UP.

    Corrige 3 defeitos do regex antigo `([\\d]+[,.][\\d]{2})`:
      • truncava a 2 casas (7,255 € → 7,25 em vez de 7,26);
      • não apanhava euros redondos sem decimais (16 € → 0);
      • float sem arredondamento controlado.
    Se a célula tiver >1 valor monetário (ex.: bonificado + faturado), usa o MAIOR
    — nunca um valor descontado menor.
    """
    nums = _MONEY_RE.findall((text or "").replace(" ", " "))
    if not nums:
        return 0.0
    best = max(Decimal(n.replace(",", ".")) for n in nums)
    return float(best.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


# Janela de varrimento diário: últimos N dias.
# 60 (e não 30) porque as portagens ESTRANGEIRAS (Espanha/roaming) entram na
# Via Verde com atraso de semanas — filtramos pela DATA DA PASSAGEM, por isso
# uma janela curta perdia-as para sempre quando só apareciam >30 dias depois.
# O upsert é idempotente e nunca sobrescreve incluir/notas, logo reprocessar
# dias antigos é seguro.
# Janela de varrimento diário (dias). 60 cobre o atraso de reconciliação das
# portagens estrangeiras. Overridável por env VV_SCRAPE_DAYS; se >90 (e sem a
# marca backfill_done em VV_Config) faz UM varrimento largo e volta a 60.
# (Backfill março–agosto já foi feito em 24/08/2026 — ver [[robo-yescapa-railway]].)
SCRAPE_DAYS = int(os.environ.get("VV_SCRAPE_DAYS", "60"))

# Acima deste nº de dias considera-se "backfill": desliga o alerta de portagens
# tardias (senão o 1º varrimento largo mandava um email gigante a ops@).
BACKFILL_THRESHOLD_DAYS = 90

def get_scrape_window():
    """Devolve (date_from, date_to) para o varrimento diário."""
    today = datetime.now(LISBON_TZ).date()
    return today - timedelta(days=SCRAPE_DAYS), today


def _ws_records(ws):
    """get_all_records tolerante a colunas vazias/duplicadas no cabeçalho."""
    try:
        return ws.get_all_records()
    except gspread.exceptions.GSpreadException:
        values = ws.get_all_values()
        if not values:
            return []
        headers = values[0]
        records = []
        for row_vals in values[1:]:
            row_dict = {}
            for i, h in enumerate(headers):
                if h and i < len(row_vals):
                    row_dict[h] = row_vals[i]
            records.append(row_dict)
        return records


def get_caucao_row(app_ss, bid):
    """Devolve (worksheet, row_dict ou None)."""
    try:
        ws = app_ss.worksheet(TAB_CAUCOES)
    except gspread.exceptions.WorksheetNotFound:
        return None, None
    for row in _ws_records(ws):
        if str(row.get("booking_id", "")).strip() == str(bid).strip():
            return ws, row
    return ws, None


def get_vv_pass_ws(app_ss):
    try:
        return app_ss.worksheet(TAB_VV_PASS)
    except gspread.exceptions.WorksheetNotFound:
        return None


def _sheet_cents(text):
    """Valor da folha ("3,5", "1.25", 1.49) em cêntimos; None se ilegível."""
    try:
        return int((Decimal(str(text).strip().replace(",", ".")) * 100).to_integral_value(ROUND_HALF_UP))
    except Exception:
        return None


def upsert_passages(app_ss, passages, plate):
    """Insere passagens em VV_Passagens sem associação a reservas.

    Chave: (data, hora, local, matrícula). A mesma portagem em horas diferentes são
    passagens diferentes. Nunca sobrescreve valor, incluir, notas ou o lançamento
    manual: uma passagem já existente com valor diferente, uma linha antiga sem hora
    ou várias passagens no mesmo minuto com valores que não batem vão para revisão.
    Passagens repetidas no mesmo minuto acrescentam só as que faltam (nunca apaga).

    Devolve (novas, revisão): novas = passagens inseridas neste run (para o alerta
    de portagens tardias); revisão = lista de dicts com o motivo.
    """
    ws = get_vv_pass_ws(app_ss)
    if ws is None:
        raise RuntimeError("Tab VV_Passagens não encontrada")

    now_str = datetime.now(LISBON_TZ).strftime("%d/%m/%Y %H:%M")
    all_vals = ws.get_all_values()
    if not all_vals:
        raise RuntimeError("Tab VV_Passagens sem cabeçalho")

    headers = all_vals[0]
    def hcol(name):
        return headers.index(name) if name in headers else -1
    if any(hcol(n) < 0 for n in ("data", "hora", "local", "matricula", "valor")):
        raise RuntimeError("Colunas de VV_Passagens incompletas")

    plate_n = normalize_plate(plate)
    existing, no_hour = {}, set()
    for row in all_vals[1:]:
        row = row + [""] * max(0, len(headers) - len(row))
        if normalize_plate(row[hcol("matricula")]) != plate_n:
            continue
        d = parse_date(row[hcol("data")])
        day = d.strftime("%d/%m/%Y") if d else row[hcol("data")].strip()
        hour, loc = row[hcol("hora")].strip(), row[hcol("local")].strip()
        if not hour:
            no_hour.add((day, loc))
        existing.setdefault((day, hour, loc), []).append(_sheet_cents(row[hcol("valor")]))

    captured = {}
    for px in passages:
        key = (px["date"].strftime("%d/%m/%Y"), str(px.get("hora", "")).strip(), str(px["location"]).strip())
        captured.setdefault(key, []).append(px)

    new_passages, review = [], []
    for key, pxs in captured.items():
        day, hour, loc = key
        base = {"matricula": plate, "data": day, "hora": hour, "local": loc}
        if not hour or (day, loc) in no_hour:
            review.append(dict(base, motivo="sem_hora", valor=str(pxs[0]["amount"])))
            continue
        have = sorted(existing.get(key, []), key=lambda c: (c is None, c or 0))
        got = sorted(_sheet_cents(px["amount"]) for px in pxs)
        def _rev(motivo):
            review.append(dict(base, motivo=motivo,
                               valor_folha=",".join(str(c) for c in have),
                               valor_via_verde=",".join(str(c) for c in got)))
        if not have:
            if len(got) > 1 and len(set(got)) > 1:
                _rev("mesmo_minuto")          # valores diferentes no mesmo minuto: ambíguo
                continue
            to_add = pxs
        elif got == have:
            continue                          # já está na folha, tal e qual
        elif len(got) > len(have) and set(got) == set(have) and len(set(got)) == 1:
            to_add = pxs[len(have):]          # repetições do mesmo minuto que faltam
        else:
            _rev("valor_alterado" if len(have) == len(got) == 1
                 else "mais_na_folha" if len(have) > len(got) and set(got) <= set(have)
                 else "mesmo_minuto")
            continue
        for px in to_add:
            new_row = [""] * len(headers)
            for field, val in [
                ("data",          day),
                ("hora",          hour),
                ("local",         loc),
                ("matricula",     plate),
                ("valor",         px["amount"]),
                ("incluir",       "TRUE"),
                ("notas",         ""),
                ("criado_em",     now_str),
                ("atualizado_em", now_str),
            ]:
                c = hcol(field)
                if c >= 0:
                    new_row[c] = val
            ws.append_row(new_row, value_input_option="USER_ENTERED")
            new_passages.append({
                "date": px["date"], "hora": hour,
                "location": loc, "amount": px["amount"], "plate": plate,
            })
    return new_passages, review


TAB_VV_REVISAO = "VV_Revisao"
_REVIEW_HEADERS = ["registado_em", "destino", "motivo", "matricula", "data", "hora", "local",
                   "valor_folha", "valor_via_verde", "estado"]


def write_review(app_ss, items, destino):
    """Acrescenta itens de revisão à tab VV_Revisao (criada se faltar), sem duplicar
    pendentes iguais. Nunca altera VV_Passagens nem Cauções."""
    if not items:
        return 0
    try:
        ws = app_ss.worksheet(TAB_VV_REVISAO)
    except gspread.exceptions.WorksheetNotFound:
        ws = app_ss.add_worksheet(title=TAB_VV_REVISAO, rows=200, cols=len(_REVIEW_HEADERS))
        ws.append_row(_REVIEW_HEADERS)
    vals = ws.get_all_values()
    seen = {tuple(r[1:7]) for r in vals[1:] if len(r) >= 7}
    now_str = datetime.now(LISBON_TZ).strftime("%d/%m/%Y %H:%M")
    added = 0
    for it in items:
        data = it.get("data", "")
        if re.match(r"^\d{4}-\d{2}-\d{2}$", data):
            data = datetime.strptime(data, "%Y-%m-%d").strftime("%d/%m/%Y")
        row = [now_str, destino, it.get("motivo", ""), it.get("matricula", ""), data,
               it.get("hora", ""), it.get("local", ""),
               str(it.get("valor_folha", it.get("antes_cents", ""))),
               str(it.get("valor_via_verde", it.get("depois_cents", it.get("valores_cents", it.get("valor", ""))))),
               "pendente"]
        if tuple(row[1:7]) in seen:
            continue
        ws.append_row(row, value_input_option="RAW")
        seen.add(tuple(row[1:7]))
        added += 1
    return added


def recalc_vv_total(app_ss, bid):
    """Soma passagens com incluir=TRUE e grava em Cauções."""
    ws = get_vv_pass_ws(app_ss)
    if ws is None:
        return 0.0

    all_vals = ws.get_all_values()
    if not all_vals:
        return 0.0

    headers = all_vals[0]
    def hcol(name):
        return headers.index(name) if name in headers else -1

    total = 0.0
    for row in all_vals[1:]:
        if len(row) <= max(hcol("booking_id"), hcol("valor"), hcol("incluir")):
            continue
        if row[hcol("booking_id")].strip() != str(bid).strip():
            continue
        if row[hcol("incluir")].strip().upper() != "TRUE":
            continue
        try:
            total += float(str(row[hcol("valor")]).replace(",", "."))
        except (ValueError, IndexError):
            pass

    total = round(total, 2)

    # Actualizar Cauções
    try:
        ws_cau = app_ss.worksheet(TAB_CAUCOES)
        headers_cau = ws_cau.row_values(1)
        now_str = datetime.now(LISBON_TZ).strftime("%d/%m/%Y %H:%M")
        today_str = datetime.now(LISBON_TZ).strftime("%d/%m/%Y")
        for i, r in enumerate(_ws_records(ws_cau), start=2):
            if str(r.get("booking_id", "")).strip() == str(bid).strip():
                def col(n):
                    return headers_cau.index(n) + 1
                ws_cau.update_cell(i, col("vv_real_confirmado"), total if total > 0 else "")
                ws_cau.update_cell(i, col("vv_data_consulta"), today_str)
                ws_cau.update_cell(i, col("atualizado_em"), now_str)
                log(f"  ✓ VV total: booking {bid} → {total:.2f}€")
                return total
    except Exception as e:
        log(f"  ⚠ Erro ao actualizar Cauções: {e}")
    return total


def write_vv(app_ss, bid, vv_total, vv_obs):
    ws, row = get_caucao_row(app_ss, bid)
    if ws is None:
        log(f"  ⚠ Tab Caucoes não encontrada em '{APP_SHEET_NAME}'")
        return
    if row is None:
        log(f"  ⚠ Booking {bid} não tem entrada em Cauções — cria primeiro na App")
        return

    headers = ws.row_values(1)

    def col(name):
        return headers.index(name) + 1

    today_str = datetime.now(LISBON_TZ).strftime("%d/%m/%Y")
    now_str = datetime.now(LISBON_TZ).strftime("%d/%m/%Y %H:%M")

    for i, r in enumerate(_ws_records(ws), start=2):
        if str(r.get("booking_id", "")).strip() == str(bid).strip():
            ws.update_cell(i, col("vv_real_confirmado"), vv_total)
            ws.update_cell(i, col("vv_obs"), vv_obs)
            ws.update_cell(i, col("vv_data_consulta"), today_str)
            ws.update_cell(i, col("atualizado_em"), now_str)
            log(f"  ✓ Gravado: booking {bid} → VV {vv_total:.2f}€")
            return


# ── Via Verde scraping ─────────────────────────────────────────────────────────

def _set_angular(page, selector, value):
    """Escreve num input Angular sem que o framework ignore a mudança."""
    applied = page.evaluate(
        """([sel, val]) => {
            const el = document.querySelector(sel);
            if (!el) return false;
            const setter = Object.getOwnPropertyDescriptor(
                window.HTMLInputElement.prototype, 'value').set;
            setter.call(el, val);
            ['input', 'change', 'keyup'].forEach(ev =>
                el.dispatchEvent(new Event(ev, {bubbles: true})));
            return el.value === val;
        }""",
        [selector, value],
    )
    if applied is not True:
        raise RuntimeError("Filtro Via Verde ausente ou não aplicado")


class _HiddenFieldParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.fields = {}

    def handle_starttag(self, tag, attrs):
        if tag == "input":
            d = dict(attrs)
            if d.get("type") == "hidden" and d.get("name"):
                self.fields[d["name"]] = d.get("value", "")


class VVLoginError(RuntimeError):
    """A Via Verde recusou a entrada ou a sessão não ficou autenticada."""


def _login_refused(resp):
    """Lê a resposta do login. Devolve o motivo da recusa ou None se não recusou.

    Só olha para Status e StatusDescription; nunca regista o corpo nem credenciais.
    Resposta que não seja JSON ou não traga estado não conta como recusa: a sessão
    é confirmada a seguir, ao abrir a página dos movimentos.
    """
    try:
        result = resp.json()
    except ValueError:
        log("  ⚠ Login Via Verde: resposta sem JSON; sessão por confirmar")
        return None
    if not isinstance(result, dict):
        return None
    status = result.get("Status")
    desc = re.sub(r"[^A-Za-z0-9 _-]", "", str(result.get("StatusDescription", "")))[:40]
    log(f"  Login Via Verde: Status={status if isinstance(status, int) else '?'} ({desc or 'sem descrição'})")
    # Só "Failure" é recusa certa (formato confirmado no portal). Outros estados
    # ficam registados e a sessão é confirmada ao abrir a página dos movimentos.
    if desc.lower() == "failure":
        return f"Login recusado pela Via Verde (Status={status}, {desc})"
    return None


def _login(page):
    """Faz login via AJAX API do Via Verde e transfere cookies para Playwright."""
    api_url = (
        "https://www.viaverde.pt/DesktopModules/UserLogin/Api.ashx"
        "?returnurl=%2fempresas%2fminha-via-verde%2fextratos-movimentos"
    )
    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
    sess = requests.Session()
    sess.headers.update({
        "User-Agent": ua,
        "Referer": "https://www.viaverde.pt/empresas/",
        "Origin": "https://www.viaverde.pt",
    })

    # Primeiro: GET à página principal para obter o ASP.NET_SessionId
    sess.get("https://www.viaverde.pt/empresas/", timeout=30)

    # Login via API AJAX
    resp = sess.post(api_url, data={
        "action": "login",
        "username": VV_EMAIL,
        "password": VV_PASSWORD,
        "rememberMe": "true",
        "lang": "pt-PT",
        "forceVVS": "false",
        "savedUrl": "%2fempresas%2fminha-via-verde%2fextratos-movimentos",
    }, timeout=30)

    if resp.status_code != 200:
        raise RuntimeError(f"Login API falhou com status {resp.status_code}")

    # O portal responde {"Status": <n>, "StatusDescription": "...", "Url": "..."}.
    # Regista-se só o estado (nunca credenciais nem o corpo) e uma recusa passa a
    # ser erro: antes era engolida e o varrimento seguia com "0 passagens".
    refused = _login_refused(resp)
    if refused:
        raise VVLoginError(refused)

    # Transferir cookies para o contexto Playwright
    playwright_cookies = []
    for c in sess.cookies:
        playwright_cookies.append({
            "name": c.name,
            "value": c.value,
            "domain": "www.viaverde.pt" if not c.domain.startswith(".") else c.domain,
            "path": c.path or "/",
        })
    page.context.add_cookies(playwright_cookies)
    log(f"  ✓ Login efectuado (AJAX API, {len(playwright_cookies)} cookies)")


def _is_logged_in(page):
    """Verifica login via URL — mais fiável que procurar 'logout' no HTML."""
    url = page.url
    if "returnurl" in url.lower():
        return False
    # Na página de empresas autenticada, o URL não tem returnurl e tem minha-via-verde ou menu de conta
    return "minha-via-verde" in url or "logout" in page.content().lower()


class VVStageError(RuntimeError):
    """Uma etapa da consulta de uma matrícula falhou; a consulta fica incompleta."""
    def __init__(self, stage, detail=""):
        super().__init__(f"{stage}: {detail}" if detail else stage)
        self.stage = stage


def scrape_movements(page, plate, date_from, date_to):
    """Consulta os movimentos de uma matrícula no período.

    Devolve (passagens, problemas). Uma etapa que falha (sessão, aba, filtros,
    paginação, tabela) levanta VVStageError com o nome da etapa: uma consulta
    incompleta nunca é tratada como "zero passagens". Linhas ilegíveis não param a
    consulta, mas ficam em `problemas` e impedem declarar cobertura completa.
    Estrutura confirmada: table.theme-default-table (2.ª tabela)
      célula[1] = matrícula, célula[2] = local + datetime, célula[5] = valor
    """
    plate_norm = normalize_plate(plate)

    # Sessão (o login é o de produção: Status=2 OK; só "Failure" é recusa)
    page.goto(VV_URL, wait_until="networkidle")
    time.sleep(2)
    if not _is_logged_in(page):
        _login(page)
        page.goto(VV_URL, wait_until="networkidle")
        time.sleep(2)
        if not _is_logged_in(page):
            raise VVLoginError("Sessão Via Verde não autenticada depois do login")

    # Aba "Movimentos"
    try:
        page.locator("a:has-text('Movimentos')").first.click()
        page.wait_for_load_state("networkidle")
        time.sleep(2)
    except Exception as e:
        # Como em produção: pode já estar ativa. Se não estiver, os filtros falham a
        # seguir e a etapa fica registada.
        log(f"  ⓘ aba Movimentos não clicada ({type(e).__name__})")

    # Expandir painel de filtros (em headless pode estar fechado)
    page.evaluate("""
        const expBtns = Array.from(document.querySelectorAll('button.expand-button.js-toggle'));
        if (expBtns.length > 0) expBtns[expBtns.length - 1].click();
    """)
    time.sleep(0.5)

    # Filtro: matrícula
    try:
        _set_angular(page, 'input.input[placeholder=" "]', plate)
    except Exception as e:
        raise VVStageError("filtro_matricula", type(e).__name__) from None
    time.sleep(0.3)

    # Filtro: datas — 2 datepickers dentro de div.filter-expanded-wrapper
    from_str = date_from.strftime("%d/%m/%Y")
    to_str = date_to.strftime("%d/%m/%Y")
    dates_ok = page.evaluate(
        """([from_s, to_s]) => {
            const dps = document.querySelectorAll(
                'div.filter-expanded-wrapper input.datepicker');
            if (dps.length < 2) return false;
            function set(inp, val) {
                const s = Object.getOwnPropertyDescriptor(
                    window.HTMLInputElement.prototype, 'value').set;
                s.call(inp, val);
                ['input','change','keyup'].forEach(ev =>
                    inp.dispatchEvent(new Event(ev, {bubbles: true})));
            }
            set(dps[0], from_s);
            set(dps[1], to_s);
            return dps[0].value === from_s && dps[1].value === to_s;
        }""",
        [from_str, to_str],
    )
    if dates_ok is not True:
        raise VVStageError("filtro_datas", "datas não confirmadas")
    time.sleep(0.3)

    # Botão "Filtrar" — JS click no último (evita conflito com duplicado escondido do Extratos)
    try:
        clicked = page.evaluate("""(() => {
            const btns = Array.from(document.querySelectorAll('button.button'));
            const filtrar = btns.filter(b => b.textContent.trim() === 'Filtrar');
            if (filtrar.length === 0) return false;
            filtrar[filtrar.length - 1].click();
            return true;
        })()""")
        page.wait_for_load_state("networkidle")
        time.sleep(2)
    except Exception as e:
        raise VVStageError("filtrar", type(e).__name__) from None
    if not clicked:
        raise VVStageError("filtrar", "botão Filtrar não encontrado")

    # Paginação: carregar todos os resultados (cap alto p/ suportar backfill de meses)
    for _ in range(120):
        try:
            btn = page.locator("button.button-border:has-text('Ver mais')")
            visible = btn.is_visible(timeout=1500)
        except Exception:
            visible = False
        if not visible:
            break
        try:
            btn.click()
            page.wait_for_load_state("networkidle")
            time.sleep(1)
        except Exception as e:
            raise VVStageError("paginacao", type(e).__name__) from None
    else:
        raise VVStageError("paginacao", "limite de páginas atingido")

    # Tabela de movimentos (2.ª tabela com class theme-default-table)
    rows_data = page.evaluate(
        """() => {
            const tables = document.querySelectorAll('table.theme-default-table');
            const t = tables[tables.length - 1];
            if (!t) return null;
            const out = [];
            t.querySelectorAll('tbody tr').forEach(tr => {
                const cells = tr.querySelectorAll('td');
                if (cells.length < 6) return;
                out.push({
                    plate:       cells[1]?.textContent.trim(),
                    description: cells[2]?.textContent.trim(),
                    value:       cells[5]?.textContent.trim(),
                });
            });
            return out;
        }"""
    )
    if rows_data is None:
        raise VVStageError("tabela", "tabela de movimentos ausente")

    passages, problems = [], []
    for row in rows_data:
        if normalize_plate(row.get("plate", "")) != plate_norm:
            continue

        desc = row.get("description", "")
        m = re.search(r"(\d{4}-\d{2}-\d{2})", desc)
        if not m:
            problems.append("linha sem data")
            continue
        row_date = datetime.strptime(m.group(1), "%Y-%m-%d").date()
        if not (date_from <= row_date <= date_to):
            continue

        hm = re.search(r"(\d{2}:\d{2})", desc)
        hora = hm.group(1) if hm else ""
        if not hora:
            problems.append("linha sem hora")

        # Valor faturado — parse robusto (Decimal, HALF_UP, sem truncar; ver parse_eur).
        # NB: para portagens estrangeiras (Espanha/Galiza) a vista Movimentos mostra o
        # provisório de Classe 1 (≈ metade do faturado de Classe 2, que só está no Extrato).
        amount = parse_eur(row.get("value", "0"))

        location = re.sub(r"\s+\d{4}-\d{2}-\d{2}.*", "", desc).strip()
        passages.append({"date": row_date, "hora": hora, "location": location, "amount": amount})

    return passages, problems


# ── Alerta de portagens tardias ─────────────────────────────────────────────────

def load_reservas_records(gc):
    try:
        ss = gc.open(GOOGLE_SHEET_NAME)
        return _ws_records(ss.worksheet(TAB_RESERVAS))
    except Exception as e:
        log(f"  ⚠ alerta: não consegui ler Reservas ({type(e).__name__}: {e})")
        return []


def _resolve_booking(reservas, plate, pdate):
    """Reserva a que pertence uma passagem: mesma matrícula e início ≤ data ≤ fim."""
    pn = normalize_plate(plate)
    for r in reservas:
        if normalize_plate(str(r.get("Matrícula", ""))) != pn:
            continue
        ci = parse_date(r.get("Data Início"))
        co = parse_date(r.get("Data Fim"))
        if ci and co and ci <= pdate <= co:
            return r
    return None


def _caucao_estado(app_ss, bid):
    try:
        _, row = get_caucao_row(app_ss, bid)
        return str((row or {}).get("estado", "")).strip()
    except Exception:
        return ""


def _fmt_eur(v):
    try:
        return f"{float(str(v).replace(',', '.')):.2f} €".replace(".", ",")
    except Exception:
        return f"{v} €"


def _send_ops_email(subject, html, body_text):
    if not all([GMAIL_CLIENT_ID, GMAIL_CLIENT_SECRET, GMAIL_REFRESH_TOKEN]):
        log("  ⚠ alerta: faltam env vars GMAIL_* — email não enviado")
        return False
    try:
        creds = UserCredentials(
            token=None, refresh_token=GMAIL_REFRESH_TOKEN,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=GMAIL_CLIENT_ID, client_secret=GMAIL_CLIENT_SECRET,
            scopes=["https://www.googleapis.com/auth/gmail.send"],
        )
        creds.refresh(Request())
        svc = build("gmail", "v1", credentials=creds, cache_discovery=False)
        msg = MIMEMultipart("alternative")
        msg.attach(MIMEText(body_text, "plain", "utf-8"))
        msg.attach(MIMEText(html, "html", "utf-8"))
        msg["To"] = OPS_NOTIFICATION_EMAIL
        msg["From"] = f"{SENDER_NAME} <{SENDER_EMAIL}>"
        msg["Subject"] = subject
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        svc.users().messages().send(userId="me", body={"raw": raw}).execute()
        return True
    except Exception as e:
        log(f"  ✗ alerta: falha ao enviar email ({type(e).__name__}: {e})")
        return False


def alert_late_passages(gc, app_ss, new_passages):
    """Avisa a equipa (email ops@) quando entram portagens de reservas JÁ
    TERMINADAS (checkout < hoje) — o caso em que é preciso cobrar ao cliente à
    parte, porque a caução pode já ter sido devolvida.

    Só considera passagens inseridas NESTE varrimento (cada uma alerta 1x).
    Passagens de reservas a decorrer/futuras não alertam (a equipa vê-as no
    fecho da caução); passagens sem reserva atribuível também não.
    """
    if not new_passages:
        return
    hoje = datetime.now(LISBON_TZ).date()
    reservas = load_reservas_records(gc)
    if not reservas:
        return

    items = []
    for px in new_passages:
        b = _resolve_booking(reservas, px["plate"], px["date"])
        if not b:
            continue
        co = parse_date(b.get("Data Fim"))
        if not co or co >= hoje:
            continue  # reserva a decorrer ou futura — não alerta
        bid = str(b.get("ID", "")).strip()
        items.append({
            "bid": bid,
            "hospede": f"{b.get('Hóspede Nome', '')} {b.get('Hóspede Apelido', '')}".strip(),
            "veiculo": f"{b.get('Veículo', '')} ({px['plate']})".strip(),
            "data_in": str(b.get("Data Início", "")),
            "data_out": str(b.get("Data Fim", "")),
            "px_data": px["date"].strftime("%d/%m/%Y"),
            "px_hora": px.get("hora", ""),
            "px_local": px["location"],
            "px_valor": px["amount"],
            "caucao_estado": _caucao_estado(app_ss, bid),
        })
    if not items:
        return

    by_bid = {}
    for it in items:
        by_bid.setdefault(it["bid"], []).append(it)

    n_px, n_res = len(items), len(by_bid)
    subject = (f"⚠ Via Verde: {n_px} portagem(ns) tardia(s) em {n_res} "
               f"reserva(s) já terminada(s) — verificar cobrança")

    rows_html, lines_txt, total_geral = [], [], 0.0
    for bid, its in by_bid.items():
        head = its[0]
        est = head["caucao_estado"]
        # "devolvida" (definitiva/parcial) = dinheiro já devolvido → urgente.
        # NB: "a_devolver" NÃO conta (ainda por devolver) — daí "devolvida", não "devolv".
        devolvida = "devolvida" in est.lower()
        flag = "🔴 CAUÇÃO JÁ DEVOLVIDA" if devolvida else ("🟡 caução: " + (est or "—"))
        subtot = 0.0
        for it in its:
            try:
                subtot += float(str(it["px_valor"]).replace(",", "."))
            except Exception:
                pass
        total_geral += subtot
        rows_html.append(
            "<tr><td colspan='3' style='padding:12px 8px 4px;border-top:2px solid #ddd'>"
            f"<b>#{_html_escape(bid)} · {_html_escape(head['hospede'])}</b> — "
            f"{_html_escape(head['veiculo'])}<br>"
            f"<span style='color:#666;font-size:13px'>estadia {_html_escape(head['data_in'])} → "
            f"{_html_escape(head['data_out'])} · subtotal {_fmt_eur(subtot)} · {flag}</span></td></tr>"
        )
        lines_txt.append(
            f"#{bid} · {head['hospede']} — {head['veiculo']} "
            f"(estadia {head['data_in']}->{head['data_out']}, {flag}, subtotal {_fmt_eur(subtot)})"
        )
        for it in its:
            rows_html.append(
                "<tr>"
                f"<td style='padding:4px 8px'>{_html_escape(it['px_data'])} {_html_escape(it['px_hora'])}</td>"
                f"<td style='padding:4px 8px'>{_html_escape(it['px_local'])}</td>"
                f"<td style='padding:4px 8px;text-align:right;white-space:nowrap'>{_fmt_eur(it['px_valor'])}</td>"
                "</tr>"
            )
            lines_txt.append(f"    {it['px_data']} {it['px_hora']} · {it['px_local']} · {_fmt_eur(it['px_valor'])}")

    html = (
        "<div style='font-family:Arial,sans-serif;max-width:640px;color:#222'>"
        "<h2 style='color:#b00;margin-bottom:4px'>Portagens Via Verde tardias</h2>"
        "<p>Entraram no último varrimento portagens de reservas <b>já terminadas</b>. "
        "Confirmem se é preciso <b>cobrar ao cliente</b> à parte — a caução pode já ter sido devolvida.</p>"
        f"<table style='border-collapse:collapse;width:100%;font-size:14px'><tbody>{''.join(rows_html)}</tbody></table>"
        f"<p style='margin-top:12px;font-size:15px'><b>Total das portagens tardias: {_fmt_eur(total_geral)}</b></p>"
        "<p style='color:#888;font-size:12px'>Alerta automático do robô Via Verde. "
        "Na App › Cauções, abre a reserva e carrega «Atualizar passagens Via Verde» para ver o detalhe.</p>"
        "</div>"
    )
    body_text = (
        "Portagens Via Verde tardias (reservas já terminadas):\n\n"
        + "\n".join(lines_txt)
        + f"\n\nTotal: {_fmt_eur(total_geral)}\n"
    )

    if _send_ops_email(subject, html, body_text):
        log(f"  ✉ alerta enviado a {OPS_NOTIFICATION_EMAIL}: "
            f"{n_px} portagem(ns) tardia(s) em {n_res} reserva(s)")


# ── Backfill único (auto-limitado por marca em VV_Config) ───────────────────────

def _backfill_done(app_ss):
    """True se o backfill largo já foi feito (marca em VV_Config)."""
    try:
        ws = app_ss.worksheet("VV_Config")
    except gspread.exceptions.WorksheetNotFound:
        return False
    for r in _ws_records(ws):
        if str(r.get("chave", "")).strip() == "backfill_done" and str(r.get("valor", "")).strip():
            return True
    return False


def _mark_backfill_done(app_ss):
    try:
        ws = app_ss.worksheet("VV_Config")
    except gspread.exceptions.WorksheetNotFound:
        ws = app_ss.add_worksheet(title="VV_Config", rows=20, cols=2)
        ws.append_row(["chave", "valor"])
    ws.append_row(["backfill_done", datetime.now(LISBON_TZ).strftime("%Y-%m-%d %H:%M")])


# ── Entry point ────────────────────────────────────────────────────────────────

def main():
    if not VV_EMAIL or not VV_PASSWORD:
        log("VV_EMAIL ou VV_PASSWORD não definidos — a saltar")
        return "skipped: no credentials"

    # A folha e o Desk são destinos independentes: sem folha, a recolha e o envio
    # direto continuam; sem Desk, a folha continua.
    gc = app_ss = None
    try:
        gc = get_gc()
        app_ss = gc.open(APP_SHEET_NAME)
    except Exception as e:
        log(f"  ✗ folha: '{APP_SHEET_NAME}' indisponível ({type(e).__name__}); segue só o Desk")

    # Janela: normalmente 60 dias. Se SCRAPE_DAYS estiver em modo backfill (>90) E
    # ainda não houver marca "backfill_done", faz UM varrimento largo e marca no fim.
    _today = datetime.now(LISBON_TZ).date()
    doing_backfill = bool(app_ss) and (SCRAPE_DAYS > BACKFILL_THRESHOLD_DAYS) and not _backfill_done(app_ss)
    _days = SCRAPE_DAYS if doing_backfill else min(SCRAPE_DAYS, 60)
    date_from, date_to = _today - timedelta(days=_days), _today
    log(f"Varrimento: {date_from.strftime('%d/%m/%Y')} → {date_to.strftime('%d/%m/%Y')}"
        + (f"  [BACKFILL único {_days}d]" if doing_backfill else ""))

    captures = {}        # matrícula → {"complete": bool, "passages": [...]}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ))
        page = ctx.new_page()

        try:
            page.goto(VV_URL, wait_until="networkidle")
            time.sleep(2)
            if not _is_logged_in(page):
                _login(page)
        except Exception as e:
            log(f"✗ etapa login: {type(e).__name__}: {e}")
            browser.close()
            return "error: login failed"

        for plate in VEHICLES.values():
            log(f"  → {plate} | {date_from.strftime('%d/%m/%Y')}–{date_to.strftime('%d/%m/%Y')}")
            try:
                passages, problems = scrape_movements(page, plate, date_from, date_to)
            except VVLoginError as e:
                # Uma só tentativa por corrida: repetir por matrícula multiplicava
                # as entradas falhadas e arrisca o bloqueio temporário da conta.
                log(f"✗ etapa login: {e}")
                break
            except VVStageError as e:
                log(f"  ✗ etapa {e.stage} ({plate}): consulta incompleta, não conta como zero passagens")
                captures[plate] = {"complete": False, "passages": []}
                continue
            except Exception as e:
                log(f"  ✗ etapa consulta ({plate}): {type(e).__name__}; consulta incompleta")
                captures[plate] = {"complete": False, "passages": []}
                continue
            if problems:
                log(f"  ⚠ {plate}: {len(problems)} linha(s) ilegível(eis); cobertura não declarada")
            captures[plate] = {"complete": not problems, "passages": passages}
            log(f"    {len(passages)} passagem(ns) lidas")

        browser.close()

    complete = [pl for pl, c in captures.items() if c["complete"]]
    if len(complete) != len(VEHICLES):
        log(f"Consulta incompleta: {len(complete)}/{len(VEHICLES)} matrícula(s) completas; "
            "não confirma ausência de portagens")

    # Destino 1 — Desk: o lote fica guardado no volume ANTES de escrever a folha.
    desk = "desligado"
    try:
        from via_verde_delivery import deliver
        desk = deliver(captures, date_from, date_to)
        log(f"Desk: {desk}")
    except Exception as e:
        desk = f"erro {type(e).__name__}"
        log(f"  ✗ etapa desk: {type(e).__name__}: {e}")

    # Destino 2 — folha VV_Passagens (independente do Desk).
    all_new, sheet_ok = [], 0
    if app_ss is not None:
        for plate, cap in captures.items():
            if not cap["passages"]:
                if cap["complete"]:
                    sheet_ok += 1
                continue
            try:
                new_px, review = upsert_passages(app_ss, cap["passages"], plate)
                log(f"    folha {plate}: {len(new_px)} nova(s), {len(review)} em revisão")
                all_new.extend(new_px)
                if review:
                    write_review(app_ss, review, "folha")
                sheet_ok += 1
            except Exception as e:
                log(f"  ✗ etapa folha ({plate}): {type(e).__name__}: {e}")
        try:
            from via_verde_delivery import enabled, _dir, REVIEW_FILE, _read_json
            if enabled():
                write_review(app_ss, _read_json(str(_dir() / REVIEW_FILE), []), "desk")
        except Exception as e:
            log(f"  ⚠ revisão do Desk não copiada para a folha ({type(e).__name__})")

    # Fecha o backfill só com todas as matrículas completas.
    if doing_backfill and len(complete) == len(VEHICLES):
        try:
            _mark_backfill_done(app_ss)
            log("  ✓ backfill único concluído — próximos varrimentos voltam a 60 dias")
        except Exception as e:
            log(f"  ⚠ não consegui marcar backfill_done ({type(e).__name__}: {e})")

    # Alerta: portagens que entraram agora mas pertencem a reservas já terminadas.
    # Desligado durante o backfill (janela larga) para não spammar ops@.
    if doing_backfill:
        log("  ⓘ backfill único: alerta de portagens tardias DESLIGADO nesta corrida")
    elif app_ss is not None:
        try:
            alert_late_passages(gc, app_ss, all_new)
        except Exception as e:
            log(f"  ⚠ alerta: erro inesperado ({type(e).__name__}: {e})")

    estado = "ok" if len(complete) == len(VEHICLES) else "error: incomplete capture"
    return f"{estado}: {len(complete)}/{len(VEHICLES)} matrícula(s) completas"


if __name__ == "__main__":
    result = main()
    log(f"Resultado: {result}")
