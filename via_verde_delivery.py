"""Entrega direta das passagens Via Verde ao Haven Desk (fila durável dedicada).

Desligada por defeito (VV_HAVEN_ENABLED != "true"). Nunca usa o token Yescapa,
nunca escreve na folha e nunca mexe em cauções: só envia passagens ao endpoint
/api/integracoes/via-verde, onde a equipa decide o que entra em cada reserva.

Configuração (Railway):
  VV_HAVEN_ENABLED   "true" para enviar; qualquer outro valor = desligado.
  VV_HAVEN_URL       https://<Desk>/api/integracoes/via-verde
  VV_HAVEN_TOKEN     igual a VIA_VERDE_INGEST_SECRET no Desk (43–128, base64url).
  VV_HAVEN_FROM      AAAA-MM-DD obrigatório: nada anterior a esta data é enviado
                     (impede reimportar histórico).
  VV_HAVEN_PLATES    matrículas a enviar, separadas por vírgulas (piloto), ou
                     "todas". Vazio = nada é enviado.
  HAVEN_QUEUE_DIR + RAILWAY_VOLUME_MOUNT_PATH: a fila tem de ficar dentro do volume.

Identidade: não há ID estável na origem (a tabela de movimentos não o mostra), por
isso a identidade é matrícula + data + hora + local. Duas passagens no mesmo minuto,
no mesmo local e na mesma viatura são ambíguas: não seguem para o Desk (que as
fundiria numa só) e vão para revisão. Um valor diferente para uma passagem já
enviada também vai para revisão e não é reenviado (o Desk recusaria o lote inteiro).
Com qualquer item em revisão, o lote segue sem declarar cobertura completa.
"""
import hashlib
import json
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from haven_queue import HavenQueue

USER_AGENT = "HavenDesk-ViaVerde/1.0 (+https://havennordis.com)"
QUEUE_FILE = "via_verde_fila.json"
LEDGER_FILE = "via_verde_enviadas.json"
REVIEW_FILE = "via_verde_revisao.json"
_PLATE_RE = re.compile(r"^[A-Z0-9]{2}-[A-Z0-9]{2}-[A-Z0-9]{2}$")
_HOUR_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def log(msg):
    print(f"[vv-desk] {msg}", flush=True)


def enabled():
    return os.getenv("VV_HAVEN_ENABLED") == "true"


def _dir():
    directory = os.environ.get("HAVEN_QUEUE_DIR", "")
    volume = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "")
    if not directory or not volume:
        raise ValueError("Via Verde: fila exige volume persistente")
    resolved, root = Path(directory).resolve(), Path(volume).resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError("Via Verde: fila fora do volume persistente")
    return resolved


def queue_path():
    return str(_dir() / QUEUE_FILE)


def format_plate(plate):
    p = re.sub(r"[^A-Z0-9]", "", str(plate).upper())
    if len(p) != 6:
        raise ValueError("Matrícula inválida")
    return f"{p[:2]}-{p[2:4]}-{p[4:]}"


ALL_PLATES = "todas"


def pilot_plates():
    """Matrículas autorizadas. Vazio = nenhuma (nada é enviado); "todas" = todas
    as consultadas. Nunca abre a todas por omissão."""
    raw = os.getenv("VV_HAVEN_PLATES", "").strip()
    if raw.lower() == ALL_PLATES:
        return ALL_PLATES
    return {format_plate(p) for p in raw.split(",") if p.strip()} or None


def start_date():
    raw = os.getenv("VV_HAVEN_FROM", "").strip()
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def to_cents(amount):
    try:
        cents = Decimal(str(amount)) * 100
    except InvalidOperation:
        return None
    if not cents.is_finite() or cents != cents.to_integral_value():
        return None
    return int(cents)


def identity(plate, day, hour, location):
    key = json.dumps({"matricula": plate, "data": day, "hora": hour, "local": location},
                     ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "vv:" + hashlib.sha256(key.encode()).hexdigest()


def passage_row(plate, passage):
    """Linha no formato do Desk, ou ValueError se não for válida (nada é adivinhado)."""
    plate = format_plate(plate)
    hour = str(passage.get("hora", "")).strip()
    location = str(passage.get("location", "")).strip()
    cents = to_cents(passage.get("amount"))
    if (not _HOUR_RE.match(hour) or not location or len(location) > 200
            or any(ord(c) < 32 or ord(c) == 127 for c in location)
            or cents is None or not 1 <= cents <= 100000):
        raise ValueError("Passagem inválida")
    day = passage["date"].isoformat()
    return {"record_id": identity(plate, day, hour, location), "matricula": plate,
            "data": day, "hora": hour, "local": location, "valor_cents": cents}


# ── Ficheiros auxiliares (no volume) ──────────────────────────────────────────

def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def _write_json(path, data):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _add_review(items):
    """Regista itens de revisão (sem duplicar o mesmo motivo para a mesma passagem)."""
    if not items:
        return
    path = str(_dir() / REVIEW_FILE)
    current = _read_json(path, [])
    seen = {(it["motivo"], it["chave"]) for it in current}
    for it in items:
        if (it["motivo"], it["chave"]) not in seen:
            current.append(dict(it, registado_em=datetime.now(timezone.utc).isoformat(timespec="seconds")))
            seen.add((it["motivo"], it["chave"]))
    _write_json(path, current)


# ── Construção do lote ────────────────────────────────────────────────────────

def build_batch(captures, date_from, date_to, sent, plates=None, start=None):
    """captures: {matrícula: {"complete": bool, "passages": [...]}}.

    Devolve (envelope ou None, revisão, resumo). O envelope só declara cobertura
    quando todas as matrículas do lote foram consultadas por inteiro (filtros,
    paginação e tabela confirmados) e nada da janela ficou em revisão.
    """
    caps = {format_plate(p): c for p, c in captures.items()}
    wanted = sorted(plates if plates else caps)
    window_from = max(date_from, start) if start else date_from
    review, complete, groups = [], bool(wanted) and window_from <= date_to, {}
    for plate in wanted:
        cap = caps.get(plate)
        if not cap or not cap.get("complete"):
            complete = False
        for p in (cap or {}).get("passages", []):
            if not window_from <= p["date"] <= date_to:
                continue
            try:
                row = passage_row(plate, p)
            except (ValueError, KeyError, AttributeError):
                complete = False
                review.append({"motivo": "passagem_invalida", "chave": f"{plate}|{p.get('date')}|{p.get('hora')}|{p.get('location')}",
                               "matricula": plate, "data": str(p.get("date")), "hora": str(p.get("hora", "")),
                               "local": str(p.get("location", ""))[:200], "valor": str(p.get("amount"))})
                continue
            groups.setdefault(row["record_id"], []).append(row)
    rows = []
    for rid, same in groups.items():
        first = same[0]
        base = {"chave": rid, "matricula": first["matricula"], "data": first["data"],
                "hora": first["hora"], "local": first["local"]}
        if len(same) > 1:
            complete = False
            review.append(dict(base, motivo="mesmo_minuto", ocorrencias=len(same),
                               valores_cents=sorted(r["valor_cents"] for r in same)))
            continue
        before = sent.get(rid)
        if before is not None and before != first["valor_cents"]:
            complete = False
            review.append(dict(base, motivo="valor_alterado", antes_cents=before,
                               depois_cents=first["valor_cents"]))
            continue
        rows.append(first)
    resumo = {"linhas": len(rows), "revisao": len(review), "cobertura": complete,
              "matriculas": wanted, "de": window_from.isoformat(), "ate": date_to.isoformat()}
    if not rows and not complete:
        return None, review, resumo
    envelope = {"version": 1, "event_id": str(uuid.uuid4()),
                "captured_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "rows": sorted(rows, key=lambda r: r["record_id"])}
    if complete:
        envelope["coverage"] = {"from": window_from.isoformat(), "to": date_to.isoformat(),
                                "plates": wanted, "complete": True}
    return envelope, review, resumo


# ── Envio ─────────────────────────────────────────────────────────────────────

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _config_ok():
    url, token = os.getenv("VV_HAVEN_URL", ""), os.getenv("VV_HAVEN_TOKEN", "")
    t = urllib.parse.urlsplit(url)
    return (t.scheme == "https" and t.hostname and not t.username and not t.password
            and not t.query and not t.fragment and t.path.rstrip("/").endswith("/api/integracoes/via-verde")
            and re.fullmatch(r"[A-Za-z0-9_-]{43,128}", token) is not None)


def send(envelope):
    """Um pedido ao Desk. Nunca regista o token nem o corpo."""
    if not enabled():
        return {"skipped": True, "reason": "desligado"}
    if not _config_ok():
        return {"skipped": True, "reason": "configuração incompleta"}
    req = urllib.request.Request(
        os.environ["VV_HAVEN_URL"], method="POST",
        data=json.dumps(envelope, separators=(",", ":")).encode(),
        headers={"Content-Type": "application/json",
                 # Sem User-Agent próprio, o alojamento do Desk responde 403 ao
                 # "Python-urllib" vindo do Railway (como a entrega Yescapa já evita).
                 "User-Agent": USER_AGENT,
                 "Authorization": "Bearer " + os.environ["VV_HAVEN_TOKEN"]})
    try:
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=25) as resp:
            body = json.loads(resp.read(65537) or b"{}")
            if resp.status == 200 and body.get("ok") is True:
                r = body.get("result") or {}
                log(f"recibo do Desk: replay={r.get('replay')} linhas={r.get('rows')} novas={r.get('inserted')}")
                return {"http": 200, "response": {"code": "accepted"}}
            return {"error_code": "resposta_nao_confirmada"}
    except urllib.error.HTTPError as err:
        if err.code == 409:      # import_unconfirmed: o Desk pede o MESMO evento outra vez
            return {"http": 503, "response": {"code": "via_verde_unconfirmed"}}
        if err.code == 400:      # lote recusado pela validação: repetir não muda nada
            return {"http": 422, "response": {"code": "invalid_snapshot"}}
        return {"http": err.code, "response": {"code": "via_verde_http"}}
    except Exception:
        return {"error_code": "via_verde_transport_error"}


def _queue():
    return HavenQueue(queue_path(), snapshot_field="captured_at")


HELD = "fora_piloto"


def outside_pilot(envelope, plates, start):
    """Motivo pelo qual um lote guardado está fora do piloto atual, ou None.

    Vale para linhas e para a cobertura: um lote sem passagens cuja cobertura
    tenha outra matrícula ou comece antes de VV_HAVEN_FROM também fica retido."""
    rows = envelope.get("rows") or []
    cov = envelope.get("coverage") or {}
    days = [r.get("data", "") for r in rows] + ([cov["from"]] if cov.get("from") else [])
    used = {r.get("matricula") for r in rows} | set(cov.get("plates") or [])
    if not rows and not cov:
        return "lote vazio sem cobertura"
    if any(d < start.isoformat() for d in days):
        return "data anterior a VV_HAVEN_FROM"
    if plates != ALL_PLATES and not used <= plates:
        return "matrícula fora de VV_HAVEN_PLATES"
    return None


def _hold_outside_pilot(queue, plates, start):
    """Retém (sem enviar nem apagar) os lotes pendentes fora do piloto."""
    held = 0
    for it in queue._items:
        if it.get("status") != "pending" or not it.get("envelope"):
            continue
        motivo = outside_pilot(it["envelope"], plates, start)
        if motivo:
            it["status"] = HELD
            it["last_code"] = motivo
            held += 1
            log(f"lote retido para revisão ({motivo}): {it['event_id']}")
    if held:
        queue._save()
    return held


def queue_summary(queue):
    """Estado da fila sem conteúdo sensível: estados, matrículas e 1.ª data."""
    plates, first = set(), None
    for it in queue._items:
        env = it.get("envelope") or {}
        for r in env.get("rows") or []:
            plates.add(r.get("matricula"))
            first = min(first or r["data"], r["data"])
        cov = env.get("coverage") or {}
        plates |= set(cov.get("plates") or [])
        if cov.get("from"):
            first = min(first or cov["from"], cov["from"])
    return {"estados": queue.counts(), "matriculas": sorted(p for p in plates if p),
            "primeira_data": first}


def _log_queue_state():
    """Com o envio desligado: só lê e regista o estado da fila (nada é enviado)."""
    try:
        path = queue_path()
    except ValueError as e:
        log(f"fila: {e}")
        return
    if not os.path.exists(path):
        log("fila: inexistente (nenhum lote guardado)")
        return
    log(f"fila (envio desligado): {queue_summary(HavenQueue(path, snapshot_field='captured_at'))}")


def flush():
    """Reenvia o que estiver pendente (mesmo event_id), só dentro do piloto.

    Sem VV_HAVEN_FROM ou VV_HAVEN_PLATES válidos não envia nada. Lotes fora do
    piloto ficam retidos (estado fora_piloto) para revisão; nunca são apagados."""
    if not enabled():
        _log_queue_state()
        return {"disabled": True}
    start = start_date()
    try:
        plates = pilot_plates()
    except ValueError:
        plates = None
    if start is None or plates is None:
        log("reenvio parado: VV_HAVEN_FROM/VV_HAVEN_PLATES em falta ou inválidos")
        return {"skipped": "piloto por configurar"}
    queue = _queue()
    held = _hold_outside_pilot(queue, plates, start)
    log(f"fila: {queue_summary(queue)}")
    resumo = queue.process(send, max_requests=3, time_budget_s=60)
    resumo["retidos"] = held
    return resumo


def enqueue_capture(captures, date_from, date_to):
    """Guarda o lote no volume ANTES de qualquer envio. Devolve (resumo, revisão)."""
    if not enabled():
        return {"disabled": True}, []
    start = start_date()
    if start is None:
        log("VV_HAVEN_FROM em falta ou inválido: nada enviado (evita histórico)")
        return {"skipped": "VV_HAVEN_FROM"}, []
    try:
        plates = pilot_plates()
    except ValueError:
        plates = None
    if plates is None:
        log("VV_HAVEN_PLATES vazio: nada enviado (indica matrículas ou 'todas')")
        return {"skipped": "VV_HAVEN_PLATES"}, []
    ledger_path = str(_dir() / LEDGER_FILE)
    sent = _read_json(ledger_path, {})
    envelope, review, resumo = build_batch(captures, date_from, date_to, sent,
                                           plates=None if plates == ALL_PLATES else plates,
                                           start=start)
    _add_review(review)
    for it in review:
        log(f"revisão: {it['motivo']} {it['matricula']} {it['data']} {it['hora']}")
    if envelope is None:
        log(f"nada a enviar: {resumo}")
        return resumo, review
    _queue().enqueue(envelope)
    for row in envelope["rows"]:
        sent.setdefault(row["record_id"], row["valor_cents"])
    _write_json(ledger_path, sent)
    resumo["event_id"] = envelope["event_id"]
    log(f"lote guardado: {resumo}")
    return resumo, review


def deliver(captures, date_from, date_to):
    resumo, review = enqueue_capture(captures, date_from, date_to)
    if resumo.get("disabled") or resumo.get("skipped"):
        return resumo
    resumo["envio"] = flush()
    return resumo
