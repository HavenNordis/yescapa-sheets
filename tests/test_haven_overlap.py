"""Reserva listada pela Yescapa em duas listas (28/11/2026): conta uma só vez,
e só com prova de que toda a lista foi vista e capturada."""
import haven_emitter as HE
import haven_sync as HS


class _Y:
    pass


def _mk(seen_conf, estado_2="TO_COME"):
    y = _Y()
    y._api_counts = {k: 0 for k in HS.BY_STATE_KEYS}
    y._api_counts["confirmed"] = 2
    y._api_counts["archived/TO_COME"] = 1
    y._intercepted = {1: {"meta_state": "confirmed", "state": "X"},
                      2: {"meta_state": "archived", "state": estado_2}}
    y._seen_by_key = {"confirmed": seen_conf, "archived/TO_COME": {2}}
    y.archived_api_total = 1
    y.detail_failures = 0
    return y


def _run(y):
    cap = {k: HE._captured(y, k) for k in HS.BY_STATE_KEYS}
    return HE._reconcile_overlap(y, y._api_counts, cap)


def test_repetida_noutra_lista_conta_uma_vez():
    assert _run(_mk({1, 2}))["confirmed"] == 1


def test_lista_nao_vista_por_inteiro_nao_ajusta():
    assert _run(_mk({1}))["confirmed"] == 2


def test_vista_mas_nao_capturada_nao_ajusta():
    assert _run(_mk({1, 3}))["confirmed"] == 2


def test_estado_nao_coberto_nao_ajusta():
    assert _run(_mk({1, 2}, estado_2="ESTRANHO"))["confirmed"] == 2


def test_sem_registo_de_listas_nao_ajusta():
    y = _mk({1, 2})
    del y._seen_by_key
    assert _run(y)["confirmed"] == 2
