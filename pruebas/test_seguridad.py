"""Pruebas de seguridad del servidor y de Zernio: python3 -m unittest pruebas.test_seguridad

Todo por HTTP real contra el servidor levantado en un puerto libre de 127.0.0.1.
Ninguna prueba sale a internet: las llamadas a Zernio se simulan.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from unittest import mock

from pruebas.test_agente import (Prueba, Respuesta, env_meta, error_http, env_zernio, esperar, evento_meta, firmar_meta,
                                 texto_meta)

from agente import cerebro
from agente.atender import Agente
from agente.proveedores import SOLO_TEXTO
from agente.proveedores.meta import Meta
from agente.proveedores.zernio import ProveedorZernio, Zernio
from agente.servidor import Webhook

SECRETO_V1 = "secreto-v1-de-prueba"
LLAVE_V2 = b"llave-de-prueba-32-bytes-ddddddd"
SECRETO_V2 = "whsec_" + base64.b64encode(LLAVE_V2).decode()
TIEMPO = 0.5          # tiempo de lectura del servidor en estas pruebas (en producción: 10 s)
PACIENCIA = 3.0       # lo más que una prueba espera una respuesta: si pasa, el servidor se colgó
_urlopen_real = urllib.request.urlopen


# --- ayudantes ----------------------------------------------------------------
def levantar(prueba: unittest.TestCase, cfg, proveedor, tiempo: float = TIEMPO):
    w = Webhook(cfg, proveedor, Agente(cfg), hilos=4)
    w.tiempo_lectura = tiempo  # antes de crear_http: así el manejador lo toma
    w.reintentos = (0, 0)
    http = w.crear_http()
    threading.Thread(target=http.serve_forever, daemon=True).start()
    hecho = []

    def parar():
        """Apaga el servidor y ESPERA a los hilos que atienden (escriben avisos.log y memoria.db)."""
        if hecho:
            return
        hecho.append(True)
        http.shutdown()
        http.server_close()
        # cancel_futures: lo que aún no empezó ya no corre (la prueba terminó y sus mocks ya no están)
        w.trabajo.shutdown(wait=True, cancel_futures=True)

    prueba.__dict__.setdefault("_parar_servidores", []).append(parar)
    prueba.addCleanup(parar)  # por si la prueba no usa temporal(); si ya se paró, no hace nada
    return w, http.server_address[1]


@contextmanager
def temporal(prueba: unittest.TestCase):
    """Carpeta temporal que, ANTES de borrarse, apaga los servidores que la prueba levantó en ella.

    Con `with tempfile.TemporaryDirectory()` la carpeta se borraba al salir del `with`, pero el
    servidor se apagaba después (en addCleanup): un hilo del grupo seguía escribiendo en datos/
    mientras rmtree borraba y salía «Directory not empty» (prueba inestable en 3.9, M2).
    """
    with tempfile.TemporaryDirectory() as d:
        try:
            yield d
        finally:
            while prueba.__dict__.get("_parar_servidores"):
                prueba._parar_servidores.pop()()


def post(puerto: int, cuerpo: bytes, headers: dict) -> tuple[int, dict]:
    req = urllib.request.Request(f"http://127.0.0.1:{puerto}/webhook", data=cuerpo, method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with _urlopen_real(req, timeout=PACIENCIA) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        with e:
            return e.code, json.loads(e.read())


def crudo(puerto: int, datos: bytes, cerrar_escritura: bool = False) -> tuple[int | None, bytes, float]:
    """Manda bytes tal cual por un socket. Devuelve (código HTTP o None, respuesta, segundos)."""
    inicio = time.monotonic()
    with socket.create_connection(("127.0.0.1", puerto), timeout=PACIENCIA) as s:
        s.settimeout(PACIENCIA)
        try:
            s.sendall(datos)
        except OSError:
            pass  # el servidor ya contestó y cerró: igual leemos lo que mandó
        if cerrar_escritura:
            s.shutdown(socket.SHUT_WR)
        partes = []
        try:
            while True:
                trozo = s.recv(65536)
                if not trozo:
                    break
                partes.append(trozo)
        except socket.timeout:
            raise AssertionError(f"el servidor no contestó ni cerró en {PACIENCIA} s (¿hilo colgado?)")
        except ConnectionResetError:
            pass
    resp = b"".join(partes)
    codigo = int(resp.split(b" ", 2)[1]) if resp.startswith(b"HTTP/") else None
    return codigo, resp, time.monotonic() - inicio


# Cabecera con forma de firma: pasa el filtro rápido y deja probar el plazo del cuerpo.
FIRMA_FALSA = "X-Hub-Signature-256: sha256=" + "0" * 64

def peticion(headers: list[str], cuerpo: bytes = b"") -> bytes:
    lineas = ["POST /webhook HTTP/1.1", "Host: 127.0.0.1", *headers]
    return ("\r\n".join(lineas) + "\r\n\r\n").encode() + cuerpo


def firmar_v1(cuerpo: bytes) -> dict:
    return {"X-Zernio-Signature": hmac.new(SECRETO_V1.encode(), cuerpo, hashlib.sha256).hexdigest()}


def firmar_v2(cuerpo: bytes, wid: str = "ev1") -> dict:
    ts = str(int(time.time()))
    firma = base64.b64encode(hmac.new(LLAVE_V2, f"{wid}.{ts}.".encode() + cuerpo, hashlib.sha256).digest()).decode()
    return {"webhook-id": wid, "webhook-timestamp": ts, "webhook-signature": "v1," + firma}


def evento_v2(mid: str, texto: str | None = "hola", **objeto) -> dict:
    return {"id": f"ev-{mid}", "type": "message.received", "apiVersion": 2,
            "data": {"zernioMessageId": f"zm-{mid}", "conversation": {"id": "conv1", "participantName": "Ana"},
                     "object": {"id": f"wamid-{mid}", "conversationId": "conv1", "accountId": "cuenta-prueba",
                                "platform": "whatsapp", "direction": "incoming", "message": texto, **objeto}}}


class ZernioFalso:
    """Imita la API de Zernio: guarda cada petición y contesta lo que le digas."""

    def __init__(self, fallas: int = 0):
        self.peticiones: list[urllib.request.Request] = []
        self.fallas = fallas

    def __call__(self, req, timeout=None):
        url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        if not url.startswith("https://api.zernio.com/"):
            return _urlopen_real(req, timeout=timeout)  # las peticiones al servidor local pasan
        self.peticiones.append(req)
        if self.fallas:
            self.fallas -= 1
            raise error_http(url, 503, "caído", cuerpo=b"")
        return Respuesta(b'{"conversationId":"conv1","messageId":"m1"}')

    def mensajes(self) -> list[dict]:
        return [json.loads(r.data) for r in self.peticiones if r.full_url.endswith("/v2/messages")]

    def llaves(self) -> list[str]:
        return [r.get_header("Idempotency-key") for r in self.peticiones if r.full_url.endswith("/v2/messages")]


# --- Content-Length y tiempos: todo antes de la firma ---------------------------
class ContentLength(Prueba):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = env_meta(tmp.name)
        cfg = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        self.w, self.puerto = levantar(self, cfg, Meta(cfg))

    def test_negativo_da_400_y_no_lee_el_cuerpo(self):
        # Antes: rfile.read(-1) leía hasta el final de la conexión (30 MB sin firma).
        codigo, resp, segundos = crudo(self.puerto, peticion(["Content-Length: -1"], b"x" * 300_000))
        self.assertEqual(codigo, 400, resp[:200])
        self.assertIn("Content-Length", json.loads(resp.split(b"\r\n\r\n", 1)[1])["error"])
        self.assertLess(segundos, 2)

    def test_no_numerico_da_400(self):
        for valor in ("abc", "1e3", "+5", "0x10", "١٢", ""):
            with self.subTest(valor=valor):
                codigo, resp, _ = crudo(self.puerto, peticion([f"Content-Length: {valor}"], b"{}"))
                self.assertEqual(codigo, 400, resp[:200])

    def test_ausente_da_411(self):
        codigo, resp, _ = crudo(self.puerto, peticion([], b"{}"), cerrar_escritura=True)
        self.assertEqual(codigo, 411, resp[:200])

    def test_enorme_da_413_sin_leerlo(self):
        for valor in ("1000001", "99999999999", "9" * 5000):
            with self.subTest(valor=valor[:20]):
                codigo, resp, segundos = crudo(self.puerto, peticion([f"Content-Length: {valor}"], b"{}"))
                self.assertEqual(codigo, 413, resp[:200])
                self.assertLess(segundos, 2)

    def test_mayor_que_lo_enviado_no_cuelga_el_hilo(self):
        # Anuncia 1000 bytes, manda 2 y deja la conexión abierta: antes el hilo esperaba para siempre.
        codigo, resp, segundos = crudo(self.puerto, peticion(["Content-Length: 1000", FIRMA_FALSA], b"{}"))
        self.assertEqual(codigo, 400, resp[:200])
        self.assertGreaterEqual(segundos, TIEMPO * 0.8)
        self.assertLess(segundos, TIEMPO + 1.5)

    def test_mayor_que_lo_enviado_y_cierra(self):
        codigo, resp, segundos = crudo(self.puerto, peticion(["Content-Length: 1000", FIRMA_FALSA], b"{}"), cerrar_escritura=True)
        self.assertEqual(codigo, 400, resp[:200])
        self.assertLess(segundos, 1)

    def test_goteo_lento_se_corta_por_tiempo_total(self):
        # Un byte cada 0.2 s: cada lectura llega a tiempo, pero el total no.
        inicio = time.monotonic()
        with socket.create_connection(("127.0.0.1", self.puerto), timeout=PACIENCIA) as s:
            s.sendall(peticion(["Content-Length: 50", FIRMA_FALSA]))
            try:
                for _ in range(40):
                    s.sendall(b" ")
                    time.sleep(0.2)
                    if time.monotonic() - inicio > TIEMPO + 1.5:
                        break
            except OSError:
                pass  # el servidor ya cortó
            s.settimeout(PACIENCIA)
            try:
                resp = s.recv(4096)
            except ConnectionResetError:
                resp = b""
        self.assertTrue(resp.startswith(b"HTTP/1.0 400") or resp == b"", resp[:200])
        self.assertLess(time.monotonic() - inicio, TIEMPO + 2)

    def test_headers_que_nunca_terminan_se_cortan(self):
        inicio = time.monotonic()
        with socket.create_connection(("127.0.0.1", self.puerto), timeout=PACIENCIA) as s:
            s.sendall(b"POST /webhook HTTP/1.1\r\nHost: x\r\n")  # sin la línea vacía final
            s.settimeout(PACIENCIA)
            try:
                self.assertEqual(s.recv(4096), b"")  # el servidor cierra
            except ConnectionResetError:
                pass
        self.assertLess(time.monotonic() - inicio, TIEMPO + 1.5)

    def test_sigue_vivo_y_lo_valido_pasa(self):
        for _ in range(3):  # varios ataques seguidos
            crudo(self.puerto, peticion(["Content-Length: 1000"], b"{}"))
            crudo(self.puerto, peticion(["Content-Length: -1"], b"{}"))
        cuerpo = json.dumps(evento_meta([])).encode()
        self.assertEqual(post(self.puerto, cuerpo, {"X-Hub-Signature-256": firmar_meta(cuerpo)}),
                         (200, {"recibidos": 0}))
        # sin firma y con Content-Length correcto: la firma se sigue exigiendo
        self.assertEqual(post(self.puerto, cuerpo, {})[0], 401)


# --- JSON firmado con formas raras: siempre una respuesta HTTP ---------------------
class FormasRaras(Prueba):
    NO_OBJETOS = (b"[]", b"[1,2]", b"1", b"-3.5", b"null", b"true", b'"hola"')

    def test_meta_json_que_no_es_objeto_da_400(self):
        with temporal(self) as d, env_meta(d) as c:
            _, puerto = levantar(self, c, Meta(c))
            for cuerpo in self.NO_OBJETOS:
                with self.subTest(cuerpo=cuerpo):
                    codigo, r = post(puerto, cuerpo, {"X-Hub-Signature-256": firmar_meta(cuerpo)})
                    self.assertEqual(codigo, 400)
                    self.assertIn("error", r)

    def test_zernio_v1_y_v2_json_que_no_es_objeto_da_400(self):
        with temporal(self) as d, env_zernio(d, ZERNIO_WEBHOOK_SECRET=SECRETO_V1) as c:
            _, puerto = levantar(self, c, ProveedorZernio(c))
            for cuerpo in self.NO_OBJETOS:
                with self.subTest(v=1, cuerpo=cuerpo):
                    self.assertEqual(post(puerto, cuerpo, firmar_v1(cuerpo))[0], 400)
        with temporal(self) as d, env_zernio(d, ZERNIO_WEBHOOK_SECRET=SECRETO_V2) as c:
            _, puerto = levantar(self, c, ProveedorZernio(c))
            for cuerpo in self.NO_OBJETOS:
                with self.subTest(v=2, cuerpo=cuerpo):
                    self.assertEqual(post(puerto, cuerpo, firmar_v2(cuerpo))[0], 400)

    def test_json_anidado_sin_fin_da_400(self):
        with temporal(self) as d, env_meta(d) as c:
            _, puerto = levantar(self, c, Meta(c))
            cuerpo = b"[" * 200_000 + b"]" * 200_000
            self.assertEqual(post(puerto, cuerpo, {"X-Hub-Signature-256": firmar_meta(cuerpo)})[0], 400)

    def test_meta_formas_raras_adentro_no_truenan(self):
        base = evento_meta([texto_meta("wamid.1", "hola")])
        raros = [
            {"object": "whatsapp_business_account", "entry": "x"},
            {"object": "whatsapp_business_account", "entry": ["x", None, 3]},
            {"object": "whatsapp_business_account", "entry": [{"changes": "x"}]},
            {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": []}]}]},
            {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages",
                                                                             "value": {"messages": "x", "contacts": 5}}]}]},
            {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": {
                "contacts": [{"wa_id": ["lista"], "profile": "x"}],
                "messages": [None, "x", {"from": ["a"], "id": {"b": 1}}, {"from": "52", "id": "w", "type": "text",
                                                                          "text": {"body": ["no", "texto"]}}]}}]}]},
            {"object": ["whatsapp_business_account"]},
        ]
        with temporal(self) as d, env_meta(d) as c:
            meta = Meta(c)
            meta.enviar = lambda e, t: None
            _, puerto = levantar(self, c, meta)
            for ev in raros:
                with self.subTest(ev=ev):
                    cuerpo = json.dumps(ev).encode()
                    codigo, r = post(puerto, cuerpo, {"X-Hub-Signature-256": firmar_meta(cuerpo)})
                    self.assertIn(codigo, (200, 400))
                    self.assertIn("recibidos" if codigo == 200 else "error", r)
            # y lo normal sigue funcionando
            self.assertEqual(len(meta.leer_webhook(base)), 1)

    def test_zernio_formas_raras_adentro_no_truenan(self):
        raros = [
            {"type": "message.received", "data": "x"},
            {"type": "message.received", "data": {"object": [1], "conversation": "x"}},
            {"type": "message.received", "data": {"object": {"conversationId": ["c"], "id": 3}}},
            {"type": "message.received", "data": {"object": {"conversationId": "c", "id": "m", "message": 5,
                                                             "attachments": "x"}}},
            {"event": "message.received", "message": "x", "account": ["a"]},
            {"event": "message.received", "message": {"direction": "incoming", "conversationId": {"a": 1}}},
            {"event": "message.received", "metadata": "x",
             "message": {"direction": "incoming", "conversationId": "c", "id": "m", "sender": "x", "text": []}},
        ]
        with temporal(self) as d, env_zernio(d, ZERNIO_WEBHOOK_SECRET=SECRETO_V1) as c:
            z = ProveedorZernio(c)
            z.enviar = lambda e, t: None
            z.completar = lambda e: e
            _, puerto = levantar(self, c, z)
            for ev in raros:
                with self.subTest(ev=ev):
                    cuerpo = json.dumps(ev).encode()
                    codigo, r = post(puerto, cuerpo, firmar_v1(cuerpo))
                    self.assertIn(codigo, (200, 400))
                    self.assertIn("recibidos" if codigo == 200 else "error", r)

    def test_si_el_proveedor_truena_igual_contesta_http(self):
        with temporal(self) as d, env_meta(d) as c:
            meta = Meta(c)
            w, puerto = levantar(self, c, meta)
            cuerpo = json.dumps(evento_meta([texto_meta("wamid.T", "hola")])).encode()
            h = {"X-Hub-Signature-256": firmar_meta(cuerpo)}
            with mock.patch.object(meta, "leer_webhook", side_effect=KeyError("x")):
                self.assertEqual(post(puerto, cuerpo, h)[0], 400)
            with mock.patch.object(w.agente.memoria, "ya_procesado", side_effect=RuntimeError("base caída")):
                self.assertEqual(post(puerto, cuerpo, h), (500, {"error": "error interno"}))


# --- Zernio: idempotencia, corte, imagen, API v2 ---------------------------------
class ZernioEnvio(Prueba):
    def _servidor(self, d, falso: ZernioFalso):
        ctx = env_zernio(d, ZERNIO_WEBHOOK_SECRET=SECRETO_V2)
        c = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        z = ProveedorZernio(c)
        p = mock.patch("urllib.request.urlopen", side_effect=falso)
        p.start()
        self.addCleanup(p.stop)
        w, puerto = levantar(self, c, z)
        return w, puerto

    def test_idempotency_key_estable_en_reintentos(self):
        with temporal(self) as d:
            falso = ZernioFalso(fallas=2)  # 503, 503 y luego sale
            w, puerto = self._servidor(d, falso)
            cuerpo = json.dumps(evento_v2("A")).encode()
            with mock.patch.object(cerebro, "pensar", return_value=cerebro.Decision("Sí, a las 6", None, False)):
                self.assertEqual(post(puerto, cuerpo, firmar_v2(cuerpo, "ev-A")), (200, {"recibidos": 1}))
                self.assertTrue(esperar(lambda: len(falso.llaves()) == 3))
            llaves = falso.llaves()
            self.assertEqual(len(set(llaves)), 1, llaves)         # la misma llave en los 3 intentos
            self.assertTrue(llaves[0] and len(llaves[0]) <= 255)
            # otro evento con el mismo texto: otra llave (no se lo come la deduplicación de Zernio)
            cuerpo = json.dumps(evento_v2("B")).encode()
            with mock.patch.object(cerebro, "pensar", return_value=cerebro.Decision("Sí, a las 6", None, False)):
                post(puerto, cuerpo, firmar_v2(cuerpo, "ev-B"))
                self.assertTrue(esperar(lambda: len(falso.llaves()) == 4))
            self.assertNotEqual(falso.llaves()[3], llaves[0])

    def test_la_llave_depende_del_evento_y_del_texto(self):
        with temporal(self) as d, env_zernio(d) as c:
            z = ProveedorZernio(c)
            falso = ZernioFalso()
            e1 = z.leer_webhook(evento_v2("1"))[0]
            e2 = z.leer_webhook(evento_v2("2"))[0]
            with mock.patch("urllib.request.urlopen", side_effect=falso):
                z.enviar(e1, "hola")
                z.enviar(e1, "hola")     # reintento del mismo mensaje
                z.enviar(e1, "adiós")    # otro texto: Zernio daría 422 con la misma llave
                z.enviar(e2, "hola")     # otro evento
            a, b, otro_texto, otro_evento = falso.llaves()
            self.assertEqual(a, b)
            self.assertEqual(len({a, otro_texto, otro_evento}), 3)
            self.assertNotIn("falsa", a)  # la llave de la API nunca va en el Idempotency-Key

    def test_corta_a_4096(self):
        with temporal(self) as d:
            falso = ZernioFalso()
            _, puerto = self._servidor(d, falso)
            cuerpo = json.dumps(evento_v2("L")).encode()
            with mock.patch.object(cerebro, "pensar", return_value=cerebro.Decision("x" * 5000, None, False)):
                self.assertEqual(post(puerto, cuerpo, firmar_v2(cuerpo, "ev-L"))[0], 200)
                self.assertTrue(esperar(lambda: falso.mensajes()))
            m = falso.mensajes()[0]
            self.assertEqual((m["conversationId"], len(m["message"])), ("conv1", 4096))
        # y el cliente directo (el que usa `escuchar`) también corta
        falso = ZernioFalso()
        with mock.patch("urllib.request.urlopen", side_effect=falso):
            Zernio("falsa").enviar("conv9", "y" * 9000)
        self.assertEqual(len(falso.mensajes()[0]["message"]), 4096)

    def test_imagen_audio_y_sticker_v2_contestan_solo_texto(self):
        with temporal(self) as d:
            falso = ZernioFalso()
            _, puerto = self._servidor(d, falso)
            with mock.patch.object(cerebro, "pensar") as pensar:
                for n, tipo in enumerate(("image", "audio", "sticker")):
                    ev = evento_v2(f"M{n}", texto=None, attachments=[{"type": tipo, "url": "https://x/y"}])
                    cuerpo = json.dumps(ev).encode()
                    self.assertEqual(post(puerto, cuerpo, firmar_v2(cuerpo, f"ev-M{n}")), (200, {"recibidos": 1}))
                self.assertTrue(esperar(lambda: len(falso.mensajes()) == 3))
            self.assertEqual([m["message"] for m in falso.mensajes()], [SOLO_TEXTO] * 3)
            pensar.assert_not_called()  # una foto no gasta una llamada a Claude
            # no se pidió nada a la conversación: el webhook ya decía que era adjunto
            self.assertFalse([r for r in falso.peticiones if "/conversations/" in r.full_url])

    def test_evento_recortado_con_adjunto_contesta_solo_texto(self):
        # dataTruncated: el webhook no trae ni texto ni adjuntos; completar() pregunta a la API.
        with temporal(self) as d, env_zernio(d) as c:
            z = ProveedorZernio(c)
            ev = {"id": "evT", "type": "message.received", "dataTruncated": True,
                  "data": {"zernioMessageId": "zmT", "object": {"id": "wamid-T", "type": "message",
                                                                "conversationId": "conv1", "accountId": "cuenta-prueba"}}}
            [e] = z.leer_webhook(ev)
            self.assertTrue(e.es_texto)
            api = [{"id": "wamid-T", "direction": "incoming", "message": None, "attachments": [{"type": "image"}]},
                   {"id": "wamid-OTRO", "direction": "incoming", "message": "otro mensaje"}]
            with mock.patch.object(Zernio, "mensajes", return_value=api):
                e = z.completar(e)
            self.assertFalse(e.es_texto)
            self.assertIsNone(e.texto)

    def test_pasa_evento_id_al_agente(self):
        with temporal(self) as d:
            falso = ZernioFalso()
            w, puerto = self._servidor(d, falso)
            cuerpo = json.dumps(evento_v2("E")).encode()
            with mock.patch.object(w.agente, "recibir", return_value="ok") as recibir:
                post(puerto, cuerpo, firmar_v2(cuerpo, "ev-E"))
                self.assertTrue(esperar(lambda: recibir.called))
            self.assertEqual(recibir.call_args.kwargs.get("evento_id"), "zernio:zm-E")

    def test_usa_la_api_v2(self):
        falso = ZernioFalso()
        with mock.patch("urllib.request.urlopen", side_effect=falso):
            z = Zernio("falsa")
            z.numeros()
            z.abrir_conversacion("acc1", "+52 55 0000-0000", "sandbox_start", "en")
        numeros, abrir = falso.peticiones
        self.assertEqual(numeros.full_url, "https://api.zernio.com/v2/phone-numbers")
        self.assertEqual(abrir.full_url, "https://api.zernio.com/v2/messages")
        self.assertEqual(json.loads(abrir.data), {"accountId": "acc1", "to": "+525500000000",
                                                   "template": {"name": "sandbox_start", "language": "en"}})
        self.assertTrue(abrir.get_header("Idempotency-key"))
        for r in falso.peticiones:
            self.assertNotIn("/api/v1", r.full_url)


if __name__ == "__main__":
    unittest.main()
