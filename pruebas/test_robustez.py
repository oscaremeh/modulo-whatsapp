"""Pruebas de robustez (sin red): python3 -m unittest pruebas.test_robustez

Reintentos que no duplican, fallas de Claude que no dejan al cliente con un humano para siempre,
booleanos como texto, errores de red, la terminal, PostgreSQL caído y permisos de la memoria.
Ninguna prueba sale a internet: Claude se simula y PostgreSQL se «busca» en 127.0.0.1.
"""
from __future__ import annotations

import io
import json
import logging
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pruebas.test_agente import Prueba, Respuesta, entorno, env_zernio  # noqa: F401 (también apaga los logs)

from agente import cerebro, pg  # noqa: E402
from agente.__main__ import _AvisosParaPersonas, main  # noqa: E402
from agente.atender import MENSAJE_FALLA, Agente, _ids_por_texto  # noqa: E402
from agente.memoria import Memoria  # noqa: E402


def _filas(memoria: Memoria, cid: str, rol: str) -> list[str]:
    return [m["texto"] for m in memoria.historial(cid, 100) if m["rol"] == rol]


def _puerto_cerrado() -> int:
    """Un puerto de 127.0.0.1 donde no escucha nadie."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    puerto = s.getsockname()[1]
    s.close()
    return puerto


def _correr(argv: list[str]) -> tuple[int, str, str]:
    """Corre `python3 -m agente <argv>` dentro del proceso; devuelve (código, salida, errores)."""
    salida, errores = io.StringIO(), io.StringIO()
    codigo = 0
    with redirect_stdout(salida), redirect_stderr(errores):
        try:
            main(argv)
        except SystemExit as e:
            codigo = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
            if isinstance(e.code, str):
                errores.write(e.code)
    return codigo, salida.getvalue(), errores.getvalue()


# --- reintento del mismo evento --------------------------------------------------
class Reintento(Prueba):
    def test_mismo_evento_dos_veces_no_duplica_ni_vuelve_a_pensar(self):
        with tempfile.TemporaryDirectory() as d, env_zernio(d) as c:
            a = Agente(c)
            dec = cerebro.Decision("¡Listo! 3 de pastor a las 8", None, False,
                                   {"tipo": "pedido", "resumen": "3 de pastor, 8 pm"})
            with mock.patch.object(cerebro, "pensar", return_value=dec) as pensar:
                primera = a.recibir("c1", ["sí, confirmo"], evento_id="meta:wamid.R1")
                # el envío falló, el servidor liberó el evento y el proveedor lo re-entrega:
                segunda = a.recibir("c1", ["sí, confirmo"], evento_id="meta:wamid.R1")
            self.assertEqual(primera, segunda)
            self.assertEqual(pensar.call_count, 1)                       # no se vuelve a llamar a Claude
            self.assertEqual(_filas(a.memoria, "c1", "cliente"), ["sí, confirmo"])  # una sola fila
            self.assertEqual(_filas(a.memoria, "c1", "agente"), [primera])
            self.assertEqual(len(a.memoria.registros()), 1)              # un solo pedido
            self.assertEqual((Path(d) / "avisos.log").read_text().count("Nuevo pedido"), 1)

    def test_sin_respuesta_guardada_piensa_otra_vez_pero_no_duplica(self):
        # El primer intento se cortó antes de guardar la respuesta (p. ej. se cayó el proceso).
        with tempfile.TemporaryDirectory() as d, env_zernio(d) as c:
            a = Agente(c)
            a.memoria.cliente("c1")
            a.memoria.guardar("c1", "cliente", "¿abren hoy?", "meta:wamid.R2")
            a.memoria.registrar("c1", "contacto", "llamar a Ana", "meta:wamid.R2")
            dec = cerebro.Decision("Sí, de 6 a 11", None, False, {"tipo": "contacto", "resumen": "llamar a Ana"})
            with mock.patch.object(cerebro, "pensar", return_value=dec):
                self.assertEqual(a.recibir("c1", ["¿abren hoy?"], evento_id="meta:wamid.R2"), "Sí, de 6 a 11")
            self.assertEqual(_filas(a.memoria, "c1", "cliente"), ["¿abren hoy?"])
            self.assertEqual(len(a.memoria.registros()), 1)

    def test_eventos_distintos_si_se_guardan(self):
        with tempfile.TemporaryDirectory() as d, env_zernio(d) as c:
            a = Agente(c)
            with mock.patch.object(cerebro, "pensar", return_value=cerebro.Decision("ok", None, False)):
                a.recibir("c1", ["hola"], evento_id="e1")
                a.recibir("c1", ["hola"], evento_id="e2")   # el cliente sí escribió dos veces «hola»
                a.recibir("c1", ["hola"])                    # sin id (chat local): siempre se guarda
            self.assertEqual(_filas(a.memoria, "c1", "cliente"), ["hola", "hola", "hola"])

    def test_reintento_de_respuesta_que_pasaba_a_humano_si_manda_el_aviso(self):
        with tempfile.TemporaryDirectory() as d, env_zernio(d) as c:
            a = Agente(c)
            dec = cerebro.Decision("Te paso con una persona", None, True)
            with mock.patch.object(cerebro, "pensar", return_value=dec):
                self.assertEqual(a.recibir("c1", ["me cobraron doble"], evento_id="z:1"), "Te paso con una persona")
                # no salió; el reintento debe volver a mandar el aviso (antes: silencio)
                self.assertEqual(a.recibir("c1", ["me cobraron doble"], evento_id="z:1"), "Te paso con una persona")
                # un mensaje nuevo, ya con humano: el agente se calla
                self.assertIsNone(a.recibir("c1", ["¿hola?"], evento_id="z:2"))
            self.assertEqual((Path(d) / "avisos.log").read_text().count("Pasar a humano"), 1)

    def test_escuchar_con_varios_mensajes_y_uno_nuevo(self):
        # escuchar junta los mensajes nuevos de una conversación y pasa sus ids separados por coma.
        self.assertEqual(_ids_por_texto("z:a,z:b", 2), ["z:a", "z:b"])
        self.assertEqual(_ids_por_texto("z:a", 2), ["z:a", "z:a"])
        self.assertEqual(_ids_por_texto("", 1), [""])
        with tempfile.TemporaryDirectory() as d, env_zernio(d) as c:
            a = Agente(c)
            with mock.patch.object(cerebro, "pensar", return_value=cerebro.Decision("ok", None, False)):
                a.recibir("c1", ["hola", "¿abren?"], evento_id="zernio:a,zernio:b")
                # el envío falló y, antes del reintento, el cliente escribió otro mensaje
                a.recibir("c1", ["hola", "¿abren?", "¿y mañana?"], evento_id="zernio:a,zernio:b,zernio:c")
            self.assertEqual(_filas(a.memoria, "c1", "cliente"), ["hola", "¿abren?", "¿y mañana?"])

    def test_base_vieja_sin_evento_id_se_migra(self):
        with tempfile.TemporaryDirectory() as d:
            ruta = Path(d) / "memoria.db"
            con = sqlite3.connect(ruta)
            con.executescript("""
                CREATE TABLE clientes (id TEXT PRIMARY KEY, telefono TEXT, nombre TEXT, notas TEXT DEFAULT '',
                                       con_humano INTEGER DEFAULT 0, creado TEXT, actualizado TEXT);
                CREATE TABLE mensajes (n INTEGER PRIMARY KEY AUTOINCREMENT, cliente TEXT, rol TEXT, texto TEXT,
                                       cuando TEXT);
                CREATE TABLE registros (n INTEGER PRIMARY KEY AUTOINCREMENT, cliente TEXT, tipo TEXT,
                                        resumen TEXT, cuando TEXT);
                INSERT INTO mensajes (cliente, rol, texto, cuando) VALUES ('c1', 'cliente', 'de antes', '2026');
            """)
            con.close()
            m = Memoria(ruta)
            m.guardar("c1", "agente", "nuevo", "e1")
            self.assertEqual(_filas(m, "c1", "cliente"), ["de antes"])
            self.assertEqual(m.mensaje_de_evento("c1", "agente", "e1"), "nuevo")
            self.assertTrue(m.registrar("c1", "pedido", "x", "e1"))
            self.assertFalse(m.registrar("c1", "pedido", "x", "e1"))
            Memoria(ruta)  # abrir otra vez no truena (la columna ya existe)


# --- falla de Claude ---------------------------------------------------------------
class FallaDeClaude(Prueba):
    def test_falla_tecnica_avisa_pero_no_deja_al_cliente_con_humano(self):
        with tempfile.TemporaryDirectory() as d, env_zernio(d) as c:
            a = Agente(c)
            with mock.patch.object(cerebro, "pensar", side_effect=RuntimeError("sin red")):
                self.assertEqual(a.recibir("c1", ["hola"]), MENSAJE_FALLA)
            self.assertEqual(a.memoria.cliente("c1")["con_humano"], 0)
            self.assertIn("Falla técnica", (Path(d) / "avisos.log").read_text())
            # ya se arregló: su siguiente mensaje sí lo contesta el agente
            with mock.patch.object(cerebro, "pensar", return_value=cerebro.Decision("¡Hola!", None, False)):
                self.assertEqual(a.recibir("c1", ["¿sigues ahí?"]), "¡Hola!")

    def test_respuesta_vacia_tampoco_pasa_a_humano(self):
        with tempfile.TemporaryDirectory() as d, env_zernio(d) as c:
            a = Agente(c)
            with mock.patch.object(cerebro, "pensar", return_value=cerebro.Decision("", None, False)):
                self.assertEqual(a.recibir("c1", ["hola"]), MENSAJE_FALLA)
            self.assertEqual(a.memoria.cliente("c1")["con_humano"], 0)


# --- cerebro: booleanos como texto y errores de red ---------------------------------------
class Cerebro(Prueba):
    def test_false_como_texto_es_falso(self):
        for valor, esperado in (('"false"', False), ('"False"', False), ('"no"', False), ('""', False),
                                ("null", False), ("0", False), ("false", False),
                                ('"true"', True), ('"sí"', True), ("true", True), ("1", True)):
            d = cerebro._extraer_json(f'{{"respuesta": "hola", "pasar_a_humano": {valor}}}')
            self.assertIs(d.pasar_a_humano, esperado, valor)

    def _api(self, fallas: list, esperas: list):
        ok = json.dumps({"content": [{"type": "text", "text": '{"respuesta": "Abrimos a las 6"}'}]}).encode()
        llamadas = []

        def urlopen(req, timeout=None):
            llamadas.append(req.full_url)
            if len(llamadas) <= len(fallas):
                raise fallas[len(llamadas) - 1]
            return Respuesta(ok)
        return urlopen, llamadas

    def test_reintenta_ante_error_de_red(self):
        fallas = [urllib.error.URLError(ConnectionResetError("conexión cortada")), socket.timeout("timed out")]
        esperas: list = []
        urlopen, llamadas = self._api(fallas, esperas)
        with tempfile.TemporaryDirectory() as d, env_zernio(d, CEREBRO="api", ANTHROPIC_API_KEY="falsa") as c, \
                mock.patch.object(urllib.request, "urlopen", urlopen), \
                mock.patch.object(cerebro.time, "sleep", side_effect=esperas.append):
            self.assertEqual(Agente(c).recibir("c1", ["¿a qué hora?"]), "Abrimos a las 6")
        self.assertEqual(len(llamadas), 3)
        self.assertEqual(tuple(esperas), cerebro.ESPERAS_API)      # las mismas esperas que el 429
        self.assertEqual(set(llamadas), {"https://api.anthropic.com/v1/messages"})

    def test_red_caida_siempre_se_rinde_con_mensaje(self):
        fallas = [urllib.error.URLError(OSError("sin internet"))] * 6  # 3 de pensar + 3 del agente
        urlopen, llamadas = self._api(fallas, [])
        with tempfile.TemporaryDirectory() as d, env_zernio(d, CEREBRO="api", ANTHROPIC_API_KEY="falsa") as c, \
                mock.patch.object(urllib.request, "urlopen", urlopen), mock.patch.object(cerebro.time, "sleep"):
            with self.assertRaises(RuntimeError) as e:
                cerebro.pensar(c, "MENU", "", "", [])
            self.assertIn("No pude llegar a la API de Anthropic", str(e.exception))
            self.assertEqual(Agente(c).recibir("c1", ["hola"]), MENSAJE_FALLA)
        self.assertEqual(len(llamadas), 3 + 3)


# --- la terminal ------------------------------------------------------------------
class Terminal(Prueba):
    def test_olvidar_help_no_borra_a_nadie(self):
        with tempfile.TemporaryDirectory() as d, env_zernio(d) as c:
            m = Memoria.de(c)
            for cid in ("--help", "-h", "local:ana"):
                m.cliente(cid)
                m.guardar(cid, "cliente", "hola")
            for argv in (["olvidar", "--help"], ["olvidar", "-h"], ["humano", "--help", "on"]):
                codigo, salida, _ = _correr(argv)
                self.assertEqual(codigo, 0, argv)
                self.assertIn("Uso:", salida)
            codigo, salida, errores = _correr(["olvidar", "-x"])
            self.assertNotEqual(codigo, 0)
            for cid in ("--help", "-h", "local:ana"):
                self.assertEqual(len(Memoria.de(c).historial(cid, 5)), 1, cid)
                self.assertEqual(Memoria.de(c).cliente(cid)["con_humano"], 0)

    def test_orden_invalida_sale_con_error(self):
        with tempfile.TemporaryDirectory() as d, env_zernio(d):
            for argv in (["inventada"], ["olvidar"], ["humano", "c1", "talvez"], ["sandbox"]):
                codigo, salida, errores = _correr(argv)
                self.assertNotEqual(codigo, 0, argv)
                self.assertIn("No entendí", errores)
            for argv in ([], ["ayuda"], ["--help"], ["-h"]):
                self.assertEqual(_correr(argv)[0], 0, argv)

    def test_chat_con_la_entrada_cerrada_o_ctrl_c_sale_limpio(self):
        # EOF desde el principio (`</dev/null`), EOF a media plática y Ctrl+C en cualquier momento.
        for entradas in ([EOFError], ["Ana", EOFError], [KeyboardInterrupt], ["Ana", KeyboardInterrupt]):
            with tempfile.TemporaryDirectory() as d, env_zernio(d), \
                    mock.patch("builtins.input", side_effect=entradas):
                codigo, _, errores = _correr(["chat"])
            self.assertEqual(codigo, 0, entradas)
            self.assertNotIn("Traceback", errores)

    def test_chat_con_dev_null_de_verdad(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"PATH": os.environ.get("PATH", ""), "CARPETA_DATOS": d, "CEREBRO": "claude-code",
                   "CARPETA_NEGOCIO": str(Path(__file__).resolve().parent.parent / "ejemplos" / "taqueria-el-guero")}
            r = subprocess.run([sys.executable, "-m", "agente", "chat"], stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=60, env=env,
                               cwd=Path(__file__).resolve().parent.parent)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_en_el_chat_los_avisos_no_parecen_errores(self):
        formato = _AvisosParaPersonas()
        aviso = logging.LogRecord("agente", logging.WARNING, "", 0, "Pasar a humano: %s", ("c1",), None)
        error = logging.LogRecord("agente", logging.ERROR, "", 0, "Falló el cerebro", (), None)
        self.assertEqual(formato.format(aviso), "Aviso: Pasar a humano: c1")
        self.assertEqual(formato.format(error), "Error: Falló el cerebro")
        with tempfile.TemporaryDirectory() as d, env_zernio(d), \
                mock.patch("builtins.input", side_effect=["Ana", EOFError]), redirect_stdout(io.StringIO()):
            main(["chat"])
            raiz = logging.getLogger()
            self.assertEqual(raiz.level, logging.WARNING)   # los INFO no salen en el chat
            self.assertIsInstance(raiz.handlers[0].formatter, _AvisosParaPersonas)


# --- PostgreSQL caído ----------------------------------------------------------------
class PostgresCaido(Prueba):
    CLAVE = "clave-super-secreta"

    def test_puerto_cerrado_da_error_claro_sin_clave(self):
        puerto = _puerto_cerrado()
        with self.assertRaises(pg.ErrorPG) as e:
            Memoria(url=f"postgresql://ana:{self.CLAVE}@127.0.0.1:{puerto}/tienda")
        texto = str(e.exception)
        self.assertTrue(texto.startswith(f"No pude conectar con PostgreSQL en 127.0.0.1:{puerto}/tienda: "), texto)
        self.assertTrue(texto.endswith("Revisa DATABASE_URL."), texto)
        self.assertNotIn(self.CLAVE, texto)
        self.assertNotIn("ana", texto)

    def test_desde_la_terminal_sin_traceback(self):
        puerto = _puerto_cerrado()
        with tempfile.TemporaryDirectory() as d, \
                env_zernio(d, DATABASE_URL=f"postgresql://ana:{self.CLAVE}@127.0.0.1:{puerto}/tienda"):
            codigo, salida, errores = _correr(["registros"])
        self.assertEqual(codigo, 1)
        self.assertIn("No pude conectar con PostgreSQL en 127.0.0.1", errores)
        self.assertNotIn("Traceback", errores)
        self.assertNotIn(self.CLAVE, errores + salida)

    def test_si_no_responde_se_rinde_a_tiempo(self):
        # Un puerto que acepta la conexión pero nunca contesta (PostgreSQL colgado).
        mudo = socket.socket()
        mudo.bind(("127.0.0.1", 0))
        mudo.listen(1)
        self.addCleanup(mudo.close)
        puerto = mudo.getsockname()[1]
        with self.assertRaises(pg.ErrorPG) as e:
            pg.Conexion(f"postgresql://u:{self.CLAVE}@127.0.0.1:{puerto}/b", espera_conexion=0.3)
        self.assertIn("no respondió en 0.3 s", str(e.exception))
        self.assertNotIn(self.CLAVE, str(e.exception))
        self.assertEqual(pg.ESPERA_CONEXION, 10)


# --- permisos ------------------------------------------------------------------------
@unittest.skipIf(os.name == "nt", "en Windows no hay permisos 600")
class Permisos(Prueba):
    def test_memoria_db_nace_en_600(self):
        with tempfile.TemporaryDirectory() as d:
            ruta = Path(d) / "datos" / "memoria.db"
            Memoria(ruta).guardar("c1", "cliente", "hola")
            self.assertEqual(ruta.stat().st_mode & 0o777, 0o600)

    def test_memoria_db_vieja_en_644_se_corrige(self):
        with tempfile.TemporaryDirectory() as d:
            ruta = Path(d) / "memoria.db"
            Memoria(ruta)
            ruta.chmod(0o644)
            Memoria(ruta)
            self.assertEqual(ruta.stat().st_mode & 0o777, 0o600)

    def test_avisos_log_en_600(self):
        with tempfile.TemporaryDirectory() as d, env_zernio(d) as c:
            with mock.patch.object(cerebro, "pensar", return_value=cerebro.Decision("Te paso", None, True)):
                Agente(c).recibir("c1", ["queja"])
            self.assertEqual((Path(d) / "avisos.log").stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
