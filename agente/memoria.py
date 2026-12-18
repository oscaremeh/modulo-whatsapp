"""Memoria por cliente: SQLite (datos/memoria.db) por omisión, o PostgreSQL si pones DATABASE_URL.

Cada cliente es una conversación de WhatsApp. Se guarda:
  * su nombre (si lo dio) y notas que el agente decide recordar
    («quiere factura», «es alérgico al cacahuate», «pidió para el sábado»),
  * los mensajes, para que el agente tenga contexto,
  * si está en manos de un humano (el agente deja de contestarle),
  * qué mensajes ya se procesaron (para no contestar dos veces el mismo; se borran a los 7 días),
  * los pedidos, citas y contactos que los clientes confirmaron (registros).

Cada mensaje y cada registro guarda el id del evento que lo trajo (evento_id). Así, si el
envío de la respuesta falla y el proveedor re-entrega el mismo evento, no se guarda dos veces
el mensaje del cliente ni el pedido, y la respuesta que ya estaba lista se vuelve a mandar tal cual.

Varios hilos la usan a la vez (el servidor atiende a varios clientes en paralelo),
por eso cada operación pasa por un candado.

¿SQLite o PostgreSQL? SQLite basta para un negocio y no necesita nada. PostgreSQL sirve
cuando tu servidor no guarda archivos entre despliegues (p. ej. Railway sin volumen).
Las dos usan exactamente el mismo código de abajo; PostgreSQL se habla con agente/pg.py,
también sin instalar nada.
"""
from __future__ import annotations

import datetime as dt
import functools
import os
import sqlite3
import threading
import time
from pathlib import Path

DIAS_PROCESADOS = 7          # los ids de eventos viejos se borran después de esto
CADA_CUANTO_LIMPIAR = 6 * 3600  # segundos

ESQUEMA = """
CREATE TABLE IF NOT EXISTS clientes (
    id TEXT PRIMARY KEY,            -- id de la conversación (o 'local:<nombre>' en el chat de prueba)
    telefono TEXT,
    nombre TEXT,
    notas TEXT DEFAULT '',
    con_humano INTEGER DEFAULT 0,
    creado TEXT,
    actualizado TEXT
);
CREATE TABLE IF NOT EXISTS mensajes (
    n {serial},
    cliente TEXT,
    rol TEXT,                       -- 'cliente' o 'agente'
    texto TEXT,
    cuando TEXT,
    evento_id TEXT DEFAULT ''       -- el evento de WhatsApp que lo trajo (para no duplicar en un reintento)
);
CREATE INDEX IF NOT EXISTS mensajes_cliente ON mensajes (cliente, n);
CREATE TABLE IF NOT EXISTS procesados (
    mensaje_id TEXT PRIMARY KEY,
    cuando TEXT
);
CREATE INDEX IF NOT EXISTS procesados_cuando ON procesados (cuando);
CREATE TABLE IF NOT EXISTS registros (
    n {serial},
    cliente TEXT,
    tipo TEXT,                      -- 'pedido', 'cita' o 'contacto'
    resumen TEXT,
    cuando TEXT,
    evento_id TEXT DEFAULT ''
);
"""

# Bases creadas antes de que existiera evento_id: se les agrega la columna al abrir.
COLUMNAS_NUEVAS = (("mensajes", "evento_id", "TEXT DEFAULT ''"), ("registros", "evento_id", "TEXT DEFAULT ''"))
INDICES = """
CREATE INDEX IF NOT EXISTS mensajes_evento ON mensajes (cliente, evento_id);
CREATE INDEX IF NOT EXISTS registros_evento ON registros (evento_id);
"""


def _con_candado(f):
    @functools.wraps(f)
    def envuelta(self, *a, **k):
        with self._candado:
            return f(self, *a, **k)
    return envuelta


def _iso(t: dt.datetime) -> str:
    return t.isoformat(timespec="seconds")


def _ahora() -> str:
    return _iso(dt.datetime.now(dt.timezone.utc))


def _carpeta_privada(carpeta: Path) -> None:
    """datos/ queda en 700: aunque la sesión tenga `umask 000`, nadie más entra a ver la memoria.

    Si ya existía con permisos abiertos (777, 755...) se cierra a 700, igual que el archivo a 600.
    La usan SQLite (memoria.db) y también atender.py para avisos.log, así que vale con
    cualquier base: con PostgreSQL datos/ solo guarda avisos.log, pero igual nace en 700.
    """
    carpeta.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "nt":
        return
    try:
        if carpeta.stat().st_mode & 0o077:
            carpeta.chmod(0o700)
    except OSError:
        pass  # p. ej. un volumen que no deja cambiar permisos: seguimos igual


def _solo_para_ti(ruta: Path) -> None:
    """La memoria trae pláticas de clientes: el archivo queda en 600 (solo tu usuario lo lee)."""
    if os.name == "nt":
        return
    try:
        if not ruta.exists():
            os.close(os.open(ruta, os.O_CREAT | os.O_WRONLY, 0o600))
        elif ruta.stat().st_mode & 0o077:
            ruta.chmod(0o600)
    except OSError:
        pass  # p. ej. un volumen que no deja cambiar permisos: seguimos igual


# --- las dos bases, con la misma forma -------------------------------------------
class _SQLite:
    nombre = "SQLite"

    def __init__(self, ruta: Path):
        _carpeta_privada(ruta.parent)
        _solo_para_ti(ruta)
        self.con = sqlite3.connect(ruta, check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(ESQUEMA.format(serial="INTEGER PRIMARY KEY AUTOINCREMENT"))
        for tabla, columna, tipo in COLUMNAS_NUEVAS:
            if columna not in [f["name"] for f in self.filas(f"PRAGMA table_info({tabla})")]:
                self.con.execute(f"ALTER TABLE {tabla} ADD COLUMN {columna} {tipo}")
        self.con.executescript(INDICES)
        self.donde = str(ruta)

    def ejecutar(self, sql: str, params: tuple = ()) -> int:
        cur = self.con.execute(sql, params)
        self.con.commit()
        return cur.rowcount

    def filas(self, sql: str, params: tuple = ()) -> list[dict]:
        return [dict(f) for f in self.con.execute(sql, params).fetchall()]

    def viva(self, espera: float) -> None:
        self.con.execute("SELECT 1").fetchall()  # trivial: si el archivo se puede leer, responde al instante


class _Postgres:
    nombre = "PostgreSQL"

    def __init__(self, url: str):
        from .pg import Conexion
        self.con = Conexion(url)  # si no conecta, ErrorPG con un mensaje claro (sin la contraseña)
        self.con.script(ESQUEMA.format(serial="BIGSERIAL PRIMARY KEY"))
        self.con.script("".join(f"ALTER TABLE {t} ADD COLUMN IF NOT EXISTS {c} {tipo};"
                                for t, c, tipo in COLUMNAS_NUEVAS) + INDICES)
        self.donde = self.con.descripcion()

    @staticmethod
    def _sql(sql: str) -> str:
        partes = sql.split("?")  # ? -> $1, $2... (nuestro SQL no lleva ? dentro de textos)
        return "".join(p + (f"${i}" if i < len(partes) else "") for i, p in enumerate(partes, 1))

    def ejecutar(self, sql: str, params: tuple = ()) -> int:
        return self.con.consulta(self._sql(sql), params)[1]

    def filas(self, sql: str, params: tuple = ()) -> list[dict]:
        return self.con.consulta(self._sql(sql), params)[0]

    def viva(self, espera: float) -> None:
        self.con.ping(espera)  # SELECT 1 con tiempo corto; ErrorPG con el porqué si no contesta


class Memoria:
    def __init__(self, ruta: Path | None = None, url: str = ""):
        self.db = _Postgres(url) if url else _SQLite(ruta)
        self._candado = threading.RLock()
        self._ultima_limpieza = 0.0
        self.limpiar_procesados()

    @classmethod
    def de(cls, cfg) -> "Memoria":
        """La memoria que pide la configuración: PostgreSQL si hay DATABASE_URL, si no SQLite."""
        return cls(cfg.carpeta_datos / "memoria.db", getattr(cfg, "database_url", ""))

    # --- ¿responde? (para /salud) ---------------------------------------
    def viva(self, espera: float = 2.0) -> tuple[bool, str]:
        """(True, "…") si la base contesta un SELECT 1; si no, (False, motivo sin contraseña).

        No se queda esperando: si otro hilo tiene la memoria ocupada más de `espera` segundos
        (p. ej. una consulta a un PostgreSQL congelado), eso ya es la respuesta.
        """
        if not self._candado.acquire(timeout=espera):
            return False, f"la memoria ({self.db.nombre}) lleva más de {espera:g} s ocupada: la base no contesta"
        try:
            self.db.viva(espera)
            return True, f"{self.db.nombre} responde"
        except Exception as e:  # noqa: BLE001 -- cualquier falla es «revisar», nunca un traceback
            motivo = str(e) if type(e).__name__ == "ErrorPG" else f"{type(e).__name__}: {e}"
            return False, f"la memoria no responde: {motivo[:300]}"
        finally:
            self._candado.release()

    # --- clientes -------------------------------------------------------
    @_con_candado
    def cliente(self, cid: str, telefono: str = "", nombre: str = "") -> dict:
        filas = self.db.filas("SELECT * FROM clientes WHERE id=?", (cid,))
        if not filas:
            self.db.ejecutar(
                "INSERT INTO clientes (id, telefono, nombre, notas, con_humano, creado, actualizado) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT (id) DO NOTHING",
                (cid, telefono, nombre, "", 0, _ahora(), _ahora()),
            )
        elif nombre and not filas[0]["nombre"]:
            self.db.ejecutar("UPDATE clientes SET nombre=? WHERE id=?", (nombre, cid))
        else:
            return filas[0]
        return self.db.filas("SELECT * FROM clientes WHERE id=?", (cid,))[0]

    @_con_candado
    def actualizar_notas(self, cid: str, resumen: str) -> None:
        """Reemplaza lo que recordamos del cliente por el resumen nuevo (máximo 1,000 caracteres)."""
        resumen = resumen.strip()
        if not resumen:
            return
        self.db.ejecutar("UPDATE clientes SET notas=?, actualizado=? WHERE id=?", (resumen[:1000], _ahora(), cid))

    @_con_candado
    def pasar_a_humano(self, cid: str, si: bool = True) -> None:
        self.db.ejecutar("UPDATE clientes SET con_humano=?, actualizado=? WHERE id=?", (int(si), _ahora(), cid))

    @_con_candado
    def olvidar(self, cid: str) -> int:
        """Borra la plática y las notas de un cliente (sus pedidos registrados se quedan). Devuelve cuántos mensajes."""
        n = self.db.ejecutar("DELETE FROM mensajes WHERE cliente=?", (cid,))
        self.db.ejecutar("UPDATE clientes SET notas='', actualizado=? WHERE id=?", (_ahora(), cid))
        return max(n, 0)

    # --- mensajes -------------------------------------------------------
    @_con_candado
    def guardar(self, cid: str, rol: str, texto: str, evento_id: str = "") -> None:
        self.db.ejecutar("INSERT INTO mensajes (cliente, rol, texto, cuando, evento_id) VALUES (?,?,?,?,?)",
                         (cid, rol, texto, _ahora(), evento_id))
        self.db.ejecutar("UPDATE clientes SET actualizado=? WHERE id=?", (_ahora(), cid))

    @_con_candado
    def mensaje_de_evento(self, cid: str, rol: str, evento_id: str) -> str | None:
        """El texto que ya se guardó para ese evento (de ese rol), o None si no hay. Sirve en los reintentos."""
        if not evento_id:
            return None
        filas = self.db.filas("SELECT texto FROM mensajes WHERE cliente=? AND rol=? AND evento_id=? "
                              "ORDER BY n DESC LIMIT 1", (cid, rol, evento_id))
        return filas[0]["texto"] if filas else None

    @_con_candado
    def quitar_de_evento(self, cid: str, rol: str, evento_id: str, textos) -> int:
        """Borra los mensajes de ese evento (de ese rol) cuyo texto esté en `textos`. Devuelve cuántos.

        Sirve para quitar el aviso de falla cuando el reintento del mismo evento sí salió bien:
        así el historial no guarda un «Perdón, tuve un problema…» que el cliente nunca recibió.
        """
        textos = list(textos)
        if not evento_id or not textos:
            return 0
        marcas = ",".join("?" * len(textos))
        n = self.db.ejecutar(f"DELETE FROM mensajes WHERE cliente=? AND rol=? AND evento_id=? AND texto IN ({marcas})",
                             (cid, rol, evento_id, *textos))
        return max(n, 0)

    @_con_candado
    def historial(self, cid: str, cuantos: int) -> list[dict]:
        filas = self.db.filas(
            "SELECT rol, texto, cuando FROM mensajes WHERE cliente=? ORDER BY n DESC LIMIT ?", (cid, cuantos))
        return list(reversed(filas))

    # --- idempotencia ---------------------------------------------------
    @_con_candado
    def ya_procesado(self, mensaje_id: str) -> bool:
        """Devuelve True si ya se vio; si no, lo marca como visto."""
        if time.monotonic() - self._ultima_limpieza > CADA_CUANTO_LIMPIAR:
            self.limpiar_procesados()
        nuevo = self.db.ejecutar(
            "INSERT INTO procesados (mensaje_id, cuando) VALUES (?,?) ON CONFLICT (mensaje_id) DO NOTHING",
            (mensaje_id, _ahora()))
        return nuevo == 0

    @_con_candado
    def liberar(self, mensaje_id: str) -> None:
        """Lo desmarca: si no se pudo contestar, que el siguiente intento sí lo procese."""
        self.db.ejecutar("DELETE FROM procesados WHERE mensaje_id=?", (mensaje_id,))

    @_con_candado
    def limpiar_procesados(self, dias: int = DIAS_PROCESADOS) -> int:
        """Borra los ids de eventos de hace más de `dias` días (los proveedores no re-entregan tan viejo).

        Ojo con el anti-replay: borrar estos ids abre la puerta a que alguien vuelva a mandar un
        webhook viejo (ya firmado) después de `dias` días. Por eso:
          * Zernio v2 firma su timestamp y se rechaza si tiene más de 5 min (zernio.firma_v2_valida).
          * Zernio v1 NO firma un timestamp aparte, pero la fecha del evento va dentro del cuerpo
            firmado: zernio.py ignora los v1 con fecha de hace más de DIAS_PROCESADOS - 1 días.
            Un v1 sin ninguna fecha legible no se puede fechar y TAMBIÉN se ignora: los eventos
            reales de Zernio siempre traen `timestamp` (obligatorio en su esquema) y `message.sentAt`.
          * Meta tampoco firma un timestamp aparte; su caso queda igual que antes (pendiente).
        """
        limite = _iso(dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=dias))
        self._ultima_limpieza = time.monotonic()
        return max(self.db.ejecutar("DELETE FROM procesados WHERE cuando < ?", (limite,)), 0)

    # --- registros (pedidos, citas, contactos) --------------------------
    @_con_candado
    def registrar(self, cid: str, tipo: str, resumen: str, evento_id: str = "") -> bool:
        """Guarda el pedido, cita o contacto. Si ese evento ya dejó uno (un reintento), no repite: devuelve False."""
        if evento_id and self.db.filas("SELECT n FROM registros WHERE evento_id=? LIMIT 1", (evento_id,)):
            return False
        self.db.ejecutar("INSERT INTO registros (cliente, tipo, resumen, cuando, evento_id) VALUES (?,?,?,?,?)",
                         (cid, (tipo or "otro")[:20], resumen[:1000], _ahora(), evento_id))
        return True

    @_con_candado
    def registros(self, cuantos: int = 20) -> list[dict]:
        return self.db.filas(
            "SELECT cliente, tipo, resumen, cuando FROM registros ORDER BY n DESC LIMIT ?", (cuantos,))
