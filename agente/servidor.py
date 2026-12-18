"""Servidor del webhook: funciona igual con Zernio o con Meta.

Cada conexión:
  * Tiene PLAZO_CABECERAS (10 s) EN TOTAL para mandar la línea de petición y las cabeceras.
    Quien las manda gota a gota (slowloris) se corta al cumplirse, mande lo que mande.
  * Hay a lo más MAX_CONEXIONES (64) a la vez, cada una con su hilo. Mientras una conexión
    todavía está mandando (cabeceras o cuerpo) se puede cortar. Si llega una más y están
    las 64 ocupadas, se corta la más vieja de las que siguen mandando, sin importar su edad
    (así /salud y los webhooks de verdad siempre entran: lo que cuesta poco es abrir y
    mandar despacio, y eso es justo lo que se corta). Solo si las 64 ya están contestando,
    503 al instante, sin hilo.

Qué pasa con cada POST que llega:
  0. Antes de leer el cuerpo: Content-Length duplicado → 400; Content-Length ausente → 411;
     negativo o no numérico → 400; más de 1 MB → 413. Si no trae las cabeceras de firma del
     proveedor (o vienen mal formadas) → 401 sin leer el cuerpo.
     El cuerpo tiene un plazo TOTAL corto (3 s más 1 s por cada 100 KB, nunca más de 10 s);
     si no llega completo → 400. Así nadie sin firma puede colgar hilos ni llenar la memoria.
  1. Se comprueba la firma (si no cuadra: 401 y no se toca nada).
     Si el JSON firmado no es un objeto o trae una forma rara → 400.
  2. El proveedor traduce el mensaje a un formato común (Entrante).
  3. Se descarta si ese evento ya se había recibido (los proveedores re-entregan).
  4. Se contesta 200 en ese momento, en milisegundos. Zernio y Meta esperan pocos segundos;
     si no les contestas, reintentan y el cliente recibiría la respuesta repetida.
  5. Ya con el 200 enviado, un grupo de hilos piensa la respuesta con Claude y la manda.
     Si mandarla falla, reintenta (2 s y 8 s después). Si aun así no sale, el evento se
     desmarca para que una nueva entrega del proveedor sí se atienda.

GET /salud (o /) dice si todo está bien: proveedor conectado, firma activada, memoria que
responde (SELECT 1 con tiempo corto), modelo. HTTP 200 con «ok»; 503 con «revisar».
Si la conexión con el proveedor falló, /salud la vuelve a revisar en segundo plano (a lo más
cada 30 s): cuando el proveedor regresa, /salud vuelve a 200 sola.
GET /webhook responde la verificación de Meta (hub.challenge).
"""
from __future__ import annotations

import contextlib
import io
import json
import logging
import socket
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .atender import Agente
from .config import Config
from .proveedores import SOLO_TEXTO, Entrante, Proveedor

log = logging.getLogger("agente")

MAXIMO_CUERPO = 1_000_000  # bytes; ningún webhook de texto se acerca a esto
REINTENTOS_ENVIO = (2, 8)  # segundos de espera antes del 2.º y 3.er intento de mandar la respuesta
TIEMPO_LECTURA = 10  # segundos máximos por cada lectura, y tope del plazo total del cuerpo
PLAZO_CABECERAS = 10  # segundos TOTALES para la línea de petición + cabeceras, lleguen como lleguen
PLAZO_CUERPO = 3.0  # segundos TOTALES para el cuerpo, más 1 s por cada BYTES_POR_SEGUNDO
BYTES_POR_SEGUNDO = 100_000  # velocidad mínima que se le pide a un cuerpo grande
MAX_CONEXIONES = 64  # conexiones (hilos) a la vez; ningún proveedor manda tantas juntas
ANTIGUEDAD_PARA_CORTAR = 0.0  # con todo lleno, se corta la más vieja de las que siguen mandando
ESPERA_MEMORIA = 2.0  # /salud: lo más que espera a que la memoria conteste
CACHE_MEMORIA = 2.0  # /salud: segundos que reusa la última revisión de la memoria
REVISAR_CONEXION_CADA = 30.0  # /salud: si el proveedor falló, se revisa de nuevo cada tantos segundos


def _es_hex(texto: str, largo: int) -> bool:
    return len(texto) == largo and all(c in "0123456789abcdef" for c in texto.lower())


def trae_firma(proveedor: str, headers: dict[str, str]) -> bool:
    """¿Trae las cabeceras de firma de su proveedor, con forma válida? Se mira ANTES de leer el cuerpo.

    No verifica nada (para eso hace falta el cuerpo): solo descarta lo que seguro no está firmado.
    Meta: X-Hub-Signature-256: sha256=<64 hex>. Zernio v2: webhook-id, webhook-timestamp (número)
    y webhook-signature (v1,...). Zernio v1: X-Zernio-Signature: <64 hex>. Un proveedor que no
    conocemos pasa siempre (se verifica después, con el cuerpo).
    """
    if proveedor == "meta":
        firma = headers.get("x-hub-signature-256", "").strip()
        return firma.startswith("sha256=") and _es_hex(firma[7:].strip(), 64)
    if proveedor == "zernio":
        if "webhook-signature" in headers:  # igual que zernio.firma_valida: v2 si trae esta cabecera
            ts = headers.get("webhook-timestamp", "").strip()
            return (bool(headers.get("webhook-id", "").strip()) and ts.isascii() and ts.isdigit()
                    and "v1," in headers.get("webhook-signature", ""))
        return _es_hex(headers.get("x-zernio-signature", "").strip(), 64)
    return True


class _Lector(io.RawIOBase):
    """Lee del socket con un plazo total (no por lectura) y se puede cortar desde otro hilo."""

    def __init__(self, sock: socket.socket, por_lectura: float):
        self.sock = sock
        self.por_lectura = por_lectura  # tope de cada recv (como antes), además del plazo total
        self.plazo: float | None = None  # time.monotonic() límite; None = sin plazo total
        self.cortada = False

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        if self.cortada:
            raise socket.timeout("conexión cortada para dar lugar a otra")
        if self.plazo is not None:
            queda = self.plazo - time.monotonic()
            if queda <= 0:
                raise socket.timeout("se acabó el plazo total")
            self.sock.settimeout(min(queda, self.por_lectura))
        n = self.sock.recv_into(b)
        if self.cortada:
            raise socket.timeout("conexión cortada para dar lugar a otra")
        return n


class _ServidorAcotado(ThreadingHTTPServer):
    """ThreadingHTTPServer con tope de conexiones a la vez (un hilo por conexión)."""

    daemon_threads = True
    request_queue_size = 128  # cola de conexiones por aceptar (la de fábrica es 5: con ráfagas se pierden)

    def __init__(self, direccion, manejador, maximo: int, antiguedad: float):
        self.maximo, self.antiguedad = maximo, antiguedad
        self._candado = threading.Lock()
        self._activas = 0  # lugares ocupados; nunca pasa de `maximo`
        # socket -> [inicio, _Lector o None]: conexiones que siguen mandando (cabeceras o cuerpo),
        # en orden de llegada. Esas se pueden cortar para dar lugar a otra.
        self._cortables: dict = {}
        self._cedidas: set = set()  # cortadas que ya cedieron su lugar a otra (no lo devuelven al salir)
        super().__init__(direccion, manejador)

    def activas(self) -> int:
        with self._candado:
            return self._activas

    def process_request(self, request, client_address):
        with self._candado:
            if self._activas < self.maximo:
                self._activas += 1
                hay_lugar = True
            else:
                hay_lugar = self._cortar_la_mas_vieja()  # la cortada le pasa su lugar: el total no cambia
            if hay_lugar:
                self._cortables[request] = [time.monotonic(), None]
        if not hay_lugar:
            return self._rechazar_lleno(request)
        try:
            super().process_request(request, client_address)
        except Exception:
            self._ya_salio(request)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._ya_salio(request)

    def _ya_salio(self, request) -> None:
        with self._candado:
            if request in self._cedidas:
                self._cedidas.discard(request)  # su lugar ya lo tiene otra
            else:
                self._activas -= 1
            self._cortables.pop(request, None)

    # lo llama el manejador
    def registrar_lector(self, request, lector: _Lector) -> None:
        with self._candado:
            if request in self._cortables:
                self._cortables[request][1] = lector
            else:
                lector.cortada = True  # la cortaron antes de que arrancara su hilo

    def ya_no_cortable(self, request) -> None:
        """Ya llegó todo lo que tenía que mandar: ahora se contesta y no se corta."""
        with self._candado:
            self._cortables.pop(request, None)

    def _cortar_la_mas_vieja(self) -> bool:
        """Con el candado tomado. Corta la conexión más vieja que sigue mandando (cabeceras o cuerpo)."""
        limite = time.monotonic() - self.antiguedad
        for sock, (inicio, lector) in self._cortables.items():  # en orden de llegada
            if inicio > limite:
                return False
            del self._cortables[sock]
            self._cedidas.add(sock)
            if lector is not None:
                lector.cortada = True
            try:
                sock.shutdown(socket.SHUT_RDWR)  # su recv() regresa ya y el hilo termina
            except OSError:
                pass
            return True
        return False

    def _rechazar_lleno(self, request) -> None:
        cuerpo = b'{"error": "demasiadas conexiones; intenta en unos segundos"}'
        try:
            request.setblocking(False)  # nunca esperar aquí: este es el hilo que acepta conexiones
            request.send(b"HTTP/1.0 503 Service Unavailable\r\nContent-Type: application/json\r\n"
                         b"Retry-After: 5\r\nConnection: close\r\nContent-Length: %d\r\n\r\n%s"
                         % (len(cuerpo), cuerpo))
        except OSError:
            pass
        self.shutdown_request(request)


class Webhook:
    def __init__(self, cfg: Config, proveedor: Proveedor, agente: Agente, hilos: int = 8):
        self.cfg, self.proveedor, self.agente = cfg, proveedor, agente
        self.trabajo = ThreadPoolExecutor(max_workers=hilos, thread_name_prefix="atiende")
        self.firma_ok, self.firma_detalle = proveedor.listo_para_webhook()
        self.conexion = {"ok": None, "detalle": "revisando…"}
        self.revisar_conexion_cada = REVISAR_CONEXION_CADA
        self._conexion_vista = time.monotonic()  # cuándo empezó la última revisión
        self._candado_conexion = threading.Lock()
        self._revisando = False
        self.reintentos = REINTENTOS_ENVIO
        self.tiempo_lectura = TIEMPO_LECTURA  # las pruebas lo bajan antes de crear_http()
        self.plazo_cabeceras = PLAZO_CABECERAS  # ídem
        self.plazo_cuerpo = PLAZO_CUERPO  # ídem
        self.max_conexiones = MAX_CONEXIONES  # ídem
        self.antiguedad_para_cortar = ANTIGUEDAD_PARA_CORTAR  # ídem
        self.espera_memoria = ESPERA_MEMORIA
        self.cache_memoria = CACHE_MEMORIA
        self._memoria_vista = (-1e9, (True, ""))  # (cuándo, (ok, detalle))

    # --- arranque -------------------------------------------------------------
    def revisar_conexion(self) -> None:
        with self._candado_conexion:
            self._revisando = True
            self._conexion_vista = time.monotonic()
        try:
            ok, detalle = self.proveedor.revisar_conexion()
        except Exception as ex:  # noqa: BLE001 -- una revisión que truena cuenta como falla
            ok, detalle = False, f"no pude revisar la conexión ({type(ex).__name__})"
        finally:
            with self._candado_conexion:
                self._revisando = False
        antes = self.conexion["ok"]
        self.conexion = {"ok": ok, "detalle": detalle}
        if ok and antes is False:
            log.info("Conexión recuperada: %s", detalle)
        elif ok != antes:
            (log.info if ok else log.error)("Conexión: %s", detalle)

    def _revisar_conexion_si_fallo(self) -> None:
        """Si la última revisión falló y ya pasó el tiempo de espera, revisa otra vez en segundo plano.

        Nunca espera al proveedor: /salud contesta con lo último que se sabe y, cuando el
        proveedor responda, la siguiente /salud ya lo dice.
        """
        if self.conexion["ok"] is not False:
            return
        with self._candado_conexion:
            if self._revisando or time.monotonic() - self._conexion_vista < self.revisar_conexion_cada:
                return
            self._revisando = True  # así dos /salud seguidas no lanzan dos revisiones
            self._conexion_vista = time.monotonic()
        threading.Thread(target=self.revisar_conexion, daemon=True, name="revisa-conexion").start()

    def revisar_memoria(self) -> tuple[bool, str]:
        """¿La memoria contesta? Barato: reusa la respuesta unos segundos y nunca espera más de 2 s."""
        cuando, resultado = self._memoria_vista
        if time.monotonic() - cuando < self.cache_memoria:
            return resultado
        viva = getattr(getattr(self.agente, "memoria", None), "viva", None)
        if viva is None:
            return True, "sin revisar"
        try:
            resultado = viva(self.espera_memoria)
        except Exception as ex:  # noqa: BLE001 -- /salud siempre contesta
            resultado = (False, f"la memoria no responde ({type(ex).__name__})")
        self._memoria_vista = (time.monotonic(), resultado)
        return resultado

    def salud(self) -> dict:
        self._revisar_conexion_si_fallo()
        problemas = []
        if self.conexion["ok"] is False:
            problemas.append(self.conexion["detalle"])
        if not self.firma_ok:
            problemas.append(self.firma_detalle)
        memoria_ok, memoria = self.revisar_memoria()
        if not memoria_ok:
            problemas.append(memoria)
        return {
            "estado": "ok" if not problemas else "revisar",
            "proveedor": self.proveedor.nombre,
            "conexion": self.conexion["detalle"],
            "memoria": memoria,
            "firma": self.firma_detalle if self.firma_ok else
                     ("SIN FIRMA (modo prueba)" if self.cfg.aceptar_sin_firma else self.firma_detalle),
            "cerebro": self.cfg.cerebro,
            "modelo": self.cfg.modelo,
            "problemas": problemas,
        }

    # --- un POST -------------------------------------------------------------
    def recibir(self, headers: dict[str, str], cuerpo: bytes) -> tuple[int, dict]:
        if not self.firma_ok and not self.cfg.aceptar_sin_firma:
            log.error("Webhook rechazado: %s.", self.firma_detalle)
            return 503, {"error": "el agente no tiene con qué verificar la firma"}
        try:
            firma_buena = self.proveedor.firma_valida(headers, cuerpo)
        except Exception as ex:  # noqa: BLE001 -- un header raro nunca tumba la conexión
            log.warning("Firma ilegible (%s): rechazado.", type(ex).__name__)
            firma_buena = False
        if self.firma_ok and not firma_buena:
            log.warning("Webhook con firma inválida: rechazado.")
            return 401, {"error": "firma inválida"}
        try:
            evento = json.loads(cuerpo)
        except (ValueError, RecursionError):  # JSON roto, UTF-8 roto o anidado sin fin
            return 400, {"error": "no es JSON"}
        if not isinstance(evento, dict):
            return 400, {"error": "el JSON tiene que ser un objeto {...}"}
        try:
            entrantes = self.proveedor.leer_webhook(evento)
        except Exception as ex:  # noqa: BLE001 -- una forma rara es 400, nunca una conexión cerrada
            log.warning("Webhook con forma inesperada (%s): rechazado.", type(ex).__name__)
            return 400, {"error": "no entiendo la forma del evento"}
        nuevos = [e for e in entrantes if not self.agente.memoria.ya_procesado(e.evento_id)]
        for e in nuevos:
            self.trabajo.submit(self.atender, e)
        return 200, {"recibidos": len(nuevos)}

    def atender(self, e: Entrante) -> None:
        try:
            e = self.proveedor.completar(e)
            if not e.es_texto:
                return self._solo_texto(e)
            if not e.texto:
                return
            log.info("← %s: %s", e.nombre or e.cliente_id, e.texto)
            # evento_id: si es un reintento del mismo evento, el agente no duplica historial ni registro.
            r = self.agente.recibir(e.cliente_id, [e.texto], telefono=e.telefono, nombre=e.nombre,
                                    evento_id=e.evento_id)
            if r:
                self._enviar(e, r)
                log.info("→ %s: %s", e.nombre or e.cliente_id, r)
        except Exception as ex:  # noqa: BLE001 -- un error con un cliente no tumba a los demás
            self.agente.memoria.liberar(e.evento_id)
            log.error("No se pudo atender %s (%s). Lo desmarqué para que el reintento sí se atienda.",
                      e.cliente_id, ex)

    def _solo_texto(self, e: Entrante) -> None:
        """Foto, audio, sticker...: se contesta SOLO_TEXTO (si no lo atiende un humano).

        Se guarda con el evento_id: si el envío falló y el proveedor re-entrega el evento, se
        vuelve a mandar pero el historial no lo repite.
        """
        memoria = self.agente.memoria
        candado = getattr(self.agente, "_candado", None)  # el mismo candado por cliente que usa atender.py
        with (candado(e.cliente_id) if candado else contextlib.nullcontext()):
            cliente = memoria.cliente(e.cliente_id, e.telefono, e.nombre)
            if e.texto and memoria.mensaje_de_evento(e.cliente_id, "cliente", e.evento_id) is None:
                memoria.guardar(e.cliente_id, "cliente", e.texto, e.evento_id)
            if cliente["con_humano"]:
                return
            if memoria.mensaje_de_evento(e.cliente_id, "agente", e.evento_id) is None:
                memoria.guardar(e.cliente_id, "agente", SOLO_TEXTO, e.evento_id)
        self._enviar(e, SOLO_TEXTO)

    def _enviar(self, e: Entrante, texto: str) -> None:
        for espera in (*self.reintentos, None):
            try:
                return self.proveedor.enviar(e, texto)
            except Exception as ex:  # noqa: BLE001
                if espera is None:
                    raise
                log.warning("No salió la respuesta a %s (%s); reintento en %s s.", e.cliente_id, ex, espera)
                time.sleep(espera)

    # --- HTTP ------------------------------------------------------------------
    def crear_http(self) -> ThreadingHTTPServer:
        webhook = self

        class Manejador(BaseHTTPRequestHandler):
            # Tiempo máximo de cada lectura del socket: un cliente callado no deja el hilo colgado.
            # Además, la línea de petición y las cabeceras tienen un plazo TOTAL (ver _Lector).
            timeout = webhook.tiempo_lectura

            def setup(self):
                super().setup()
                self.rfile.close()  # se cambia por uno que respeta el plazo total
                self.lector = _Lector(self.connection, webhook.tiempo_lectura)
                self.rfile = io.BufferedReader(self.lector)
                self.server.registrar_lector(self.request, self.lector)

            def handle_one_request(self):
                self.lector.plazo = time.monotonic() + webhook.plazo_cabeceras
                super().handle_one_request()

            def parse_request(self):
                ok = super().parse_request()  # aquí se leen las cabeceras
                # Ya llegaron. Sigue siendo cortable hasta tener el cuerpo (_leer_cuerpo tiene su plazo).
                self.lector.plazo = None
                return ok

            def _responder(self, codigo: int, cuerpo, tipo="application/json"):
                datos = cuerpo.encode() if isinstance(cuerpo, str) else json.dumps(cuerpo, ensure_ascii=False).encode()
                try:
                    self.connection.settimeout(webhook.tiempo_lectura)
                    self.send_response(codigo)
                    self.send_header("Content-Type", f"{tipo}; charset=utf-8")
                    self.send_header("Content-Length", str(len(datos)))
                    if codigo >= 400:
                        self.send_header("Connection", "close")
                        self.close_connection = True
                    self.end_headers()
                    self.wfile.write(datos)
                    self.wfile.flush()
                except OSError:
                    # El cliente ya se fue (o no lee): se cierra limpio, sin traceback.
                    self.close_connection = True

            def _rechazar_sin_leer(self, codigo: int, cuerpo: dict):
                """Contesta un error sin haber leído el cuerpo, y cierra con cortesía.

                Si se cierra el socket con bytes sin leer, el sistema manda un RST y el
                cliente puede perder la respuesta. Así que, ya contestado, se descarta lo
                que siga llegando con tope de 1 MB y 1 s; luego se cierra.
                """
                self._responder(codigo, cuerpo)
                try:
                    self.connection.shutdown(socket.SHUT_WR)
                    fin, tirados = time.monotonic() + 1.0, 0
                    while tirados < MAXIMO_CUERPO:
                        queda = fin - time.monotonic()
                        if queda <= 0:
                            break
                        self.connection.settimeout(queda)
                        trozo = self.connection.recv(65536)
                        if not trozo:
                            break
                        tirados += len(trozo)
                except OSError:
                    pass
                self.close_connection = True

            def _leer_cuerpo(self, largo: int) -> bytes | None:
                """Lee exactamente `largo` bytes con un plazo total corto. None si no llegan.

                El plazo es PLAZO_CUERPO más 1 s por cada BYTES_POR_SEGUNDO, nunca más que
                tiempo_lectura: un webhook de unos KB tiene ~3 s. Quien gotea se corta ahí.
                """
                plazo = min(webhook.tiempo_lectura, webhook.plazo_cuerpo + largo / BYTES_POR_SEGUNDO)
                self.lector.plazo = time.monotonic() + plazo  # _Lector lo respeta en cada recv
                partes, falta = [], largo
                try:
                    while falta > 0:
                        trozo = self.rfile.read1(min(falta, 65536))
                        if not trozo:
                            return None  # el cliente cerró antes de mandar lo que anunció
                        partes.append(trozo)
                        falta -= len(trozo)
                except OSError:  # incluye socket.timeout (plazo cumplido o conexión cortada)
                    return None
                finally:
                    self.lector.plazo = None
                return b"".join(partes)

            def do_GET(self):
                self.server.ya_no_cortable(self.request)  # un GET no tiene cuerpo: ya llegó todo
                url = urllib.parse.urlsplit(self.path)
                params = dict(urllib.parse.parse_qsl(url.query))
                if "hub.mode" in params:
                    codigo, texto = webhook.proveedor.verificar_url(params)
                    return self._responder(codigo, texto, "text/plain")
                if url.path in ("/", "/salud", "/webhook"):
                    salud = webhook.salud()
                    return self._responder(200 if salud["estado"] == "ok" else 503, salud)
                self._responder(404, {"error": "no existe"})

            def do_POST(self):
                if urllib.parse.urlsplit(self.path).path not in ("/", "/webhook"):
                    return self._responder(404, {"error": "no existe"})
                # Todo esto va ANTES de la firma: sin estas reglas, cualquiera (sin firmar)
                # podía hacer que el servidor leyera megas de más o se quedara esperando.
                if len(self.headers.get_all("Content-Length") or []) > 1:
                    # Dos Content-Length (aunque digan lo mismo): un proxy podría leer uno y nosotros otro.
                    return self._rechazar_sin_leer(400, {"error": "Content-Length duplicado"})
                anunciado = self.headers.get("Content-Length")
                if anunciado is None:
                    return self._rechazar_sin_leer(411, {"error": "falta Content-Length"})
                anunciado = anunciado.strip()
                if not (anunciado.isascii() and anunciado.isdigit()):  # -1, abc, 1e3, ...
                    return self._rechazar_sin_leer(400, {"error": "Content-Length inválido"})
                # len > 15: un número de miles de dígitos ni se convierte (int() truena en Python 3.11+).
                if len(anunciado) > 15 or int(anunciado) > MAXIMO_CUERPO:
                    return self._rechazar_sin_leer(413, {"error": "demasiado grande"})
                headers = {k.lower(): v for k, v in self.headers.items()}
                if webhook.firma_ok:
                    if not trae_firma(webhook.proveedor.nombre, headers):
                        # Sin las cabeceras de firma no hay nada que verificar: ni se lee el cuerpo.
                        log.warning("Webhook sin cabeceras de firma: rechazado sin leer el cuerpo.")
                        return self._rechazar_sin_leer(401, {"error": "firma inválida"})
                elif not webhook.cfg.aceptar_sin_firma:
                    log.error("Webhook rechazado: %s.", webhook.firma_detalle)
                    return self._rechazar_sin_leer(503, {"error": "el agente no tiene con qué verificar la firma"})
                cuerpo = self._leer_cuerpo(int(anunciado))
                if cuerpo is None:
                    log.warning("POST con cuerpo incompleto o lento: cortado.")
                    return self._responder(400, {"error": "el cuerpo no llegó completo a tiempo"})
                self.server.ya_no_cortable(self.request)  # ya llegó todo: ahora se contesta
                try:
                    codigo, respuesta = webhook.recibir(headers, cuerpo)
                except Exception as ex:  # noqa: BLE001 -- pase lo que pase, se contesta HTTP
                    log.error("Error al recibir el webhook (%s).", type(ex).__name__)
                    codigo, respuesta = 500, {"error": "error interno"}
                self._responder(codigo, respuesta)

            def log_message(self, *a):
                pass

        return _ServidorAcotado(("0.0.0.0", self.cfg.puerto), Manejador,
                                maximo=self.max_conexiones, antiguedad=self.antiguedad_para_cortar)


def servir(cfg: Config, proveedor: Proveedor, agente: Agente) -> None:
    w = Webhook(cfg, proveedor, agente)
    if not w.firma_ok:
        if cfg.aceptar_sin_firma:
            log.warning("⚠️  ⚠️  ACEPTAR_SIN_FIRMA=1: cualquiera que sepa tu URL puede mandarle mensajes al agente. "
                        "Úsalo solo para probar.")
        else:
            log.error("No puedo verificar firmas (%s): voy a rechazar los webhooks hasta que lo pongas.",
                      w.firma_detalle)
    threading.Thread(target=w.revisar_conexion, daemon=True).start()  # si falla, /salud la reintenta
    log.info("Servidor con %s en el puerto %s (memoria en %s)", proveedor.nombre, cfg.puerto, agente.memoria.db.donde)
    w.crear_http().serve_forever()
