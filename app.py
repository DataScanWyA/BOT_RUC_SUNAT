"""Servicio local de consulta. No accede a SQL Server ni modifica peticiones."""
import asyncio
import logging
import os
import time
import unicodedata
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path

from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from playwright.async_api import Error as BrowserError, TimeoutError as BrowserTimeout
from browser_windows import BrowserWindowMinimizer, headless_enabled

URL = "https://e-consultaruc.sunat.gob.pe/cl-ti-itmrconsruc/FrameCriterioBusquedaWeb.jsp"
ACTIONS = ("getRepLeg", "getCantTrab", "getLocAnex")
log = logging.getLogger("uvicorn.error")


class Consulta(BaseModel):
    ruc: str = Field(pattern=r"^[0-9]{11}$")


class Ficha(BaseModel):
    ruc: str
    html_principal: str
    adicionales: dict[str, str]
    tiempo_ms: int
    error_adicional: str | None = None


class SunatError(Exception):
    pass


class SunatInputError(SunatError):
    """SUNAT rechazó el RUC; no significa que el navegador esté caído."""


async def submit_search(page, ruc):
    dialog_event = asyncio.Event()
    dialog_messages = []
    http_event = asyncio.Event()
    http_status = []

    async def on_dialog(dialog):
        dialog_messages.append(dialog.message)
        try:
            await dialog.dismiss()
        finally:
            dialog_event.set()

    def on_response(response):
        if response.status >= 400 and response.request.is_navigation_request():
            http_status.append(response.status)
            http_event.set()

    def raise_dialog():
        message = " ".join(dialog_messages[-1].split())[:500]
        normalized = message.lower()
        if "ruc" in normalized and any(word in normalized for word in ("válido", "valido", "incorrecto", "inválido", "invalido")):
            raise SunatInputError(f"SUNAT rechazó el RUC {ruc}: {message}")
        raise SunatError(f"SUNAT mostró un aviso: {message}")

    page.on("dialog", on_dialog)
    page.on("response", on_response)
    tasks = []
    try:
        await page.locator("button:has-text('Buscar'), input[type='submit'][value*='Buscar'], input[type='button'][value*='Buscar']").first.click(no_wait_after=True)
        if dialog_event.is_set():
            raise_dialog()
        # Esperar contenido reconocible también funciona cuando la ficha se actualiza
        # sin navegación completa. Un alert de validación compite con esa espera.
        tasks = [asyncio.create_task(page.wait_for_function("""ruc => {
            const text = document.body?.innerText || '';
            const title = document.title.toLowerCase();
            return [...document.querySelectorAll('div.list-group-item')].some(
                item => item.innerText.includes('Número de RUC') && item.innerText.includes(ruc))
                || !!document.querySelector('#challenge-form, #cf-challenge-running, #cf-error-details')
                || ['just a moment', 'un momento', 'attention required', 'access denied'].some(s => title.includes(s))
                || /ruc.{0,50}(no existe|no se encuentra|no es v[aá]lido)/i.test(text);
        }""", arg=ruc, timeout=0)),
                 asyncio.create_task(dialog_event.wait()), asyncio.create_task(http_event.wait())]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if dialog_event.is_set():
            raise_dialog()
        if http_event.is_set():
            raise SunatError(f"SUNAT respondió HTTP {http_status[-1]} en la búsqueda")
        await tasks[0]
        html = await page.content()
        validate_html(html, 200)
        validate_main(html, ruc)
        return html
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        page.remove_listener("dialog", on_dialog)
        page.remove_listener("response", on_response)


def validate_html(html: str, status: int) -> None:
    if status >= 400:
        raise SunatError(f"SUNAT respondió HTTP {status}; no se obtuvieron datos válidos")
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text().lower() if soup.title else ""
    if (soup.select_one("#challenge-form, #cf-challenge-running, #cf-error-details")
            or any(marker in title for marker in (
                "just a moment", "un momento", "attention required", "access denied"))):
        raise SunatError("SUNAT requiere verificación de seguridad; consulta no completada")
    if not html.strip():
        raise SunatError("SUNAT devolvió una respuesta vacía")


def validate_main(html: str, ruc: str) -> None:
    soup = BeautifulSoup(html, "html.parser")
    message = " ".join(soup.get_text(" ", strip=True).split()).lower()
    normalized = "".join(char for char in unicodedata.normalize("NFD", message)
                         if not unicodedata.combining(char))
    if (f"numero de ruc {ruc} consultado no es valido" in normalized
            or f"ruc {ruc} no es valido" in normalized):
        raise SunatInputError(f"SUNAT rechazó el RUC {ruc}: número no válido")
    # No aceptar el formulario inicial, un desafío ni una página de error como ficha.
    items = soup.select("div.list-group-item")
    if not any("Número de RUC" in item.get_text() and ruc in item.get_text() for item in items):
        raise SunatError("SUNAT no devolvió la ficha del RUC solicitado")


def validate_additional(html: str, action: str = "adicional") -> None:
    soup = BeautifulSoup(html, "html.parser")
    text = " ".join(soup.get_text(" ", strip=True).lower().split())
    # SUNAT mezcla "encontro información" y "encontró informacion". Conservar
    # el HTML original, pero comparar los mensajes sin depender de las tildes.
    text = "".join(char for char in unicodedata.normalize("NFD", text)
                   if not unicodedata.combining(char))
    # SUNAT no genera tabla cuando no hubo declaraciones en los últimos 12
    # períodos. Esta respuesta es distinta de un fallo del servicio.
    no_worker_declarations = (
        action == "getCantTrab"
        and "cantidad de trabajadores" in text
        and "no existen declaraciones presentadas por el contribuyente consultado" in text
    )
    if soup.select_one("table tbody") is None and not no_worker_declarations and not any(marker in text for marker in (
            "no se encontro informacion",
            "no tiene representantes", "no tiene establecimientos anexos")):
        for element in soup.select("script, style"):
            element.decompose()
        summary = " ".join(soup.get_text(" ", strip=True).split())[:350]
        raise SunatError(f"SUNAT devolvió {action} no reconocido. Respuesta: {summary}")


class BrowserService:
    def __init__(self, profile=None, recycle_offset=3600):
        self.profile = profile
        self.recycle_offset = recycle_offset
        self.next_recycle = None
        self.context = None
        self.manager = None
        self.lock = asyncio.Lock()
        # La admisión de consultas no debe confundirse con una breve prueba de salud.
        self.query_lock = asyncio.Lock()
        self.healthy = False
        self.health_timeouts = 0
        self.recovering_since = None
        # Una ficha con muchos locales anexos puede superar 30s aun respondiendo bien.
        # El plazo cubre ficha principal y las tres consultas adicionales juntas.
        self.timeout = float(os.getenv("BOT_SERVICE_TIMEOUT_SECONDS", "120"))
        if not 1 <= self.timeout <= 120:
            raise ValueError("BOT_SERVICE_TIMEOUT_SECONDS debe estar entre 1 y 120")

    async def start(self):
        from camoufox.async_api import AsyncCamoufox
        profile = Path(self.profile or os.getenv("BOT_CAMOUFOX_PROFILE", str(
            Path(os.getenv("LOCALAPPDATA", str(Path.home()))) /
            "BOT_DTS_ConsultaRucSunat" / "CamoufoxProfile"))).resolve()
        profile.mkdir(parents=True, exist_ok=True)
        self.manager = AsyncCamoufox(
            headless=headless_enabled(),
            persistent_context=True, user_data_dir=str(profile),
        )
        self.context = await self.manager.__aenter__()
        context = self.context
        context.on("close", lambda *_: self._closed(context))
        self.healthy = True
        self.health_timeouts = 0
        if self.next_recycle is None:
            self.next_recycle = time.monotonic() + self.recycle_offset
        log.info("Camoufox iniciado en modo %s. Perfil=%s",
                 "oculto (headless)" if headless_enabled() else "normal, con minimización automática", profile)

    def _closed(self, context):
        if self.context is context:
            self.healthy = False
            log.error("Camoufox se cerró inesperadamente; se recuperará automáticamente")

    async def close(self):
        self.healthy = False
        self.context = None
        if self.manager:
            # Conservar manager si falla: no abrir el perfil sobre un proceso sin cerrar.
            async with asyncio.timeout(15):
                await self.manager.__aexit__(None, None, None)
            self.manager = None

    async def recover(self):
        log.warning("Recuperando navegador Camoufox")
        self.recovering_since = time.monotonic()
        try:
            async with asyncio.timeout(90):
                await self.close()
                await self.start()
                self.next_recycle = time.monotonic() + 3600
        finally:
            self.recovering_since = None
        log.info("Navegador recuperado; listo para nuevas consultas")

    async def _close_page(self, page):
        if page is not None and not page.is_closed():
            try:
                async with asyncio.timeout(5):
                    await page.close()
            except Exception:
                self.healthy = False
                log.exception("No se pudo cerrar la pestaña; se renovará el navegador")

    async def check_health(self):
        if self.context is None or not self.healthy:
            return False
        if self.query_lock.locked() or self.lock.locked():
            return True  # No interferir con una consulta o recuperación en curso.
        async with self.lock:
            page = None
            try:
                async with asyncio.timeout(15):
                    page = await self.context.new_page()
                    await page.evaluate("1 + 1")  # Comprobación local, sin SUNAT ni SQL.
                self.health_timeouts = 0
            except (TimeoutError, BrowserTimeout):
                self.health_timeouts += 1
                # Abrir una pestaña puede tardar con cuatro navegadores arrancando.
                # Confirmar el bloqueo; no renovar por una única prueba lenta.
                if self.health_timeouts >= 3:
                    self.healthy = False
                log.warning("Prueba local lenta Perfil=%s Intentos=%s/3; navegador_sano=%s",
                            self.profile or "principal", self.health_timeouts, self.healthy)
            except Exception:
                self.healthy = False
                log.exception("Falló la comprobación local del navegador")
            finally:
                await self._close_page(page)
        return self.healthy

    async def maintain(self):
        while True:
            await asyncio.sleep(30)
            try:
                if not await self.check_health() and not self.lock.locked():
                    async with self.lock:
                        await self.recover()
                log.info("HEARTBEAT perfil=%s navegador=%s ocupado=%s",
                         self.profile or "principal", self.healthy, self.lock.locked())
            except Exception:
                self.healthy = False
                log.exception("No se pudo recuperar el navegador; se reintentará")

    async def query(self, ruc: str) -> Ficha:
        # Solo otra consulta provoca "ocupado". Una prueba de salud ya iniciada
        # termina primero (máximo 15s + 5s de limpieza), sin rechazar la consulta.
        if self.query_lock.locked():
            raise HTTPException(503, "Servicio ocupado; reintente desde la cola del bot")
        if self.recovering_since is not None:
            raise HTTPException(503, "Navegador recuperándose; reintente desde la cola del bot")
        async with self.query_lock, self.lock:
            started = time.monotonic()
            page = None
            stage = "preparar navegador"
            try:
                if self.context is None or not self.healthy:
                    await self.recover()
                elif time.monotonic() >= self.next_recycle:
                    log.info("Renovación programada de Camoufox. Perfil=%s", self.profile or "principal")
                    await self.recover()
                async with asyncio.timeout(self.timeout):
                    # Una apertura lenta no debe obligar a devolver la petición a
                    # la cola durante 60s. Reintentar solo el formulario inicial,
                    # antes de enviar el RUC, sin reiniciar el plazo total de 120s.
                    for attempt in range(1, 3):
                        stage = f"crear pestaña SUNAT (intento {attempt}/2)"
                        page = await self.context.new_page()
                        stage = f"abrir formulario SUNAT (intento {attempt}/2)"
                        try:
                            response = await page.goto(URL, wait_until="domcontentloaded", timeout=30000)
                            break
                        except BrowserTimeout as exc:
                            if attempt == 2:
                                raise
                            log.warning("RUC=%s Formulario lento; reintento 2/2 con pestaña nueva "
                                        "dentro del plazo total de %ss. Perfil=%s Detalle=%s",
                                        ruc, self.timeout, self.profile or "principal", str(exc)[:1500])
                            await self._close_page(page)
                            page = None
                            if not self.healthy:
                                raise  # El mantenimiento recuperará el navegador.
                    validate_html(await page.content(), response.status if response else 200)
                    field = page.locator("input[name='search1'], input#search1, input[placeholder*='RUC']").first
                    stage = "ingresar RUC"
                    await field.fill(ruc)
                    stage = "buscar y esperar respuesta de SUNAT"
                    main = await submit_search(page, ruc)
                    additional = {}
                    additional_error = None
                    if ruc.startswith("20"):
                        for action in ACTIONS:
                            stage = action
                            for attempt in range(3 if action == "getLocAnex" else 1):
                                try:
                                    result = await page.evaluate("""async ({ruc, action}) => {
                                const body = new URLSearchParams({accion: action,
                                    contexto: 'ti-it', modo: '1', desRuc: '', nroRuc: ruc});
                                const response = await fetch('/cl-ti-itmrconsruc/jcrS00Alias', {
                                    method: 'POST', body, credentials: 'include'});
                                // Algunas páginas de SUNAT envían bytes Windows-1252 sin
                                // un charset consistente. response.text() siempre usa UTF-8
                                // y destruye los acentos del mensaje "No se encontró información".
                                const bytes = await response.arrayBuffer();
                                let html = new TextDecoder('utf-8').decode(bytes);
                                if (html.includes('\uFFFD')) {
                                    html = new TextDecoder('windows-1252').decode(bytes);
                                }
                                return {status: response.status, html};
                                    }""", {"ruc": ruc, "action": action})
                                    validate_html(result["html"], result["status"])
                                    validate_additional(result["html"], action)
                                    additional[action] = result["html"]
                                    break
                                except SunatError as exc:
                                    if action != "getLocAnex":
                                        raise
                                    if attempt == 2:
                                        additional_error = f"No se obtuvieron locales anexos tras 3 intentos: {exc}"[:1000]
                                        log.warning("RUC=%s %s", ruc, additional_error)
                                    else:
                                        await asyncio.sleep(1)
                    self.health_timeouts = 0
                    return Ficha(ruc=ruc, html_principal=main, adicionales=additional,
                                 tiempo_ms=round((time.monotonic() - started) * 1000),
                                 error_adicional=additional_error)
            except (TimeoutError, BrowserTimeout) as exc:
                # Una consulta lenta no demuestra que el proceso del navegador murió.
                log.warning("RUC=%s Tiempo agotado Etapa=%s URL=%s Perfil=%s Transcurrido=%sms "
                            "Detalle=%s; se comprobará salud local sin reiniciar por defecto",
                            ruc, stage, page.url if page else "sin página", self.profile or "principal",
                            round((time.monotonic() - started) * 1000),
                            str(exc)[:1500] or "Se agotó el plazo total de la consulta")
                raise
            except BrowserError:
                self.healthy = False
                log.exception("RUC=%s Falló el navegador; se renovará antes de otra consulta", ruc)
                raise
            finally:
                await self._close_page(page)


class BrowserPool:
    """Cuatro navegadores aislados: cookies, páginas y recuperación independientes."""

    def __init__(self, count=4):
        if not 1 <= count <= 4:
            raise ValueError("El servicio admite entre 1 y 4 workers")
        root = Path(os.getenv("BOT_CAMOUFOX_PROFILE", str(
            Path(os.getenv("LOCALAPPDATA", str(Path.home()))) /
            "BOT_DTS_ConsultaRucSunat" / "CamoufoxProfile"))).resolve()
        self.workers = [BrowserService(root / f"Worker-{i + 1}", recycle_offset=(i + 1) * 900)
                        for i in range(count)]
        self.busy = set()
        self.inflight = {}
        self.closing = False
        # Solo fichas completas y exitosas. Plazo breve para los reenvíos del usuario.
        self.cache = OrderedDict()
        self.cache_seconds = float(os.getenv("BOT_QUERY_CACHE_SECONDS", "15"))
        if not 0 <= self.cache_seconds <= 60:
            raise ValueError("BOT_QUERY_CACHE_SECONDS debe estar entre 0 y 60")
        self.cache_limit = 32

    @property
    def recovering_since(self):
        if any(worker.healthy for worker in self.workers):
            return None
        times = [worker.recovering_since for worker in self.workers
                 if worker.recovering_since is not None]
        return min(times) if times else None

    async def start(self):
        self.closing = False
        tasks = [asyncio.create_task(worker.start()) for worker in self.workers]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(*(worker.close() for worker in self.workers), return_exceptions=True)
            raise
        log.info("Servicio preparado con %s workers y perfiles independientes; modo=%s",
                 len(self.workers), "headless" if headless_enabled() else "minimizado")

    async def close(self):
        self.closing = True
        queries = list(self.inflight.values())
        for query in queries:
            query.cancel()
        await asyncio.gather(*queries, return_exceptions=True)
        self.inflight.clear()
        self.busy.clear()
        self.cache.clear()
        results = await asyncio.gather(*(worker.close() for worker in self.workers), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def check_health(self):
        # /health es una lectura rápida del estado mantenido en segundo plano.
        # No abrir cuatro pestañas por cada consulta del supervisor y del bot.
        return any(worker.healthy for worker in self.workers)

    async def maintain(self):
        async def maintain_worker(index, worker):
            if index:
                await asyncio.sleep(index * 7.5)
            await worker.maintain()
        await asyncio.gather(*(maintain_worker(index, worker)
                               for index, worker in enumerate(self.workers)))

    async def query(self, ruc):
        if self.closing:
            raise HTTPException(503, "Servicio cerrándose; reintente desde la cola del bot")
        now = time.monotonic()
        def response(result):
            return result.model_copy(deep=True, update={
                "tiempo_ms": round((time.monotonic() - now) * 1000)})
        for key, (expires, _) in list(self.cache.items()):
            if expires <= now:
                del self.cache[key]
        if ruc in self.cache:
            self.cache.move_to_end(ruc)
            log.info("RUC=%s Resultado reciente reutilizado; sin nueva consulta a SUNAT", ruc)
            return response(self.cache[ruc][1])
        if ruc in self.inflight:
            log.info("RUC=%s Consulta repetida; compartiendo consulta SUNAT en curso", ruc)
            return response(await asyncio.shield(self.inflight[ruc]))
        available = [i for i in range(len(self.workers))
                     if i not in self.busy and self.workers[i].recovering_since is None]
        if not available:
            raise HTTPException(503, "Todos los workers están ocupados o recuperándose; reintente desde la cola del bot")
        index = min(available, key=lambda i: not self.workers[i].healthy)
        # No hay await entre comprobar y reservar: admisión atómica en el event loop.
        self.busy.add(index)
        log.info("Navegador-%s RUC=%s Consulta asignada Activos=%s/%s",
                 index + 1, ruc, len(self.busy), len(self.workers))
        async def execute():
            try:
                result = await self.workers[index].query(ruc)
                if self.cache_seconds > 0:
                    self.cache[ruc] = (time.monotonic() + self.cache_seconds, result.model_copy(deep=True))
                    while len(self.cache) > self.cache_limit:
                        self.cache.popitem(last=False)
                return result
            finally:
                self.busy.remove(index)
                self.inflight.pop(ruc, None)

        task = asyncio.create_task(execute())
        self.inflight[ruc] = task
        # Si un cliente se desconecta, otros siguen esperando la misma consulta.
        # Observar la excepción incluso cuando ya no queda ningún cliente esperando.
        task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        return response(await asyncio.shield(task))


def create_app(service=None):
    browser = service if service is not None else BrowserPool()

    @asynccontextmanager
    async def lifespan(app):
        maintenance = None
        minimization = None
        try:
            log.info("Iniciando aplicación SUNAT")
            if os.name == "nt" and not headless_enabled() and isinstance(browser, (BrowserService, BrowserPool)):
                minimization = asyncio.create_task(BrowserWindowMinimizer().run())
            async with asyncio.timeout(120):
                await browser.start()
            if isinstance(browser, (BrowserService, BrowserPool)):
                maintenance = asyncio.create_task(browser.maintain())
            yield
        except Exception:
            log.exception("Error de ciclo de vida del servicio")
            raise
        finally:
            if maintenance:
                maintenance.cancel()
                try:
                    await maintenance
                except asyncio.CancelledError:
                    pass
            log.info("Deteniendo aplicación SUNAT")
            try:
                await browser.close()
            finally:
                if minimization:
                    minimization.cancel()
                    await asyncio.gather(minimization, return_exceptions=True)
            log.info("Aplicación SUNAT detenida normalmente")

    app = FastAPI(title="SUNAT Consulta RUC", version="1.0.0", lifespan=lifespan)

    @app.get("/health")
    async def health():
        if isinstance(browser, (BrowserService, BrowserPool)) and browser.recovering_since is not None:
            return JSONResponse(status_code=503, content={"status": "recovering", "browser": "camoufox",
                "recovery_age_seconds": round(time.monotonic() - browser.recovering_since)})
        healthy = await browser.check_health() if isinstance(browser, (BrowserService, BrowserPool)) else browser.context is not None
        if not healthy:
            if isinstance(browser, (BrowserService, BrowserPool)):
                # Incluye el intervalo de espera antes del siguiente intento de maintain().
                # El supervisor limita el margen total, aunque este estado se repita.
                return JSONResponse(status_code=503, content={"status": "recovering",
                    "browser": "camoufox", "message": "Navegador pendiente de recuperación"})
            raise HTTPException(503, "Navegador no disponible")
        status = {"status": "ok", "browser": "camoufox"}
        if isinstance(browser, BrowserPool):
            status.update(workers_total=len(browser.workers), workers_busy=len(browser.busy),
                          workers_healthy=sum(worker.healthy for worker in browser.workers))
        return status

    @app.post("/consulta", response_model=Ficha)
    async def consulta(request: Consulta):
        log.info("RUC=%s Consulta iniciada", request.ruc)
        try:
            result = await browser.query(request.ruc)
            log.info("RUC=%s Resultado=OK Total=%sms", request.ruc, result.tiempo_ms)
            return result
        except (TimeoutError, BrowserTimeout):
            log.warning("RUC=%s Tiempo de consulta agotado (HTTP 504)", request.ruc)
            raise HTTPException(504, "Se agotó el tiempo de consulta de SUNAT")
        except SunatInputError as exc:
            log.warning("RUC=%s DATO_INVALIDO %s", request.ruc, exc)
            raise HTTPException(422, {"code": "RUC_INVALIDO", "message": str(exc)})
        except SunatError as exc:
            log.warning("RUC=%s %s", request.ruc, exc)
            raise HTTPException(502, str(exc))
        except HTTPException:
            raise
        except Exception:
            log.exception("Error consultando SUNAT RUC=%s", request.ruc)
            raise HTTPException(502, "Falló la navegación de SUNAT; consulte el log del servicio")

    return app


app = create_app()
