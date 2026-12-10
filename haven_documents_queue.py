"""
haven_documents_queue.py — Fila durável (SÓ para os PDFs ao Haven Desk). v1.

ESTADO: PREPARADO E DESLIGADO. Só é aberta/usada com a integração ligada
(haven_documents_emitter), ou em testes com um caminho explícito.

Difere da fila de RESERVAS (haven_queue): aqui cada item carrega BYTES de PDF, que
não cabem no índice JSON. Guardamos:
  - índice:  <dir>/haven_docs_fila.json   (metadados + estado de cada envio)
  - blobs:   <dir>/blobs/<event_id>.pdf   (os bytes ORIGINAIS, imutáveis)
As repetições reutilizam SEMPRE o mesmo event_id e os MESMOS bytes (o blob).

Garantias herdadas da fila de reservas:
  - CONCORRÊNCIA: o ciclo ler-modificar-gravar (enqueue/process/requeue) corre dentro
    de um lock entre PROCESSOS e relê o índice ANTES de mutar. Assim o automático e o
    reenvio manual não se sobrepõem (sem lost update); tornar o os.replace atómico não
    bastava. A confirmação (status 'done') é gravada ANTES de o PDF ser removido.
  - enqueue TRANSACIONAL: o item só fica disponível depois de blob + índice
    persistirem; se algo falhar, desfaz-se (blob e registo) e a exceção propaga.
  - índice corrompido → quarentena sem apagar a evidência; se a quarentena falhar,
    LEVANTA (não devolve [] nem sobrescreve).
  - com a integração ligada, o diretório tem de estar contido no volume Railway.
  - backoff exponencial com jitter (teto 15 min) e sinal de atraso após 24 h.

Estados terminais próprios dos documentos:
  done    entregue/duplicado reconhecido (blob apagado; fica recibo leve)
  review  conflito de referência / código Tally sem ligação → REVISÃO humana
          (conserva blob + registo; NÃO reenvia sozinho; requeue() retoma)
  fatal   auth/formato/limite/409 não recuperável (conserva blob + registo)
"""
import json
import os
import random
import tempfile
import time as _time
from datetime import datetime, timezone, timedelta

import haven_documents as HD

# Lock entre PROCESSOS (não só threads): fcntl em POSIX (Railway/Linux),
# msvcrt em Windows (dev/local). Serializa o ciclo ler-modificar-gravar do índice.
try:
    import fcntl as _fcntl
    _HAVE_FCNTL = True
except ImportError:                     # Windows
    _HAVE_FCNTL = False
    import msvcrt as _msvcrt


class _InterProcessLock:
    """Lock exclusivo, entre processos, via ficheiro sidecar. Bloqueante.
    Protege TODO o ciclo ler-modificar-gravar — não basta tornar o os.replace
    atómico, porque duas instâncias que leram o índice antes de gravar perder-se-iam
    uma à outra (lost update)."""

    def __init__(self, path: str):
        self.path = path
        self._fd = None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self._fd = open(self.path, "a+")
        if _HAVE_FCNTL:
            _fcntl.flock(self._fd.fileno(), _fcntl.LOCK_EX)     # bloqueia até obter
        else:
            while True:                                         # msvcrt: tentar até obter
                try:
                    self._fd.seek(0)
                    _msvcrt.locking(self._fd.fileno(), _msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    _time.sleep(0.05)
        return self

    def __exit__(self, *exc):
        try:
            if _HAVE_FCNTL:
                _fcntl.flock(self._fd.fileno(), _fcntl.LOCK_UN)
            else:
                self._fd.seek(0)
                _msvcrt.locking(self._fd.fileno(), _msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        finally:
            try:
                self._fd.close()
            except OSError:
                pass
            self._fd = None

BASE_BACKOFF_S = 60
MAX_BACKOFF_S = 900            # 15 min (inclui jitter)
GIVE_UP_AFTER_S = 24 * 3600    # 24 h → sinal de atraso (NÃO deixa de tentar)
DEFAULT_QUEUE_DIR = ".haven_docs_queue"
INDEX_NAME = "haven_docs_fila.json"
DEFAULT_MAX_REQUESTS = 5
DEFAULT_TIME_BUDGET_S = 90
MAX_RECEIPTS = 500


def _now():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _safe(v, limit=60) -> str:
    s = "".join(c if (c.isalnum() or c in " _-.:/()!=") else "?" for c in str(v or ""))
    return s[:limit] or "-"


def queue_dir() -> str:
    """Diretório da fila de documentos.
    Com HAVEN_DOCUMENTS_ENABLED=true: exige RAILWAY_VOLUME_MOUNT_PATH, recusa o
    default efémero e exige que o caminho RESOLVIDO fique DENTRO do volume (links e
    '..' resolvidos). Desligado/testes aceitam um caminho explícito."""
    d = os.getenv("HAVEN_DOCUMENTS_QUEUE_DIR", "").strip()
    enabled = os.getenv("HAVEN_DOCUMENTS_ENABLED", "").strip().lower() == "true"
    if enabled:
        if not d or d == DEFAULT_QUEUE_DIR:
            raise RuntimeError("HAVEN_DOCUMENTS_QUEUE_DIR tem de apontar para um "
                               "volume persistente quando a integração está ligada "
                               "— sem fallback efémero.")
        vol = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
        if not vol:
            raise RuntimeError("RAILWAY_VOLUME_MOUNT_PATH ausente; integração ligada exige volume declarado.")
        vol_r = os.path.realpath(vol)
        d_r = os.path.realpath(d)
        if not (d_r == vol_r or d_r.startswith(vol_r + os.sep)):
            raise RuntimeError(
                f"HAVEN_DOCUMENTS_QUEUE_DIR ({d}) está fora do volume "
                f"RAILWAY_VOLUME_MOUNT_PATH ({vol}) — recusado.")
    return d or DEFAULT_QUEUE_DIR


def index_path() -> str:
    return os.path.join(queue_dir(), INDEX_NAME)


def _log_delivery(action: str, result, code: str, tipo: str, origem: str, attempts: int) -> None:
    """Uma linha por tentativa, para os registos do Railway. NUNCA escreve bytes de
    PDF, token, links privados, referência de reserva nem nome de cliente — só o
    tipo/origem do documento, a ação e o que o Desk respondeu (HTTP + código)."""
    try:
        r = result if isinstance(result, dict) else {}
        if r.get("skipped"):
            detalhe = "nao enviado: " + _safe(r.get("reason"))
        elif "http" in r:
            detalhe = f"http={_safe(r.get('http'), 5)} codigo={_safe(code)}"
        else:
            detalhe = "sem resposta: " + _safe(r.get("error_code") or "resultado invalido")
        print(f"[haven-docs] entrega: tipo={_safe(tipo, 12)} origem={_safe(origem, 12)} "
              f"acao={_safe(action, 12)} {detalhe} tentativa={int(attempts)}", flush=True)
    except Exception:
        pass


class HavenDocumentsQueue:
    def __init__(self, path: str):
        """`path` é o ficheiro de índice JSON; os blobs ficam em <dir>/blobs/."""
        self.path = path
        self.blobs_dir = os.path.join(os.path.dirname(path) or ".", "blobs")
        self.lock_path = path + ".lock"
        self.corrupt_quarantined = None
        self._items = self._load()

    # --- concorrência entre processos --------------------------------------

    def _lock(self):
        """Lock exclusivo entre processos (ver _InterProcessLock)."""
        return _InterProcessLock(self.lock_path)

    def _reload(self):
        """Relê o índice do disco. DEVE correr DENTRO do lock, imediatamente antes
        de mutar, para apanhar o que outro processo gravou entretanto."""
        self._items = self._load()

    # --- persistência do índice --------------------------------------------

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return []
        except json.JSONDecodeError:
            quar = f"{self.path}.corrupt-{_now().strftime('%Y%m%dT%H%M%SZ')}"
            try:
                os.replace(self.path, quar)
            except OSError as ex:
                raise RuntimeError(
                    f"[haven-docs] ERRO: fila corrompida e a quarentena falhou "
                    f"({type(ex).__name__}); recuso abrir/escrever para não apagar "
                    f"a evidência em {os.path.basename(self.path)}.") from None
            self.corrupt_quarantined = quar
            print(f"[haven-docs] ERRO operacional: fila corrompida movida para "
                  f"quarentena ({os.path.basename(quar)}); a começar fila nova sem "
                  f"apagar a evidência.", flush=True)
            return []

    def _save(self):
        d = os.path.dirname(self.path) or "."
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._items, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

    # --- blobs --------------------------------------------------------------

    def _blob_path(self, event_id: str) -> str:
        return os.path.join(self.blobs_dir, f"{event_id}.pdf")

    def _write_blob(self, event_id: str, pdf_bytes: bytes):
        os.makedirs(self.blobs_dir, exist_ok=True)
        dest = self._blob_path(event_id)
        fd, tmp = tempfile.mkstemp(dir=self.blobs_dir, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(bytes(pdf_bytes))
            os.replace(tmp, dest)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

    def _read_blob(self, event_id: str):
        try:
            with open(self._blob_path(event_id), "rb") as f:
                return f.read()
        except OSError:
            return None

    def _remove_blob(self, event_id: str):
        try:
            os.remove(self._blob_path(event_id))
        except OSError:
            pass

    # --- API ----------------------------------------------------------------

    def enqueue(self, meta: dict, pdf_bytes: bytes) -> bool:
        """TRANSACIONAL: grava blob, depois índice; se o índice falhar, desfaz blob
        e registo e propaga. Idempotente: um event_id já em fila/recibo devolve
        False (não cria duplicado). Validação local protege contra lixo."""
        erros = HD.validate(meta, pdf_bytes)
        if erros:
            raise ValueError("documento inválido: " + "; ".join(erros[:5]))
        eid = meta["event_id"]
        with self._lock():
            self._reload()                      # vê o que outra instância já gravou
            if any(it["event_id"] == eid for it in self._items):
                return False                    # idempotente: não duplica
            self._write_blob(eid, pdf_bytes)
            rec = {
                "event_id": eid,
                "origem": meta["origem"],
                "referencia": meta["referencia"],
                "tipo": meta["tipo"],
                "sha256": meta["sha256"],
                "size": int(meta.get("size") or len(pdf_bytes)),
                "status": "pending",
                "attempts": 0,
                "first_attempt_at": None,
                "next_attempt_at": _iso(_now()),
                "delayed": False,
                "last_action": None,
                "last_code": None,
            }
            self._items.append(rec)
            try:
                self._save()
            except Exception:
                self._items.pop()
                self._remove_blob(eid)
                raise
            return True

    def _meta_of(self, it: dict) -> dict:
        return {k: it[k] for k in ("event_id", "origem", "referencia", "tipo", "sha256", "size")}

    def due(self, now=None, only=None):
        """Pendentes já elegíveis. Se `only` (conjunto de event_id) for dado,
        restringe a esses — usado pelo reenvio manual para tocar SÓ nos IDs pedidos,
        mesmo que a fila tenha outros PDFs pendentes."""
        now = now or _now()
        out = []
        for it in self._items:
            if it.get("status") != "pending":
                continue
            if only is not None and it.get("event_id") not in only:
                continue
            nxt = datetime.fromisoformat(it["next_attempt_at"].replace("Z", "+00:00"))
            if nxt <= now:
                out.append(it)
        return out

    def _backoff(self, attempts: int) -> float:
        delay = min(BASE_BACKOFF_S * (2 ** max(0, attempts - 1)), MAX_BACKOFF_S)
        delay += random.uniform(0, 0.25 * delay)
        return min(delay, MAX_BACKOFF_S)

    def process(self, send_fn, now=None, max_requests=DEFAULT_MAX_REQUESTS,
                time_budget_s=DEFAULT_TIME_BUDGET_S, only=None) -> dict:
        """Drena as pendentes. `send_fn(meta, pdf_bytes)` devolve o formato de
        haven_documents.send_document; a classificação decide a ação.
        `only` (conjunto de event_id) limita o processamento a esses IDs — os
        restantes PDFs pendentes na fila ficam intactos (reenvio manual seletivo)."""
        now = now or _now()
        resumo = {"done": 0, "retry": 0, "review": 0, "fatal": 0, "parar": 0,
                  "delayed": 0, "sem_blob": 0, "parou_lote": False, "restantes": 0}
        start = _time.monotonic()
        feitos = 0
        novos_atrasados = 0
        # Todo o ciclo decorre dentro do lock entre processos, com releitura prévia:
        # a rotina automática e o reenvio manual nunca interleavam escritas ao índice.
        with self._lock():
            self._reload()
            for it in self.due(now, only=only):
                if feitos >= max_requests or (_time.monotonic() - start) > time_budget_s:
                    break
                pdf = self._read_blob(it["event_id"])
                if pdf is None or HD.sha256_hex(pdf) != it.get("sha256"):
                    # Sem bytes íntegros não se envia (nunca inventar/adivinhar).
                    it["status"] = "fatal"
                    it["last_code"] = "blob_indisponivel"
                    resumo["sem_blob"] += 1
                    _log_delivery("sem_blob", {"error_code": "blob_indisponivel"}, "",
                                  it.get("tipo"), it.get("origem"), it.get("attempts", 0))
                    self._save()
                    continue

                if it["first_attempt_at"] is None:
                    it["first_attempt_at"] = _iso(now)
                it["attempts"] += 1
                feitos += 1
                try:
                    result = send_fn(self._meta_of(it), pdf)
                except Exception:
                    result = {"error_code": "transport_error"}
                action = HD.classify(result)
                it["last_action"] = action
                code = HD._code_of(result) if isinstance(result, dict) else ""
                _log_delivery(action, result, code, it.get("tipo"), it.get("origem"), it["attempts"])

                if action == "done":
                    # Persiste a CONFIRMAÇÃO antes de apagar o PDF: se algo falhar
                    # a seguir, o índice já diz 'done' (não se reenvia nem se perde).
                    it["status"] = "done"
                    self._save()
                    self._remove_blob(it["event_id"])
                    resumo["done"] += 1
                    continue
                elif action == "review":
                    it["status"] = "review"
                    it["last_code"] = code
                    resumo["review"] += 1
                elif action == "fatal":
                    it["status"] = "fatal"
                    it["last_code"] = code
                    resumo["fatal"] += 1
                elif action == "parar":
                    it["attempts"] -= 1
                    resumo["parar"] += 1
                    resumo["parou_lote"] = True
                    self._save()
                    break
                else:  # retry
                    resumo["retry"] += 1
                    ra = result.get("retry_after", 0) if isinstance(result, dict) else 0
                    delay = max(int(ra or 0), self._backoff(it["attempts"]))
                    it["next_attempt_at"] = _iso(now + timedelta(seconds=delay))
                    first = datetime.fromisoformat(it["first_attempt_at"].replace("Z", "+00:00"))
                    if (now - first).total_seconds() > GIVE_UP_AFTER_S:
                        if not it.get("delayed"):
                            it["delayed"] = True
                            novos_atrasados += 1
                        resumo["delayed"] += 1
                self._save()

            if novos_atrasados:
                print(f"[haven-docs] ALERTA: {novos_atrasados} envio(s) pendente(s) há "
                      f"mais de 24h; continuam elegíveis para recuperação.", flush=True)
            if resumo["review"]:
                print(f"[haven-docs] ALERTA: {resumo['review']} documento(s) marcados para "
                      f"REVISÃO (conflito de referência / código sem ligação).", flush=True)
            resumo["restantes"] = len(self.due(now, only=only))
            self._compact()
        return resumo

    def _compact(self):
        """Só compacta CONFIRMADAS (done) em recibos leves; pending/review/fatal
        conservam o registo completo (evidência)."""
        receipts, live = [], []
        for it in self._items:
            if it.get("status") == "done":
                receipts.append({"event_id": it["event_id"], "status": "done"})
            else:
                live.append(it)
        self._items = live + receipts[-MAX_RECEIPTS:]
        self._save()

    def requeue(self, event_id: str) -> bool:
        """Retoma explícita (após resolver a revisão/credencial) SEM novo ID: volta
        um review/fatal a pending. Só funciona se o blob ainda existir."""
        with self._lock():
            self._reload()
            it = self.get(event_id)
            if (it and it.get("status") in ("review", "fatal")
                    and self._read_blob(event_id) is not None):
                it["status"] = "pending"
                it["delayed"] = False
                it["next_attempt_at"] = _iso(_now())
                self._save()
                return True
            return False

    def get(self, event_id: str):
        for it in self._items:
            if it["event_id"] == event_id:
                return it
        return None

    def counts(self):
        c = {}
        for it in self._items:
            c[it.get("status")] = c.get(it.get("status"), 0) + 1
        return c
