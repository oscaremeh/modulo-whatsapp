"""Vuelta 5: cuerpo lento (slowloris del cuerpo), firma antes de leer el cuerpo, flood de mudas,
tope de conexiones exacto y /salud que vuelve a revisar al proveedor.

    python3 -m unittest pruebas.test_servidor_v5

Todo en 127.0.0.1 y sin internet: Meta se simula con un servidor local.
"""
from __future__ import annotations

import json
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from agente.proveedores import meta as meta_mod
from agente.proveedores.meta import Meta
from agente.servidor import trae_firma
from pruebas.test_servidor_v4 import TEL, Base, entorno, esperar, evento_meta, firmar

FIRMA_FALSA = "sha256=" + "0" * 64  # con forma válida: pasa el filtro previo, pero no la verificación


def cuerpo_lento(puerto, cada: float, hasta: float, resultado: dict, clave, alto: threading.Event,
                 firma: str | None = FIRMA_FALSA):
    """Cabeceras completas, Content-Length: 1000 y el cuerpo gota a gota. Anota cómo terminó."""
    inicio = time.monotonic()
    try:
        s = socket.create_connection(("127.0.0.1", puerto), timeout=3)
    except OSError:
        resultado[clave] = ("no-conecto", 0.0)
        return
    with s:
        extra = f"X-Hub-Signature-256: {firma}\r\n" if firma else ""
        try:
            s.sendall(("POST /webhook HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                       f"Content-Length: 1000\r\n{extra}\r\n").encode())
            s.setblocking(False)
            while time.monotonic() - inicio < hasta and not alto.is_set():
                time.sleep(cada)
                try:
                    datos = s.recv(200)
                    resultado[clave] = ("contesto:" + datos.split(b"\r\n")[0].decode(errors="replace"),
                                        time.monotonic() - inicio)
                    return
                except BlockingIOError:
                    pass
                s.send(b"x")
            resultado[clave] = ("aguanto", time.monotonic() - inicio)
        except OSError:
            resultado[clave] = ("cortada", time.monotonic() - inicio)


def leer_respuesta(s: socket.socket) -> bytes:
    resp = b""
    try:
        while True:
            trozo = s.recv(4096)
            if not trozo:
                break
            resp += trozo
    except ConnectionResetError:
        pass
    return resp


class Ataque:
    """Lanza N conexiones de cuerpo lento y las detiene al terminar la prueba."""

    def __init__(self, prueba, puerto, n, cada=0.2, hasta=20.0, firma=FIRMA_FALSA):
        self.resultado: dict = {}
        self.alto = threading.Event()
        self.hilos = [threading.Thread(target=cuerpo_lento, daemon=True,
                                       args=(puerto, cada, hasta, self.resultado, i, self.alto, firma))
                      for i in range(n)]
        for h in self.hilos:
            h.start()
        prueba.addCleanup(self.parar)

    def parar(self):
        self.alto.set()
        for h in self.hilos:
            h.join(5)


# --- 1. firma antes del cuerpo ------------------------------------------------------
class FirmaAntesDelCuerpo(Base):
    def test_sin_firma_401_sin_leer_el_cuerpo(self):
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            _, _, puerto = self.levantar(c, tiempo_lectura=5, plazo_cuerpo=5)
            for extra in ("", "X-Hub-Signature-256: sha256=corta\r\n", "X-Hub-Signature-256: abc\r\n"):
                with self.subTest(extra=extra):
                    inicio = time.monotonic()
                    with socket.create_connection(("127.0.0.1", puerto), timeout=3) as s:
                        # Anuncia 1000 bytes y no manda ninguno: antes esperaba el cuerpo 10 s.
                        s.sendall(("POST /webhook HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\n"
                                   + extra + "\r\n").encode())
                        s.settimeout(3)
                        resp = leer_respuesta(s)
                    self.assertTrue(resp.startswith(b"HTTP/1.0 401"), resp[:100])
                    self.assertLess(time.monotonic() - inicio, 1.5)  # 1 s de cortesía, a lo más

    def test_con_firma_valida_pasa_y_con_firma_falsa_401(self):
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            _, _, puerto = self.levantar(c)
            cuerpo = evento_meta({"from": TEL, "id": "wamid.V5", "type": "reaction"})
            self.assertEqual(self.post(puerto, cuerpo, {"X-Hub-Signature-256": firmar(cuerpo)}),
                             (200, {"recibidos": 0}))
            self.assertEqual(self.post(puerto, cuerpo, {"X-Hub-Signature-256": FIRMA_FALSA})[0], 401)

    def test_trae_firma_por_proveedor(self):
        hexa = "ab" * 32
        self.assertTrue(trae_firma("meta", {"x-hub-signature-256": "sha256=" + hexa}))
        self.assertFalse(trae_firma("meta", {}))
        self.assertFalse(trae_firma("meta", {"x-hub-signature-256": hexa}))  # falta sha256=
        self.assertFalse(trae_firma("meta", {"x-zernio-signature": hexa}))  # cabecera de otro
        v2 = {"webhook-id": "ev1", "webhook-timestamp": "1700000000", "webhook-signature": "v1,abc="}
        self.assertTrue(trae_firma("zernio", v2))
        for falta in v2:
            self.assertFalse(trae_firma("zernio", {**v2, falta: ""}), falta)
        self.assertFalse(trae_firma("zernio", {**v2, "webhook-timestamp": "ayer"}))
        self.assertTrue(trae_firma("zernio", {"x-zernio-signature": hexa.upper()}))
        self.assertFalse(trae_firma("zernio", {"x-zernio-signature": "abc"}))
        self.assertFalse(trae_firma("zernio", {}))
        self.assertTrue(trae_firma("otro", {}))  # proveedor desconocido: se verifica después

    def test_sin_firma_configurada_503_sin_leer(self):
        with tempfile.TemporaryDirectory() as d, entorno(d, META_APP_SECRET="") as c:
            _, _, puerto = self.levantar(c, tiempo_lectura=5, plazo_cuerpo=5)
            inicio = time.monotonic()
            with socket.create_connection(("127.0.0.1", puerto), timeout=3) as s:
                s.sendall(b"POST /webhook HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\n\r\n")
                s.settimeout(3)
                resp = leer_respuesta(s)
            self.assertTrue(resp.startswith(b"HTTP/1.0 503"), resp[:100])
            self.assertLess(time.monotonic() - inicio, 1.5)


# --- 2. cuerpo lento ------------------------------------------------------------------
class CuerpoLento(Base):
    def test_goteo_del_cuerpo_se_corta_en_el_plazo_total(self):
        # Cada gota llega a tiempo (tope por lectura 5 s), pero el cuerpo tiene 0.5 s en total.
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            _, http, puerto = self.levantar(c, tiempo_lectura=5, plazo_cuerpo=0.5)
            ataque = Ataque(self, puerto, 5, cada=0.1, hasta=6)
            self.assertTrue(esperar(lambda: len(ataque.resultado) == 5, 4), ataque.resultado)
            for como, segundos in ataque.resultado.values():
                self.assertIn(como, ("contesto:HTTP/1.0 400 Bad Request", "cortada"))
                self.assertLess(segundos, 1.5)
            self.assertTrue(esperar(lambda: http.activas() == 0, 2))

    def test_plazo_del_cuerpo_crece_con_el_tamano_con_tope(self):
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            _, _, puerto = self.levantar(c, tiempo_lectura=5, plazo_cuerpo=0.3)
            cuerpo = evento_meta({"from": TEL, "id": "wamid.GR", "type": "reaction"})
            cuerpo = cuerpo[:-1] + b',"relleno":"' + b"x" * 60_000 + b'"}'
            with socket.create_connection(("127.0.0.1", puerto), timeout=3) as s:
                s.sendall(b"POST /webhook HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n"
                          b"X-Hub-Signature-256: %s\r\n\r\n" % (len(cuerpo), firmar(cuerpo).encode()))
                # 60 KB en 3 trozos durante 0.5 s: más que plazo_cuerpo, pero dentro de 0.3 + 0.6 s
                tercio = len(cuerpo) // 3
                for i in range(3):
                    s.sendall(cuerpo[i * tercio:(i + 1) * tercio if i < 2 else None])
                    time.sleep(0.25 if i < 2 else 0)
                s.settimeout(3)
                resp = leer_respuesta(s)
            self.assertTrue(resp.startswith(b"HTTP/1.0 200"), resp[:100])

    def test_salud_y_webhook_entran_con_70_cuerpos_lentos(self):
        # Lo que encontró Lupa: 70 conexiones con cuerpo lento llenaban las 64 y /salud daba 503.
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            w, http, puerto = self.levantar(c, tiempo_lectura=10, plazo_cuerpo=8)
            self.assertEqual(http.maximo, 64)
            ataque = Ataque(self, puerto, 70, cada=0.3, hasta=12)
            self.assertTrue(esperar(lambda: http.activas() == 64, 5), http.activas())
            maximo_visto = [0]
            alto = threading.Event()

            def vigilar():
                while not alto.is_set():
                    maximo_visto[0] = max(maximo_visto[0], http.activas())
                    time.sleep(0.005)
            vigia = threading.Thread(target=vigilar, daemon=True)
            vigia.start()
            for i in range(3):
                codigo, s = self.salud(puerto)
                self.assertEqual((codigo, s["estado"]), (200, "ok"), f"/salud vuelta {i}")
                cuerpo = evento_meta({"from": TEL, "id": f"wamid.ATQ{i}", "type": "reaction"})
                self.assertEqual(self.post(puerto, cuerpo, {"X-Hub-Signature-256": firmar(cuerpo)}),
                                 (200, {"recibidos": 0}), f"webhook vuelta {i}")
                time.sleep(0.5)
            alto.set()
            vigia.join(2)
            self.assertLessEqual(maximo_visto[0], 64)  # el contador nunca pasa del tope
            ataque.parar()
            self.assertTrue(esperar(lambda: http.activas() == 0, 5), http.activas())

    def test_flood_de_mudas_no_tapa_los_webhooks(self):
        # Conexiones mudas abiertas sin parar, mucho más rápido de lo que caben: antes solo se
        # cortaban las de más de 1 s y los webhooks recibían 503.
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            _, http, puerto = self.levantar(c, max_conexiones=8, plazo_cabeceras=5, tiempo_lectura=5)
            alto = threading.Event()
            abiertas: list = []

            def inundar():
                while not alto.is_set():
                    try:
                        abiertas.append(socket.create_connection(("127.0.0.1", puerto), timeout=1))
                    except OSError:
                        pass
                    time.sleep(0.005)  # ~200 por segundo

            hilo = threading.Thread(target=inundar, daemon=True)
            hilo.start()

            def limpiar():
                alto.set()
                hilo.join(3)
                for s in abiertas:
                    s.close()
            self.addCleanup(limpiar)
            self.assertTrue(esperar(lambda: http.activas() == 8, 3))
            codigos = []
            for i in range(10):
                cuerpo = evento_meta({"from": TEL, "id": f"wamid.FL{i}", "type": "reaction"})
                codigos.append(self.post(puerto, cuerpo, {"X-Hub-Signature-256": firmar(cuerpo)})[0])
                codigos.append(self.salud(puerto)[0])
            self.assertEqual(codigos, [200] * 20)
            self.assertLessEqual(http.activas(), 8)


# --- 3. /salud vuelve a revisar al proveedor (M1) -----------------------------------
class GraphFalso:
    """Imita la Graph API de Meta en 127.0.0.1: cuelga sin contestar hasta que `arriba` sea True."""

    def __init__(self, prueba):
        self.arriba = False
        self.llamadas = 0
        falso = self

        class Manejador(BaseHTTPRequestHandler):
            def do_GET(self):
                falso.llamadas += 1
                if not falso.arriba:
                    self.close_connection = True  # «no contestó»: cierra sin respuesta
                    return
                cuerpo = b'{"verified_name": "Taqueria", "display_phone_number": "+52 55"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(cuerpo)))
                self.end_headers()
                self.wfile.write(cuerpo)

            def log_message(self, *a):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Manejador)
        self.http.daemon_threads = True
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        prueba.addCleanup(self.http.server_close)
        prueba.addCleanup(self.http.shutdown)
        parche = mock.patch.object(meta_mod, "GRAPH", f"http://127.0.0.1:{self.http.server_address[1]}")
        parche.start()
        prueba.addCleanup(parche.stop)


class ConexionRecuperada(Base):
    def test_salud_vuelve_a_200_cuando_el_proveedor_regresa(self):
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            graph = GraphFalso(self)
            w, _, puerto = self.levantar(c, Meta(c), revisar_conexion_cada=0.3)
            w.revisar_conexion()  # lo que hace servir() al arrancar: el proveedor no contesta
            self.assertIs(w.conexion["ok"], False)
            codigo, s = self.salud(puerto)
            self.assertEqual(codigo, 503)
            self.assertIn("Meta no respondió bien", s["conexion"])
            graph.arriba = True
            # Antes se quedaba en 503 para siempre; ahora una /salud posterior lo vuelve a revisar.
            self.assertTrue(esperar(lambda: self.salud(puerto)[0] == 200, 5))
            self.assertIn("Meta conectado", self.salud(puerto)[1]["conexion"])

    def test_no_martilla_al_proveedor_ni_espera_por_el(self):
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            graph = GraphFalso(self)
            w, _, puerto = self.levantar(c, Meta(c), revisar_conexion_cada=60)
            w.revisar_conexion()
            self.assertEqual(graph.llamadas, 1)
            for _ in range(10):
                self.assertEqual(self.salud(puerto)[0], 503)
            self.assertEqual(graph.llamadas, 1)  # dentro de los 60 s no se vuelve a revisar
            # Vencido el tiempo, /salud lanza la revisión en segundo plano y contesta sin esperarla.
            w.revisar_conexion_cada = 0
            proveedor_lento = threading.Event()
            original = w.proveedor.revisar_conexion

            def lento():
                proveedor_lento.wait(5)
                return original()
            w.proveedor.revisar_conexion = lento
            inicio = time.monotonic()
            self.assertEqual(self.salud(puerto)[0], 503)
            self.assertEqual(self.salud(puerto)[0], 503)  # la segunda no lanza otra (ya hay una en curso)
            self.assertLess(time.monotonic() - inicio, 1.0)
            graph.arriba = True
            proveedor_lento.set()
            self.assertTrue(esperar(lambda: w.conexion["ok"] is True, 3))
            self.assertEqual(graph.llamadas, 2)
            self.assertEqual(self.salud(puerto)[0], 200)


if __name__ == "__main__":
    unittest.main()
