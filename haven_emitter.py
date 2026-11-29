"""
haven_emitter.py — Orquestração da entrega independente ao Haven. v2 (revisão).

ESTADO: PREPARADO E DESLIGADO. Não toca nas planilhas e não envia sem ativação.

Item 4 da revisão — três resultados SEPARADOS e independentes:
  (a) captura nova VÁLIDA → enfileirada;
  (b) fluxo original das planilhas (fica no yescapa_sheets.py, inalterado);
  (c) drenagem LIMITADA da fila (reenvio de pendentes antigos).
`delivery_cycle` cobre (a) e (c): drena SEMPRE as pendentes (recuperação não
depende da captura atual nem das planilhas) e só enfileira a nova se for válida.
Nunca levanta → uma falha deste ramo não impede as planilhas nem a recuperação.

Prova positiva da extração (item 2): usa os counts CRUS da captura (chave em
falta = count não recebido → incompleto) e o sinal detail_ok (todos os detalhes
necessários obtidos). Incompleto/ inválido → não enfileira a nova, mas drena as
antigas válidas na mesma.
"""
import os
import uuid

import haven_sync as HS
import haven_queue as HQ


def _captured(yp, key: str) -> int:
    meta, state = (key.split("/", 1) + [None])[:2] if "/" in key else (key, None)
    intercepted = getattr(yp, "_intercepted", {}) or {}
    return sum(1 for b in intercepted.values()
               if b.get("meta_state") == meta and (state is None or b.get("state") == state))


def _reconcile_overlap(yp, api_totals: dict, captured: dict) -> dict:
    """A Yescapa pode listar a mesma reserva em duas listas (visto a 28/11/2026:
    uma reserva na lista `confirmed` cujo estado próprio é archived/TO_COME).
    Cada reserva segue uma só vez, no grupo do seu estado próprio; a contagem da
    lista não-arquivada desce pelo nº de repetidas, e SÓ com prova positiva:
    todas as reservas anunciadas nessa lista foram vistas e todas as que faltam
    ao grupo estão capturadas noutro grupo coberto. Os grupos arquivados nunca
    são ajustados (o total independente de arquivadas continua a valer)."""
    out = dict(api_totals)
    try:
        seen = getattr(yp, "_seen_by_key", {}) or {}
        inter = getattr(yp, "_intercepted", {}) or {}
        for k in ("confirmed", "waiting", "todo"):
            total = out.get(k)
            if not isinstance(total, int) or total <= captured.get(k, 0):
                continue
            vistas = seen.get(k) or set()
            if len(vistas) != total or any(bid not in inter for bid in vistas):
                continue
            noutro = [HS._row_group(str(inter[b].get("state")), str(inter[b].get("meta_state")))
                      for b in vistas]
            noutro = [g for g in noutro if g != k]
            if any(g is None for g in noutro) or len(noutro) != total - captured.get(k, 0):
                continue
            out[k] = captured[k]
            print(f"[haven] {len(noutro)} reserva(s) da lista {k} com estado próprio "
                  f"{','.join(sorted(set(noutro)))}: contada(s) uma só vez", flush=True)
    except Exception:
        return dict(api_totals)
    return out


def build_capture_envelope(yp, yescapa_only, snapshot_at, event_id=None):
    """Devolve (envelope, erros). envelope=None se incompleto/ inválido.
    - api_totals CRUS (getattr _api_counts) — chave em falta = não recebido.
    - captured recontado do _intercepted (dedup por id).
    - detail_ok = nenhum detalhe necessário falhou (yp.detail_failures == 0).
    """
    try:
        api_totals = dict(getattr(yp, "_api_counts", {}) or {})   # CRU (pode faltar chaves)
        captured = {k: _captured(yp, k) for k in HS.BY_STATE_KEYS}
        api_totals = _reconcile_overlap(yp, api_totals, captured)
        archived = getattr(yp, "archived_api_total", None)
        detail_ok = (getattr(yp, "detail_failures", 0) == 0)
        paginacao_ok = all(api_totals.get(k) == captured[k]
                           for k in HS.BY_STATE_KEYS if k in api_totals)
        env = HS.build_envelope(
            yescapa_only or [], api_totals, captured, archived, snapshot_at,
            event_id or uuid.uuid4().hex, detail_ok=detail_ok, pagination_ok=paginacao_ok,
        )
        erros = HS.validate_envelope(env)
    except Exception as ex:
        # Isolar: uma captura malformada NUNCA pode impedir a drenagem de pendentes.
        return None, [f"erro ao construir captura: {type(ex).__name__}"]
    if erros or not env["extraction"]["complete"]:
        return None, (erros or ["extração incompleta"])
    return env, []


def capture_diagnosis(yp, erros=None) -> str:
    """Motivo, numa linha, de a captura não seguir para o Haven. Só contagens e
    nomes de estados: nunca ids, nomes de clientes ou conteúdo de reservas.
    Nunca levanta."""
    try:
        api_totals = dict(getattr(yp, "_api_counts", {}) or {})
        partes = []
        falhas = getattr(yp, "detail_failures", 0)
        if falhas:
            partes.append(f"detalhes falhados={int(falhas)}")
        em_falta = [k for k in HS.BY_STATE_KEYS if k not in api_totals]
        if em_falta:
            partes.append("contagens em falta=" + ",".join(em_falta))
        for k in HS.BY_STATE_KEYS:
            if k in api_totals:
                cap = _captured(yp, k)
                if api_totals[k] != cap:
                    txt = f"{k}: api={api_totals[k]} capturadas={cap}"
                    vistas = (getattr(yp, "_seen_by_key", {}) or {}).get(k)
                    if vistas is not None:
                        inter = getattr(yp, "_intercepted", {}) or {}
                        fora = {}
                        for bid in vistas:
                            b = inter.get(bid) or {}
                            g = HS._row_group(str(b.get("state")), str(b.get("meta_state")))
                            if g != k:
                                nome = g or f"{b.get('meta_state')}/{b.get('state')}"
                                fora[nome] = fora.get(nome, 0) + 1
                        txt += f" vistas na lista={len(vistas)}"
                        if fora:
                            txt += " guardadas noutro estado=" + ",".join(
                                f"{HQ._safe(n, 40)}:{c}" for n, c in sorted(fora.items()))
                    partes.append(txt)
        arq = getattr(yp, "archived_api_total", None)
        soma = sum(api_totals.get(k, 0) or 0 for k in HS.ARCHIVED_KEYS)
        if arq is None:
            partes.append("total de arquivadas não recebido")
        elif arq != soma:
            partes.append(f"arquivadas: total={arq} soma dos subgrupos={soma}")
        unicas = len(getattr(yp, "_intercepted", {}) or {})
        partes.append(f"reservas únicas={unicas} soma das contagens="
                      f"{sum(v for v in api_totals.values() if isinstance(v, int))}")
        if erros and len(partes) == 1:
            partes.append("validação: " + HQ._safe(erros[0], 100))
        return " | ".join(partes)
    except Exception as ex:
        return f"diagnóstico indisponível ({type(ex).__name__})"


def delivery_cycle(queue, send_fn, new_env=None, max_requests=None, time_budget_s=None):
    """(a) enfileira a captura nova SE válida; (c) drena pendentes (limitado).
    Independente das planilhas e da validade da captura. Nunca levanta."""
    resumo = {"enqueued": False}
    try:
        if new_env is not None:
            resumo["enqueued"] = queue.enqueue(new_env)
    except Exception as e:
        resumo["enqueue_error"] = type(e).__name__
    try:
        kwargs = {}
        if max_requests is not None:
            kwargs["max_requests"] = max_requests
        if time_budget_s is not None:
            kwargs["time_budget_s"] = time_budget_s
        resumo["drain"] = queue.process(send_fn, **kwargs)
    except Exception as e:
        resumo["drain_error"] = type(e).__name__
    return resumo
