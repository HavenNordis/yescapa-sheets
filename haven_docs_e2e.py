"""
haven_docs_e2e.py — Harness de teste PONTA-A-PONTA do envio de PDFs ao Haven Desk.

Para validar a integração contra um endpoint de TESTE (POST /api/public/yescapa/
documents) com UMA referência FICTÍCIA. Gera PDFs de teste em memória — NÃO toca no
Drive, NÃO lê dados de cliente — enfileira e drena SÓ os event_id desta referência.
NUNCA drena a fila histórica (usa `only=`).

Dry-run por omissão (só mostra o plano). `--send` faz o envio real e exige a
integração ligada (HAVEN_DOCUMENTS_ENABLED=true + URL de teste + TOKEN), que devem
ser configurados FORA do chat.

Cenários cobertos (ver README no fim do ficheiro):
  1. contrato + seguro + checklist na referência certa      -> --send
  2. repetição sem duplicar                                  -> --repeat 2
  3. reserva ainda não importada                             -> --ref de uma reserva
                                                                que o Desk ainda não tem
  4. falha do Drive sem parar o Desk                         -> por desenho: este harness
     enfileira SEM Drive; a independência Drive<->Desk está em drive_archiver.
     deliver_document e no teste test_deliver_document_independente_do_drive.

Exemplos (PowerShell; as env vars do passo --send são definidas fora do chat):
  python haven_docs_e2e.py                        # simulação (dry-run) da ref fictícia
  python haven_docs_e2e.py --send                 # 1 ciclo: enfileira + drena só esta ref
  python haven_docs_e2e.py --send --repeat 2      # repete: 2º ciclo não duplica
  python haven_docs_e2e.py --ref E2E-SEM-RESERVA-0001 --send   # reserva por importar
"""
import argparse
import sys

import haven_documents as HD

DEFAULT_REF = "E2E-FICTICIA-0001"


def fake_pdf(ref: str, tipo: str) -> bytes:
    """PDF mínimo válido, rotulado, SEM dados de cliente."""
    return (f"%PDF-1.4\n% haven-docs e2e tipo={tipo} ref={ref} (ficticio)\n%%EOF\n").encode()


def build_plan(ref: str, tipos: list, origem: str) -> list:
    """Lista de (meta, pdf_bytes) para a referência fictícia. Puro, sem rede."""
    plano = []
    for tipo in tipos:
        pdf = fake_pdf(ref, tipo)
        meta = HD.build_meta(origem, ref, tipo, pdf)
        plano.append((meta, pdf))
    return plano


def _print_plan(ref: str, plano: list, vai_enviar: bool) -> None:
    print("\n=== Teste e2e Haven Desk — %s ===" %
          ("ENVIO (endpoint de teste)" if vai_enviar else "SIMULAÇÃO (dry-run)"))
    print(f"  referência fictícia: {ref}")
    for meta, pdf in plano:
        erros = HD.validate(meta, pdf)
        estado = "OK" if not erros else ("INVÁLIDO: " + "; ".join(erros[:3]))
        print(f"  {meta['tipo']:<9} {meta['size']:>5} B  sha256={meta['sha256'][:12]}  "
              f"event_id={meta['event_id']}  [{estado}]")
    print("")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Teste e2e do envio de PDFs ao Haven Desk (dry-run por omissão).")
    ap.add_argument("--ref", default=DEFAULT_REF, help="referência FICTÍCIA (nunca um ID real)")
    ap.add_argument("--tipos", default="contrato,seguro,checklist")
    ap.add_argument("--origem", default="yescapa", choices=list(HD.ORIGENS))
    ap.add_argument("--send", action="store_true", help="envia de facto (exige integração ligada)")
    ap.add_argument("--repeat", type=int, default=1, help="nº de ciclos enfileirar+drenar (p/ testar não-duplicação)")
    args = ap.parse_args(argv)

    ref = str(args.ref).strip()
    if not ref or HD._safe_ref(ref) != ref:
        print("ERRO: --ref inválida (use só [A-Za-z0-9._-], fictícia).", file=sys.stderr)
        return 2
    tipos = [t.strip() for t in args.tipos.split(",") if t.strip()]
    for t in tipos:
        if t not in HD.TIPOS:
            print(f"ERRO: tipo inválido: {t!r}", file=sys.stderr)
            return 2

    plano = build_plan(ref, tipos, args.origem)
    _print_plan(ref, plano, vai_enviar=args.send)

    if not args.send:
        print("Simulação concluída. Repete com --send (endpoint de teste ligado) para enviar.")
        return 0

    if not HD.is_enabled():
        print("ERRO: integração DESLIGADA. Define HAVEN_DOCUMENTS_ENABLED=true + URL de "
              "teste + TOKEN (fora do chat) antes de --send.", file=sys.stderr)
        return 3

    # Só os event_id desta referência — NUNCA a fila histórica.
    import haven_documents_emitter as HDE
    alvo = {meta["event_id"] for meta, _ in plano}
    for ciclo in range(1, max(1, args.repeat) + 1):
        enfileirados = 0
        for meta, pdf in plano:
            r = HDE.tee_document(args.origem, ref, meta["tipo"], pdf)
            if r.get("enqueued"):
                enfileirados += 1
        resultado = HDE.drain(only=alvo)
        print(f"  ciclo {ciclo}: enfileirados={enfileirados} (0 no 2.º ciclo = sem duplicado); "
              f"drenagem={resultado}")
    print("\nFeito. Verifica no Desk: um lote recente, repetição sem duplicar, e "
          "(se a reserva ainda não existir) estado de espera para retry.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
