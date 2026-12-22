"""
docs_desk_compare.py — Arquivo de documentos: comparação folha × Haven Desk.

MODO DE COMPARAÇÃO, SÓ LEITURA. Não substitui nada:
  - o drive_archiver e o checklist_runner continuam a decidir pela folha;
  - este módulo nunca escreve na folha, nunca faz upload ao Drive, nunca envia
    PDFs nem mensagens. Lê a folha (Reservas, Documentos, Checklists) e, se
    houver leitura configurada, pergunta ao Desk o que ELE sabe de cada reserva;
    depois compara a ação que cada lado tomaria e explica cada divergência.

Ação por reserva e por tipo de documento (Contrato, Seguro, Fatura, Checklist):
  anexar        — falta e a reserva está ativa: o arquivador iria buscá-lo
  ja_arquivado  — já existe (na folha: link; no Desk: cópia com checksum)
  nao_arquivar  — reserva cancelada/não confirmada: não se anexa nada novo
  desistiu      — o arquivador já parou de tentar (estado terminal na folha)
  rever_ref     — checklist com referência que não liga a nenhuma reserva
  reserva_ausente — o Desk não conhece a referência
  nao_suportado — o Desk não guarda este tipo de documento
  sem_leitura   — o Desk não respondeu ou a leitura não está configurada

A leitura do Desk ainda NÃO existe do lado do Desk. O contrato proposto está em
DOCS_DESK_COMPARE.md (POST /api/integracoes/documentos/consulta, só metadados,
token próprio de leitura). Sem ela, o relatório marca tudo como `sem_leitura` e
mostra apenas o lado da folha — é o comportamento esperado até o Desk a publicar.

Env vars:
  DOCS_DESK_COMPARE          "true" liga o relatório (qualquer outro valor = desligado)
  DOCS_DESK_READ_URL         endpoint de consulta do Desk (opcional)
  DOCS_DESK_READ_TOKEN       token SÓ de leitura, diferente de todos os outros
  DOCS_COMPARE_MAX_REFS      máximo de referências por execução (default 60)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from collections import Counter

USER_AGENT = "HavenDesk-Documentos/1.0 (+https://havennordis.com)"
KINDS = ("Contrato", "Seguro", "Fatura", "Checklist")
# Tipos que haven_documents.mirrors aceita hoje (CHECK da migração 20261119170000).
DESK_KINDS = {"Contrato", "Seguro", "Checklist", "Formulário original"}
DOCS_TERMINAIS_DESISTIU = {"falhou_permanente", "incompleto_checkin"}
DESK_CANCELADOS = {"cancelled", "canceled", "cancelada", "cancelled_guest",
                   "cancelled_owner", "cancelled_both"}
MAX_REFS = int(os.getenv("DOCS_COMPARE_MAX_REFS", "60") or 60)


def log(msg: str) -> None:
    print(f"[docs-compare] {msg}", flush=True)


def enabled() -> bool:
    return os.getenv("DOCS_DESK_COMPARE", "").strip().lower() == "true"


def _s(v) -> str:
    return str(v if v is not None else "").strip()


def _ref(v) -> str:
    return _s(v).upper().lstrip("#").strip()


def checksum(pdf_bytes: bytes) -> str:
    return hashlib.sha256(pdf_bytes).hexdigest()


# --- Lado da folha ---------------------------------------------------------

def _cancelada(row: dict) -> bool:
    estado = _s(row.get("Estado")).upper()
    return "CANCELLED" in estado or "CANCELED" in estado


def _ativa(row: dict) -> bool:
    return _s(row.get("Estado Meta")).lower() in ("confirmed", "archived") and not _cancelada(row)


def sheet_view(reservas: list, docs_rows: list, checklist_rows: list) -> dict:
    """{ref: {"origem", "ativa", "cancelada", "estado_docs", "docs": {kind: link},
              "checklists": [{"sid","estado"}], "na_folha": bool}}"""
    view: dict = {}
    for row in reservas:
        ref = _ref(row.get("ID"))
        if not ref:
            continue
        view[ref] = {
            "origem": "yescapa" if ref.isdigit() else "direta",
            "ativa": _ativa(row), "cancelada": _cancelada(row),
            "estado_docs": "", "docs": {}, "checklists": [], "na_folha": True,
        }
    vazio = lambda: {"origem": "?", "ativa": False, "cancelada": False,  # noqa: E731
                     "estado_docs": "", "docs": {}, "checklists": [], "na_folha": False}
    for row in docs_rows:
        ref = _ref(row.get("booking_id"))
        if not ref:
            continue
        v = view.setdefault(ref, vazio())
        v["estado_docs"] = _s(row.get("estado"))
        for kind, col in (("Contrato", "contrato"), ("Seguro", "seguro"), ("Fatura", "fatura")):
            if _s(row.get(col)):
                v["docs"][kind] = _s(row.get(col))
    for row in checklist_rows:
        ref = _ref(row.get("booking_id"))
        sid = _s(row.get("tally_submission_id"))
        if not sid:
            continue
        v = view.setdefault(ref or f"?{sid}", vazio())
        v["checklists"].append({"sid": sid, "estado": _s(row.get("estado"))})
        if _s(row.get("pdf_drive")) and _s(row.get("estado")).startswith("gerado"):
            v["docs"]["Checklist"] = _s(row.get("pdf_drive"))
    return view


def sheet_action(v: dict, kind: str) -> str:
    if kind == "Checklist":
        if any(c["estado"] == "sem_reserva" for c in v["checklists"]):
            return "rever_ref"
        if "Checklist" in v["docs"]:
            return "ja_arquivado"
        return "anexar" if v["checklists"] else "sem_registo"
    if not v["na_folha"]:
        return "reserva_ausente"
    if v["cancelada"] or not v["ativa"]:
        return "ja_arquivado" if kind in v["docs"] else "nao_arquivar"
    if v["origem"] == "direta":
        return "nao_aplicavel"  # reservas diretas não têm PDFs da Yescapa
    if kind in v["docs"]:
        return "ja_arquivado"
    if v["estado_docs"] in DOCS_TERMINAIS_DESISTIU:
        return "desistiu"
    return "anexar"


# --- Lado do Desk ----------------------------------------------------------

def desk_action(item, kind: str, novo_checksum: str | None = None) -> str:
    """Ação que o robô tomaria se decidisse pelo que o Desk devolve."""
    if item is None:
        return "sem_leitura"
    if not item.get("found"):
        return "reserva_ausente"
    docs = [d for d in item.get("documents") or [] if d.get("kind") == kind]
    guardados = [d for d in docs if d.get("checksum") and not d.get("issue")]
    status = _s(item.get("status")).lower()
    if status in DESK_CANCELADOS or item.get("active") is False:
        return "ja_arquivado" if guardados else "nao_arquivar"
    if kind not in DESK_KINDS:
        return "nao_suportado"
    if novo_checksum is not None and guardados:
        return "ja_arquivado" if any(d["checksum"] == novo_checksum for d in guardados) else "nova_versao"
    if guardados:
        return "ja_arquivado"
    return "anexar"


def _cause(kind: str, folha: str, desk: str, v: dict, item) -> str:
    if desk == "sem_leitura":
        return "leitura do Desk não disponível (endpoint de consulta por publicar)"
    if desk == "nao_suportado":
        return f"o Desk não guarda '{kind}' (haven_documents.mirrors só aceita Contrato, Seguro, Checklist, Formulário original)"
    if desk == "reserva_ausente" and folha != "reserva_ausente":
        return "referência ausente no Desk (external_reservations sem esta referência Yescapa)"
    if folha == "rever_ref" and desk != "reserva_ausente":
        return "a folha não liga a referência da checklist; o Desk liga-a (ex.: código HN ou reserva direta)"
    if folha == "reserva_ausente":
        return "o Desk conhece a reserva mas a folha Reservas não"
    if v["cancelada"] != (_s((item or {}).get("status")).lower() in DESK_CANCELADOS):
        return "estado diferente: cancelada num lado e ativa no outro"
    if folha == "ja_arquivado" and desk == "anexar":
        return "documento no Drive/folha sem cópia no Desk (índice de documentos não importado ou espelho por correr)"
    if folha == "anexar" and desk == "ja_arquivado":
        return "o Desk já tem cópia que a folha não registou"
    if desk == "nova_versao":
        return "o mesmo documento mudou de conteúdo: o Desk guarda nova versão por checksum; a folha sobrescreve o ficheiro"
    if folha == "desistiu":
        return "o arquivador desistiu (estado terminal) mas o Desk ainda o pede"
    return "decisões diferentes sem causa identificada — rever à mão"


def compare(view: dict, desk: dict | None, refs=None) -> list:
    """Uma linha por (ref, tipo): {ref, tipo, folha, desk, igual, causa, ligacao}."""
    out = []
    for ref in sorted(refs if refs is not None else view):
        v = view.get(ref)
        if v is None:
            continue
        item = None if desk is None else desk.get(ref, {"found": False})
        ligacao = _s(((item or {}).get("linked") or {}).get("booking_code"))
        for kind in KINDS:
            folha = sheet_action(v, kind)
            if folha in ("sem_registo", "nao_aplicavel"):
                continue
            # Referência que só aparece numa checklist: compara-se só a checklist.
            if not v["na_folha"] and kind != "Checklist" and not v["estado_docs"]:
                continue
            d = desk_action(item, kind)
            # Equivalências: reserva cancelada sem documento — ninguém anexa.
            igual = folha == d or {folha, d} == {"nao_arquivar", "reserva_ausente"} and v["cancelada"]
            if folha == "rever_ref" and d == "reserva_ausente":
                igual = True  # os dois lados recusam-se a anexar a uma referência solta
            out.append({
                "ref": ref, "tipo": kind, "folha": folha, "desk": d, "igual": bool(igual),
                "causa": "" if igual else _cause(kind, folha, d, v, item), "ligacao": ligacao,
            })
    return out


def reprocess_decision(item, kind: str, pdf_bytes: bytes) -> str:
    """Reprocessamento do MESMO documento: o mesmo conteúdo nunca volta a ser anexado."""
    return desk_action(item, kind, checksum(pdf_bytes))


# --- Leitura do Desk (contrato proposto) -----------------------------------

def read_desk(refs: list, url: str | None = None, token: str | None = None,
              opener=None, timeout: float = 20.0):
    """POST {version:1, refs:[...]} → {ref: item}. Devolve None se não configurado ou
    se a resposta falhar (nunca levanta: é só comparação)."""
    url = (url if url is not None else os.getenv("DOCS_DESK_READ_URL", "")).strip()
    token = (token if token is not None else os.getenv("DOCS_DESK_READ_TOKEN", "")).strip()
    if not url or not token:
        log("leitura do Desk por configurar — relatório só com o lado da folha")
        return None
    if not url.startswith("https://"):
        log("DOCS_DESK_READ_URL tem de ser https — leitura ignorada")
        return None
    body = json.dumps({"version": 1, "refs": refs[:MAX_REFS]}).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
        "Accept": "application/json", "User-Agent": USER_AGENT,
    })
    try:
        with (opener or urllib.request.urlopen)(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        log(f"leitura do Desk recusada: HTTP {e.code}")
        return None
    except Exception as e:  # rede, JSON inválido…
        log(f"leitura do Desk falhou: {type(e).__name__}")
        return None
    if not isinstance(data, dict) or data.get("ok") is not True or not isinstance(data.get("items"), list):
        log("leitura do Desk com formato inesperado — ignorada")
        return None
    return {_ref(i.get("ref")): i for i in data["items"] if isinstance(i, dict) and _ref(i.get("ref"))}


# --- Execução --------------------------------------------------------------

def summarize(rows: list) -> dict:
    div = [r for r in rows if not r["igual"]]
    return {
        "comparados": len(rows), "iguais": len(rows) - len(div), "divergentes": len(div),
        "causas": dict(Counter(r["causa"] for r in div).most_common(6)),
    }


def pick_refs(view: dict) -> list:
    """Referências relevantes, limitadas: ativas, com checklist, ou com documentos."""
    refs = [r for r, v in view.items()
            if v["ativa"] or v["checklists"] or v["docs"] or v["cancelada"]]
    return sorted(refs, key=lambda r: (not r.isdigit(), r), reverse=True)[:MAX_REFS]


def run(spreadsheet=None) -> dict:
    """Lê a folha (só leitura), consulta o Desk se houver leitura e regista o relatório."""
    if not enabled():
        return {"skipped": True}
    if spreadsheet is None:
        from drive_archiver import get_google_clients, GOOGLE_SHEET_NAME
        spreadsheet = get_google_clients()[0].open(GOOGLE_SHEET_NAME)
    tabs = {}
    for name in ("Reservas", "Documentos", "Checklists"):
        try:
            tabs[name] = spreadsheet.worksheet(name).get_all_records(numericise_ignore=["all"])
        except Exception as e:
            log(f"aba '{name}' ilegível ({type(e).__name__}) — comparação cancelada")
            return {"error": f"aba {name}"}
    view = sheet_view(tabs["Reservas"], tabs["Documentos"], tabs["Checklists"])
    refs = pick_refs(view)
    desk = read_desk(refs)
    rows = compare(view, desk, refs)
    resumo = summarize(rows)
    log(f"resumo: {resumo}")
    for r in [r for r in rows if not r["igual"]][:15]:
        log(f"  ≠ #{r['ref']} {r['tipo']}: folha={r['folha']} desk={r['desk']} — {r['causa']}")
    return resumo
