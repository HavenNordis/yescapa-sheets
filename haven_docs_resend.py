"""
haven_docs_resend.py — Reenvio MANUAL de PDFs antigos ao Haven Desk. v1.

Uso humano, pontual. NÃO faz reenvio em massa: exige IDs EXATOS da Yescapa e,
por omissão, apenas SIMULA (dry-run) — mostra o que seria enviado, sem enviar.
Só envia com --send (e a integração tem de estar ligada).

Reaproveita os PDFs JÁ arquivados no Drive (Contrato.pdf / Seguro.pdf /
Checklist #<id>.pdf) — não volta a fazer scraping à Yescapa. Se o PDF não existir
no Drive, reporta "sem PDF" e NÃO inventa nada.

Exemplos:
  python haven_docs_resend.py --ids 3799211,3825132              # simulação (dry-run)
  python haven_docs_resend.py --ids 3799211 --tipos seguro       # só o seguro
  python haven_docs_resend.py --ids 3799211 --send               # enfileira e drena

A referência é sempre o ID EXATO (nunca por nome/email/data). origem 'tally_legado'
só é aceite com --tipos checklist.
"""
import argparse
import re
import sys

import haven_documents as HD

# Reutiliza os clientes/helpers do arquivador (sem duplicar credenciais/lógica).
import drive_archiver as DA

_FOLDER_RE = re.compile(r"/folders/([A-Za-z0-9_-]+)")
_FILENAME = {
    "contrato": lambda ref: "Contrato.pdf",
    "seguro": lambda ref: "Seguro.pdf",
    "checklist": lambda ref: f"Checklist #{ref}.pdf",
}
MAX_IDS = 50                      # trava de segurança contra reenvio em massa


def _folder_id(url: str):
    m = _FOLDER_RE.search(url or "")
    return m.group(1) if m else None


def build_plan(referencia: str, tipo: str, origem: str, pdf_bytes: bytes) -> dict:
    """Plano de UM envio (puro, sem rede). Não expõe bytes nem segredos."""
    meta = HD.build_meta(origem, referencia, tipo, pdf_bytes)
    erros = HD.validate(meta, pdf_bytes)
    return {
        "referencia": referencia, "tipo": tipo, "origem": origem,
        "sha256_12": meta["sha256"][:12], "size": meta["size"],
        "event_id": meta["event_id"], "erros": erros,
    }


def parse_ids(raw: str) -> list:
    ids = [x.strip() for x in str(raw or "").replace(";", ",").split(",") if x.strip()]
    # dedup preservando ordem
    vistos, out = set(), []
    for i in ids:
        if i not in vistos:
            vistos.add(i); out.append(i)
    return out


def validate_args(ids: list, tipos: list, origem: str) -> list:
    erros = []
    if not ids:
        erros.append("indica pelo menos um ID exato em --ids (sem reenvio em massa)")
    if len(ids) > MAX_IDS:
        erros.append(f"demasiados IDs ({len(ids)} > {MAX_IDS}): isto é reenvio manual, não em massa")
    for t in tipos:
        if t not in HD.TIPOS:
            erros.append(f"tipo inválido: {t!r}")
    if origem not in HD.ORIGENS:
        erros.append(f"origem inválida: {origem!r}")
    if origem == "tally_legado" and tipos != ["checklist"]:
        erros.append("origem 'tally_legado' só é aceite com --tipos checklist")
    return erros


def _download(drive, file_id: str) -> bytes:
    return drive.files().get_media(fileId=file_id, supportsAllDrives=True).execute()


def collect(sheets, drive, ids: list, tipos: list, origem: str):
    """Para cada ID exato e tipo pedido, localiza o PDF arquivado no Drive e
    constrói o plano. Devolve (planos, em_falta)."""
    spreadsheet = sheets.open(DA.GOOGLE_SHEET_NAME)
    docs_ws = spreadsheet.worksheet(DA.DOCS_WORKSHEET)
    state = DA.load_state(docs_ws)                       # booking_id -> {pasta, ...}

    planos, em_falta = [], []
    for ref in ids:
        info = state.get(str(ref))
        folder = _folder_id(info.get("pasta")) if info else None
        if not folder:
            em_falta.append({"referencia": ref, "tipo": "*", "motivo": "sem pasta no Drive"})
            continue
        for tipo in tipos:
            filename = _FILENAME[tipo](ref)
            fid = DA.find_file(drive, filename, folder)
            if not fid:
                em_falta.append({"referencia": ref, "tipo": tipo, "motivo": "sem PDF no Drive"})
                continue
            try:
                pdf = _download(drive, fid)
            except Exception as ex:                       # não inventa — reporta
                em_falta.append({"referencia": ref, "tipo": tipo,
                                 "motivo": f"download falhou: {type(ex).__name__}"})
                continue
            planos.append(build_plan(str(ref), tipo, origem, pdf) | {"_bytes": pdf})
    return planos, em_falta


def _print_plan(planos, em_falta, vai_enviar: bool):
    print("\n=== Reenvio manual ao Haven Desk — %s ===" %
          ("ENVIO" if vai_enviar else "SIMULAÇÃO (dry-run)"))
    if not planos:
        print("  (nada a enviar)")
    for p in planos:
        estado = "OK" if not p["erros"] else ("INVÁLIDO: " + "; ".join(p["erros"][:3]))
        print(f"  #{p['referencia']:<14} {p['tipo']:<9} {p['size']:>8} B  "
              f"sha256={p['sha256_12']}  event_id={p['event_id']}  [{estado}]")
    for m in em_falta:
        print(f"  #{m['referencia']:<14} {m['tipo']:<9} — {m['motivo']} (ignorado)")
    print("")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Reenvio manual de PDFs ao Haven Desk (dry-run por omissão).")
    ap.add_argument("--ids", required=True, help="IDs EXATOS da Yescapa, separados por vírgula")
    ap.add_argument("--tipos", default="contrato,seguro,checklist",
                    help="subconjunto de contrato,seguro,checklist")
    ap.add_argument("--origem", default="yescapa", choices=list(HD.ORIGENS))
    ap.add_argument("--send", action="store_true",
                    help="enfileira e drena de facto (por omissão só simula)")
    args = ap.parse_args(argv)

    ids = parse_ids(args.ids)
    tipos = [t.strip() for t in args.tipos.split(",") if t.strip()]
    erros = validate_args(ids, tipos, args.origem)
    if erros:
        for e in erros:
            print(f"ERRO: {e}", file=sys.stderr)
        return 2

    if args.send and not HD.is_enabled():
        print("ERRO: integração DESLIGADA (HAVEN_DOCUMENTS_ENABLED!=true ou sem URL/TOKEN). "
              "Sem --send faço só a simulação.", file=sys.stderr)
        return 3

    sheets, drive = DA.get_google_clients()
    planos, em_falta = collect(sheets, drive, ids, tipos, args.origem)
    _print_plan(planos, em_falta, vai_enviar=args.send)

    validos = [p for p in planos if not p["erros"]]
    if not args.send:
        print(f"Simulação: {len(validos)} prontos, {len(planos) - len(validos)} inválidos, "
              f"{len(em_falta)} em falta. Repete com --send para enviar.")
        return 0

    # Envio real: enfileira (idempotente — duplicados não criam cópias) e drena
    # APENAS os event_id destes IDs. Outros PDFs pendentes na fila ficam intactos.
    import haven_documents_emitter as HDE
    enfileirados = 0
    alvo = set()
    for p in validos:
        alvo.add(p["event_id"])
        r = HDE.tee_document(p["origem"], p["referencia"], p["tipo"], p["_bytes"])
        if r.get("enqueued"):
            enfileirados += 1
    resultado = HDE.drain(only=alvo)
    print(f"Enfileirados {enfileirados}/{len(validos)} (restantes já estavam na fila). "
          f"Drenagem (só os IDs pedidos): {resultado}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
