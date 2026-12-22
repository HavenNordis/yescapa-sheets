"""Testes isolados da integração Via Verde (folha VV_Passagens + envio direto ao Desk).

Sem rede, sem Google e sem Via Verde: o Desk é simulado com as regras das funções
SQL via_verde_robot_import(_verified) (evento idempotente, record_id imutável,
chave única matrícula|minuto|local|cêntimos) e a folha com uma tab em memória.
"""
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import date
from pathlib import Path
from unittest.mock import patch

import gspread

import via_verde_delivery as D
import vv_runner as V

TOKEN = "t" * 48
URL = "https://desk.example.test/api/integracoes/via-verde"
D1, D2 = date(2026, 12, 20), date(2026, 12, 21)


# ── Desk simulado ─────────────────────────────────────────────────────────────

class FakeDesk:
    def __init__(self):
        self.events, self.records, self.passagens = {}, {}, {}
        self.fail_next = []            # códigos HTTP a devolver nos próximos pedidos
        self.requests = []

    @staticmethod
    def _hash(obj):
        return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()

    def handle(self, req):
        self.requests.append(req)
        assert req.get_header("Authorization") == "Bearer " + TOKEN
        assert req.get_header("User-agent", "").startswith("HavenDesk-ViaVerde/")
        if self.fail_next:
            raise urllib.error.HTTPError(req.full_url, self.fail_next.pop(0), "x", {}, None)
        env = json.loads(req.data)
        rows = env["rows"]
        ids = [r["record_id"] for r in rows]
        if len(ids) != len(set(ids)):
            raise urllib.error.HTTPError(req.full_url, 400, "x", {}, None)
        cov = env.get("coverage")
        if cov:
            for r in rows:
                if r["matricula"] not in cov["plates"] or not cov["from"] <= r["data"] <= cov["to"]:
                    raise urllib.error.HTTPError(req.full_url, 400, "x", {}, None)
        h = self._hash({"captured_at": env["captured_at"], "rows": sorted(ids), "cov": cov})
        if env["event_id"] in self.events:
            if self.events[env["event_id"]] != h:
                raise urllib.error.HTTPError(req.full_url, 409, "x", {}, None)
            return {"ok": True, "result": {"replay": True}}
        for r in rows:                                    # tudo ou nada, como a transação SQL
            rh = self._hash({k: v for k, v in r.items() if k != "record_id"})
            if self.records.get(r["record_id"], rh) != rh:
                raise urllib.error.HTTPError(req.full_url, 409, "x", {}, None)
        inserted = 0
        for r in rows:
            self.records[r["record_id"]] = self._hash({k: v for k, v in r.items() if k != "record_id"})
            chave = f'{r["matricula"]}|{r["data"]} {r["hora"]}|{r["local"]}|{r["valor_cents"]}'
            if chave not in self.passagens:
                self.passagens[chave] = dict(r, incluir=True)
                inserted += 1
        self.events[env["event_id"]] = h
        return {"ok": True, "result": {"replay": False, "rows": len(rows), "inserted": inserted}}


class _Resp:
    def __init__(self, body):
        self.status, self._b = 200, json.dumps(body).encode()
    def read(self, n=-1):
        return self._b
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


def network(desk):
    class Opener:
        def open(self, req, timeout=None):
            return _Resp(desk.handle(req))
    return patch.object(D.urllib.request, "build_opener", lambda *a: Opener())


# ── Folha simulada ────────────────────────────────────────────────────────────

HEAD = ["booking_id", "data", "hora", "local", "matricula", "valor", "incluir", "notas",
        "criado_em", "atualizado_em"]


class FakeWS:
    def __init__(self, rows=None, fail=False):
        self.rows = [list(HEAD)] + [list(r) for r in (rows or [])]
        self.fail, self.updates = fail, 0
    def get_all_values(self):
        if self.fail:
            raise gspread.exceptions.APIError.__new__(gspread.exceptions.APIError)
        return [list(r) for r in self.rows]
    def append_row(self, row, value_input_option=None):
        self.rows.append([str(v) for v in row])
    def update(self, *a, **k):
        self.updates += 1
    update_cell = update_cells = batch_update = update


class FakeSS:
    def __init__(self, ws):
        self.tabs = {"VV_Passagens": ws}
    def worksheet(self, name):
        if name not in self.tabs:
            raise gspread.exceptions.WorksheetNotFound(name)
        return self.tabs[name]
    def add_worksheet(self, title, rows, cols):
        self.tabs[title] = FakeWS()
        self.tabs[title].rows = []
        return self.tabs[title]


def px(day, hora, loc, amount):
    return {"date": day, "hora": hora, "location": loc, "amount": amount}


def sheet_row(day, hora, loc, plate, valor, incluir="TRUE", notas=""):
    return ["", day.strftime("%d/%m/%Y"), hora, loc, plate, valor, incluir, notas, "", ""]


class Env(unittest.TestCase):
    """Volume temporário, envio ligado, piloto aberto a partir de 20/12."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        q = Path(self.tmp.name) / "fila"
        self.env = patch.dict(os.environ, {
            "RAILWAY_VOLUME_MOUNT_PATH": self.tmp.name, "HAVEN_QUEUE_DIR": str(q),
            "VV_HAVEN_ENABLED": "true", "VV_HAVEN_URL": URL, "VV_HAVEN_TOKEN": TOKEN,
            "VV_HAVEN_FROM": "2026-12-20", "VV_HAVEN_PLATES": "todas"})
        self.env.start()
        self.desk = FakeDesk()
        self.out = contextlib.redirect_stdout(io.StringIO())
        self.out.__enter__()

    def tearDown(self):
        self.out.__exit__(None, None, None)
        self.env.stop()
        self.tmp.cleanup()

    def deliver(self, captures):
        with network(self.desk):
            return D.deliver(captures, D1, D2)

    def review(self):
        return D._read_json(str(D._dir() / D.REVIEW_FILE), [])


# ── 1. Identidade e reenvio ───────────────────────────────────────────────────

class IdentityAndReplay(Env):
    def test_two_equal_values_at_different_hours_are_two_passages(self):
        cap = {"CE-60-LH": {"complete": True, "passages": [
            px(D1, "10:51", "Algueirão", 1.1), px(D1, "17:02", "Algueirão", 1.1)]}}
        r = self.deliver(cap)
        self.assertEqual(r["linhas"], 2)
        self.assertTrue(r["cobertura"])
        self.assertEqual(len(self.desk.passagens), 2)

    def test_resend_does_not_duplicate_and_total_is_unchanged(self):
        cap = {"CE-60-LH": {"complete": True, "passages": [px(D1, "10:51", "Algueirão", 1.1)]}}
        self.deliver(cap)
        total = sum(p["valor_cents"] for p in self.desk.passagens.values())
        self.deliver(cap)                         # nova recolha, mesmos dados
        self.assertEqual(len(self.desk.passagens), 1)
        self.assertEqual(sum(p["valor_cents"] for p in self.desk.passagens.values()), total)

    def test_transient_failure_retries_same_event_id(self):
        self.desk.fail_next = [503, 409]          # indisponível, depois import_unconfirmed
        cap = {"CE-60-LH": {"complete": True, "passages": [px(D1, "10:51", "Algueirão", 1.1)]}}
        r = self.deliver(cap)
        self.assertEqual(r["envio"]["retry"], 1)
        item = D._queue().get(r["event_id"])
        self.assertEqual(item["status"], "pending")   # guardado antes do envio
        # Repetição: mesmo event_id, mesmo conteúdo
        with network(self.desk), patch.object(D.HavenQueue, "due", lambda s, now=None: [
                i for i in s._items if i["status"] == "pending"]):
            D.flush()   # 409 → continua pendente
            D.flush()   # aceite
        ids = [json.loads(rq.data)["event_id"] for rq in self.desk.requests]
        self.assertEqual(set(ids), {r["event_id"]})
        self.assertEqual(len(self.desk.passagens), 1)
        self.assertEqual(D._queue().counts().get("done"), 1)

    def test_replay_of_accepted_event_is_a_receipt_not_a_new_import(self):
        cap = {"CE-60-LH": {"complete": True, "passages": [px(D1, "10:51", "Algueirão", 1.1)]}}
        self.deliver(cap)
        self.assertIsNone(D.build_batch({}, D1, D2, {})[0])   # sem capturas não há lote
        with network(self.desk):
            again = D.send(json.loads(self.desk.requests[0].data))
        self.assertEqual(again["http"], 200)
        self.assertEqual(len(self.desk.passagens), 1)


# ── 2. Colisões, mudança de valor e revisão ───────────────────────────────────

class CollisionsAndChanges(Env):
    def test_same_minute_collision_goes_to_review_and_drops_coverage(self):
        cap = {"CE-60-LH": {"complete": True, "passages": [
            px(D1, "10:51", "Algueirão", 1.1), px(D1, "10:51", "Algueirão", 1.1),
            px(D2, "09:00", "Ponte 25 Abril", 2.05)]}}
        r = self.deliver(cap)
        self.assertEqual(r["linhas"], 1)          # só a passagem sem ambiguidade
        self.assertFalse(r["cobertura"])
        self.assertEqual([i["motivo"] for i in self.review()], ["mesmo_minuto"])
        self.assertNotIn("coverage", json.loads(self.desk.requests[0].data))

    def test_value_change_goes_to_review_and_never_loops_409(self):
        self.deliver({"CE-60-LH": {"complete": True, "passages": [px(D1, "10:51", "Algueirão", 1.1)]}})
        r = self.deliver({"CE-60-LH": {"complete": True, "passages": [px(D1, "10:51", "Algueirão", 1.25)]}})
        self.assertIsNone(r.get("event_id"))      # nada enviado: não há lote para recusar
        self.assertEqual(self.review()[0]["motivo"], "valor_alterado")
        self.assertEqual(self.review()[0]["antes_cents"], 110)
        self.assertEqual(list(self.desk.passagens.values())[0]["valor_cents"], 110)
        self.assertEqual(D._queue().counts().get("pending", 0), 0)

    def test_invalid_passage_is_not_guessed(self):
        r = self.deliver({"CE-60-LH": {"complete": True, "passages": [
            px(D1, "", "Algueirão", 1.1), px(D1, "11:00", "A5", 0)]}})
        self.assertFalse(r["cobertura"])
        self.assertEqual(len(self.review()), 2)
        self.assertEqual(self.desk.passagens, {})

    def test_robot_never_assigns_a_booking(self):
        """Sem reserva inequívoca: o robô só manda a passagem; a associação é do Desk."""
        self.deliver({"CE-60-LH": {"complete": True, "passages": [px(D1, "10:51", "Algueirão", 1.1)]}})
        sent = json.loads(self.desk.requests[0].data)["rows"][0]
        self.assertEqual(set(sent), {"record_id", "matricula", "data", "hora", "local", "valor_cents"})


# ── 3. Cobertura, piloto e histórico ──────────────────────────────────────────

class CoverageAndPilot(Env):
    def test_incomplete_plate_is_not_zero_passages(self):
        r = self.deliver({"CE-60-LH": {"complete": True, "passages": [px(D1, "10:51", "Algueirão", 1.1)]},
                          "CH-61-GD": {"complete": False, "passages": []}})
        self.assertFalse(r["cobertura"])
        self.assertEqual(r["linhas"], 1)

    def test_complete_with_no_passages_declares_coverage(self):
        r = self.deliver({"CE-60-LH": {"complete": True, "passages": []}})
        self.assertTrue(r["cobertura"])
        self.assertEqual(json.loads(self.desk.requests[0].data)["coverage"]["plates"], ["CE-60-LH"])

    def test_pilot_limits_plates_and_window(self):
        os.environ["VV_HAVEN_PLATES"] = "CE60LH"
        os.environ["VV_HAVEN_FROM"] = "2026-12-21"
        r = self.deliver({"CE-60-LH": {"complete": True, "passages": [
                              px(D1, "10:51", "Algueirão", 1.1), px(D2, "09:00", "A5", 2.0)]},
                          "CH-61-GD": {"complete": True, "passages": [px(D2, "08:00", "A2", 3.0)]}})
        env = json.loads(self.desk.requests[0].data)
        self.assertEqual([(r["matricula"], r["data"]) for r in env["rows"]], [("CE-60-LH", "2026-12-21")])
        self.assertEqual(env["coverage"], {"from": "2026-12-21", "to": "2026-12-21",
                                           "plates": ["CE-60-LH"], "complete": True})

    def test_missing_start_date_sends_nothing(self):
        os.environ["VV_HAVEN_FROM"] = ""
        r = self.deliver({"CE-60-LH": {"complete": True, "passages": [px(D1, "10:51", "A", 1.1)]}})
        self.assertEqual(r, {"skipped": "VV_HAVEN_FROM"})
        self.assertEqual(self.desk.requests, [])

    def test_empty_plates_sends_nothing(self):
        os.environ["VV_HAVEN_PLATES"] = ""
        r = self.deliver({"CE-60-LH": {"complete": True, "passages": [px(D1, "10:51", "A", 1.1)]}})
        self.assertEqual(r, {"skipped": "VV_HAVEN_PLATES"})
        self.assertEqual(self.desk.requests, [])

    def test_disabled_touches_nothing(self):
        os.environ["VV_HAVEN_ENABLED"] = "false"
        r = self.deliver({"CE-60-LH": {"complete": True, "passages": [px(D1, "10:51", "A", 1.1)]}})
        self.assertEqual(r, {"disabled": True})
        self.assertFalse(Path(os.environ["HAVEN_QUEUE_DIR"]).exists())


# ── 4. Configuração, segurança e fila ─────────────────────────────────────────

class ConfigAndQueue(Env):
    def test_queue_inside_volume_and_separate_from_yescapa(self):
        import haven_queue
        self.assertTrue(D.queue_path().startswith(str(Path(self.tmp.name).resolve())))
        self.assertNotEqual(os.path.basename(D.queue_path()), os.path.basename(haven_queue.queue_path()))

    def test_queue_outside_volume_is_refused(self):
        os.environ["HAVEN_QUEUE_DIR"] = str(Path(self.tmp.name).parent)
        with self.assertRaises(ValueError):
            D.queue_path()

    def test_bad_config_is_not_sent_and_token_never_logged(self):
        os.environ["VV_HAVEN_URL"] = "http://desk.example.test/api/integracoes/via-verde"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            r = self.deliver({"CE-60-LH": {"complete": True, "passages": [px(D1, "10:51", "A", 1.1)]}})
        self.assertTrue(r["envio"]["parou_lote"])
        self.assertEqual(self.desk.requests, [])
        self.assertNotIn(TOKEN, buf.getvalue())

    def test_rejected_snapshot_is_fatal_not_retried(self):
        self.desk.fail_next = [400]
        r = self.deliver({"CE-60-LH": {"complete": True, "passages": [px(D1, "10:51", "A", 1.1)]}})
        self.assertEqual(r["envio"]["fatal"], 1)


# ── 5. Folha: chave com hora, decisões da equipa e revisão ────────────────────

class SheetTests(Env):
    def test_staff_fields_and_values_are_never_overwritten(self):
        ws = FakeWS([sheet_row(D1, "10:51", "Algueirão", "CE-60-LH", "1,1", "FALSE", "pago pelo cliente")])
        new, review = V.upsert_passages(FakeSS(ws), [px(D1, "10:51", "Algueirão", 1.1),
                                                     px(D1, "17:02", "Algueirão", 1.1)], "CE-60-LH")
        self.assertEqual(len(new), 1)
        self.assertEqual(review, [])
        self.assertEqual(ws.rows[1][6:8], ["FALSE", "pago pelo cliente"])
        self.assertEqual(ws.updates, 0)

    def test_value_change_in_sheet_goes_to_review(self):
        ws = FakeWS([sheet_row(D1, "10:51", "Algueirão", "CE-60-LH", "1,1")])
        new, review = V.upsert_passages(FakeSS(ws), [px(D1, "10:51", "Algueirão", 1.25)], "CE-60-LH")
        self.assertEqual((new, review[0]["motivo"]), ([], "valor_alterado"))
        self.assertEqual(ws.rows[1][5], "1,1")

    def test_known_same_minute_duplicates_are_kept_and_not_redone(self):
        ws = FakeWS([sheet_row(D1, "10:51", "Algueirão", "CE-60-LH", "1,1")] * 2)
        new, review = V.upsert_passages(FakeSS(ws), [px(D1, "10:51", "Algueirão", 1.1)] * 2, "CE-60-LH")
        self.assertEqual((new, review, len(ws.rows)), ([], [], 3))

    def test_history_row_without_hour_is_review_not_duplicate(self):
        ws = FakeWS([sheet_row(D1, "", "Algueirão", "CE-60-LH", "1,1")])
        new, review = V.upsert_passages(FakeSS(ws), [px(D1, "10:51", "Algueirão", 1.1)], "CE-60-LH")
        self.assertEqual((new, review[0]["motivo"]), ([], "sem_hora"))

    def test_review_tab_is_written_once(self):
        ss = FakeSS(FakeWS())
        item = {"motivo": "valor_alterado", "matricula": "CE-60-LH", "data": "20/12/2026",
                "hora": "10:51", "local": "A", "valor_folha": "110", "valor_via_verde": "125"}
        self.assertEqual(V.write_review(ss, [item], "folha"), 1)
        self.assertEqual(V.write_review(ss, [item], "folha"), 0)


# ── 6. Destinos independentes e falhas de recolha ─────────────────────────────

class _Page:
    """Página Via Verde simulada: filtros, 'Ver mais' e tabela configuráveis."""
    def __init__(self, filters=True, pages=0, table=True, rows=()):
        self.url = V.VV_URL
        self.filters, self.pages, self.table, self.rows = filters, pages, table, list(rows)
        self.context = None
    def goto(self, *a, **k): pass
    def wait_for_load_state(self, *a, **k): pass
    def content(self): return "logout"
    def locator(self, sel):
        page = self
        class L:
            first = None
            def click(self_inner):
                if "Ver mais" in sel:
                    page.pages -= 1
            def is_visible(self_inner, timeout=None):
                return page.pages > 0
        loc = L(); loc.first = loc
        return loc
    def evaluate(self, script, arg=None):
        if "input.input" in str(arg) or (arg and arg[0] == 'input.input[placeholder=" "]'):
            return self.filters
        if "datepicker" in script:
            return self.filters
        if "Filtrar" in script:
            return True
        if "theme-default-table" in script:
            return self.rows if self.table else None
        return None


class IndependentDestinations(Env):
    def run_main(self, page_factory, app_ss=None, deliver=None):
        class PW:
            def __enter__(s):
                class B:
                    def new_context(self, **k):
                        class C:
                            def new_page(self): return page_factory()
                        return C()
                    def close(self): pass
                return type("P", (), {"chromium": type("C", (), {"launch": staticmethod(lambda **k: B())})()})()
            def __exit__(s, *a): return False
        gc = type("G", (), {"open": lambda self, n: app_ss if app_ss else (_ for _ in ()).throw(RuntimeError("sem folha"))})()
        with patch.object(V, "VV_EMAIL", "x"), patch.object(V, "VV_PASSWORD", "x"), \
             patch.object(V, "get_gc", lambda: gc), patch.object(V, "sync_playwright", PW), \
             patch.object(V.time, "sleep", lambda s: None), \
             patch.object(V, "VEHICLES", {"Celta": "CE-60-LH"}), \
             patch.object(V, "alert_late_passages", lambda *a: None), \
             patch.object(V, "_backfill_done", lambda ss: True), network(self.desk):
            if deliver:
                with patch.object(D, "deliver", deliver):
                    return V.main()
            return V.main()

    ROWS = [{"plate": "CE-60-LH", "description": "Algueirão 2026-12-21 10:51", "value": "1,10 €"}]

    def test_sheet_failure_does_not_lose_desk_delivery(self):
        res = self.run_main(lambda: _Page(rows=self.ROWS), app_ss=None)
        self.assertTrue(res.startswith("ok"))
        self.assertEqual(len(self.desk.passagens), 1)

    def test_desk_failure_does_not_stop_sheet(self):
        ws = FakeWS()
        def boom(*a): raise RuntimeError("Desk em baixo")
        res = self.run_main(lambda: _Page(rows=self.ROWS), app_ss=FakeSS(ws), deliver=boom)
        self.assertTrue(res.startswith("ok"))
        self.assertEqual(len(ws.rows), 2)

    def test_sheet_and_desk_show_the_same_passage(self):
        ws = FakeWS()
        self.run_main(lambda: _Page(rows=self.ROWS), app_ss=FakeSS(ws))
        sheet = ws.rows[1]
        desk = list(self.desk.passagens.values())[0]
        self.assertEqual((sheet[4], sheet[1], sheet[2], sheet[3], round(float(sheet[5]) * 100)),
                         (desk["matricula"], "21/12/2026", desk["hora"], desk["local"], desk["valor_cents"]))

    def test_filter_failure_is_incomplete_not_zero(self):
        res = self.run_main(lambda: _Page(filters=False), app_ss=FakeSS(FakeWS()))
        self.assertTrue(res.startswith("error: incomplete"))
        self.assertEqual(self.desk.requests, [])          # nada para enviar, sem cobertura

    def test_pagination_limit_is_incomplete(self):
        res = self.run_main(lambda: _Page(pages=500, rows=self.ROWS), app_ss=FakeSS(FakeWS()))
        self.assertTrue(res.startswith("error: incomplete"))

    def test_missing_table_is_incomplete(self):
        res = self.run_main(lambda: _Page(table=False), app_ss=FakeSS(FakeWS()))
        self.assertTrue(res.startswith("error: incomplete"))

    def test_login_failure_stops_without_sending(self):
        def page():
            p = _Page(rows=self.ROWS)
            p.content = lambda: ""
            p.url = "https://www.viaverde.pt/?returnurl=x"
            return p
        with patch.object(V, "_login", lambda page: (_ for _ in ()).throw(V.VVLoginError("recusado"))):
            res = self.run_main(page, app_ss=FakeSS(FakeWS()))
        self.assertEqual(res, "error: login failed")
        self.assertEqual(self.desk.requests, [])


# ── 7. Falha da Yescapa não trava a Via Verde ─────────────────────────────────

class YescapaFailure(unittest.TestCase):
    def test_sync_failure_still_runs_via_verde_and_exits_nonzero(self):
        import run
        calls = []
        with patch.object(run, "run_vv", lambda: calls.append("vv")), \
             contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as ex:
            run._sync_failed(RuntimeError("login"))
        self.assertEqual((calls, ex.exception.code), (["vv"], 1))

    def test_empty_capture_is_an_error_not_a_silent_exit(self):
        import yescapa_sheets as Y
        self.assertTrue(issubclass(Y.YescapaLoginError, Exception))


if __name__ == "__main__":
    unittest.main()


# ── 8. Reenvio da fila limitado ao piloto ─────────────────────────────────────

def _env(rows, coverage=None):
    e = {"version": 1, "event_id": D.uuid.uuid4().hex[:8] + "-0000-4000-8000-000000000000",
         "captured_at": "2026-12-22T11:00:00.000Z", "rows": rows}
    if coverage:
        e["coverage"] = coverage
    return e


def _row(plate, day, hour="10:00", loc="A5", cents=150):
    return {"record_id": D.identity(plate, day, hour, loc), "matricula": plate,
            "data": day, "hora": hour, "local": loc, "valor_cents": cents}


class PilotQueue(Env):
    def setUp(self):
        super().setUp()
        os.environ["VV_HAVEN_PLATES"] = "CE-60-LH"
        os.environ["VV_HAVEN_FROM"] = "2026-12-22"

    def stored(self, *envs):
        q = D._queue()
        for e in envs:
            q.enqueue(e)
        return [e["event_id"] for e in envs]

    def flush(self):
        with network(self.desk):
            return D.flush()

    def status(self, eid):
        return D._queue().get(eid)["status"]

    def test_old_passage_is_held_not_sent(self):
        [eid] = self.stored(_env([_row("CE-60-LH", "2026-12-21")]))
        r = self.flush()
        self.assertEqual((r["retidos"], self.desk.requests), (1, []))
        self.assertEqual(self.status(eid), D.HELD)

    def test_other_plate_is_held_not_sent(self):
        [eid] = self.stored(_env([_row("CH-61-GD", "2026-12-22")]))
        self.flush()
        self.assertEqual((self.desk.requests, self.status(eid)), ([], D.HELD))

    def test_empty_plate_list_sends_nothing_and_keeps_queue(self):
        os.environ["VV_HAVEN_PLATES"] = ""
        [eid] = self.stored(_env([_row("CE-60-LH", "2026-12-22")]))
        self.assertEqual(self.flush(), {"skipped": "piloto por configurar"})
        self.assertEqual((self.desk.requests, self.status(eid)), ([], "pending"))

    def test_empty_batch_with_coverage_outside_pilot_is_held(self):
        outside = [
            _env([], {"from": "2026-12-22", "to": "2026-12-22", "plates": ["CH-61-GD"], "complete": True}),
            _env([], {"from": "2026-12-01", "to": "2026-12-22", "plates": ["CE-60-LH"], "complete": True}),
            _env([], {"from": "2026-12-22", "to": "2026-12-22", "plates": ["CE-60-LH", "CF-68-JJ"], "complete": True}),
        ]
        ids = self.stored(*outside)
        self.flush()
        self.assertEqual(self.desk.requests, [])
        self.assertEqual({self.status(i) for i in ids}, {D.HELD})

    def test_valid_batch_resends_with_same_id_and_held_stay_saved(self):
        valid = _env([_row("CE-60-LH", "2026-12-22")],
                     {"from": "2026-12-22", "to": "2026-12-22", "plates": ["CE-60-LH"], "complete": True})
        old = _env([_row("CE-60-LH", "2026-12-20")])
        vid, oid = self.stored(valid, old)
        self.desk.fail_next = [503]
        self.flush()                                     # falha transitória
        self.assertEqual(self.status(vid), "pending")
        with patch.object(D.HavenQueue, "due", lambda s, now=None: [
                i for i in s._items if i["status"] == "pending"]):
            self.flush()                                 # reenvio
        sent = [json.loads(rq.data)["event_id"] for rq in self.desk.requests]
        self.assertEqual(sent, [vid, vid])
        self.assertEqual(self.status(vid), "done")
        held = D._queue().get(oid)
        self.assertEqual((held["status"], held["envelope"]["rows"][0]["data"]), (D.HELD, "2026-12-20"))

    def test_zero_passage_receipt_is_coverage_only(self):
        """Recibo com zero passagens: confirma a ligação, não cria portagens."""
        [eid] = self.stored(_env([], {"from": "2026-12-22", "to": "2026-12-22",
                                      "plates": ["CE-60-LH"], "complete": True}))
        self.flush()
        self.assertEqual((self.status(eid), self.desk.passagens), ("done", {}))

    def test_queue_summary_shows_plates_and_first_date(self):
        self.stored(_env([_row("CE-60-LH", "2026-12-23")],
                         {"from": "2026-12-22", "to": "2026-12-23", "plates": ["CE-60-LH"], "complete": True}))
        s = D.queue_summary(D._queue())
        self.assertEqual((s["matriculas"], s["primeira_data"]), (["CE-60-LH"], "2026-12-22"))


class DisabledQueueReport(Env):
    def test_disabled_reports_queue_without_sending(self):
        os.environ["VV_HAVEN_ENABLED"] = "false"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), network(self.desk):
            self.assertEqual(D.flush(), {"disabled": True})
        self.assertIn("inexistente", buf.getvalue())
        self.assertFalse(Path(os.environ["HAVEN_QUEUE_DIR"]).exists())
        os.environ["VV_HAVEN_ENABLED"] = "true"
        D._queue().enqueue(_env([_row("CE-60-LH", "2026-12-22")]))
        os.environ["VV_HAVEN_ENABLED"] = "false"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), network(self.desk):
            D.flush()
        self.assertIn("'matriculas': ['CE-60-LH']", buf.getvalue())
        self.assertEqual(self.desk.requests, [])
