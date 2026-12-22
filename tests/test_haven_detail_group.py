"""Lista e ficha da Yescapa discordam do grupo da reserva (17/12/2026): a reserva
segue no grupo da ficha, contada uma só vez, e só entre grupos não arquivados."""
import haven_emitter as HE
import haven_sync as HS


class _Y:
    pass


def _mk(meta_ficha="waiting", estado_ficha="ACCEPTED", meta_lista="todo", estado_lista="ACCEPTED"):
    y = _Y()
    y._api_counts = {k: 0 for k in HS.BY_STATE_KEYS}
    y._api_counts["confirmed"] = 1
    y._api_counts[meta_lista if meta_lista != "archived" else f"archived/{estado_lista}"] += 1
    y._intercepted = {1: {"id": 1, "meta_state": "confirmed", "state": "TO_COME"},
                      2: {"id": 2, "meta_state": meta_lista, "state": estado_lista}}
    y._seen_by_key = {}
    y.archived_api_total = y._api_counts.get("archived/TO_COME", 0)
    y.detail_failures = 0
    rows = [{h: "" for h in HS.HEADERS} for _ in range(2)]
    rows[0].update({"ID": 1, "Estado": "TO_COME", "Estado Meta": "confirmed"})
    rows[1].update({"ID": 2, "Estado": estado_ficha, "Estado Meta": meta_ficha})
    return y, rows


def test_grupo_da_ficha_prevalece_e_captura_segue():
    y, rows = _mk()
    env, erros = HE.build_capture_envelope(y, rows, "2026-12-18T12:00:00Z", "a"*32)
    assert erros == [] and env is not None
    by = env["extraction"]["by_state"]
    assert by["waiting"] == {"api_total": 1, "captured": 1}
    assert by["todo"] == {"api_total": 0, "captured": 0}
    assert env["extraction"]["complete"] is True


def test_sem_correcao_ficava_bloqueada():
    y, rows = _mk()
    cap = {k: HE._captured(y, k) for k in HS.BY_STATE_KEYS}
    env = HS.build_envelope(rows, dict(y._api_counts), cap, y.archived_api_total,
                            "2026-12-18T12:00:00Z", "e1", detail_ok=True, pagination_ok=True)
    assert any("distribuição da matriz no grupo waiting" in e for e in HS.validate_envelope(env))


def test_grupos_iguais_nao_mexe():
    y, rows = _mk(meta_ficha="todo")
    api, cap = HE._reconcile_detail_group(y, rows, dict(y._api_counts),
                                          {k: HE._captured(y, k) for k in HS.BY_STATE_KEYS})
    assert api == y._api_counts and cap["todo"] == 1


def test_arquivada_nunca_mexe():
    y, rows = _mk(meta_lista="archived", estado_lista="TO_COME", meta_ficha="confirmed",
                  estado_ficha="TO_COME")
    env, erros = HE.build_capture_envelope(y, rows, "2026-12-18T12:00:00Z", "a"*32)
    assert env is None and erros


def test_lista_incompleta_nao_mexe():
    y, rows = _mk()
    y._api_counts["todo"] = 2          # lista anunciava 2, só 1 capturada
    api, cap = HE._reconcile_detail_group(y, rows, dict(y._api_counts),
                                          {k: HE._captured(y, k) for k in HS.BY_STATE_KEYS})
    assert api["todo"] == 2 and cap["waiting"] == 0


def test_estado_desconhecido_na_ficha_nao_mexe():
    y, rows = _mk(meta_ficha="estranho")
    api, cap = HE._reconcile_detail_group(y, rows, dict(y._api_counts),
                                          {k: HE._captured(y, k) for k in HS.BY_STATE_KEYS})
    assert api == y._api_counts and cap["todo"] == 1
