"""Testes do envio de PDFs (contrato/seguro/checklist) ao Haven Desk.

Cobre: helpers (sha256/event_id/validação/multipart/classify), transporte
desligado, fila durável com blobs, idempotência, espera pela importação da
reserva, revisão de conflitos, isolamento (Desk indisponível não quebra o Drive),
rejeição de ficheiro inválido/grande, contenção do volume, e ausência de segredos
nos logs. Usa SÓ PDFs fictícios — nunca dados de cliente.
"""
import json
import os

import pytest

import haven_documents as HD
import haven_documents_queue as HDQ
import haven_documents_emitter as HDE

MARKER = b"CONTEUDO-SECRETO-DO-PDF-marker"
PDF = b"%PDF-1.4\n" + MARKER + b"\n%%EOF\n"
PDF2 = b"%PDF-1.4\n" + MARKER + b"-v2\n%%EOF\n"
REF = "900000000000001"


def _qpath(tmp_path):
    return str(tmp_path / "haven_docs_fila.json")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    # Garante estado DESLIGADO por omissão em cada teste.
    for k in ("HAVEN_DOCUMENTS_ENABLED", "HAVEN_DOCUMENTS_URL", "HAVEN_DOCUMENTS_TOKEN",
              "HAVEN_DOCUMENTS_QUEUE_DIR", "RAILWAY_VOLUME_MOUNT_PATH",
              "HAVEN_DOCUMENTS_TEST_URL", "HAVEN_DOCUMENTS_PROD_HOST"):
        monkeypatch.delenv(k, raising=False)


def _enable(monkeypatch, vol_dir):
    """Liga a integração com um 'volume' de testes contido em vol_dir."""
    qdir = os.path.join(str(vol_dir), "q")
    monkeypatch.setenv("HAVEN_DOCUMENTS_ENABLED", "true")
    monkeypatch.setenv("HAVEN_DOCUMENTS_URL", "https://desk.example.test/docs")
    monkeypatch.setenv("HAVEN_DOCUMENTS_TOKEN", "tok_" + "x" * 40)
    monkeypatch.setenv("RAILWAY_VOLUME_MOUNT_PATH", str(vol_dir))
    monkeypatch.setenv("HAVEN_DOCUMENTS_QUEUE_DIR", qdir)
    return qdir


# --- Respostas fictícias do Desk -------------------------------------------

ACEITE = {"http": 200, "response": {"status": "accepted"}, "retry_after": 0}
REPLAYED = {"http": 200, "response": {"replayed": True}, "retry_after": 0}
POR_IMPORTAR = {"http": 202, "response": {"code": "reservation_not_imported"}, "retry_after": 0}
REVISAO = {"http": 409, "response": {"code": "needs_review"}, "retry_after": 0}
INDISPONIVEL = {"http": 503, "response": {}, "retry_after": 0}


# --- Helpers puros ----------------------------------------------------------

def test_sha256_e_event_id_estavel():
    sha = HD.sha256_hex(PDF)
    assert len(sha) == 64
    e1 = HD.make_event_id("yescapa", REF, "contrato", sha)
    e2 = HD.make_event_id("yescapa", REF, "contrato", HD.sha256_hex(PDF))
    assert e1 == e2                                   # mesmo conteúdo → mesmo ID
    assert HD.EVENT_ID_RE.match(e1)


def test_event_id_muda_com_versao_nova():
    e1 = HD.make_event_id("yescapa", REF, "contrato", HD.sha256_hex(PDF))
    e2 = HD.make_event_id("yescapa", REF, "contrato", HD.sha256_hex(PDF2))
    assert e1 != e2                                   # bytes diferentes → ID diferente


def test_validate_ok():
    meta = HD.build_meta("yescapa", REF, "seguro", PDF)
    assert HD.validate(meta, PDF) == []


def test_validate_rejeita_nao_pdf():
    meta = HD.build_meta("yescapa", REF, "contrato", b"<html>nope</html>")
    assert any("não é PDF" in e for e in HD.validate(meta, b"<html>nope</html>"))


def test_validate_rejeita_grande():
    big = b"%PDF" + b"0" * (HD.MAX_PDF_BYTES + 1)
    meta = HD.build_meta("yescapa", REF, "contrato", big)
    assert any("acima do limite" in e for e in HD.validate(meta, big))


def test_validate_rejeita_tipo_origem_e_ref():
    meta = HD.build_meta("fonte_x", "", "boleto", PDF)
    erros = HD.validate(meta, PDF)
    assert any("origem" in e for e in erros)
    assert any("tipo" in e for e in erros)
    assert any("referencia" in e for e in erros)


def test_validate_rejeita_sha_trocado():
    meta = HD.build_meta("yescapa", REF, "contrato", PDF)
    meta["sha256"] = "0" * 64
    assert any("sha256" in e for e in HD.validate(meta, PDF))


def test_build_multipart_tem_campos_e_ficheiro():
    meta = HD.build_meta("yescapa", REF, "contrato", PDF)
    body, ctype = HD.build_multipart(meta, PDF)
    assert ctype.startswith("multipart/form-data; boundary=")
    for name in ("event_id", "origem", "referencia", "tipo", "sha256"):
        assert ('name="%s"' % name).encode() in body
    assert b'name="file"; filename=' in body
    assert b"Content-Type: application/pdf" in body
    assert PDF in body                                 # bytes originais intactos
    assert meta["sha256"].encode() in body


def test_classify_mapeamento():
    assert HD.classify(ACEITE) == "done"
    assert HD.classify(REPLAYED) == "done"
    assert HD.classify({"http": 200, "response": {"code": "duplicate"}}) == "done"
    assert HD.classify(POR_IMPORTAR) == "retry"
    assert HD.classify(REVISAO) == "review"
    assert HD.classify(INDISPONIVEL) == "retry"
    assert HD.classify({"http": 429, "response": {}}) == "retry"
    assert HD.classify({"error_code": "transport_error"}) == "retry"
    assert HD.classify({"http": 401, "response": {}}) == "fatal"
    assert HD.classify({"http": 413, "response": {}}) == "fatal"
    assert HD.classify({"http": 409, "response": {"code": "writer_not_enabled"}}) == "parar"
    assert HD.classify({"skipped": True, "reason": "documento inválido"}) == "fatal"
    assert HD.classify({"skipped": True, "reason": "desligado"}) == "parar"


# --- Transporte desligado ---------------------------------------------------

def test_send_document_desligado_e_noop():
    meta = HD.build_meta("yescapa", REF, "contrato", PDF)
    res = HD.send_document(meta, PDF)
    assert res.get("skipped") and "desligado" in res["reason"]


def test_send_document_multipart_real(monkeypatch):
    """Com a integração ligada, send_document faz POST multipart com os campos e o
    PDF — verificado interceptando urlopen (sem rede)."""
    monkeypatch.setenv("HAVEN_DOCUMENTS_ENABLED", "true")
    monkeypatch.setenv("HAVEN_DOCUMENTS_URL", "https://desk.example.test/docs")
    monkeypatch.setenv("HAVEN_DOCUMENTS_TOKEN", "tok_" + "y" * 40)
    capturado = {}

    class _Resp:
        status = 200
        headers = {}
        def read(self, n=-1):
            return json.dumps({"status": "accepted"}).encode()
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def _fake_urlopen(req, timeout=None):
        capturado["ctype"] = req.get_header("Content-type")
        capturado["auth"] = req.get_header("Authorization")
        capturado["body"] = req.data
        return _Resp()

    monkeypatch.setattr(HD.urllib.request, "urlopen", _fake_urlopen)
    meta = HD.build_meta("yescapa", REF, "checklist", PDF)
    res = HD.send_document(meta, PDF)
    assert res["http"] == 200 and HD.classify(res) == "done"
    assert capturado["ctype"].startswith("multipart/form-data")
    assert capturado["auth"].startswith("Bearer ")
    assert PDF in capturado["body"]
    assert b'name="tipo"' in capturado["body"]


# --- Fila: três tipos na reserva certa --------------------------------------

def test_tres_tipos_na_reserva_certa(tmp_path):
    q = HDQ.HavenDocumentsQueue(_qpath(tmp_path))
    for tipo in ("contrato", "seguro", "checklist"):
        meta = HD.build_meta("yescapa", REF, tipo, PDF)
        assert q.enqueue(meta, PDF) is True
    recebidos = []
    q.process(lambda meta, pdf: recebidos.append((meta, pdf)) or ACEITE)
    assert len(recebidos) == 3
    tipos = {m["tipo"] for m, _ in recebidos}
    assert tipos == {"contrato", "seguro", "checklist"}
    for m, pdf in recebidos:
        assert m["origem"] == "yescapa" and m["referencia"] == REF
        assert m["sha256"] == HD.sha256_hex(PDF) and pdf == PDF     # bytes originais
    assert q.counts().get("done") == 3


# --- Reenvio sem duplicados -------------------------------------------------

def test_reenvio_sem_duplicados(tmp_path):
    q = HDQ.HavenDocumentsQueue(_qpath(tmp_path))
    meta = HD.build_meta("yescapa", REF, "contrato", PDF)
    assert q.enqueue(meta, PDF) is True
    assert q.enqueue(meta, PDF) is False               # mesmo event_id → não duplica
    # Entrega e reabre: um novo pedido com o mesmo conteúdo continua a não duplicar.
    enviados = []
    q.process(lambda m, p: enviados.append(m["event_id"]) or ACEITE)
    assert len(enviados) == 1
    q2 = HDQ.HavenDocumentsQueue(_qpath(tmp_path))
    assert q2.enqueue(meta, PDF) is False              # recibo 'done' ainda dedup


def test_desk_replayed_conta_como_done(tmp_path):
    q = HDQ.HavenDocumentsQueue(_qpath(tmp_path))
    q.enqueue(HD.build_meta("yescapa", REF, "seguro", PDF), PDF)
    q.process(lambda m, p: REPLAYED)                   # Desk já o tinha
    assert q.counts().get("done") == 1


# --- PDF chega antes da reserva ---------------------------------------------

def test_pdf_antes_da_reserva_repete(tmp_path):
    from datetime import timedelta
    q = HDQ.HavenDocumentsQueue(_qpath(tmp_path))
    q.enqueue(HD.build_meta("yescapa", REF, "contrato", PDF), PDF)
    t0 = HDQ._now()                                    # enqueue usa o agora real
    r = q.process(lambda m, p: POR_IMPORTAR, now=t0)   # reserva ainda não importada
    assert r["retry"] == 1 and q.counts().get("pending") == 1
    # Mais tarde (passado o backoff) a reserva já existe → entrega.
    t1 = t0 + timedelta(hours=1)
    enviados = []
    q.process(lambda m, p: enviados.append(1) or ACEITE, now=t1)
    assert len(enviados) == 1 and q.counts().get("done") == 1


# --- Código Tally sem ligação → revisão -------------------------------------

def test_tally_sem_ligacao_vai_para_revisao(tmp_path, capsys):
    q = HDQ.HavenDocumentsQueue(_qpath(tmp_path))
    meta = HD.build_meta("tally_legado", "TALLY-OLD-123", "checklist", PDF)
    q.enqueue(meta, PDF)
    r = q.process(lambda m, p: REVISAO)
    assert r["review"] == 1
    assert q.get(meta["event_id"])["status"] == "review"
    # Não é reenviado sozinho (deixou de estar pending).
    r2 = q.process(lambda m, p: ACEITE)
    assert r2["done"] == 0
    assert "REVIS" in capsys.readouterr().out.upper()
    # requeue() retoma com o MESMO event_id/bytes após resolução humana.
    assert q.requeue(meta["event_id"]) is True
    q.process(lambda m, p: ACEITE)
    assert q.counts().get("done") == 1


# --- Desk indisponível não interrompe o Drive -------------------------------

def test_desk_indisponivel_repete_sem_levantar(tmp_path):
    q = HDQ.HavenDocumentsQueue(_qpath(tmp_path))
    q.enqueue(HD.build_meta("yescapa", REF, "seguro", PDF), PDF)
    def _rebenta(meta, pdf):
        raise RuntimeError("desk down")
    r = q.process(_rebenta)                            # exceção no envio não levanta
    assert r["retry"] == 1 and q.counts().get("pending") == 1


def test_retry_after_respeitado(tmp_path):
    from datetime import timedelta
    q = HDQ.HavenDocumentsQueue(_qpath(tmp_path))
    meta = HD.build_meta("yescapa", REF, "seguro", PDF)
    q.enqueue(meta, PDF)
    t0 = HDQ._now()
    resp = {"http": 503, "response": {}, "retry_after": 600}   # Retry-After = 10 min
    q.process(lambda m, p: resp, now=t0)
    it = q.get(meta["event_id"])
    prox = HDQ.datetime.fromisoformat(it["next_attempt_at"].replace("Z", "+00:00"))
    # Próxima tentativa respeita o Retry-After (>= ~10 min), não só o backoff base.
    assert (prox - t0) >= timedelta(seconds=590)


# --- Reenvio seletivo: só os IDs pedidos, com outros pendentes na fila -------

def test_process_only_toca_so_nos_ids_pedidos(tmp_path):
    q = HDQ.HavenDocumentsQueue(_qpath(tmp_path))
    metas = {}
    for tipo in ("contrato", "seguro", "checklist"):
        m = HD.build_meta("yescapa", REF, tipo, PDF)
        q.enqueue(m, PDF); metas[tipo] = m
    # PDF doutra reserva, já pendente — NÃO pode ser tocado pelo reenvio seletivo.
    outro = HD.build_meta("yescapa", "900000000000002", "contrato", PDF2)
    q.enqueue(outro, PDF2)
    assert q.counts().get("pending") == 4

    enviados = []
    alvo = {metas["seguro"]["event_id"]}
    r = q.process(lambda m, p: enviados.append(m["event_id"]) or ACEITE, only=alvo)
    assert enviados == [metas["seguro"]["event_id"]]   # SÓ o seguro foi enviado
    assert r["done"] == 1 and r["restantes"] == 0      # restantes conta só o alvo
    assert q.counts().get("pending") == 3              # os outros 3 ficam intactos
    assert q.get(outro["event_id"])["status"] == "pending"


def test_drain_only_via_emitter(monkeypatch, tmp_path):
    vol = tmp_path / "vol"
    vol.mkdir()
    _enable(monkeypatch, vol)
    HDE.tee_document("yescapa", REF, "contrato", PDF)
    e2 = HDE.tee_document("yescapa", REF, "seguro", PDF)
    enviados = []
    r = HDE.drain(send_fn=lambda m, p: enviados.append(m["tipo"]) or ACEITE,
                  only={e2["event_id"]})
    assert enviados == ["seguro"] and r["done"] == 1   # contrato fica pendente


def test_tee_isolado_nunca_levanta(monkeypatch, tmp_path):
    vol = tmp_path / "vol"
    vol.mkdir()
    _enable(monkeypatch, vol)
    def _boom():
        raise RuntimeError("fila partida")
    monkeypatch.setattr(HDE, "_open_queue", _boom)
    # Mesmo com a fila a rebentar, o tee devolve e NÃO propaga (Drive intacto).
    res = HDE.tee_document("yescapa", REF, "contrato", PDF)
    assert res.get("skipped") and res.get("reason") == "erro"


# --- Ficheiro inválido / acima do limite rejeitado --------------------------

def test_enqueue_rejeita_invalido(tmp_path):
    q = HDQ.HavenDocumentsQueue(_qpath(tmp_path))
    meta = HD.build_meta("yescapa", REF, "contrato", b"<html>")
    with pytest.raises(ValueError):
        q.enqueue(meta, b"<html>")
    assert q.counts() == {}                            # nada enfileirado
    assert not os.path.exists(q._blob_path(meta["event_id"]))


def test_send_document_invalido_e_fatal(monkeypatch):
    monkeypatch.setenv("HAVEN_DOCUMENTS_ENABLED", "true")
    monkeypatch.setenv("HAVEN_DOCUMENTS_URL", "https://desk.example.test/docs")
    monkeypatch.setenv("HAVEN_DOCUMENTS_TOKEN", "tok_" + "z" * 40)
    meta = HD.build_meta("yescapa", REF, "contrato", b"<html>nope")
    res = HD.send_document(meta, b"<html>nope")
    assert res.get("skipped") and res["reason"] == "documento inválido"
    assert HD.classify(res) == "fatal"


# --- Tee/drain desligados: nenhuma fila em disco ----------------------------

def test_tee_desligado_nao_cria_fila(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    res = HDE.tee_document("yescapa", REF, "contrato", PDF)
    assert res.get("skipped") and res["reason"] == "desligado"
    assert HDE.drain().get("skipped")
    assert not os.path.exists(os.path.join(str(tmp_path), HDQ.DEFAULT_QUEUE_DIR))


def test_tee_ligado_enfileira(monkeypatch, tmp_path):
    vol = tmp_path / "vol"
    vol.mkdir()
    _enable(monkeypatch, vol)
    res = HDE.tee_document("yescapa", REF, "contrato", PDF)
    assert res.get("enqueued") is True
    # Drena com um send_fn fictício (sem rede).
    enviados = []
    r = HDE.drain(send_fn=lambda m, p: enviados.append(m["tipo"]) or ACEITE)
    assert enviados == ["contrato"] and r["done"] == 1


def test_tee_ligado_sem_bytes_nao_enfileira(monkeypatch, tmp_path):
    vol = tmp_path / "vol"
    vol.mkdir()
    _enable(monkeypatch, vol)
    res = HDE.tee_document("yescapa", REF, "contrato", b"")   # origem sem PDF
    assert res.get("skipped") and res["reason"] == "sem bytes"


# --- Contenção do volume ----------------------------------------------------

def test_queue_dir_exige_volume_quando_ligado(monkeypatch, tmp_path):
    monkeypatch.setenv("HAVEN_DOCUMENTS_ENABLED", "true")
    monkeypatch.setenv("HAVEN_DOCUMENTS_QUEUE_DIR", str(tmp_path / "fora"))
    # Sem RAILWAY_VOLUME_MOUNT_PATH → recusa.
    with pytest.raises(RuntimeError):
        HDQ.queue_dir()
    # Com volume mas dir FORA dele → recusa.
    monkeypatch.setenv("RAILWAY_VOLUME_MOUNT_PATH", str(tmp_path / "vol"))
    (tmp_path / "vol").mkdir()
    with pytest.raises(RuntimeError):
        HDQ.queue_dir()
    # Dir DENTRO do volume → aceite.
    inside = str(tmp_path / "vol" / "q")
    monkeypatch.setenv("HAVEN_DOCUMENTS_QUEUE_DIR", inside)
    assert HDQ.queue_dir() == inside


def test_queue_dir_desligado_default():
    assert HDQ.queue_dir() == HDQ.DEFAULT_QUEUE_DIR    # sem env → default local


# --- Sem segredos nos logs --------------------------------------------------

def test_sem_segredos_nos_logs(tmp_path, capsys):
    q = HDQ.HavenDocumentsQueue(_qpath(tmp_path))
    q.enqueue(HD.build_meta("yescapa", REF, "contrato", PDF), PDF)
    q.process(lambda m, p: INDISPONIVEL)               # gera uma linha de log
    out = capsys.readouterr().out
    assert MARKER.decode() not in out                  # nunca os bytes do PDF
    assert "900000000000001" not in out                # nunca a referência da reserva


# --- Concorrência: lost update entre duas instâncias (bug reportado) --------

def test_duas_instancias_nao_perdem_registo(tmp_path):
    """Reproduz o bug: duas instâncias abrem o MESMO índice (vazio), uma enfileira
    o contrato e a outra o seguro. Com o lock + releitura, nenhum se perde."""
    p = _qpath(tmp_path)
    q1 = HDQ.HavenDocumentsQueue(p)
    q2 = HDQ.HavenDocumentsQueue(p)                    # abriu antes de q1 gravar
    q1.enqueue(HD.build_meta("yescapa", REF, "contrato", PDF), PDF)
    q2.enqueue(HD.build_meta("yescapa", REF, "seguro", PDF), PDF)

    q3 = HDQ.HavenDocumentsQueue(p)                    # reabre do disco
    assert {it["tipo"] for it in q3._items} == {"contrato", "seguro"}
    for tipo in ("contrato", "seguro"):
        eid = HD.make_event_id("yescapa", REF, tipo, HD.sha256_hex(PDF))
        assert os.path.exists(q3._blob_path(eid))      # ambos os PDFs em disco


def test_enqueue_concorrente_threads(tmp_path):
    import threading
    p = _qpath(tmp_path)
    N = 12
    barrier = threading.Barrier(N)
    erros = []

    def worker(i):
        try:
            q = HDQ.HavenDocumentsQueue(p)             # instância própria por thread
            meta = HD.build_meta("yescapa", f"90000000{i:04d}", "contrato", PDF)
            barrier.wait()                             # arrancam todas juntas
            q.enqueue(meta, PDF)
        except Exception as e:                         # pragma: no cover
            erros.append(repr(e))

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(N)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert erros == []
    q = HDQ.HavenDocumentsQueue(p)
    assert len(q._items) == N                          # nenhum lost update
    assert len({it["event_id"] for it in q._items}) == N


def test_reenvio_seletivo_durante_rotina_automatica(tmp_path):
    """Reenvio manual (só seguro) a correr ao mesmo tempo que a rotina automática
    (toda a fila). Cada documento é entregue EXATAMENTE uma vez e nada se perde."""
    import threading
    p = _qpath(tmp_path)
    setup = HDQ.HavenDocumentsQueue(p)
    m_c = HD.build_meta("yescapa", REF, "contrato", PDF)
    m_s = HD.build_meta("yescapa", REF, "seguro", PDF)
    setup.enqueue(m_c, PDF)
    setup.enqueue(m_s, PDF)

    enviados = []
    slock = threading.Lock()

    def send_fn(meta, pdf):
        with slock:
            enviados.append(meta["event_id"])
        return ACEITE

    barrier = threading.Barrier(2)

    def auto():
        HDQ.HavenDocumentsQueue(p); barrier.wait()
        HDQ.HavenDocumentsQueue(p).process(send_fn)

    def manual():
        HDQ.HavenDocumentsQueue(p); barrier.wait()
        HDQ.HavenDocumentsQueue(p).process(send_fn, only={m_s["event_id"]})

    ta = threading.Thread(target=auto)
    tm = threading.Thread(target=manual)
    ta.start(); tm.start(); ta.join(); tm.join()

    assert len(enviados) == len(set(enviados))                 # sem entrega duplicada
    assert set(enviados) == {m_c["event_id"], m_s["event_id"]}  # ambos entregues
    q = HDQ.HavenDocumentsQueue(p)
    assert q.counts().get("done") == 2                         # nenhum registo perdido


def test_confirmacao_gravada_antes_de_remover_pdf(tmp_path, monkeypatch):
    q = HDQ.HavenDocumentsQueue(_qpath(tmp_path))
    meta = HD.build_meta("yescapa", REF, "contrato", PDF)
    q.enqueue(meta, PDF)
    # Mesmo que a remoção do blob não aconteça, a confirmação 'done' já foi gravada.
    monkeypatch.setattr(q, "_remove_blob", lambda eid: None)
    q.process(lambda m, p: ACEITE)
    reaberta = HDQ.HavenDocumentsQueue(_qpath(tmp_path))
    rec = reaberta.get(meta["event_id"])
    assert rec and rec["status"] == "done"             # persistido independente do blob


# --- Fila corrompida: quarentena sem perder evidência -----------------------

def test_fila_corrompida_vai_para_quarentena(tmp_path):
    p = _qpath(tmp_path)
    with open(p, "w", encoding="utf-8") as f:
        f.write("{ isto não é json válido")
    q = HDQ.HavenDocumentsQueue(p)
    assert q._items == [] and q.corrupt_quarantined     # começou nova, guardou a evidência
    assert os.path.exists(q.corrupt_quarantined)


# --- Endpoint, HTTPS e regra de origem --------------------------------------

def test_resolve_url_base_ou_completo(monkeypatch):
    monkeypatch.setenv("HAVEN_DOCUMENTS_URL", "https://desk.example.test")
    assert HD.resolve_url() == "https://desk.example.test/api/public/yescapa/documents"
    monkeypatch.setenv("HAVEN_DOCUMENTS_URL", "https://desk.example.test/")
    assert HD.resolve_url() == "https://desk.example.test/api/public/yescapa/documents"
    # URL já completo não duplica o caminho
    monkeypatch.setenv("HAVEN_DOCUMENTS_URL", "https://desk.example.test/api/public/yescapa/documents")
    assert HD.resolve_url() == "https://desk.example.test/api/public/yescapa/documents"


def test_send_rejeita_url_nao_https(monkeypatch):
    monkeypatch.setenv("HAVEN_DOCUMENTS_ENABLED", "true")
    monkeypatch.setenv("HAVEN_DOCUMENTS_URL", "http://desk.example.test")   # sem S
    monkeypatch.setenv("HAVEN_DOCUMENTS_TOKEN", "tok_" + "x" * 40)
    meta = HD.build_meta("yescapa", REF, "contrato", PDF)
    res = HD.send_document(meta, PDF)
    assert res.get("skipped") and "HTTPS" in res["reason"]
    assert HD.classify(res) == "parar"


def test_validate_tally_legado_so_checklist():
    # contrato/seguro com origem tally_legado → inválido
    m = HD.build_meta("tally_legado", "T-1", "contrato", PDF)
    assert any("tally_legado" in e for e in HD.validate(m, PDF))
    # checklist com tally_legado → válido
    m2 = HD.build_meta("tally_legado", "T-1", "checklist", PDF)
    assert HD.validate(m2, PDF) == []
    # contrato exige origem yescapa (outra origem é barrada antes mesmo da regra)
    m3 = HD.build_meta("yescapa", REF, "contrato", PDF)
    assert HD.validate(m3, PDF) == []


# --- Independência Drive <-> Desk (item 1) ----------------------------------

def test_deliver_document_independente_do_drive(monkeypatch):
    import drive_archiver as DA
    chamadas = []
    monkeypatch.setattr(DA, "_tee_haven_document", lambda ref, fn, b: chamadas.append((ref, fn, b)))
    # 1) Drive OK → devolve url e o Desk também é chamado
    monkeypatch.setattr(DA, "upload_pdf", lambda drive, b, name, fid: "FID1")
    monkeypatch.setattr(DA, "file_url", lambda fid: "url://" + fid)
    url, ok = DA.deliver_document(object(), "folder", "Contrato.pdf", PDF, REF)
    assert ok is True and url == "url://FID1"
    assert chamadas[-1] == (REF, "Contrato.pdf", PDF)
    # 2) Drive FALHA → Desk continua a ser chamado (envio não depende do Drive)
    def _boom(*a, **k):
        raise RuntimeError("drive down")
    monkeypatch.setattr(DA, "upload_pdf", _boom)
    url2, ok2 = DA.deliver_document(object(), "folder", "Seguro.pdf", PDF, REF)
    assert ok2 is False and url2 is None
    assert chamadas[-1] == (REF, "Seguro.pdf", PDF)         # enfileirado na mesma


def test_deliver_document_falha_desk_nao_bloqueia_drive(monkeypatch):
    import drive_archiver as DA
    monkeypatch.setattr(DA, "upload_pdf", lambda drive, b, name, fid: "FID2")
    monkeypatch.setattr(DA, "file_url", lambda fid: "url://" + fid)
    def _boom(*a, **k):
        raise RuntimeError("desk down")
    monkeypatch.setattr(DA, "_tee_haven_document", _boom)
    url, ok = DA.deliver_document(object(), "folder", "Contrato.pdf", PDF, REF)
    assert ok is True and url == "url://FID2"               # Drive intacto apesar do Desk


# --- Ferramenta de reenvio manual (item 4) ----------------------------------

def test_resend_parse_ids_dedup():
    import haven_docs_resend as RS
    assert RS.parse_ids("900000000001, 900000000002;900000000001,, 900000000003") == \
        ["900000000001", "900000000002", "900000000003"]


def test_resend_validate_args():
    import haven_docs_resend as RS
    assert any("sem reenvio em massa" in e for e in RS.validate_args([], ["contrato"], "yescapa"))
    assert RS.validate_args(["1"] * (RS.MAX_IDS + 1), ["checklist"], "yescapa")
    assert any("tally_legado" in e for e in RS.validate_args(["1"], ["contrato"], "tally_legado"))
    assert RS.validate_args(["900000000001"], ["checklist"], "tally_legado") == []
    assert RS.validate_args(["900000000001"], ["contrato", "seguro"], "yescapa") == []


def test_resend_folder_id():
    import haven_docs_resend as RS
    assert RS._folder_id("https://drive.google.com/drive/folders/ABC_123-xyz") == "ABC_123-xyz"
    assert RS._folder_id("") is None


def test_resend_build_plan_nao_expoe_bytes():
    import haven_docs_resend as RS
    p = RS.build_plan(REF, "contrato", "yescapa", PDF)
    assert p["erros"] == [] and p["size"] == len(PDF)
    assert p["sha256_12"] == HD.sha256_hex(PDF)[:12]
    assert MARKER.decode() not in str(p)                    # plano não contém os bytes


# --- Harness e2e (ponta-a-ponta) --------------------------------------------

def test_e2e_pdf_ficticio_valido_e_estavel():
    import haven_docs_e2e as E2E
    a = E2E.fake_pdf("900000000001", "contrato")
    assert a.startswith(b"%PDF") and b"ficticio" in a       # PDF válido e rotulado
    assert HD.validate(HD.build_meta("yescapa", "900000000001", "contrato", a), a) == []
    # Determinístico: mesmos bytes => mesmo event_id (repetição não duplica).
    plano1 = E2E.build_plan("900000000001", ["contrato", "seguro", "checklist"], "yescapa")
    plano2 = E2E.build_plan("900000000001", ["contrato", "seguro", "checklist"], "yescapa")
    assert [m["event_id"] for m, _ in plano1] == [m["event_id"] for m, _ in plano2]
    assert len({m["event_id"] for m, _ in plano1}) == 3     # 3 tipos => 3 event_id distintos


def test_e2e_dry_run_por_omissao_nao_envia(monkeypatch, capsys):
    import haven_docs_e2e as E2E
    chamou = {"tee": 0}
    import haven_documents_emitter as HDE
    monkeypatch.setattr(HDE, "tee_document", lambda *a, **k: chamou.__setitem__("tee", chamou["tee"] + 1))
    rc = E2E.main(["--ref", "900000000001"])                # sem --send
    assert rc == 0 and chamou["tee"] == 0                   # dry-run não enfileira nada
    assert "SIMULA" in capsys.readouterr().out.upper()


def test_e2e_ref_yescapa_tem_de_ser_numerica():
    import haven_docs_e2e as E2E
    assert E2E.main(["--ref", "E2E-SEM-RESERVA-0001"]) == 2  # não numérica (recetor recusa)
    assert E2E.main(["--ref", "12"]) == 2                    # curta demais (<4)
    assert E2E.main(["--ref", "1234"]) == 0                  # numérica 4 dígitos (dry-run ok)
    assert E2E.main(["--ref", "ref com espaços/##"]) == 2


def test_e2e_send_desligado_recusa(monkeypatch):
    import haven_docs_e2e as E2E
    # Sem origem de teste → recusa (antes mesmo do gate de ativação).
    assert E2E.main(["--send", "--ref", "900000000001"]) == 3


def test_e2e_recusa_dominio_producao(monkeypatch):
    import haven_docs_e2e as E2E
    monkeypatch.setenv("HAVEN_DOCUMENTS_ENABLED", "true")
    monkeypatch.setenv("HAVEN_DOCUMENTS_TOKEN", "tok_" + "x" * 40)
    monkeypatch.setenv("HAVEN_DOCUMENTS_TEST_URL",
                       "https://haven-nordis.workspace-de-5837.chatgpt.site")
    assert E2E.main(["--send", "--ref", "900000000001"]) == 3   # domínio de produção recusado


def test_e2e_variante_muda_event_id():
    import haven_docs_e2e as E2E
    a = E2E.build_plan("900000000001", ["contrato"], "yescapa", variante="")
    b = E2E.build_plan("900000000001", ["contrato"], "yescapa", variante="v2")
    assert a[0][0]["event_id"] != b[0][0]["event_id"]       # bytes novos => versão distinguível
    c = E2E.build_plan("900000000001", ["contrato"], "yescapa", variante="v2")
    assert b[0][0]["event_id"] == c[0][0]["event_id"]       # mesma variante => mesmo id


def test_e2e_dump_pdf_escreve_sem_dados_cliente(tmp_path):
    import haven_docs_e2e as E2E
    rc = E2E.main(["--ref", "900000000001", "--dump-pdf", str(tmp_path)])
    assert rc == 0
    ficheiros = sorted(p.name for p in tmp_path.glob("*.pdf"))
    assert ficheiros == ["checklist-900000000001.pdf", "contrato-900000000001.pdf",
                         "seguro-900000000001.pdf"]
    for p in tmp_path.glob("*.pdf"):
        assert p.read_bytes().startswith(b"%PDF")
