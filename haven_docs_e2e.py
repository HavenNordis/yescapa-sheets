"""
haven_docs_e2e.py — Harness de teste PONTA-A-PONTA do envio de PDFs ao Haven Desk.

Para validar a integração contra um endpoint de TESTE SEPARADO
(POST /api/public/yescapa/documents) com UMA referência FICTÍCIA. Gera PDFs de teste
em memória — NÃO toca no Drive, NÃO lê dados de cliente — enfileira e drena SÓ os
event_id desta referência (only=). NUNCA drena a fila histórica.

Segurança do roteiro:
  - Origem de teste SEPARADA: o envio usa HAVEN_DOCUMENTS_TEST_URL (não a URL de
    produção). O script RECUSA um domínio de produção (lista por defeito +
    HAVEN_DOCUMENTS_PROD_HOST) e exige https.
  - Dry-run por omissão. `--send` exige a integração ligada (HAVEN_DOCUMENTS_ENABLED
    =true + TOKEN), configurada FORA do chat.
  - Referência Yescapa tem de ser NUMÉRICA de 4 a 12 dígitos (formato do recetor).

Cenários:
  1. contrato + seguro + checklist na referência certa (existe no Desk de teste)
       python haven_docs_e2e.py --ref <num-que-existe> --send
  2. repetição sem duplicar (dedup do ROBÔ, mesma fila)
       python haven_docs_e2e.py --ref <num> --send --repeat 2
  2b. REPLAY no DESK (fila NOVA a cada ciclo → o robô volta mesmo a enviar o mesmo
      event_id; prova a idempotência do Desk, não só a do robô)
       python haven_docs_e2e.py --ref <num> --send --fila-nova      # correr 2x
  3. reserva ainda NÃO importada → 202 reservation_not_imported (ref numérica
     fictícia que NÃO existe na base de teste)
       python haven_docs_e2e.py --ref 900000000001 --send
  4. falha do Drive sem parar o Desk → por desenho (drive_archiver.deliver_document
     arquiva e enfileira em separado); este harness enfileira SEM Drive. Ver testes
     test_deliver_document_independente_do_drive / test_desk_indisponivel_repete_sem_levantar.
  5. anexo MANUAL + envio dos mesmos bytes pelo robô (não deve haver 2 cópias atuais;
     bytes diferentes = versão nova distinguível, mesmo com o mesmo nome):
       python haven_docs_e2e.py --ref <num> --dump-pdf ./e2e-anexos   # escreve os PDFs
       # anexa manualmente esses ficheiros no Desk e depois:
       python haven_docs_e2e.py --ref <num> --send                    # MESMOS bytes → sem 2ª cópia
       python haven_docs_e2e.py --ref <num> --send --variante v2       # bytes novos → versão nova

Nada de dados reais, fila histórica nem token no chat.
"""
import argparse
import os
import re
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import haven_documents as HD

DEFAULT_REF = "900000000001"                 # fictícia, numérica (4–12 dígitos)
# Domínios recusados para --send (produção). Extensível por HAVEN_DOCUMENTS_PROD_HOST.
DEFAULT_PROD_HOSTS = {"haven-nordis.workspace-de-5837.chatgpt.site"}


def _prod_hosts() -> set:
    extra = {h.strip().lower() for h in os.getenv("HAVEN_DOCUMENTS_PROD_HOST", "").split(",") if h.strip()}
    return {h.lower() for h in DEFAULT_PROD_HOSTS} | extra


def valid_ref(ref: str, origem: str) -> bool:
    """yescapa: numérica 4–12 dígitos (formato do recetor). tally_legado: código
    seguro do form original."""
    if origem == "yescapa":
        return bool(re.fullmatch(r"\d{4,12}", ref or ""))
    return bool(ref) and HD._safe_ref(ref) == ref


def fake_pdf(ref: str, tipo: str, variante: str = "") -> bytes:
    """PDF mínimo válido, rotulado, SEM dados de cliente. `variante` muda os bytes
    (→ novo sha256 → novo event_id → versão nova no Desk)."""
    extra = f" v={variante}" if variante else ""
    return (f"%PDF-1.4\n% haven-docs e2e tipo={tipo} ref={ref}{extra} (ficticio)\n%%EOF\n").encode()


def filename_for(ref: str, tipo: str) -> str:
    """Mesmo nome que o robô usa no multipart — para o anexo manual coincidir."""
    return f"{tipo}-{HD._safe_ref(ref)}.pdf"


def build_plan(ref: str, tipos: list, origem: str, variante: str = "") -> list:
    """Lista de (meta, pdf_bytes). Puro, sem rede."""
    plano = []
    for tipo in tipos:
        pdf = fake_pdf(ref, tipo, variante)
        plano.append((HD.build_meta(origem, ref, tipo, pdf), pdf))
    return plano


def _print_plan(ref: str, variante: str, plano: list, vai_enviar: bool) -> None:
    print("\n=== Teste e2e Haven Desk — %s ===" %
          ("ENVIO (origem de teste)" if vai_enviar else "SIMULAÇÃO (dry-run)"))
    print(f"  referência fictícia: {ref}" + (f"   variante: {variante}" if variante else ""))
    for meta, pdf in plano:
        erros = HD.validate(meta, pdf)
        estado = "OK" if not erros else ("INVÁLIDO: " + "; ".join(erros[:3]))
        print(f"  {meta['tipo']:<9} {meta['size']:>5} B  sha256={meta['sha256'][:12]}  "
              f"event_id={meta['event_id']}  [{estado}]")
    print("")


def _resolve_test_url():
    """Origem de TESTE separada da produção. Devolve (url, None) ou (None, erro)."""
    url = os.getenv("HAVEN_DOCUMENTS_TEST_URL", "").strip()
    if not url:
        return None, ("define HAVEN_DOCUMENTS_TEST_URL com a ORIGEM de teste "
                      "(separada da produção) antes de --send")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        return None, "HAVEN_DOCUMENTS_TEST_URL tem de ser https com host válido"
    if parts.hostname.lower() in _prod_hosts():
        return None, (f"recusado: {parts.hostname} é um domínio de PRODUÇÃO — "
                      "usa uma origem de teste separada")
    return url, None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Teste e2e do envio de PDFs ao Haven Desk (dry-run por omissão).")
    ap.add_argument("--ref", default=DEFAULT_REF, help="referência FICTÍCIA (yescapa: numérica 4–12 dígitos)")
    ap.add_argument("--tipos", default="contrato,seguro,checklist")
    ap.add_argument("--origem", default="yescapa", choices=list(HD.ORIGENS))
    ap.add_argument("--variante", default="", help="muda os bytes (→ versão nova no Desk)")
    ap.add_argument("--send", action="store_true", help="envia de facto (exige integração ligada + origem de teste)")
    ap.add_argument("--repeat", type=int, default=1, help="nº de ciclos enfileirar+drenar")
    ap.add_argument("--fila-nova", dest="fila_nova", action="store_true",
                    help="usa uma fila de teste NOVA (o robô volta a enviar → testa o replay do Desk)")
    ap.add_argument("--dump-pdf", dest="dump_pdf", default="",
                    help="escreve os PDFs fictícios nesta pasta (para anexo MANUAL dos mesmos bytes)")
    args = ap.parse_args(argv)

    ref = str(args.ref).strip()
    if not valid_ref(ref, args.origem):
        print(f"ERRO: --ref inválida para origem {args.origem} "
              f"({'numérica 4–12 dígitos' if args.origem == 'yescapa' else 'código seguro'}); "
              "tem de ser fictícia.", file=sys.stderr)
        return 2
    tipos = [t.strip() for t in args.tipos.split(",") if t.strip()]
    for t in tipos:
        if t not in HD.TIPOS:
            print(f"ERRO: tipo inválido: {t!r}", file=sys.stderr)
            return 2

    plano = build_plan(ref, tipos, args.origem, args.variante)
    _print_plan(ref, args.variante, plano, vai_enviar=args.send)

    if args.dump_pdf:
        dest = Path(args.dump_pdf)
        dest.mkdir(parents=True, exist_ok=True)
        for meta, pdf in plano:
            fp = dest / filename_for(ref, meta["tipo"])
            fp.write_bytes(pdf)
            print(f"  escrito: {fp}  (anexa este ficheiro MANUALMENTE no Desk)")
        print("")

    if not args.send:
        print("Dry-run concluído. Com a origem de teste ligada, usa --send.")
        return 0

    # --- Envio real: SÓ contra a origem de TESTE separada -------------------
    test_url, err = _resolve_test_url()
    if err:
        print(f"ERRO: {err}", file=sys.stderr)
        return 3
    os.environ["HAVEN_DOCUMENTS_URL"] = test_url      # força a origem de teste neste processo

    if args.fila_nova:
        vol = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
        if not vol:
            print("ERRO: --fila-nova exige RAILWAY_VOLUME_MOUNT_PATH (volume de teste).", file=sys.stderr)
            return 3
        os.environ["HAVEN_DOCUMENTS_QUEUE_DIR"] = str(Path(vol) / f"e2e-fila-{uuid.uuid4().hex[:8]}")
        print(f"  fila NOVA: {os.environ['HAVEN_DOCUMENTS_QUEUE_DIR']} (o robô re-transmite → testa replay do Desk)")

    if not HD.is_enabled():
        print("ERRO: integração DESLIGADA. Define HAVEN_DOCUMENTS_ENABLED=true + "
              "HAVEN_DOCUMENTS_TEST_URL + TOKEN (fora do chat) antes de --send.", file=sys.stderr)
        return 3

    import haven_documents_emitter as HDE
    alvo = {meta["event_id"] for meta, _ in plano}    # SÓ esta referência; nunca a fila histórica
    for ciclo in range(1, max(1, args.repeat) + 1):
        enfileirados = 0
        for meta, pdf in plano:
            r = HDE.tee_document(args.origem, ref, meta["tipo"], pdf)
            if r.get("enqueued"):
                enfileirados += 1
        resultado = HDE.drain(only=alvo)
        print(f"  ciclo {ciclo}: enfileirados={enfileirados}; drenagem={resultado}")
    print("\nFeito. Verifica no Desk: lote recente, repetição/replay sem duplicar, "
          "e (se a reserva não existir) estado de espera para retry.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
