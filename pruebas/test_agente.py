"""Pruebas sin red: python3 -m unittest discover -s pruebas -t .

Ninguna prueba sale a internet: las llamadas a Zernio, Meta y Anthropic se simulan.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import io
import json
import logging
import os
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

RAIZ = Path(__file__).resolve().parent.parent
TAQUERIA = RAIZ / "ejemplos" / "taqueria-el-guero"

from agente import cerebro, config, pg  # noqa: E402
from agente.atender import Agente  # noqa: E402
from agente.memoria import Memoria, _Postgres  # noqa: E402
from agente.proveedores import SOLO_TEXTO, Entrante, elegir  # noqa: E402
from agente.proveedores.meta import Meta  # noqa: E402
from agente.proveedores.zernio import ProveedorZernio, firma_valida  # noqa: E402
from agente.revisar import tabla_modelos  # noqa: E402
from agente.servidor import Webhook  # noqa: E402

SECRETO_META = "secreto-de-app-de-prueba"
VERIFY = "palabra-secreta"
PHONE_ID = "1234567890"
logging.disable(logging.CRITICAL)  # los avisos esperados no ensucian la salida


@contextmanager
def entorno(datos: str, **vars_):
    """Config aislada: sin el .env real del proyecto y sin variables de tu terminal."""
    base = {"CARPETA_NEGOCIO": str(TAQUERIA), "CARPETA_DATOS": datos, "PUERTO": "0",
            "CEREBRO": "claude-code", "PATH": os.environ.get("PATH", "")}
    base.update(vars_)
    with tempfile.TemporaryDirectory() as raiz_falsa, \
         mock.patch.object(config, "RAIZ", Path(raiz_falsa)), \
         mock.patch.dict(os.environ, base, clear=True):
        yield config.cargar()


def env_zernio(datos, **extra):
    return entorno(datos, PROVEEDOR="zernio", ZERNIO_API_KEY="falsa", ZERNIO_ACCOUNT_ID="cuenta-prueba", **extra)


def env_meta(datos, **extra):
    return entorno(datos, PROVEEDOR="meta", META_ACCESS_TOKEN="token-falso", META_PHONE_NUMBER_ID=PHONE_ID,
                   META_APP_SECRET=SECRETO_META, META_VERIFY_TOKEN=VERIFY, **extra)


def firmar_meta(cuerpo: bytes, secreto: str = SECRETO_META) -> str:
    return "sha256=" + hmac.new(secreto.encode(), cuerpo, hashlib.sha256).hexdigest()


def evento_meta(mensajes: list[dict], phone_id: str = PHONE_ID, statuses: list | None = None) -> dict:
    valor = {"messaging_product": "whatsapp",
             "metadata": {"display_phone_number": "15550001111", "phone_number_id": phone_id},
             "contacts": [{"wa_id": "5215500000000", "profile": {"name": "Ana"}}]}
    if mensajes:
        valor["messages"] = mensajes
    if statuses:
        valor["statuses"] = statuses
    return {"object": "whatsapp_business_account",
            "entry": [{"id": "WABA", "changes": [{"field": "messages", "value": valor}]}]}


def texto_meta(mid: str, body: str) -> dict:
    return {"from": "5215500000000", "id": mid, "timestamp": "1", "type": "text", "text": {"body": body}}


class Respuesta(io.BytesIO):
    """Imita lo que devuelve urlopen."""
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def esperar(condicion, segundos=5.0):
    fin = time.time() + segundos
    while time.time() < fin:
        if condicion():
            return True
        time.sleep(0.02)
    return False


_ERRORES_HTTP: list = []  # errores HTTP falsos que armó la prueba en curso (se cierran al final)


def error_http(url: str, codigo: int, motivo: str, headers: dict | None = None, cuerpo: bytes = b"{}"):
    """Un urllib.error.HTTPError falso que se cierra solo al terminar la prueba (sin ResourceWarning)."""
    e = urllib.error.HTTPError(url, codigo, motivo, headers or {}, io.BytesIO(cuerpo))
    _ERRORES_HTTP.append(e)
    return e


def cerrar_memoria(m: Memoria) -> None:
    """Cierra la conexión de una Memoria (SQLite o PostgreSQL)."""
    if hasattr(m, "cerrar"):
        m.cerrar()
        return
    con = m.db.con
    (con.close if isinstance(con, sqlite3.Connection) else con.cerrar)()


class Prueba(unittest.TestCase):
    """Base de estas pruebas: al terminar cada una cierra TODAS las memorias que se abrieron
    (también las que abren por dentro Agente, el servidor o `python3 -m agente`) y los errores
    HTTP falsos. Así Python 3.12+ no avisa ResourceWarning por conexiones SQLite sin cerrar."""

    def setUp(self):
        super().setUp()
        abiertas: list = []
        original = Memoria.__init__

        def vigilada(m, *a, **k):
            original(m, *a, **k)
            abiertas.append(m)

        def cerrar_todo():
            for m in abiertas:
                try:
                    cerrar_memoria(m)
                except Exception:  # noqa: BLE001 -- ya cerrada o la base se fue: no importa al limpiar
                    pass
            while _ERRORES_HTTP:
                _ERRORES_HTTP.pop().close()

        self.addCleanup(cerrar_todo)  # corre al último (después de apagar servidores)
        parche = mock.patch.object(Memoria, "__init__", vigilada)
        parche.start()
        self.addCleanup(parche.stop)


# --- memoria -----------------------------------------------------------------
class Memoria_(Prueba):
    def test_cliente_historial_y_notas(self):
        with tempfile.TemporaryDirectory() as d:
            m = Memoria(Path(d) / "m.db")
            m.cliente("c1", "+52", "Ana")
            m.guardar("c1", "cliente", "hola")
            m.guardar("c1", "agente", "qué onda")
            self.assertEqual([r["texto"] for r in m.historial("c1", 10)], ["hola", "qué onda"])
            m.actualizar_notas("c1", "- Se llama Ana\n- Pidió 3 de pastor")
            self.assertEqual(m.cliente("c1")["notas"], "- Se llama Ana\n- Pidió 3 de pastor")

    def test_no_procesa_dos_veces(self):
        with tempfile.TemporaryDirectory() as d:
            m = Memoria(Path(d) / "m.db")
            self.assertFalse(m.ya_procesado("msg1"))
            self.assertTrue(m.ya_procesado("msg1"))

    def test_registros(self):
        with tempfile.TemporaryDirectory() as d:
            m = Memoria(Path(d) / "m.db")
            m.registrar("c1", "pedido", "3 de pastor para las 8")
            r = m.registros()
            self.assertEqual((r[0]["tipo"], r[0]["resumen"]), ("pedido", "3 de pastor para las 8"))

    def test_aguanta_hilos(self):
        with tempfile.TemporaryDirectory() as d:
            m = Memoria(Path(d) / "m.db")
            hilos = [threading.Thread(target=lambda i=i: [m.guardar(f"c{i}", "cliente", str(n)) for n in range(30)])
                     for i in range(6)]
            [h.start() for h in hilos]
            [h.join() for h in hilos]
            self.assertEqual(sum(len(m.historial(f"c{i}", 100)) for i in range(6)), 180)


# --- config, multi-negocio y modelos ------------------------------------------
class Config_(Prueba):
    def test_guardar_en_env(self):
        with tempfile.TemporaryDirectory() as d:
            ruta = Path(d) / ".env"
            ruta.write_text("# comentario\nMODELO=claude-sonnet-5-5\nOTRA=1\n")
            config.guardar_en_env(ruta, "MODELO", "claude-haiku-5-5")
            config.guardar_en_env(ruta, "NUEVA", "x")
            self.assertEqual(config.leer_env(ruta), {"MODELO": "claude-haiku-5-5", "OTRA": "1", "NUEVA": "x"})
            self.assertIn("# comentario", ruta.read_text())
            self.assertEqual(ruta.stat().st_mode & 0o777, 0o600)

    def test_multi_negocio_cada_uno_con_su_env_y_memoria(self):
        with tempfile.TemporaryDirectory() as d:
            for nombre, modelo in (("taqueria", "claude-haiku-5-5"), ("dentista", "claude-opus-5-5")):
                carpeta = Path(d) / nombre
                carpeta.mkdir()
                (carpeta / "negocio.md").write_text(f"# {nombre}")
                (carpeta / ".env").write_text(f"MODELO={modelo}\nPROVEEDOR=meta\n")
            with tempfile.TemporaryDirectory() as raiz, mock.patch.object(config, "RAIZ", Path(raiz)), \
                 mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True):
                a, b = config.cargar(Path(d) / "taqueria"), config.cargar(Path(d) / "dentista")
            self.assertEqual((a.modelo, b.modelo), ("claude-haiku-5-5", "claude-opus-5-5"))
            self.assertEqual(a.carpeta_datos, (Path(d) / "taqueria" / "datos").resolve())
            self.assertNotEqual(a.carpeta_datos, b.carpeta_datos)
            self.assertEqual(b.archivo_env, (Path(d) / "dentista" / ".env").resolve())
            self.assertIn("dentista", cerebro.leer_negocio(b.carpeta_negocio))

    def test_haiku_por_omision_y_proveedor(self):
        with tempfile.TemporaryDirectory() as d:
            with entorno(d) as c:
                self.assertEqual(c.modelo, "claude-haiku-5-5")
            with entorno(d, META_ACCESS_TOKEN="t") as c:
                self.assertEqual(c.proveedor, "meta")
            with entorno(d, PROVEEDOR="telegram") as c, self.assertRaises(SystemExit):
                elegir(c)

    def test_tabla_de_modelos_con_precios_oficiales(self):
        self.assertEqual(config.MODELOS["claude-haiku-5-5"][1:], (0.10, 0.50))
        self.assertEqual(config.MODELOS["claude-sonnet-5-5"][1:], (2.00, 10.00))
        self.assertEqual(config.MODELOS["claude-opus-5-5"][1:], (4.00, 20.00))
        with tempfile.TemporaryDirectory() as d, entorno(d, MODELO="claude-sonnet-5-5") as c:
            tabla = tabla_modelos(c)
        for nombre in ("Haiku 5.5", "Sonnet 5.5", "Opus 5.5", "pricing"):
            self.assertIn(nombre, tabla)
        self.assertIn("← el tuyo", [l for l in tabla.splitlines() if "Sonnet" in l][0])


# --- cerebro -----------------------------------------------------------------
class Cerebro(Prueba):
    def test_json_con_texto_alrededor(self):
        d = cerebro._extraer_json('Claro:\n{"respuesta": "Son 131 pesos", "nota_cliente": null, '
                                  '"pasar_a_humano": false, "registro": {"tipo": "pedido", "resumen": "3 pastor"}}')
        self.assertEqual(d.respuesta, "Son 131 pesos")
        self.assertFalse(d.pasar_a_humano)
        self.assertEqual(d.registro["resumen"], "3 pastor")

    def test_sin_json_usa_el_texto(self):
        self.assertEqual(cerebro._extraer_json("Hola").respuesta, "Hola")

    def test_prompt_incluye_negocio_fecha_y_memoria(self):
        sistema, usuario = cerebro.armar_prompt("MENU X", "Ana", "- quiere factura",
                                                [{"rol": "cliente", "texto": "hola"}])
        self.assertIn("MENU X", sistema)
        self.assertIn("Fecha y hora:", usuario)
        self.assertIn("quiere factura", usuario)
        self.assertIn("Cliente: hola", usuario)

    def test_lee_conocimiento_en_varios_formatos(self):
        with tempfile.TemporaryDirectory() as d:
            c = Path(d)
            (c / "negocio.md").write_text("Abrimos 9 a 5")
            (c / "README.md").write_text("no lo leas")
            (c / "conocimiento" / "precios").mkdir(parents=True)
            (c / "conocimiento" / "faq.txt").write_text("¿Factura? Sí")
            (c / "conocimiento" / "precios" / "lista.csv").write_text("taco,25")
            (c / "conocimiento" / "foto.png").write_bytes(b"\x89PNG")
            texto = cerebro.leer_negocio(c)
            for esperado in ("Abrimos 9 a 5", "¿Factura? Sí", "taco,25"):
                self.assertIn(esperado, texto)
            self.assertNotIn("no lo leas", texto)

    def test_api_manda_cache_y_reintenta_sin_esfuerzo(self):
        enviados = []

        def falso(req, timeout=0):
            enviados.append(json.loads(req.data))
            if len(enviados) == 1:
                raise error_http(req.full_url, 400, "bad", cuerpo=b'{"error":"output_config.effort not supported"}')
            return Respuesta(json.dumps({"content": [{"type": "text", "text": '{"respuesta":"hola"}'}]}).encode())

        with tempfile.TemporaryDirectory() as d, \
             entorno(d, CEREBRO="api", ANTHROPIC_API_KEY="sk-falsa", ESFUERZO="low") as c, \
             mock.patch.object(cerebro, "_sin_esfuerzo", False), \
             mock.patch("urllib.request.urlopen", side_effect=falso):
            d_ = cerebro.pensar(c, "MENU", "", "", [])
        self.assertEqual(d_.respuesta, "hola")
        self.assertEqual(enviados[0]["model"], "claude-haiku-5-5")
        self.assertEqual(enviados[0]["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(enviados[0]["output_config"], {"effort": "low"})
        self.assertNotIn("output_config", enviados[1])


# --- atender -----------------------------------------------------------------
class Atender(Prueba):
    def test_pasa_a_humano_y_se_calla(self):
        with tempfile.TemporaryDirectory() as d, env_zernio(d) as c:
            a = Agente(c)
            with mock.patch.object(cerebro, "pensar",
                                   return_value=cerebro.Decision("Te paso con una persona", "- queja", True)):
                self.assertEqual(a.recibir("c1", ["me cobraron doble"]), "Te paso con una persona")
            self.assertIsNone(a.recibir("c1", ["¿hola?"]))
            self.assertIn("Pasar a humano", (Path(d) / "avisos.log").read_text())

    def test_si_falla_claude_contesta_algo(self):
        with tempfile.TemporaryDirectory() as d, env_zernio(d) as c:
            with mock.patch.object(cerebro, "pensar", side_effect=RuntimeError("sin red")):
                self.assertIn("persona", Agente(c).recibir("c2", ["hola"]))

    def test_guarda_registro_confirmado(self):
        with tempfile.TemporaryDirectory() as d, env_zernio(d) as c:
            a = Agente(c)
            dec = cerebro.Decision("¡Listo!", None, False, {"tipo": "pedido", "resumen": "2 de pastor, 8 pm"})
            with mock.patch.object(cerebro, "pensar", return_value=dec):
                a.recibir("c3", ["sí, confirmo"])
            self.assertEqual(a.memoria.registros()[0]["resumen"], "2 de pastor, 8 pm")
            self.assertIn("Nuevo pedido", (Path(d) / "avisos.log").read_text())

    def test_un_cliente_en_orden_varios_en_paralelo(self):
        with tempfile.TemporaryDirectory() as d, env_zernio(d) as c:
            a = Agente(c)
            activos: dict[str, int] = {}
            maximo: dict[str, int] = {}
            global_ = {"ahora": 0, "max": 0}
            candado = threading.Lock()

            def lento(cfg, negocio, nombre, notas, historial):
                cid = historial[-1]["texto"].split(":")[0]
                with candado:
                    activos[cid] = activos.get(cid, 0) + 1
                    maximo[cid] = max(maximo.get(cid, 0), activos[cid])
                    global_["ahora"] += 1
                    global_["max"] = max(global_["max"], global_["ahora"])
                time.sleep(0.15)
                with candado:
                    activos[cid] -= 1
                    global_["ahora"] -= 1
                return cerebro.Decision("ok", None, False)

            with mock.patch.object(cerebro, "pensar", side_effect=lento):
                hilos = [threading.Thread(target=a.recibir, args=(cid, [f"{cid}:{n}"]))
                         for cid in ("ana", "beto") for n in range(2)]
                [h.start() for h in hilos]
                [h.join() for h in hilos]
            self.assertEqual(maximo, {"ana": 1, "beto": 1})   # el mismo cliente, uno a la vez
            self.assertEqual(global_["max"], 2)                # clientes distintos, al mismo tiempo


# --- Zernio ------------------------------------------------------------------
class Zernio_(Prueba):
    def _firmar_v2(self, llave: bytes, wid: str, ts: str, cuerpo: bytes) -> str:
        return "v1," + base64.b64encode(
            hmac.new(llave, f"{wid}.{ts}.".encode() + cuerpo, hashlib.sha256).digest()).decode()

    def test_firma_v2_whsec(self):
        llave = b"llave-de-prueba-32-bytes-aaaaaaa"
        secreto = "whsec_" + base64.b64encode(llave).decode()
        ts, cuerpo = str(int(time.time())), b'{"a":1}'
        h = {"webhook-id": "e1", "webhook-timestamp": ts, "webhook-signature": self._firmar_v2(llave, "e1", ts, cuerpo)}
        self.assertTrue(firma_valida(secreto, h, cuerpo))
        self.assertFalse(firma_valida(secreto, h, b'{"a":2}'))

    def test_firma_v2_vieja_se_rechaza(self):
        ts, cuerpo = str(int(time.time()) - 3600), b"{}"
        h = {"webhook-id": "e1", "webhook-timestamp": ts, "webhook-signature": self._firmar_v2(b"s", "e1", ts, cuerpo)}
        self.assertFalse(firma_valida("s", h, cuerpo))

    def test_firma_v1_hex(self):
        cuerpo = b'{"event":"message.received"}'
        bien = hmac.new(b"mi-secreto", cuerpo, hashlib.sha256).hexdigest()
        self.assertTrue(firma_valida("mi-secreto", {"x-zernio-signature": bien}, cuerpo))
        self.assertFalse(firma_valida("otro", {"x-zernio-signature": bien}, cuerpo))
        self.assertFalse(firma_valida("mi-secreto", {}, cuerpo))

    def test_lee_v1_y_descarta_lo_ajeno(self):
        with tempfile.TemporaryDirectory() as d, env_zernio(d) as c:
            p = ProveedorZernio(c)
            ahora = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            ev = {"event": "message.received", "id": "ev9", "timestamp": ahora,
                  "message": {"id": "m9", "conversationId": "conv9", "platform": "whatsapp", "direction": "incoming",
                              "text": "¿abren hoy?", "sender": {"phoneNumber": "+52811", "name": "Beto"}},
                  "account": {"id": "cuenta-prueba"}}
            [e] = p.leer_webhook(ev)
            self.assertEqual((e.evento_id, e.cliente_id, e.texto, e.nombre), ("zernio:m9", "conv9", "¿abren hoy?", "Beto"))
            self.assertEqual(p.leer_webhook({**ev, "account": {"id": "otra-cuenta"}}), [])
            self.assertEqual(p.leer_webhook({**ev, "message": {**ev["message"], "platform": "instagram"}}), [])
            self.assertEqual(p.leer_webhook({**ev, "metadata": {"standby": True}}), [])
            foto = {**ev, "message": {**ev["message"], "text": "", "attachments": [{"type": "image"}]}}
            self.assertFalse(p.leer_webhook(foto)[0].es_texto)


# --- Meta (sin red) ----------------------------------------------------------
class Meta_(Prueba):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self._env = env_meta(self.tmp.name)
        self.cfg = self._env.__enter__()
        self.meta = Meta(self.cfg)

    def tearDown(self):
        self._env.__exit__(None, None, None)
        self.tmp.cleanup()

    def test_falta_token_o_numero_no_se_cae(self):
        with tempfile.TemporaryDirectory() as d, entorno(d, PROVEEDOR="meta") as c:
            ok, detalle = Meta(c).revisar_conexion()
            self.assertFalse(ok)
            self.assertIn("META_ACCESS_TOKEN", detalle)

    def test_verificacion_get(self):
        ok = {"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "1158201444"}
        self.assertEqual(self.meta.verificar_url(ok), (200, "1158201444"))
        self.assertEqual(self.meta.verificar_url({**ok, "hub.verify_token": "otra"})[0], 403)
        self.assertEqual(self.meta.verificar_url({"hub.challenge": "x"}), (200, "ok"))

    def test_firma(self):
        cuerpo = json.dumps(evento_meta([texto_meta("wamid.1", "hola")])).encode()
        self.assertTrue(self.meta.firma_valida({"x-hub-signature-256": firmar_meta(cuerpo)}, cuerpo))
        self.assertFalse(self.meta.firma_valida({"x-hub-signature-256": firmar_meta(cuerpo, "otro")}, cuerpo))
        self.assertFalse(self.meta.firma_valida({"x-hub-signature-256": firmar_meta(cuerpo)}, cuerpo + b" "))
        self.assertFalse(self.meta.firma_valida({}, cuerpo))
        self.assertFalse(self.meta.firma_valida({"x-hub-signature-256": firmar_meta(cuerpo)[7:]}, cuerpo))

    def test_lee_texto_botones_y_listas(self):
        ev = evento_meta([
            texto_meta("wamid.1", "¿Tienen de pastor?"),
            {"from": "5215500000000", "id": "wamid.2", "type": "button", "button": {"text": "Sí, confirmo"}},
            {"from": "5215500000000", "id": "wamid.3", "type": "interactive",
             "interactive": {"type": "list_reply", "list_reply": {"id": "a", "title": "Orden de 5"}}},
            {"from": "5215500000000", "id": "wamid.4", "type": "reaction", "reaction": {"emoji": "👍"}},
        ])
        es = self.meta.leer_webhook(ev)
        self.assertEqual([e.texto for e in es], ["¿Tienen de pastor?", "Sí, confirmo", "Orden de 5"])
        e = es[0]
        self.assertEqual((e.evento_id, e.cliente_id, e.destino, e.telefono, e.nombre),
                         ("meta:wamid.1", "meta:5215500000000", "5215500000000", "+5215500000000", "Ana"))

    def test_ignora_estados_otros_numeros_y_otros_objetos(self):
        self.assertEqual(self.meta.leer_webhook(evento_meta([], statuses=[{"id": "x", "status": "read"}])), [])
        self.assertEqual(self.meta.leer_webhook(evento_meta([texto_meta("w", "hola")], phone_id="999")), [])
        self.assertEqual(self.meta.leer_webhook({"object": "page", "entry": []}), [])

    def test_foto_no_es_texto(self):
        [e] = self.meta.leer_webhook(evento_meta([{"from": "5215500000000", "id": "wamid.9", "type": "image",
                                                   "image": {"id": "media1"}}]))
        self.assertFalse(e.es_texto)

    def test_enviar_arma_la_peticion_correcta(self):
        peticiones = []

        def falso(req, timeout=0):
            peticiones.append(req)
            return Respuesta(b'{"messages":[{"id":"wamid.out"}]}')

        e = Entrante("meta:wamid.1", "meta:5215500000000", "5215500000000", "hola", extra={"mensaje_id": "wamid.1"})
        with mock.patch("urllib.request.urlopen", side_effect=falso):
            self.meta.enviar(e, "x" * 5000)
        leido, envio = peticiones
        self.assertEqual(envio.full_url, f"https://graph.facebook.com/v27.0/{PHONE_ID}/messages")
        self.assertEqual(envio.get_header("Authorization"), "Bearer token-falso")
        cuerpo = json.loads(envio.data)
        self.assertEqual((cuerpo["to"], cuerpo["type"], len(cuerpo["text"]["body"])), ("5215500000000", "text", 4096))
        self.assertEqual(json.loads(leido.data)["status"], "read")

    def test_si_marcar_leido_falla_igual_contesta(self):
        llamadas = []

        def falso(req, timeout=0):
            llamadas.append(json.loads(req.data))
            if "status" in llamadas[-1]:
                raise error_http(req.full_url, 400, "x")
            return Respuesta(b"{}")

        e = Entrante("meta:w", "meta:52", "52", "hola", extra={"mensaje_id": "w"})
        with mock.patch("urllib.request.urlopen", side_effect=falso):
            self.meta.enviar(e, "hola")
        self.assertEqual(llamadas[-1]["text"]["body"], "hola")

    def test_revisar_conexion(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=Respuesta(b'{"verified_name":"Taqueria","display_phone_number":"+1 555"}')):
            ok, detalle = self.meta.revisar_conexion()
        self.assertTrue(ok)
        self.assertIn("Taqueria", detalle)
        with mock.patch("urllib.request.urlopen",
                        side_effect=error_http("u", 401, "x", cuerpo=b"token vencido")):
            self.assertFalse(self.meta.revisar_conexion()[0])


# --- servidor de webhook, de punta a punta en HTTP ---------------------------
class Servidor(Prueba):
    def _levantar(self, cfg, proveedor):
        w = Webhook(cfg, proveedor, Agente(cfg), hilos=4)
        http = w.crear_http()
        threading.Thread(target=http.serve_forever, daemon=True).start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        return w, f"http://127.0.0.1:{http.server_address[1]}"

    def _post(self, url, cuerpo: bytes, headers: dict) -> tuple[int, dict]:
        req = urllib.request.Request(url, data=cuerpo, method="POST",
                                     headers={"Content-Type": "application/json", **headers})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def _salud_503(self, url) -> dict:
        """/salud con «revisar» responde 503 (así Docker y Railway lo ven como enfermo)."""
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(f"{url}/salud")
        with e.exception as r:
            self.assertEqual(r.code, 503)
            return json.loads(r.read())

    def test_meta_completo(self):
        with tempfile.TemporaryDirectory() as d, env_meta(d) as c:
            enviados = []
            meta = Meta(c)
            meta.enviar = lambda e, t: enviados.append((e.destino, t))
            meta.revisar_conexion = lambda: (True, "ok")

            def lento(*a, **k):
                time.sleep(0.3)  # Claude tardando: el 200 no debe esperar esto
                return cerebro.Decision("¡Sí hay pastor!", None, False)

            w, url = self._levantar(c, meta)
            with urllib.request.urlopen(f"{url}/webhook?hub.mode=subscribe&hub.verify_token={VERIFY}"
                                        "&hub.challenge=777") as r:
                self.assertEqual(r.read(), b"777")
            with self.assertRaises(urllib.error.HTTPError) as no:
                urllib.request.urlopen(f"{url}/webhook?hub.mode=subscribe&hub.verify_token=mal&hub.challenge=1")
            no.exception.close()
            self.assertEqual(no.exception.code, 403)

            cuerpo = json.dumps(evento_meta([texto_meta("wamid.A", "¿hay pastor?")])).encode()
            with mock.patch.object(cerebro, "pensar", side_effect=lento):
                inicio = time.time()
                for _ in range(2):  # Meta re-entrega: no se contesta dos veces
                    self.assertEqual(self._post(f"{url}/webhook", cuerpo,
                                                {"X-Hub-Signature-256": firmar_meta(cuerpo)})[0], 200)
                self.assertLess(time.time() - inicio, 0.3)
                self.assertTrue(esperar(lambda: enviados))
                time.sleep(0.4)
            self.assertEqual(enviados, [("5215500000000", "¡Sí hay pastor!")])
            self.assertEqual(self._post(f"{url}/webhook", cuerpo, {"X-Hub-Signature-256": "sha256=00"})[0], 401)

            foto = json.dumps(evento_meta([{"from": "5215500000000", "id": "wamid.F", "type": "audio"}])).encode()
            self._post(f"{url}/webhook", foto, {"X-Hub-Signature-256": firmar_meta(foto)})
            self.assertTrue(esperar(lambda: len(enviados) == 2))
            self.assertEqual(enviados[1][1], SOLO_TEXTO)

            w.revisar_conexion()
            with urllib.request.urlopen(f"{url}/salud") as r:
                salud = json.loads(r.read())
            self.assertEqual((salud["estado"], salud["proveedor"], salud["modelo"]), ("ok", "meta", "claude-haiku-5-5"))

    def test_zernio_v2_completo(self):
        llave = b"llave-de-prueba-32-bytes-bbbbbbb"
        secreto = "whsec_" + base64.b64encode(llave).decode()
        with tempfile.TemporaryDirectory() as d, env_zernio(d, ZERNIO_WEBHOOK_SECRET=secreto) as c:
            enviados = []
            z = ProveedorZernio(c)
            z.enviar = lambda e, t: enviados.append((e.destino, t))
            _, url = self._levantar(c, z)
            evento = {"id": "ev1", "type": "message.received", "apiVersion": 2,
                      "data": {"zernioMessageId": "zm1", "conversation": {"id": "conv1", "participantName": "Ana"},
                               "object": {"id": "wamid1", "conversationId": "conv1", "accountId": "cuenta-prueba",
                                          "direction": "incoming", "message": "hola"}}}
            cuerpo = json.dumps(evento).encode()
            ts = str(int(time.time()))
            firma = "v1," + base64.b64encode(hmac.new(llave, f"ev1.{ts}.".encode() + cuerpo,
                                                      hashlib.sha256).digest()).decode()
            h = {"webhook-id": "ev1", "webhook-timestamp": ts, "webhook-signature": firma}
            with mock.patch.object(cerebro, "pensar", return_value=cerebro.Decision("¡Qué onda!", None, False)):
                self.assertEqual(self._post(url, cuerpo, h), (200, {"recibidos": 1}))
                self.assertEqual(self._post(url, cuerpo, h), (200, {"recibidos": 0}))
                self.assertTrue(esperar(lambda: enviados))
            self.assertEqual(enviados, [("conv1", "¡Qué onda!")])
            self.assertEqual(self._post(url, cuerpo, {**h, "webhook-signature": "v1,AAAA"})[0], 401)

    def test_sin_secreto_rechaza_salvo_modo_prueba(self):
        with tempfile.TemporaryDirectory() as d:
            with env_zernio(d) as c:
                _, url = self._levantar(c, ProveedorZernio(c))
                self.assertEqual(self._post(url, b"{}", {})[0], 503)
                self.assertEqual(self._salud_503(url)["estado"], "revisar")
            with env_zernio(d, ACEPTAR_SIN_FIRMA="1") as c:
                _, url = self._levantar(c, ProveedorZernio(c))
                self.assertEqual(self._post(url, b"{}", {}), (200, {"recibidos": 0}))
                self.assertEqual(self._post(url, b"no json", {})[0], 400)


# --- casos difíciles (rúbrica «Más duro») ------------------------------------
class Dificiles(Prueba):
    """Firma rara, sin llaves, envío que falla, eventos viejos, olvidar, emoji, texto largo, API 429."""

    _levantar = Servidor._levantar
    _post = Servidor._post
    _salud_503 = Servidor._salud_503

    def _zernio_v2(self, d, **extra):
        llave = b"llave-de-prueba-32-bytes-ccccccc"
        return env_zernio(d, ZERNIO_WEBHOOK_SECRET="whsec_" + base64.b64encode(llave).decode(), **extra), llave

    def test_firma_no_ascii_da_401_en_los_tres(self):
        cuerpo = json.dumps(evento_meta([texto_meta("wamid.X", "hola")])).encode()
        with tempfile.TemporaryDirectory() as d, env_meta(d) as c:
            _, url = self._levantar(c, Meta(c))
            for firma in ("sha256=éé", "sha256=ñ" * 3, "sha256=", "nada"):
                self.assertEqual(self._post(url, cuerpo, {"X-Hub-Signature-256": firma})[0], 401, firma)
            self.assertEqual(self._post(url, cuerpo, {})[0], 401)  # sin firma
        with tempfile.TemporaryDirectory() as d, env_zernio(d, ZERNIO_WEBHOOK_SECRET="mi-secreto") as c:
            _, url = self._levantar(c, ProveedorZernio(c))
            self.assertEqual(self._post(url, b"{}", {"X-Zernio-Signature": "éé"})[0], 401)
        ctx, _ = self._zernio_v2(tempfile.mkdtemp())
        with ctx as c:
            _, url = self._levantar(c, ProveedorZernio(c))
            h = {"webhook-id": "e1", "webhook-timestamp": str(int(time.time())), "webhook-signature": "v1,éé"}
            self.assertEqual(self._post(url, b"{}", h)[0], 401)
        # y la función directa tampoco truena
        self.assertFalse(firma_valida("s", {"x-zernio-signature": "ñ"}, b"{}"))

    def test_cuerpo_vacio_firmado_da_400(self):
        with tempfile.TemporaryDirectory() as d, env_meta(d) as c:
            _, url = self._levantar(c, Meta(c))
            self.assertEqual(self._post(url, b"", {"X-Hub-Signature-256": firmar_meta(b"")})[0], 400)

    def test_sin_llaves_de_zernio_arranca_y_avisa(self):
        with tempfile.TemporaryDirectory() as d, \
                entorno(d, PROVEEDOR="zernio", ZERNIO_WEBHOOK_SECRET="s") as c:
            p = elegir(c)  # antes: ErrorZernio y el servidor no arrancaba
            w, url = self._levantar(c, p)
            w.revisar_conexion()
            salud = self._salud_503(url)
            self.assertEqual(salud["estado"], "revisar")
            self.assertTrue(any("ZERNIO_API_KEY" in x for x in salud["problemas"]))

    def test_si_falla_el_envio_reintenta_y_libera_el_evento(self):
        with tempfile.TemporaryDirectory() as d, env_meta(d) as c:
            intentos = []
            meta = Meta(c)

            def falla(e, t):
                intentos.append(t)
                raise RuntimeError("Meta caído")
            meta.enviar = falla
            w, url = self._levantar(c, meta)
            w.reintentos = (0, 0)
            cuerpo = json.dumps(evento_meta([texto_meta("wamid.R", "¿abren?")])).encode()
            h = {"X-Hub-Signature-256": firmar_meta(cuerpo)}
            with mock.patch.object(cerebro, "pensar", return_value=cerebro.Decision("Sí, a las 6", None, False)):
                self.assertEqual(self._post(url, cuerpo, h), (200, {"recibidos": 1}))
                self.assertTrue(esperar(lambda: len(intentos) == 3))   # 1 + 2 reintentos
                # quedó libre: la re-entrega de Meta sí se atiende y ahora sale
                self.assertTrue(esperar(lambda: self._post(url, cuerpo, h) == (200, {"recibidos": 1}), 3))
                self.assertTrue(esperar(lambda: len(intentos) >= 4))
                w.trabajo.shutdown(wait=True)

    def test_si_falla_una_vez_el_segundo_intento_basta(self):
        with tempfile.TemporaryDirectory() as d, env_meta(d) as c:
            intentos = []
            meta = Meta(c)

            def una_falla(e, t):
                intentos.append(t)
                if len(intentos) == 1:
                    raise RuntimeError("timeout")
            meta.enviar = una_falla
            w, url = self._levantar(c, meta)
            w.reintentos = (0, 0)
            cuerpo = json.dumps(evento_meta([texto_meta("wamid.S", "hola 🌮🌮")])).encode()
            h = {"X-Hub-Signature-256": firmar_meta(cuerpo)}
            with mock.patch.object(cerebro, "pensar", return_value=cerebro.Decision("¡Hola! 🌮", None, False)) as p:
                self._post(url, cuerpo, h)
                self.assertTrue(esperar(lambda: len(intentos) == 2))
                self.assertEqual(self._post(url, cuerpo, h), (200, {"recibidos": 0}))  # ya no se libera
            self.assertEqual(intentos, ["¡Hola! 🌮", "¡Hola! 🌮"])
            self.assertEqual(p.call_args.args[4][-1]["texto"], "hola 🌮🌮")  # el emoji llega intacto

    def test_texto_largo_se_atiende_y_se_corta_al_mandar(self):
        with tempfile.TemporaryDirectory() as d, env_meta(d) as c:
            enviados = []
            meta = Meta(c)
            meta._marcar_leido = lambda e: None
            meta._llamar = lambda m, r, cuerpo=None: enviados.append(cuerpo) or {}
            _, url = self._levantar(c, meta)
            cuerpo = json.dumps(evento_meta([texto_meta("wamid.L", "taco " * 4000)])).encode()
            with mock.patch.object(cerebro, "pensar", return_value=cerebro.Decision("x" * 9000, None, False)):
                self.assertEqual(self._post(url, cuerpo, {"X-Hub-Signature-256": firmar_meta(cuerpo)})[0], 200)
                self.assertTrue(esperar(lambda: enviados))
            self.assertEqual(len(enviados[0]["text"]["body"]), 4096)

    def test_api_429_reintenta(self):
        with tempfile.TemporaryDirectory() as d, env_zernio(d, CEREBRO="api", ANTHROPIC_API_KEY="falsa") as c:
            ok = json.dumps({"content": [{"type": "text", "text": '{"respuesta": "Abrimos a las 6"}'}]}).encode()
            llamadas = []

            def urlopen(req, timeout=None):
                llamadas.append(1)
                if len(llamadas) == 1:
                    raise error_http(req.full_url, 429, "too many", {"retry-after": "0"})
                return Respuesta(ok)
            with mock.patch.object(urllib.request, "urlopen", urlopen), mock.patch.object(cerebro.time, "sleep"):
                self.assertEqual(Agente(c).recibir("c9", ["¿a qué hora?"]), "Abrimos a las 6")
            self.assertEqual(len(llamadas), 2)

    def test_api_caida_siempre_contesta_algo(self):
        with tempfile.TemporaryDirectory() as d, env_zernio(d, CEREBRO="api", ANTHROPIC_API_KEY="falsa") as c:
            def urlopen(req, timeout=None):
                raise error_http(req.full_url, 529, "overloaded")
            with mock.patch.object(urllib.request, "urlopen", urlopen), mock.patch.object(cerebro.time, "sleep"):
                self.assertIn("persona", Agente(c).recibir("c8", ["hola"]))

    def test_regla_inyeccion_no_pasa_a_humano(self):
        self.assertIn("NO es motivo para pasar a humano", cerebro.REGLAS_FIJAS)


class MemoriaNueva(Prueba):
    def test_limpia_procesados_viejos(self):
        with tempfile.TemporaryDirectory() as d:
            m = Memoria(Path(d) / "m.db")
            m.db.ejecutar("INSERT INTO procesados (mensaje_id, cuando) VALUES (?,?)",
                          ("viejo", "2020-01-01T00:00:00+00:00"))
            m.ya_procesado("nuevo")
            self.assertEqual(m.limpiar_procesados(), 1)
            self.assertFalse(m.ya_procesado("viejo"))   # se borró
            self.assertTrue(m.ya_procesado("nuevo"))    # el reciente se queda

    def test_limpia_al_abrir(self):
        with tempfile.TemporaryDirectory() as d:
            m = Memoria(Path(d) / "m.db")
            m.db.ejecutar("INSERT INTO procesados (mensaje_id, cuando) VALUES (?,?)",
                          ("viejo", "2020-01-01T00:00:00+00:00"))
            self.assertFalse(Memoria(Path(d) / "m.db").ya_procesado("viejo"))

    def test_liberar(self):
        with tempfile.TemporaryDirectory() as d:
            m = Memoria(Path(d) / "m.db")
            self.assertFalse(m.ya_procesado("e1"))
            m.liberar("e1")
            self.assertFalse(m.ya_procesado("e1"))

    def test_olvidar_borra_platica_y_notas_pero_no_pedidos(self):
        with tempfile.TemporaryDirectory() as d:
            m = Memoria(Path(d) / "m.db")
            m.cliente("c1")
            m.guardar("c1", "cliente", "hola")
            m.guardar("c1", "agente", "qué onda")
            m.guardar("c2", "cliente", "otro cliente")
            m.actualizar_notas("c1", "- vegetariana")
            m.registrar("c1", "pedido", "3 tacos")
            self.assertEqual(m.olvidar("c1"), 2)
            self.assertEqual(m.historial("c1", 10), [])
            self.assertEqual(m.cliente("c1")["notas"], "")
            self.assertEqual(len(m.historial("c2", 10)), 1)
            self.assertEqual(len(m.registros()), 1)

    def test_olvidar_y_limpiar_desde_la_terminal(self):
        from agente.__main__ import main
        with tempfile.TemporaryDirectory() as d, env_zernio(d) as c:
            m = Memoria.de(c)
            m.cliente("local:ana")
            m.guardar("local:ana", "cliente", "hola")
            with mock.patch("builtins.print"):
                main(["olvidar", "local:ana"])
            self.assertEqual(Memoria.de(c).historial("local:ana", 5), [])
            with mock.patch("builtins.input", side_effect=["Ana", "limpiar", EOFError]), \
                    mock.patch("builtins.print") as impreso:
                main(["chat"])
            self.assertTrue(any("borradas" in str(x) for x in impreso.call_args_list))


def borrar_de_postgres(m: Memoria, cid: str) -> None:
    """Deja la base como estaba: borra TODO lo que la prueba creó con ese id (las 4 tablas)."""
    for sql in ("DELETE FROM mensajes WHERE cliente=?", "DELETE FROM registros WHERE cliente=?",
                "DELETE FROM procesados WHERE mensaje_id=?", "DELETE FROM clientes WHERE id=?"):
        m.db.ejecutar(sql, (cid,))


class Postgres(Prueba):
    def test_scram_vector_oficial_rfc7677(self):
        s = pg.Scram("pencil", usuario="user", nonce="rOprNGfwEbeRWgbNEkqO")
        self.assertEqual(s.inicial(), "n,,n=user,r=rOprNGfwEbeRWgbNEkqO")
        primero = "r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0,s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096"
        self.assertEqual(s.final(primero), "c=biws,r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0,"
                                           "p=dHzbZapWIk4jUhN+Ute9ytag9zjfMHgsqmmiz7AndVQ=")
        s.comprobar("v=6rriTRBi23WpRR/wtup+mMhUZUn/dB5nLTJRsjl95G4=")
        with self.assertRaises(pg.ErrorPG):
            s.comprobar("v=AAAA")

    def test_parametros_de_sqlite_a_postgres(self):
        self.assertEqual(_Postgres._sql("SELECT * FROM t WHERE a=? AND b=? LIMIT ?"),
                         "SELECT * FROM t WHERE a=$1 AND b=$2 LIMIT $3")
        self.assertEqual(_Postgres._sql("SELECT 1"), "SELECT 1")

    def test_url_invalida(self):
        with self.assertRaises(pg.ErrorPG):
            pg.Conexion("mysql://x@y/z")

    @unittest.skipUnless(os.environ.get("PRUEBA_DATABASE_URL"), "pon PRUEBA_DATABASE_URL para probar con un PostgreSQL de verdad")
    def test_memoria_completa_en_postgres_de_verdad(self):
        url = os.environ["PRUEBA_DATABASE_URL"]
        m = Memoria(url=url)
        cid = f"prueba:{uuid.uuid4().hex}"  # único por corrida: nunca choca con otra ni con datos reales
        self.addCleanup(borrar_de_postgres, m, cid)
        m.cliente(cid, "+52", "Ana")
        m.cliente(cid, "+52", "Otra")  # no cambia el nombre
        m.guardar(cid, "cliente", "hola 🌮 'comillas' ; DROP TABLE clientes; --")
        m.guardar(cid, "agente", "qué onda")
        self.assertEqual([r["texto"] for r in m.historial(cid, 10)],
                         ["hola 🌮 'comillas' ; DROP TABLE clientes; --", "qué onda"])
        m.actualizar_notas(cid, "- vegetariana")
        m.pasar_a_humano(cid)
        fila = m.cliente(cid)
        self.assertEqual((fila["nombre"], fila["notas"], fila["con_humano"]), ("Ana", "- vegetariana", 1))
        self.assertFalse(m.ya_procesado(cid))
        self.assertTrue(m.ya_procesado(cid))
        m.liberar(cid)
        self.assertFalse(m.ya_procesado(cid))
        m.registrar(cid, "pedido", "3 tacos")
        self.assertEqual(m.registros(1)[0]["resumen"], "3 tacos")
        self.assertEqual(m.olvidar(cid), 2)
        m.db.con.cerrar()  # se corta la conexión: debe reconectarse solo
        self.assertEqual(m.historial(cid, 5), [])
        # varios hilos a la vez
        hilos = [threading.Thread(target=m.guardar, args=(cid, "cliente", str(i))) for i in range(20)]
        [h.start() for h in hilos]
        [h.join() for h in hilos]
        self.assertEqual(len(m.historial(cid, 50)), 20)


# --- auditoría del repo ------------------------------------------------------
def _auditar():
    spec = importlib.util.spec_from_file_location("auditar", RAIZ / "scripts" / "auditar.py")
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


def _git(carpeta: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=Prueba", "-c", "user.email=prueba@ejemplo.invalid",
                    "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                   cwd=carpeta, check=True, capture_output=True)


class Auditoria(Prueba):
    def test_repo_limpio(self):
        self.assertEqual(_auditar().auditar(), [])

    def test_llaves_de_zernio_y_meta_y_valores_genericos(self):
        a = _auditar()
        zernio, meta, otra = secrets.token_hex(32), secrets.token_hex(16), secrets.token_urlsafe(30)
        casos = {
            f"ZERNIO_API_KEY=sk_{zernio}\n": "Zernio",
            f"ZERNIO_API_KEY={zernio[:40]}\n": "Zernio (ZERNIO_API_KEY)",   # solo la parte hex
            f'META_APP_SECRET="{meta}"\n': "Meta (META_APP_SECRET)",
            f"OTRO_SERVICIO_TOKEN = '{otra}1a'\n": "valor en OTRO_SERVICIO_TOKEN",
            f'{{"stripe_secret_key": "{otra}9z"}}': "valor en stripe_secret_key",
        }
        for texto, tipo in casos.items():
            self.assertIn(tipo, a.llaves_en(texto), tipo)
        # Lo que hay hoy en el repo no son llaves: vacíos, relleno, referencias y valores de prueba.
        for texto in ("ZERNIO_API_KEY=\n", "ZERNIO_API_KEY=...\n", "META_APP_SECRET=<tu-secreto>\n",
                      "ANTHROPIC_API_KEY=sk-falsa\n", 'ZERNIO_WEBHOOK_SECRET="secreto-v1-de-prueba"\n',
                      "X_TOKEN=os.environ['X_TOKEN']\n", "API_KEY=${API_KEY}\n", "CARACTERES_POR_TOKEN = 3.5\n",
                      "LLAVE_SECRET=pon-aqui-tu-llave-12345678\n", "hub.verify_token=mal&hub.challenge=1"):
            self.assertEqual(a.llaves_en(texto), [], texto)

    @unittest.skipIf(shutil.which("git") is None, "hace falta git")
    def test_detecta_llave_plantada_en_archivo_y_en_historial(self):
        a = _auditar()
        zernio, meta = secrets.token_hex(20), secrets.token_hex(16)
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            _git(repo, "init", "-q")
            (repo / "config.txt").write_text(f"ZERNIO_API_KEY={zernio}\nMETA_APP_SECRET={meta}\n")
            sucios = a.revisar_archivos(repo)  # todavía sin commit: iría a git
            self.assertTrue(any("ZERNIO_API_KEY" in e and "config.txt" in e for e in sucios), sucios)
            self.assertTrue(any("META_APP_SECRET" in e for e in sucios), sucios)
            self.assertEqual(a.revisar_historial(repo), [])  # no hay commits todavía

            _git(repo, "add", "config.txt")
            _git(repo, "commit", "-q", "-m", "con llave")
            (repo / "config.txt").write_text("ZERNIO_API_KEY=\nMETA_APP_SECRET=\n")
            (repo / ".env").write_text("X=1\n")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", "la quito (pero sigue en el historial) y subo un .env")
            self.assertEqual([e for e in a.revisar_archivos(repo) if "config.txt" in e], [])
            historia = a.revisar_historial(repo)
            self.assertTrue(any("ZERNIO_API_KEY" in e and "historial" in e for e in historia), historia)
            self.assertTrue(any("META_APP_SECRET" in e for e in historia), historia)
            self.assertTrue(any(".env" in e and "subió" in e for e in historia), historia)
            # Nunca imprime la llave, solo dónde está.
            todo = "\n".join(sucios + historia)
            self.assertNotIn(zernio, todo)
            self.assertNotIn(meta, todo)


if __name__ == "__main__":
    unittest.main()
