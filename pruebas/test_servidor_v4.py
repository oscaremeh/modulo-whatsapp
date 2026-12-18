"""Vuelta 4: slowloris, tope de conexiones, /salud con la memoria, Content-Length duplicado,
«solo texto» sin duplicar, pie de foto, replay de Zernio v1 y permisos de datos/.

    python3 -m unittest pruebas.test_servidor_v4

Todo en 127.0.0.1 y sin internet: Meta, Zernio y Claude se simulan.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from agente import cerebro, config, pg
from agente.atender import Agente
from agente.memoria import Memoria
from agente.proveedores import SOLO_TEXTO, Entrante
from agente.proveedores.meta import Meta
from agente.proveedores.zernio import EDAD_MAXIMA_V1, ProveedorZernio
from agente.servidor import Webhook
from pruebas.test_agente import Prueba

RAIZ = Path(__file__).resolve().parent.parent
TAQUERIA = RAIZ / "ejemplos" / "taqueria-el-guero"
SECRETO = "secreto-de-app-v4"
PHONE_ID = "1234567890"
TEL = "5215500000000"
logging.disable(logging.CRITICAL)


@contextmanager
def entorno(datos: str, **extra):
    base = {"CARPETA_NEGOCIO": str(TAQUERIA), "CARPETA_DATOS": datos, "PUERTO": "0",
            "CEREBRO": "claude-code", "PATH": os.environ.get("PATH", ""),
            "PROVEEDOR": "meta", "META_ACCESS_TOKEN": "token-falso", "META_PHONE_NUMBER_ID": PHONE_ID,
            "META_APP_SECRET": SECRETO, "META_VERIFY_TOKEN": "palabra"}
    base.update(extra)
    with tempfile.TemporaryDirectory() as raiz_falsa, \
            mock.patch.object(config, "RAIZ", Path(raiz_falsa)), \
            mock.patch.dict(os.environ, base, clear=True):
        yield config.cargar()


def firmar(cuerpo: bytes) -> str:
    return "sha256=" + hmac.new(SECRETO.encode(), cuerpo, hashlib.sha256).hexdigest()


def evento_meta(mensaje: dict) -> bytes:
    valor = {"messaging_product": "whatsapp", "metadata": {"phone_number_id": PHONE_ID},
             "contacts": [{"wa_id": TEL, "profile": {"name": "Ana"}}], "messages": [mensaje]}
    return json.dumps({"object": "whatsapp_business_account",
                       "entry": [{"changes": [{"field": "messages", "value": valor}]}]}).encode()


def esperar(condicion, segundos=5.0):
    fin = time.monotonic() + segundos
    while time.monotonic() < fin:
        if condicion():
            return True
        time.sleep(0.02)
    return False


class Base(Prueba):
    def levantar(self, cfg, proveedor=None, **ajustes):
        proveedor = proveedor or Meta(cfg)
        w = Webhook(cfg, proveedor, Agente(cfg), hilos=4)
        w.reintentos = (0, 0)
        w.cache_memoria = 0  # cada /salud revisa de nuevo
        for k, v in ajustes.items():
            setattr(w, k, v)  # antes de crear_http(): así el manejador lo toma
        http = w.crear_http()
        threading.Thread(target=http.serve_forever, daemon=True).start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        return w, http, http.server_address[1]

    @staticmethod
    def salud(puerto) -> tuple[int, dict]:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{puerto}/salud", timeout=3) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:  # sin esto, 3.14+ avisa ResourceWarning por el socket sin cerrar
                return e.code, json.loads(e.read())

    @staticmethod
    def post(puerto, cuerpo: bytes, headers: dict) -> tuple[int, dict]:
        req = urllib.request.Request(f"http://127.0.0.1:{puerto}/webhook", data=cuerpo, method="POST",
                                     headers={"Content-Type": "application/json", **headers})
        try:
            with urllib.request.urlopen(req, timeout=3) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:  # sin esto, 3.14+ avisa ResourceWarning por el socket sin cerrar
                return e.code, json.loads(e.read())


def gotero(puerto, cada: float, hasta: float, resultado: dict, clave: int):
    """Una conexión slowloris: manda una cabecera cada `cada` s y anota cuándo la cortaron."""
    inicio = time.monotonic()
    try:
        s = socket.create_connection(("127.0.0.1", puerto), timeout=3)
    except OSError:
        resultado[clave] = ("no-conecto", 0.0)
        return
    with s:
        try:
            s.sendall(b"POST /webhook HTTP/1.1\r\nHost: x\r\n")
            i = 0
            while time.monotonic() - inicio < hasta:
                time.sleep(cada)
                s.sendall(b"X-%d: y\r\n" % i)
                i += 1
            resultado[clave] = ("aguanto", time.monotonic() - inicio)
        except OSError:
            resultado[clave] = ("cortada", time.monotonic() - inicio)


# --- 1. slowloris y tope de conexiones -----------------------------------------
class Slowloris(Base):
    def test_cabeceras_gota_a_gota_se_cortan_en_el_plazo_total(self):
        # Cada gota llega antes del tope por lectura (0.6 s), pero el plazo TOTAL es 1 s.
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            w, http, puerto = self.levantar(c, tiempo_lectura=0.6, plazo_cabeceras=1.0)
            resultado: dict = {}
            hilos = [threading.Thread(target=gotero, args=(puerto, 0.25, 6, resultado, n), daemon=True)
                     for n in range(20)]
            for h in hilos:
                h.start()
            self.assertTrue(esperar(lambda: http.activas() >= 20, 2))
            codigo, s = self.salud(puerto)  # mientras gotean, /salud contesta
            self.assertEqual((codigo, s["estado"]), (200, "ok"))
            # antes del cambio aguantaban los 6 s; ahora se cortan a ~1 s
            self.assertTrue(esperar(lambda: http.activas() == 0, 3), f"siguen {http.activas()} conexiones")
            for h in hilos:
                h.join(8)
            self.assertEqual({r[0] for r in resultado.values()}, {"cortada"}, resultado)
            self.assertLess(max(r[1] for r in resultado.values()), 3.0)

    def test_tope_de_conexiones_contesta_503_sin_hilo(self):
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            w, http, puerto = self.levantar(c, max_conexiones=4, antiguedad_para_cortar=60,
                                            plazo_cabeceras=5, tiempo_lectura=5)
            calladas = [socket.create_connection(("127.0.0.1", puerto), timeout=3) for _ in range(4)]
            for s in calladas:
                self.addCleanup(s.close)
            self.assertTrue(esperar(lambda: http.activas() == 4, 2))
            hilos_antes = threading.active_count()
            inicio = time.monotonic()
            with socket.create_connection(("127.0.0.1", puerto), timeout=3) as s:
                resp = b""
                try:
                    while True:
                        trozo = s.recv(4096)
                        if not trozo:
                            break
                        resp += trozo
                except ConnectionResetError:
                    pass
            self.assertLess(time.monotonic() - inicio, 1.0)
            self.assertTrue(resp.startswith(b"HTTP/1.0 503") or resp == b"", resp[:100])
            self.assertEqual(http.activas(), 4)
            self.assertLessEqual(threading.active_count(), hilos_antes)  # no se creó hilo

    def test_lleno_de_lentas_salud_igual_entra(self):
        # Las lentas que llevan más de `antiguedad_para_cortar` sin cabeceras ceden su lugar.
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            w, http, puerto = self.levantar(c, max_conexiones=4, antiguedad_para_cortar=0.2,
                                            plazo_cabeceras=5, tiempo_lectura=5)
            calladas = [socket.create_connection(("127.0.0.1", puerto), timeout=3) for _ in range(4)]
            for s in calladas:
                self.addCleanup(s.close)
            self.assertTrue(esperar(lambda: http.activas() == 4, 2))
            time.sleep(0.3)
            for _ in range(3):
                codigo, s = self.salud(puerto)
                self.assertEqual(codigo, 200)
            self.assertTrue(esperar(lambda: http.activas() <= 4, 1))
            # la primera callada fue la cortada: el servidor le cerró
            calladas[0].settimeout(2)
            try:
                self.assertEqual(calladas[0].recv(10), b"")
            except ConnectionResetError:
                pass


# --- 2. /salud ------------------------------------------------------------------
class Salud(Base):
    def test_revisar_es_503_y_ok_es_200(self):
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            w, _, puerto = self.levantar(c)
            codigo, s = self.salud(puerto)
            self.assertEqual((codigo, s["estado"]), (200, "ok"))
            self.assertEqual(s["memoria"], "SQLite responde")
        with tempfile.TemporaryDirectory() as d, entorno(d, META_APP_SECRET="") as c:
            _, _, puerto = self.levantar(c)
            codigo, s = self.salud(puerto)
            self.assertEqual((codigo, s["estado"]), (503, "revisar"))
            self.assertTrue(any("META_APP_SECRET" in p for p in s["problemas"]))

    def test_memoria_caida_da_503_con_motivo(self):
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            w, _, puerto = self.levantar(c)
            motivo = "No pude conectar con PostgreSQL en db:5432/agente: rechazó la conexión"
            with mock.patch.object(w.agente.memoria.db, "viva", side_effect=pg.ErrorPG(motivo)):
                codigo, s = self.salud(puerto)
            self.assertEqual((codigo, s["estado"]), (503, "revisar"))
            self.assertIn("rechazó la conexión", s["memoria"])
            self.assertIn(s["memoria"], s["problemas"])
            self.assertEqual(self.salud(puerto)[0], 200)  # se recupera sola

    def test_memoria_ocupada_no_cuelga_salud(self):
        # Un hilo con la memoria tomada (p. ej. consulta a un PG congelado): /salud contesta igual.
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            w, _, puerto = self.levantar(c, espera_memoria=0.3)
            tomada, soltar = threading.Event(), threading.Event()

            def ocupar():
                with w.agente.memoria._candado:
                    tomada.set()
                    soltar.wait(5)
            threading.Thread(target=ocupar, daemon=True).start()
            tomada.wait(2)
            inicio = time.monotonic()
            codigo, s = self.salud(puerto)
            soltar.set()
            self.assertLess(time.monotonic() - inicio, 1.5)
            self.assertEqual(codigo, 503)
            self.assertIn("ocupada", s["memoria"])

    def test_pg_congelado_se_rinde_rapido_y_sin_contrasena(self):
        # Un «PostgreSQL» que acepta la conexión y nunca contesta (como `docker pause`).
        mudo = socket.socket()
        mudo.bind(("127.0.0.1", 0))
        mudo.listen(5)
        self.addCleanup(mudo.close)
        con = pg.Conexion.__new__(pg.Conexion)
        con.host, con.puerto, con.base = "127.0.0.1", mudo.getsockname()[1], "agente"
        con.usuario, con.clave, con.sslmode = "yo", "clave-super-secreta", "disable"
        con.timeout, con.espera_conexion = 0.5, 0.5
        con._caida_hasta, con._caida_motivo = 0.0, ""
        con.sock = socket.create_connection(("127.0.0.1", con.puerto), timeout=1)
        inicio = time.monotonic()
        with self.assertRaises(pg.ErrorPG) as e:
            con.consulta("SELECT 1")
        self.assertLess(time.monotonic() - inicio, 1.5)  # antes: 15 s + 10 s de reconexión
        self.assertIn("no respondió en 0.5 s", str(e.exception))
        self.assertNotIn("clave-super-secreta", str(e.exception))
        inicio = time.monotonic()
        with self.assertRaises(pg.ErrorPG):
            con.ping(0.5)  # recién caída: falla al instante, sin formar fila
        self.assertLess(time.monotonic() - inicio, 0.2)
        self.assertEqual(pg.ESPERA_CONSULTA, 6)


# --- 3. detalles ----------------------------------------------------------------
class Detalles(Base):
    def test_content_length_duplicado_da_400(self):
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            _, _, puerto = self.levantar(c)
            for cls in ((b"2", b"2"), (b"2", b"5")):
                datos = (b"POST /webhook HTTP/1.1\r\nHost: x\r\nContent-Length: " + cls[0]
                         + b"\r\nContent-Length: " + cls[1] + b"\r\n\r\n{}")
                with socket.create_connection(("127.0.0.1", puerto), timeout=3) as s:
                    s.sendall(datos)
                    s.settimeout(3)
                    resp = b""
                    while b"duplicado" not in resp:
                        trozo = s.recv(4096)
                        if not trozo:
                            break
                        resp += trozo
                self.assertTrue(resp.startswith(b"HTTP/1.0 400"), resp[:80])
                self.assertIn(b"duplicado", resp)

    def test_solo_texto_no_se_duplica_en_una_reentrega(self):
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            meta = Meta(c)
            intentos = []

            def enviar(e, t):
                intentos.append(t)
                if len(intentos) <= 3:
                    raise RuntimeError("Meta caído")  # los 3 intentos del primer envío fallan
            meta.enviar = enviar
            w, _, puerto = self.levantar(c, meta)
            cuerpo = evento_meta({"from": TEL, "id": "wamid.AUD", "type": "audio", "audio": {"id": "1"}})
            h = {"X-Hub-Signature-256": firmar(cuerpo)}
            with mock.patch.object(cerebro, "pensar") as pensar:
                self.assertEqual(self.post(puerto, cuerpo, h), (200, {"recibidos": 1}))
                self.assertTrue(esperar(lambda: len(intentos) == 3))
                # quedó liberado: la re-entrega se atiende y ahora sí sale
                self.assertTrue(esperar(lambda: self.post(puerto, cuerpo, h) == (200, {"recibidos": 1}), 3))
                self.assertTrue(esperar(lambda: len(intentos) == 4))
                w.trabajo.shutdown(wait=True)
            pensar.assert_not_called()
            historial = w.agente.memoria.historial(f"meta:{TEL}", 50)
            self.assertEqual([m["texto"] for m in historial], [SOLO_TEXTO])

    def test_foto_con_pie_se_contesta_con_marca(self):
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            meta = Meta(c)
            [e] = meta.leer_webhook(json.loads(evento_meta(
                {"from": TEL, "id": "wamid.F1", "type": "image",
                 "image": {"id": "9", "caption": "¿tienen este en talla M?"}})))
            self.assertTrue(e.es_texto)
            self.assertEqual(e.texto, "[Mandó una foto que no puedo ver] ¿tienen este en talla M?")
            [sin_pie] = meta.leer_webhook(json.loads(evento_meta(
                {"from": TEL, "id": "wamid.F2", "type": "image", "image": {"id": "9"}})))
            self.assertEqual((sin_pie.es_texto, sin_pie.texto), (False, None))

    def test_zernio_v1_viejo_se_ignora(self):
        with tempfile.TemporaryDirectory() as d, \
                entorno(d, PROVEEDOR="zernio", ZERNIO_API_KEY="falsa", ZERNIO_ACCOUNT_ID="cta") as c:
            z = ProveedorZernio(c)

            def ev(cuando):
                return {"event": "message.received", "id": "ev1", "timestamp": cuando, "account": {"id": "cta"},
                        "message": {"id": "m1", "conversationId": "conv1", "platform": "whatsapp",
                                    "direction": "incoming", "text": "hola"}}
            ahora = time.time()
            viejo = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ahora - EDAD_MAXIMA_V1 - 3600))
            reciente = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ahora - 60))
            self.assertEqual(z.leer_webhook(ev(viejo)), [])
            self.assertEqual(z.leer_webhook(ev(int((ahora - EDAD_MAXIMA_V1 - 60) * 1000))), [])  # epoch en ms
            self.assertEqual(len(z.leer_webhook(ev(reciente))), 1)
            self.assertEqual(z.leer_webhook(ev(None)), [])  # sin fecha: no se puede descartar un replay

    def test_datos_queda_en_700(self):
        anterior = os.umask(0)
        try:
            with tempfile.TemporaryDirectory() as d:
                nueva = Path(d) / "nueva" / "datos"
                Memoria(nueva / "memoria.db")
                self.assertEqual(nueva.stat().st_mode & 0o777, 0o700)
                abierta = Path(d) / "abierta"
                abierta.mkdir(mode=0o777)
                os.chmod(abierta, 0o777)
                Memoria(abierta / "memoria.db")
                self.assertEqual(abierta.stat().st_mode & 0o777, 0o700)
                self.assertEqual((abierta / "memoria.db").stat().st_mode & 0o777, 0o600)
        finally:
            os.umask(anterior)

    def test_solo_texto_directo_dos_veces_un_registro(self):
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            meta = Meta(c)
            enviados = []
            meta.enviar = lambda e, t: enviados.append(t)
            w = Webhook(c, meta, Agente(c), hilos=1)
            e = Entrante(evento_id="meta:X", cliente_id=f"meta:{TEL}", destino=TEL, texto=None, es_texto=False)
            w.atender(e)
            w.atender(e)
            self.assertEqual(enviados, [SOLO_TEXTO, SOLO_TEXTO])
            self.assertEqual(len(w.agente.memoria.historial(f"meta:{TEL}", 50)), 1)
            w.trabajo.shutdown(wait=True)


if __name__ == "__main__":
    unittest.main()
