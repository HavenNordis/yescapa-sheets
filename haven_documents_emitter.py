"""
haven_documents_emitter.py — Orquestração do envio de PDFs ao Haven Desk. v1.

ESTADO: PREPARADO E DESLIGADO. Tudo é no-op sem HAVEN_DOCUMENTS_ENABLED=="true".

Dois pontos de uso, ambos ISOLADOS (nunca levantam → nunca quebram o Drive/planilha):
  - tee_document(...)  : chamado logo a seguir ao robô guardar/gerar o PDF, com os
                         MESMOS bytes (contrato/seguro vêm do drive_archiver; a
                         checklist vem do checklist_runner). Enfileira o envio.
  - drain(...)         : chamado 1x por corrida (run.py) para drenar a fila: envia,
                         repete os temporários e os que esperam pela importação da
                         reserva, e sinaliza para revisão os conflitos.

Garantias:
  - Sem bytes de PDF (origem não produziu documento) → NÃO enfileira, NÃO marca
    nada como sincronizado.
  - Reaproveita bytes: não há novo scraping nem nova geração de PDF.
  - Nunca regista PDFs, tokens nem links privados.
"""
import haven_documents as HD
import haven_documents_queue as HDQ


def _open_queue():
    return HDQ.HavenDocumentsQueue(HDQ.index_path())


def tee_document(origem: str, referencia: str, tipo: str, pdf_bytes: bytes) -> dict:
    """Enfileira UM PDF para o Desk, reutilizando os bytes que o robô já tem.
    No-op (sem efeitos) se a integração estiver desligada. Nunca levanta."""
    if not HD.is_enabled():
        return {"skipped": True, "reason": "desligado"}
    try:
        if not isinstance(pdf_bytes, (bytes, bytearray)) or not pdf_bytes:
            return {"skipped": True, "reason": "sem bytes"}   # sem PDF → nada a fazer
        meta = HD.build_meta(origem, referencia, tipo, pdf_bytes)
        erros = HD.validate(meta, pdf_bytes)
        if erros:
            print(f"[haven-docs] nao enfileirado: tipo={HDQ._safe(tipo,12)} "
                  f"origem={HDQ._safe(origem,12)} invalido={HDQ._safe(erros[0],80)}", flush=True)
            return {"skipped": True, "reason": "invalido", "erros": erros[:5]}
        q = _open_queue()
        novo = q.enqueue(meta, pdf_bytes)
        return {"enqueued": bool(novo), "event_id": meta["event_id"]}
    except Exception as e:
        # Isolado: uma falha do ramo Haven NUNCA pode quebrar o Drive/planilha.
        print(f"[haven-docs] tee falhou (isolado): {type(e).__name__}", flush=True)
        return {"skipped": True, "reason": "erro", "error": type(e).__name__}


def drain(send_fn=None, max_requests=None, time_budget_s=None, only=None) -> dict:
    """Drena a fila de documentos. No-op se desligado. Nunca levanta.
    `only` (conjunto de event_id) limita a esses IDs — os restantes pendentes ficam
    intactos (usado pelo reenvio manual seletivo)."""
    if not HD.is_enabled():
        return {"skipped": True, "reason": "desligado"}
    try:
        q = _open_queue()
    except Exception as e:
        print(f"[haven-docs] fila indisponivel (isolado): {type(e).__name__}", flush=True)
        return {"skipped": True, "reason": "fila", "error": type(e).__name__}
    kwargs = {}
    if max_requests is not None:
        kwargs["max_requests"] = max_requests
    if time_budget_s is not None:
        kwargs["time_budget_s"] = time_budget_s
    if only is not None:
        kwargs["only"] = only
    try:
        return q.process(send_fn or HD.send_document, **kwargs)
    except Exception as e:
        print(f"[haven-docs] drenagem falhou (isolado): {type(e).__name__}", flush=True)
        return {"error": type(e).__name__}
