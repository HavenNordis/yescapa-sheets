"""Comparação folha × Desk do arquivo de documentos (modo só leitura)."""

import io
import json
import os
import sys
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import docs_desk_compare as C  # noqa: E402

SHA_A = "a" * 64
SHA_B = "b" * 64


def reserva(ref, meta="confirmed", estado="CONFIRMED"):
    return {"ID": ref, "Estado Meta": meta, "Estado": estado, "Hóspede Nome": "X"}


def docs(ref, estado="arquivado", contrato="", seguro="", fatura=""):
    return {"booking_id": ref, "estado": estado, "contrato": contrato,
            "seguro": seguro, "fatura": fatura}


def check(sid, ref, estado="gerado:v5", pdf=""):
    return {"tally_submission_id": sid, "booking_id": ref, "estado": estado, "pdf_drive": pdf}


def item(ref, found=True, status="confirmed", linked=None, documents=()):
    return {"ref": ref, "found": found, "status": status, "active": status == "confirmed",
            "linked": linked, "documents": list(documents)}


def doc(kind, sha=SHA_A, issue=None):
    return {"kind": kind, "checksum": sha, "issue": issue}


def by(rows, tipo):
    return next(r for r in rows if r["tipo"] == tipo)


class ImportadaLigadaADireta(unittest.TestCase):
    """#3825132 (Yescapa) ligada à HN-2026-0003 no Desk."""

    def setUp(self):
        self.view = C.sheet_view(
            [reserva("3825132")],
            [docs("3825132", contrato="https://d/c", seguro="https://d/s", fatura="https://d/f")],
            [check("t1", "3825132", pdf="https://d/k")],
        )
        self.desk = {"3825132": item("3825132", linked={"booking_code": "HN-2026-0003"},
                                     documents=[doc("Contrato"), doc("Seguro"), doc("Checklist")])}

    def test_contrato_seguro_checklist_iguais_e_ligacao_visivel(self):
        rows = C.compare(self.view, self.desk)
        for tipo in ("Contrato", "Seguro", "Checklist"):
            r = by(rows, tipo)
            self.assertTrue(r["igual"], r)
            self.assertEqual(r["ligacao"], "HN-2026-0003")

    def test_uma_so_reserva_sem_duplicar_pela_direta(self):
        rows = C.compare(self.view, self.desk)
        self.assertEqual({r["ref"] for r in rows}, {"3825132"})
        self.assertEqual(len([r for r in rows if r["tipo"] == "Contrato"]), 1)

    def test_fatura_diverge_porque_o_desk_nao_a_guarda(self):
        r = by(C.compare(self.view, self.desk), "Fatura")
        self.assertFalse(r["igual"])
        self.assertEqual((r["folha"], r["desk"]), ("ja_arquivado", "nao_suportado"))
        self.assertIn("não guarda 'Fatura'", r["causa"])

    def test_documento_na_folha_sem_copia_no_desk(self):
        desk = {"3825132": item("3825132", linked={"booking_code": "HN-2026-0003"})}
        r = by(C.compare(self.view, desk), "Contrato")
        self.assertEqual((r["folha"], r["desk"]), ("ja_arquivado", "anexar"))
        self.assertIn("sem cópia no Desk", r["causa"])

    def test_copia_com_problema_nao_conta_como_guardada(self):
        desk = {"3825132": item("3825132", documents=[doc("Contrato", issue="permission")])}
        self.assertEqual(by(C.compare(self.view, desk), "Contrato")["desk"], "anexar")


class Cancelada(unittest.TestCase):
    def setUp(self):
        self.view = C.sheet_view([reserva("3800001", meta="archived", estado="CANCELLED_GUEST")], [], [])

    def test_cancelada_nos_dois_lados_ninguem_anexa(self):
        rows = C.compare(self.view, {"3800001": item("3800001", status="cancelled")})
        self.assertTrue(all(r["igual"] for r in rows), rows)
        self.assertEqual({r["folha"] for r in rows}, {"nao_arquivar"})

    def test_cancelada_preserva_documentos_ja_guardados(self):
        desk = {"3800001": item("3800001", status="cancelled", documents=[doc("Contrato")])}
        self.assertEqual(C.desk_action(desk["3800001"], "Contrato"), "ja_arquivado")
        self.assertEqual(C.desk_action(desk["3800001"], "Seguro"), "nao_arquivar")

    def test_estado_diferente_e_apontado(self):
        r = by(C.compare(self.view, {"3800001": item("3800001")}), "Contrato")
        self.assertFalse(r["igual"])
        self.assertIn("estado diferente", r["causa"])


class ChecklistReferenciaSolta(unittest.TestCase):
    def setUp(self):
        self.view = C.sheet_view([], [], [check("t9", "3899999", estado="sem_reserva")])

    def test_ninguem_anexa_a_referencia_desconhecida(self):
        rows = C.compare(self.view, {})
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["folha"], r["desk"], r["igual"]), ("rever_ref", "reserva_ausente", True))

    def test_desk_liga_o_que_a_folha_nao_liga(self):
        r = C.compare(self.view, {"3899999": item("3899999", linked={"booking_code": "HN-2026-0009"})})[0]
        self.assertFalse(r["igual"])
        self.assertIn("o Desk liga-a", r["causa"])


class Reprocessamento(unittest.TestCase):
    def test_mesmo_documento_nao_volta_a_ser_anexado(self):
        pdf = b"%PDF-1.4 contrato"
        it = item("1", documents=[doc("Contrato", sha=C.checksum(pdf))])
        self.assertEqual(C.reprocess_decision(it, "Contrato", pdf), "ja_arquivado")
        self.assertEqual(C.reprocess_decision(it, "Contrato", pdf), "ja_arquivado")

    def test_conteudo_novo_e_nova_versao_nao_substituicao(self):
        it = item("1", documents=[doc("Contrato", sha=SHA_B)])
        self.assertEqual(C.reprocess_decision(it, "Contrato", b"%PDF outro"), "nova_versao")

    def test_primeira_vez_anexa(self):
        self.assertEqual(C.reprocess_decision(item("1"), "Contrato", b"%PDF"), "anexar")


class SemLeituraDoDesk(unittest.TestCase):
    def test_tudo_marcado_sem_leitura_com_causa(self):
        view = C.sheet_view([reserva("1")], [docs("1", contrato="x")], [])
        rows = C.compare(view, None)
        self.assertTrue(rows)
        self.assertTrue(all(r["desk"] == "sem_leitura" and not r["igual"] for r in rows))
        self.assertIn("por publicar", rows[0]["causa"])

    def test_desistiu_e_reserva_direta(self):
        view = C.sheet_view([reserva("2"), reserva("HN-2026-0003")],
                            [docs("2", estado="incompleto_checkin")], [])
        self.assertEqual(C.sheet_action(view["2"], "Contrato"), "desistiu")
        self.assertEqual(C.sheet_action(view["HN-2026-0003"], "Contrato"), "nao_aplicavel")


class FakeWS:
    def __init__(self, records):
        self.records = records

    def get_all_records(self, **_):
        return self.records

    def __getattr__(self, name):  # qualquer escrita falha o teste
        raise AssertionError(f"escrita proibida: {name}")


class FakeSS:
    def __init__(self, tabs):
        self.tabs = tabs

    def worksheet(self, name):
        return FakeWS(self.tabs[name])


class Execucao(unittest.TestCase):
    TABS = {"Reservas": [reserva("3825132")],
            "Documentos": [docs("3825132", contrato="c", seguro="s", fatura="f")],
            "Checklists": []}

    def test_desligado_nao_le_nada(self):
        with mock.patch.dict(os.environ, {"DOCS_DESK_COMPARE": ""}):
            self.assertEqual(C.run(FakeSS({})), {"skipped": True})

    def test_ligado_so_le_a_folha_e_nunca_escreve(self):
        env = {"DOCS_DESK_COMPARE": "true", "DOCS_DESK_READ_URL": "", "DOCS_DESK_READ_TOKEN": ""}
        with mock.patch.dict(os.environ, env):
            res = C.run(FakeSS(self.TABS))
        self.assertEqual(res["comparados"], 3)
        self.assertEqual(res["divergentes"], 3)

    def test_aba_ilegivel_cancela_sem_erro(self):
        with mock.patch.dict(os.environ, {"DOCS_DESK_COMPARE": "true"}):
            self.assertEqual(C.run(FakeSS({}))["error"], "aba Reservas")


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class LeituraDesk(unittest.TestCase):
    URL = "https://desk.test/api/integracoes/documentos/consulta"

    def test_sem_configuracao(self):
        self.assertIsNone(C.read_desk(["1"], url="", token=""))

    def test_recusa_http_sem_tls(self):
        self.assertIsNone(C.read_desk(["1"], url="http://desk.test/x", token="t"))

    def test_pedido_so_com_referencias_e_cabecalhos(self):
        seen = {}

        def opener(req, timeout):
            seen["auth"] = req.get_header("Authorization")
            seen["ua"] = req.get_header("User-agent")
            seen["body"] = json.loads(req.data)
            return Resp(json.dumps({"ok": True, "items": [item("#3825132")]}).encode())

        out = C.read_desk(["3825132"], url=self.URL, token="tok", opener=opener)
        self.assertEqual(list(out), ["3825132"])
        self.assertEqual(seen["auth"], "Bearer tok")
        self.assertTrue(seen["ua"].startswith("HavenDesk-Documentos/"))
        self.assertEqual(seen["body"], {"version": 1, "refs": ["3825132"]})

    def test_erros_nao_levantam(self):
        def http403(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 403, "x", {}, None)

        self.assertIsNone(C.read_desk(["1"], url=self.URL, token="t", opener=http403))
        self.assertIsNone(C.read_desk(["1"], url=self.URL, token="t",
                                      opener=lambda r, timeout: Resp(b"not json")))
        self.assertIsNone(C.read_desk(["1"], url=self.URL, token="t",
                                      opener=lambda r, timeout: Resp(b'{"ok":false}')))


if __name__ == "__main__":
    unittest.main()
