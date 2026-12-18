"""Defectos menores de la revisión v4: python3 -m unittest pruebas.test_menores_v5

* datos/ en 700 (y avisos.log en 600) aunque la sesión tenga `umask 000` y la memoria esté en
  PostgreSQL (antes atender.py hacía mkdir sin modo y datos/ nacía en 777).
* Zernio v1 sin fecha legible se ignora (no hay con qué descartar un replay).
* El aviso de falla no se queda en el historial cuando el reintento del mismo evento sí sale bien.

Ninguna prueba sale a internet. Las de PostgreSQL de verdad solo corren con PRUEBA_DATABASE_URL.
"""
from __future__ import annotations

import os
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from pruebas.test_agente import Prueba, borrar_de_postgres, entorno, env_zernio

from agente import cerebro
from agente.atender import MENSAJE_FALLA, Agente
from agente.memoria import Memoria
from agente.proveedores.zernio import EDAD_MAXIMA_V1, ProveedorZernio

PG = os.environ.get("PRUEBA_DATABASE_URL", "")


def modo(ruta: Path) -> int:
    return ruta.stat().st_mode & 0o777


class _Umask0:
    """`umask 000` mientras dura el bloque (es de todo el proceso: se regresa siempre)."""

    def __enter__(self):
        self.anterior = os.umask(0)
        return self

    def __exit__(self, *a):
        os.umask(self.anterior)


# --- defecto 6: datos/ en 700 con cualquier base ------------------------------------
@unittest.skipIf(os.name == "nt", "en Windows los permisos no van con chmod")
class DatosPrivados(Prueba):
    def _agente_sin_sqlite(self, cfg, otra: Path) -> Agente:
        """Como con PostgreSQL: la memoria NO vive en datos/, así que nadie más crea esa carpeta."""
        with mock.patch.object(Memoria, "de", classmethod(lambda cls, c: cls(otra / "m.db"))):
            return Agente(cfg)

    def test_umask_000_sin_sqlite_datos_nace_en_700(self):
        with tempfile.TemporaryDirectory() as d, _Umask0():
            datos = Path(d) / "neg" / "datos"
            with entorno(str(datos)) as c:
                a = self._agente_sin_sqlite(c, Path(d) / "aparte")
                self.assertFalse(datos.exists())
                a._anotar("Nuevo pedido de prueba")
            self.assertEqual(modo(datos), 0o700)
            self.assertEqual(modo(datos / "avisos.log"), 0o600)

    def test_umask_000_datos_viejo_en_777_se_cierra(self):
        with tempfile.TemporaryDirectory() as d, _Umask0():
            datos = Path(d) / "datos"
            datos.mkdir(mode=0o777)
            os.chmod(datos, 0o777)
            with entorno(str(datos)) as c:
                self._agente_sin_sqlite(c, Path(d) / "aparte")._anotar("aviso")
            self.assertEqual(modo(datos), 0o700)
            self.assertEqual(modo(datos / "avisos.log"), 0o600)

    def test_avisos_symlink_no_se_sigue(self):
        with tempfile.TemporaryDirectory() as d:
            datos = Path(d) / "datos"
            datos.mkdir(mode=0o700)
            ajeno = Path(d) / "ajeno.txt"
            ajeno.write_text("no tocar\n")
            os.chmod(ajeno, 0o644)
            (datos / "avisos.log").symlink_to(ajeno)
            with entorno(str(datos)) as c:
                self._agente_sin_sqlite(c, Path(d) / "aparte")._anotar("aviso")  # no truena
            self.assertEqual(ajeno.read_text(), "no tocar\n")
            self.assertEqual(modo(ajeno), 0o644)

    @unittest.skipUnless(PG, "pon PRUEBA_DATABASE_URL para probar con un PostgreSQL de verdad")
    def test_umask_000_con_postgres_de_verdad(self):
        with tempfile.TemporaryDirectory() as d, _Umask0():
            datos = Path(d) / "pgdatos" / "datos"
            with entorno(str(datos), DATABASE_URL=PG) as c:
                a = Agente(c)
                self.assertEqual(a.memoria.db.nombre, "PostgreSQL")
                a._anotar("Falla técnica de prueba")
            self.assertEqual(modo(datos), 0o700)
            self.assertEqual(modo(datos / "avisos.log"), 0o600)


# --- defecto 10: Zernio v1 sin fecha ----------------------------------------------
class ZernioV1SinFecha(Prueba):
    @staticmethod
    def _ev(**fechas) -> dict:
        msg = {"id": "m1", "conversationId": "conv1", "platform": "whatsapp", "direction": "incoming",
               "text": "hola", "sender": {"id": "s1", "phoneNumber": "+52", "name": "Ana"}}
        msg.update({k: v for k, v in fechas.items() if k == "sentAt"})
        ev = {"event": "message.received", "id": "ev1", "account": {"id": "cuenta-prueba"}, "message": msg}
        ev.update({k: v for k, v in fechas.items() if k != "sentAt"})
        return ev

    def test_sin_fecha_se_ignora(self):
        with tempfile.TemporaryDirectory() as d, env_zernio(d) as c:
            z = ProveedorZernio(c)
            self.assertEqual(z.leer_webhook(self._ev()), [])
            self.assertEqual(z.leer_webhook(self._ev(timestamp="no es fecha")), [])
            self.assertEqual(z.leer_webhook(self._ev(timestamp=None, sentAt="")), [])
            self.assertEqual(z.leer_webhook(self._ev(timestamp=True)), [])

    def test_con_fecha_reciente_se_acepta(self):
        ahora = time.time()
        iso = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ahora - 30))
        with tempfile.TemporaryDirectory() as d, env_zernio(d) as c:
            z = ProveedorZernio(c)
            # Como los manda Zernio: `timestamp` arriba y `sentAt` en el mensaje
            [e] = z.leer_webhook(self._ev(timestamp=iso, sentAt=iso))
            self.assertEqual((e.evento_id, e.texto), ("zernio:m1", "hola"))
            self.assertEqual(len(z.leer_webhook(self._ev(sentAt=iso))), 1)            # solo sentAt
            self.assertEqual(len(z.leer_webhook(self._ev(timestamp=int(ahora * 1000)))), 1)  # epoch en ms
            viejo = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ahora - EDAD_MAXIMA_V1 - 60))
            self.assertEqual(z.leer_webhook(self._ev(timestamp=viejo)), [])


# --- M3: el aviso de falla no se queda en el historial ----------------------------
class FallaQueNoQueda(Prueba):
    def _reintento(self, a: Agente, cid: str):
        bien = cerebro.Decision("Abrimos de martes a domingo.", None, False)
        with mock.patch.object(cerebro, "pensar", side_effect=RuntimeError("Claude caído")):
            self.assertEqual(a.recibir(cid, ["¿abren hoy?"], evento_id="zernio:m1"), MENSAJE_FALLA)
            # el envío falló y el proveedor lo re-entrega; Claude sigue caído
            self.assertEqual(a.recibir(cid, ["¿abren hoy?"], evento_id="zernio:m1"), MENSAJE_FALLA)
        agente = [m["texto"] for m in a.memoria.historial(cid, 20) if m["rol"] == "agente"]
        self.assertEqual(agente, [MENSAJE_FALLA])  # no se acumulan dos avisos
        with mock.patch.object(cerebro, "pensar", return_value=bien) as pensar:
            self.assertEqual(a.recibir(cid, ["¿abren hoy?"], evento_id="zernio:m1"), bien.respuesta)
            # lo que vio Claude: solo el mensaje del cliente, sin la disculpa
            visto = pensar.call_args[0][4]
            self.assertEqual([m["rol"] for m in visto], ["cliente"])
        historial = a.memoria.historial(cid, 20)
        self.assertNotIn(MENSAJE_FALLA, [m["texto"] for m in historial])
        self.assertEqual([(m["rol"], m["texto"]) for m in historial],
                         [("cliente", "¿abren hoy?"), ("agente", bien.respuesta)])
        # una 3.ª entrega devuelve la respuesta buena sin llamar a Claude
        with mock.patch.object(cerebro, "pensar", side_effect=AssertionError("no debía llamarse")):
            self.assertEqual(a.recibir(cid, ["¿abren hoy?"], evento_id="zernio:m1"), bien.respuesta)

    def test_sqlite(self):
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            self._reintento(Agente(c), "c1")

    def test_falla_de_otro_evento_no_se_borra(self):
        # Solo se quita la falla del MISMO evento: otra plática sí la recibió.
        with tempfile.TemporaryDirectory() as d, entorno(d) as c:
            a = Agente(c)
            with mock.patch.object(cerebro, "pensar", side_effect=RuntimeError("caído")):
                a.recibir("c1", ["hola"], evento_id="zernio:m0")
            with mock.patch.object(cerebro, "pensar", side_effect=RuntimeError("caído")):
                a.recibir("c1", ["¿abren?"], evento_id="zernio:m1")
            with mock.patch.object(cerebro, "pensar", return_value=cerebro.Decision("Sí", None, False)):
                a.recibir("c1", ["¿abren?"], evento_id="zernio:m1")
            self.assertEqual([m["texto"] for m in a.memoria.historial("c1", 20) if m["rol"] == "agente"],
                             [MENSAJE_FALLA, "Sí"])

    @unittest.skipUnless(PG, "pon PRUEBA_DATABASE_URL para probar con un PostgreSQL de verdad")
    def test_postgres_de_verdad(self):
        with tempfile.TemporaryDirectory() as d, entorno(d, DATABASE_URL=PG) as c:
            a = Agente(c)
            cid = f"prueba:{uuid.uuid4().hex}"  # único: nunca choca con datos reales
            self.addCleanup(borrar_de_postgres, a.memoria, cid)
            self._reintento(a, cid)


if __name__ == "__main__":
    unittest.main()
