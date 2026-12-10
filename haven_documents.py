"""
haven_documents.py — Envio de PDFs (contrato/seguro/checklist) ao Haven Desk. v1.

ESTADO: PREPARADO E DESLIGADO. Não envia nada sem as env vars de ativação
(HAVEN_DOCUMENTS_ENABLED=="true" + URL + TOKEN). Independente do envio de
RESERVAS (haven_sync) — env vars, fila e gate SEPARADOS. Não usa chaves Supabase.

O que isto faz (lado EMISSOR):
  - Reaproveita os bytes do PDF que o robô já descarregou/gerou (sem novo scraping
    nem nova geração) e envia UM PDF de cada vez por HTTPS, multipart/form-data.
  - Endpoint: POST {HAVEN_DOCUMENTS_URL}/api/public/yescapa/documents (resolve_url()
    aceita a origem ou o URL completo). Authorization: Bearer {HAVEN_DOCUMENTS_TOKEN}.
  - Campos (exatamente estes, por esta ordem):
      event_id   identificador estável (reutilizado nas repetições do mesmo envio)
      origem     "yescapa" | "tally_legado" (tally_legado só para checklist)
      referencia nº exato da reserva (yescapa) OU código original do form legado
      tipo       "contrato" | "seguro" | "checklist"
      sha256     hash do conteúdo original
      file       o PDF original em application/pdf (<= 10 MiB)
  - NUNCA envia links do Drive, faturas, documentos de identificação nem dados de
    cliente desnecessários. NUNCA regista PDFs, tokens ou links privados nos logs.

Env vars (só na ATIVAÇÃO; ausência/≠true = desligado):
  HAVEN_DOCUMENTS_ENABLED  "true" habilita (qualquer outro valor = desligado)
  HAVEN_DOCUMENTS_URL      endpoint exclusivo desta integração
  HAVEN_DOCUMENTS_TOKEN    credencial exclusiva — nunca logar (não é chave Supabase)
"""
import hashlib
import json
import os
import re
import urllib.error
import urllib.request
import uuid

TIPOS = ("contrato", "seguro", "checklist")
ORIGENS = ("yescapa", "tally_legado")

# Endpoint do Desk. HAVEN_DOCUMENTS_URL pode ser a origem (ex.: https://desk.test)
# OU o URL completo; resolve_url() garante o caminho canónico em qualquer caso.
DOCUMENTS_PATH = "/api/public/yescapa/documents"

MAX_PDF_BYTES = 10 * 1024 * 1024        # 10 MiB — acima disto é rejeitado
MAX_RESPONSE_BYTES = 65536              # corpo de resposta lido de forma LIMITADA
HTTP_TIMEOUT_S = 20

EVENT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,100}$")
_SAFE_REF_RE = re.compile(r"[^A-Za-z0-9._-]+")

# Códigos de resposta do Desk → significado (contrato v0, a confirmar).
_OK_CODES = {"accepted", "accepted_with_reviews", "stored", "stored_version"}
_DUP_CODES = {"duplicate", "already_received", "already_stored"}
_WAIT_CODES = {"reservation_not_imported", "booking_not_found", "pending_import"}
_REVIEW_CODES = {"needs_review", "reference_conflict", "unlinked_reference",
                 "tally_unlinked", "ambiguous_reference"}
_STOP_CODES = {"configuration_changed", "writer_not_enabled"}


# --- Config / ativação -----------------------------------------------------

def is_enabled() -> bool:
    return bool(
        os.getenv("HAVEN_DOCUMENTS_ENABLED", "").strip().lower() == "true"
        and os.getenv("HAVEN_DOCUMENTS_URL", "").strip()
        and os.getenv("HAVEN_DOCUMENTS_TOKEN", "").strip()
    )


def resolve_url() -> str:
    """URL final do POST. Aceita em HAVEN_DOCUMENTS_URL a origem (https://desk.test)
    OU o endpoint completo; em qualquer caso garante o caminho canónico
    /api/public/yescapa/documents, sem o duplicar."""
    base = os.environ["HAVEN_DOCUMENTS_URL"].strip().rstrip("/")
    if base.endswith(DOCUMENTS_PATH):
        return base
    return base + DOCUMENTS_PATH


# --- Helpers de conteúdo ---------------------------------------------------

def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data if isinstance(data, (bytes, bytearray)) else b"").hexdigest()


def _safe_ref(referencia: str) -> str:
    return _SAFE_REF_RE.sub("-", str(referencia or "")).strip("-")


def make_event_id(origem: str, referencia: str, tipo: str, sha256: str) -> str:
    """ID ESTÁVEL do envio: a mesma (origem, referência, tipo, conteúdo) dá sempre
    o mesmo event_id → as repetições reutilizam-no e o Desk reconhece o duplicado.
    Uma VERSÃO NOVA do mesmo documento (bytes diferentes → sha256 diferente) dá um
    event_id diferente → segue como versão nova (o Desk guarda em histórico)."""
    base = f"doc-{origem}-{_safe_ref(referencia)[:40]}-{tipo}-{str(sha256)[:16]}"
    base = _SAFE_REF_RE.sub("-", base)[:100]
    if not EVENT_ID_RE.match(base):           # salvaguarda: nunca devolver inválido
        base = "doc-" + uuid.uuid4().hex
    return base


def build_meta(origem: str, referencia: str, tipo: str, pdf_bytes: bytes,
               event_id: str = None) -> dict:
    """Constrói os metadados do envio a partir dos bytes (calcula sha256 e event_id
    estável). NÃO valida — ver validate()."""
    sha = sha256_hex(pdf_bytes)
    return {
        "event_id": event_id or make_event_id(origem, referencia, tipo, sha),
        "origem": str(origem or ""),
        "referencia": str(referencia or ""),
        "tipo": str(tipo or ""),
        "sha256": sha,
        "size": len(pdf_bytes or b""),
    }


# --- Validação (guarda antes de enfileirar/enviar) -------------------------

def validate(meta: dict, pdf_bytes: bytes) -> list:
    """Erros (lista vazia = válido). Rejeita tipo/origem inválidos, referência
    vazia/insegura, conteúdo que não é PDF, tamanho 0 ou > 10 MB, e sha256 que não
    bate com os bytes. Um ficheiro inválido NUNCA deve ser enfileirado nem marcado
    como sincronizado."""
    e = []
    if not isinstance(meta, dict):
        return ["meta não-dict"]
    if meta.get("origem") not in ORIGENS:
        e.append(f"origem inválida: {meta.get('origem')!r}")
    if meta.get("tipo") not in TIPOS:
        e.append(f"tipo inválido: {meta.get('tipo')!r}")
    # 'tally_legado' é um atalho só para checklists antigas sem reserva Yescapa;
    # contrato/seguro vêm sempre de uma reserva Yescapa (origem 'yescapa').
    if meta.get("origem") == "tally_legado" and meta.get("tipo") != "checklist":
        e.append("origem 'tally_legado' só é válida para checklist")
    if meta.get("tipo") in ("contrato", "seguro") and meta.get("origem") != "yescapa":
        e.append("contrato/seguro exigem origem 'yescapa'")
    ref = str(meta.get("referencia", "") or "")
    if not ref.strip():
        e.append("referencia vazia")
    elif _safe_ref(ref) != ref:
        e.append("referencia com caracteres inesperados")
    if not isinstance(pdf_bytes, (bytes, bytearray)) or len(pdf_bytes) == 0:
        e.append("sem bytes de PDF")
        return e
    if bytes(pdf_bytes[:4]) != b"%PDF":
        e.append("conteúdo não é PDF (%PDF em falta)")
    if len(pdf_bytes) > MAX_PDF_BYTES:
        e.append(f"PDF acima do limite ({len(pdf_bytes)} > {MAX_PDF_BYTES} bytes)")
    if meta.get("sha256") != sha256_hex(pdf_bytes):
        e.append("sha256 não corresponde aos bytes")
    eid = meta.get("event_id")
    if not (isinstance(eid, str) and EVENT_ID_RE.match(eid)):
        e.append("event_id inválido (8–100 [A-Za-z0-9._-])")
    return e


# --- Multipart/form-data (sem dependências; urllib) ------------------------

def build_multipart(meta: dict, pdf_bytes: bytes):
    """Devolve (corpo_bytes, content_type). Ordem dos campos: event_id, origem,
    referencia, tipo, sha256, file. O ficheiro vai como application/pdf."""
    boundary = "----havendocs" + uuid.uuid4().hex
    crlf = b"\r\n"
    out = []

    def field(name, value):
        out.append(b"--" + boundary.encode())
        out.append(('Content-Disposition: form-data; name="%s"' % name).encode())
        out.append(b"")
        out.append(str(value).encode("utf-8"))

    for name in ("event_id", "origem", "referencia", "tipo", "sha256"):
        field(name, meta.get(name, ""))

    filename = f"{meta.get('tipo', 'documento')}-{_safe_ref(meta.get('referencia'))}.pdf"
    out.append(b"--" + boundary.encode())
    out.append(('Content-Disposition: form-data; name="file"; filename="%s"' % filename).encode())
    out.append(b"Content-Type: application/pdf")
    out.append(b"")
    body = crlf.join(out) + crlf + bytes(pdf_bytes) + crlf
    body += b"--" + boundary.encode() + b"--" + crlf
    return body, f"multipart/form-data; boundary={boundary}"


# --- Normalização da resposta (nunca devolve corpo bruto nem segredos) ------

def _retry_after(headers) -> int:
    try:
        v = headers.get("Retry-After") if headers else None
        return int(v) if v is not None else 0
    except (TypeError, ValueError):
        return 0


def _normalize(http, raw_body, headers) -> dict:
    parsed = {}
    try:
        data = json.loads((raw_body or b"").decode("utf-8", "ignore") or "{}")
        if isinstance(data, dict):
            for key in ("ok", "status", "code", "replayed", "duplicate"):
                if key in data:
                    parsed[key] = data[key]
    except (ValueError, AttributeError):
        parsed = {}
    return {"http": http, "response": parsed, "retry_after": _retry_after(headers)}


# --- Envio (DESLIGADO sem env de ativação) ---------------------------------

def send_document(meta: dict, pdf_bytes: bytes) -> dict:
    """POST multipart ao Desk. Desligado (no-op) sem ativação. Nunca levanta,
    nunca devolve texto bruto nem segredos. Formato normalizado para a fila."""
    if not is_enabled():
        return {"skipped": True, "reason": "desligado (HAVEN_DOCUMENTS_ENABLED!=true ou sem URL/TOKEN)"}

    erros = validate(meta, pdf_bytes)
    if erros:
        return {"skipped": True, "reason": "documento inválido", "erros": erros[:20]}

    url = resolve_url()
    if not url.lower().startswith("https://"):
        return {"skipped": True, "reason": "URL não é HTTPS"}
    token = os.environ["HAVEN_DOCUMENTS_TOKEN"].strip()
    body, content_type = build_multipart(meta, pdf_bytes)
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("User-Agent", "HavenDesk-Docs/1.0 (+https://havennordis.com)")
    req.add_header("Content-Type", content_type)
    req.add_header("Authorization", f"Bearer {token}")   # nunca logado/retornado
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
            return _normalize(resp.status, resp.read(MAX_RESPONSE_BYTES), getattr(resp, "headers", None))
    except urllib.error.HTTPError as ex:
        try:
            raw = ex.read(MAX_RESPONSE_BYTES)
        except Exception:
            raw = b""
        return _normalize(ex.code, raw, getattr(ex, "headers", None))
    except Exception:
        return {"error_code": "transport_error"}


def _code_of(result: dict) -> str:
    body = (result or {}).get("response") or {}
    return str(body.get("code") or body.get("status") or "")


def classify(result: dict) -> str:
    """Resultado de send_document → ação: done|retry|review|fatal|parar.
      done   entregue (ou duplicado reconhecido, ou versão guardada) — remove da fila
      retry  temporário (rede/5xx/429) OU reserva ainda não importada → repetir
      review conflito de referência / código Tally sem ligação → sinalizar p/ humano
      fatal  auth, formato/limite inválido, ou 409 não recuperável
      parar  desligado/validação local/config → suspende o lote (não conta tentativa)
    """
    if not isinstance(result, dict):
        return "retry"
    if result.get("skipped"):
        # inválido localmente = fatal (nunca vai passar); desligado/config = parar
        return "fatal" if result.get("reason") == "documento inválido" else "parar"
    if "error_code" in result and "http" not in result:
        return "retry"

    http = result.get("http")
    code = _code_of(result)
    if http == 200:
        body = result.get("response") or {}
        if body.get("replayed") or body.get("duplicate") or code in _DUP_CODES:
            return "done"
        if code in _OK_CODES:
            return "done"
        return "retry"
    if http == 202:
        # 202 = aceite mas ainda não finalizado (ex.: reserva por importar) → repetir.
        return "retry"
    if http in (408, 429, 503) or (isinstance(http, int) and 500 <= http <= 599):
        return "retry"
    if http in (401, 403):
        return "fatal"
    if http == 409:
        if code in _REVIEW_CODES:
            return "review"
        if code in _STOP_CODES:
            return "parar"
        if code in _WAIT_CODES:
            return "retry"
        return "fatal"
    if http in (400, 413, 415, 422):
        return "fatal"
    return "retry"
