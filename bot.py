"""Bot Python independiente: cola prioritaria y recorrido continuo de EMPRESA."""
import asyncio
import json
import logging
import os
import re
import signal
import time
from dataclasses import dataclass
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from fpgen_compat import apply as apply_fpgen_compat

apply_fpgen_compat()

import pyodbc
from bs4 import BeautifulSoup
from app import BrowserPool, SunatInputError

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
STATE.mkdir(exist_ok=True)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    handlers=[logging.StreamHandler(), logging.FileHandler(ROOT / "bot.log", encoding="utf-8")])
log = logging.getLogger("bot")
ACTIONS = ("getRepLeg", "getCantTrab", "getLocAnex")
COLUMNS = ("EMPRESA", "ESTADO", "CONDICION", "DOMICILIO_FISCAL", "GIRO", "CIIU2",
           "CIIU3", "TIPO", "FACTURACION", "CONTABILIDAD", "COMERCIO_EXTERIOR",
           "NOMBRE_COMERCIAL", "FECHA_INICIO", "FECHA_INSCRIPCION", "FECHA_BAJA")

@dataclass
class Job:
    id_peticion: int
    id_empresa: int
    ruc: str

@contextmanager
def connection():
    value = os.environ.get("BOT_SQL_CONNECTION_STRING")
    if not value:
        config = ROOT / ".env"
        if config.is_file():
            for line in config.read_text(encoding="utf-8-sig").splitlines():
                key, separator, setting = line.strip().partition("=")
                if separator and key.strip() == "BOT_SQL_CONNECTION_STRING":
                    value = setting.strip().strip('"').strip("'")
                    break
    if not value:
        raise RuntimeError("Configure BOT_SQL_CONNECTION_STRING en .env o en el entorno")
    db = pyodbc.connect(value, autocommit=False, timeout=20)
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

def rows(cursor):
    names = [c[0] for c in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]

def select_job():
    with connection() as db:
        cur = db.cursor()
        result = rows(cur.execute("EXEC dbo.SP_CONSULTA_SUNAT_RUC"))
        db.commit()
        if result:
            r = result[0]
            return Job(int(r["IdPeticion"]), int(r["IdEmpresa"]), str(r["Ruc"]).strip()), True
        pending = cur.execute("""SELECT CASE WHEN EXISTS
            (SELECT 1 FROM dbo.PETICION_CONSULTA_RUC_SUNAT
             WHERE FLAG IS NULL AND PRIORIDAD IN (1, 2)
               AND (PETICION_TOMADA IS NULL OR PETICION_TOMADA = 0)) THEN 1 ELSE 0 END""").fetchval()
        return None, bool(pending)

def get_batch(after):
    with connection() as db:
        cur = db.cursor()
        return [Job(0, int(r["IdEmpresa"]), str(r["Ruc"]).strip())
                for r in rows(cur.execute("EXEC dbo.SP_SIGUIENTE_EMPRESA_ACTUALIZAR @UltimoId=?, @Cantidad=?", after, 20))]

def release(job):
    with connection() as db:
        db.cursor().execute("""UPDATE dbo.PETICION_CONSULTA_RUC_SUNAT
            SET PETICION_TOMADA=NULL, FECHA_INICIO=NULL
            WHERE ID_PETICION=? AND FLAG IS NULL""", job.id_peticion)
        db.commit()

def finish(job, error=None):
    with connection() as db:
        cur = db.cursor()
        cur.execute("EXEC dbo.SP_SCRAPPER_ACTUALIZAR__PETICION_SUNAT @IdPeticion=?", job.id_peticion)
        cur.execute("UPDATE dbo.PETICION_CONSULTA_RUC_SUNAT SET ERROR_CONSULTA=? WHERE ID_PETICION=?",
                    error, job.id_peticion)
        db.commit()

def clean(node):
    return " ".join(node.get_text(" ", strip=True).split()) if node else ""

def parse_main(html):
    soup = BeautifulSoup(html, "html.parser")
    found = {}
    labels = {
        "Número de RUC": "EMPRESA", "Nombre Comercial": "NOMBRE_COMERCIAL",
        "Fecha de Inscripción": "FECHA_INSCRIPCION",
        "Fecha de Inicio de Actividades": "FECHA_INICIO",
        "Estado del Contribuyente": "ESTADO",
        "Condición del Contribuyente": "CONDICION",
        "Tipo Contribuyente": "TIPO", "Domicilio Fiscal": "DOMICILIO_FISCAL",
        "Sistema Emisión de Comprobante": "FACTURACION",
        "Actividad Comercio Exterior": "COMERCIO_EXTERIOR",
        "Sistema Contabilidad": "CONTABILIDAD",
    }
    for heading in soup.select("div.list-group-item h4.list-group-item-heading"):
        label = clean(heading).rstrip(":")
        parent = heading.parent
        sibling = parent.find_next_sibling("div") if parent else None
        if not sibling:
            continue
        value = clean(sibling)
        if label in labels:
            found[labels[label]] = value
        if label == "Actividad(es) Económica(s)":
            cells = [clean(td) for td in sibling.select("table td")]
            for key, index in (("GIRO", 0), ("CIIU2", 1), ("CIIU3", 0)):
                found[key] = cells[index] if len(cells) > index else None
    if found.get("EMPRESA"):
        found["EMPRESA"] = found["EMPRESA"].partition("-")[2].strip() or found["EMPRESA"]
    if found.get("ESTADO"):
        match = re.search(r"\b\d{2}/\d{2}/\d{4}\b", found["ESTADO"])
        if match:
            found["FECHA_BAJA"] = match.group()
        found["ESTADO"] = found["ESTADO"].splitlines()[0].strip()
    return found

def table_rows(html, minimum):
    soup = BeautifulSoup(html, "html.parser")
    return [[clean(td) for td in tr.select("td")] for tr in soup.select("table tbody tr")
            if len(tr.select("td")) >= minimum]

def worker_rows(rows, enterprise_id, ruc):
    result = []
    for row in rows:
        values = [str(value).replace(",", "").replace(" ", "").strip() for value in row[1:4]]
        if not all(value.isdecimal() for value in values):
            log.warning("RUC=%s periodo=%s: cifras de trabajadores no numéricas (%s); fila omitida",
                        ruc, row[0], row[1:4])
            continue
        result.append((enterprise_id, row[0], *(int(value) for value in values)))
    return result

def parse_sunat_date(value):
    if value is None or str(value).strip().casefold() in ("", "no declara", "-"):
        return None
    return datetime.strptime(str(value).strip(), "%d/%m/%Y").date()

def save(job, ficha, invalid=False):
    for attempt in range(3):
        try:
            return _save_once(job, ficha, invalid)
        except pyodbc.Error as error:
            if attempt == 2 or not any("1205" in str(part) for part in error.args):
                raise
            delay = 0.5 * (2 ** attempt)
            log.warning("Deadlock al guardar RUC=%s; reintento %s/2 en %.1f s", job.ruc, attempt + 1, delay)
            time.sleep(delay)

def _save_once(job, ficha, invalid=False):
    data = parse_main(ficha.html_principal) if ficha else {}
    if not invalid and not data.get("EMPRESA"):
        raise ValueError("La ficha no contiene razón social; se reintentará")
    with connection() as db:
        cur = db.cursor()
        for key in ("FECHA_INICIO", "FECHA_INSCRIPCION", "FECHA_BAJA"):
            data[key] = parse_sunat_date(data.get(key))
        args = [job.id_empresa, job.ruc] + [data.get(key) for key in COLUMNS] + [0 if invalid else 1]
        placeholders = ",".join("?" for _ in args)
        # Los parámetros se pasan por nombre para respetar el contrato del SP.
        names = ["IdEmpresa", "RUC"] + list(COLUMNS) + ["CAMBIAR"]
        statement = "EXEC dbo.SP_SCRAPPER_ACTUALIZARRUC_V2 " + ", ".join(
            "@" + name + "=?" for name in names) + ", @ID_EMPRESA_SALIDA=? OUTPUT"
        output = cur.execute("DECLARE @id INT; " + statement.replace("@ID_EMPRESA_SALIDA=? OUTPUT", "@ID_EMPRESA_SALIDA=@id OUTPUT")
                             + "; SELECT @id", args).fetchone()
        enterprise_id = int(output[0] or 0)
        if ficha and job.ruc.startswith("20") and enterprise_id:
            extra = ficha.adicionales
            if any(not extra.get(action) for action in ACTIONS if action != "getLocAnex"):
                raise ValueError("Faltan tablas adicionales de SUNAT")
            reps = table_rows(extra["getRepLeg"], 5)
            workers = table_rows(extra["getCantTrab"], 4)
            addresses = table_rows(extra["getLocAnex"], 4) if extra.get("getLocAnex") else []
            cur.execute("EXEC dbo.SP_REPRESENTANTE_DELETE @ID_EMPRESA=?", enterprise_id)
            if reps:
                cur.executemany("""INSERT INTO dbo.REPRESENTANTE
                    (ID_EMPRESA,CARGO,TIPO_DOC,DOCUMENTO,FECHA,NOMBRE) VALUES (?,?,?,?,?,?)""",
                    [(enterprise_id, r[3], r[0], r[1], r[4], r[2]) for r in reps])
            worker_values = worker_rows(workers, enterprise_id, job.ruc)
            if worker_values:
                cur.executemany("""INSERT INTO dbo.EMPRESA_NUMERO_TRABAJADORES
                    (ID_EMPRESA,PERIODO,N_TRABAJADORES,N_PENSIONISTA,N_PRESTADORES_SERVICIO)
                    VALUES (?,?,?,?,?)""",
                    worker_values)
            if addresses:
                cur.executemany("""INSERT INTO dbo.EMPRESA_DIR_ANEXO
                    (ID_EMPRESA,CODIGO,TIPO_ESTABLECIMIENTO,DIRECCION,ACTIVIDAD_ECONOMICA)
                    VALUES (?,?,?,?,?)""",
                    [(enterprise_id, *r[:4]) for r in addresses])
        db.commit()
        return enterprise_id

class Coordinator:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.cursor_path = STATE / "recorrido.json"
        self.retry_path = STATE / "reintentos-barrido.json"
        self.cursor = json.loads(self.cursor_path.read_text())["last_id"] if self.cursor_path.exists() else 0
        self.loaded = self.cursor
        self.batch = []
        self.done = set()
        self.retries = json.loads(self.retry_path.read_text()) if self.retry_path.exists() else {}
        self.next_cycle = 0
        self.stop = asyncio.Event()

    def write_json(self, path, value):
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        temp.replace(path)

    async def next(self):
        async with self.lock:
            job, pending = await asyncio.to_thread(select_job)
            if job:
                return job
            if pending:
                return None
            now = time.monotonic()
            due = next((key for key, value in self.retries.items() if value["due"] <= time.time()), None)
            if due:
                value = self.retries[due]
                value["due"] = time.time() + 60
                self.write_json(self.retry_path, self.retries)
                return Job(0, int(due), value["ruc"])
            if not self.batch:
                if now < self.next_cycle:
                    return None
                self.batch = await asyncio.to_thread(get_batch, self.loaded)
                if not self.batch:
                    self.loaded = self.cursor = 0
                    self.write_json(self.cursor_path, {"last_id": 0})
                    self.next_cycle = now + 10
                    log.info("Recorrido completo; nuevo ciclo en 10 segundos")
                    return None
                self.loaded = self.batch[-1].id_empresa
            for item in self.batch:
                if item.id_empresa not in self.done and not getattr(item, "assigned", False):
                    item.assigned = True
                    return item
            return None

    async def complete(self, job, success):
        async with self.lock:
            if job.id_peticion:
                return
            if success:
                self.retries.pop(str(job.id_empresa), None)
            else:
                self.retries[str(job.id_empresa)] = {"ruc": job.ruc, "due": time.time() + 60}
            self.write_json(self.retry_path, self.retries)
            self.done.add(job.id_empresa)
            while self.batch and self.batch[0].id_empresa in self.done:
                first = self.batch.pop(0)
                self.done.remove(first.id_empresa)
                self.cursor = first.id_empresa
                self.write_json(self.cursor_path, {"last_id": self.cursor})

async def worker(index, coordinator, pool):
    while not coordinator.stop.is_set():
        try:
            job = await coordinator.next()
            if not job:
                await asyncio.sleep(.2)
                continue
            log.info("Worker-%s %s IdEmpresa=%s RUC=%s", index,
                     "petición" if job.id_peticion else "barrido", job.id_empresa, job.ruc)
            ok = False
            error_text = None
            can_finish = True
            for attempt in range(3 if job.id_peticion else 1):
                ficha = None
                try:
                    ficha = await pool.query(job.ruc)
                    enterprise_id = await asyncio.to_thread(save, job, ficha)
                    error_text = ficha.error_adicional
                    log.info("Worker-%s guardado IdEmpresa=%s RUC=%s", index, enterprise_id, job.ruc)
                    ok = True
                    break
                except SunatInputError as exc:
                    error_text = f"RUC inválido: {exc}"[:1000]
                    log.warning("Worker-%s RUC inválido=%s: %s", index, job.ruc, exc)
                    if job.id_peticion:
                        try:
                            await asyncio.to_thread(save, job, None, True)
                            ok = True
                        except Exception:
                            can_finish = False
                            log.exception("Worker-%s no pudo registrar RUC inválido=%s", index, job.ruc)
                    else:
                        ok = True
                    break
                except Exception as exc:
                    error_text = f"Consulta fallida tras {attempt + 1} intento(s): {exc}"[:1000]
                    log.exception("Worker-%s error RUC=%s intento=%s", index, job.ruc, attempt + 1)
                    if ficha is not None:
                        can_finish = False
                        break
                    if attempt < 2 and job.id_peticion:
                        await asyncio.sleep(1)
            if job.id_peticion:
                if can_finish and (ok or error_text):
                    await asyncio.to_thread(finish, job, error_text)
                else:
                    await asyncio.to_thread(release, job)
            else:
                await coordinator.complete(job, ok)
        except Exception:
            log.exception("Worker-%s error de coordinación", index)
            await asyncio.sleep(5)

async def main():
    coordinator = Coordinator()
    pool = BrowserPool(count=4)
    await pool.start()
    loop = asyncio.get_running_loop()
    for kind in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(kind, coordinator.stop.set)
        except NotImplementedError:
            pass
    tasks = [asyncio.create_task(worker(i + 1, coordinator, pool)) for i in range(4)]
    log.info("Bot Python iniciado: 4 navegadores; barrido de EMPRESA en lotes de 20")
    try:
        await coordinator.stop.wait()
    finally:
        await asyncio.gather(*tasks)
        await pool.close()

if __name__ == "__main__":
    asyncio.run(main())


