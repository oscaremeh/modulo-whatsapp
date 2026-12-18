"""Cliente mínimo de PostgreSQL, solo con la biblioteca estándar de Python (sin psycopg ni pip).

Hace lo justo que necesita la memoria del agente:
  * conectarse con una URL tipo postgresql://usuario:clave@host:5432/base?sslmode=require
  * TLS (sslmode disable | prefer | require | verify-full; por omisión prefer, como psql)
  * entrar con SCRAM-SHA-256 (lo normal hoy, p. ej. Railway, Supabase, Neon), md5 o contraseña
  * correr consultas con parámetros ($1, $2...) por el protocolo extendido:
    los valores viajan aparte del SQL, así que no hay inyección SQL posible.

Si la conexión se corta (reinicio de la base, red), se reconecta una vez y reintenta.
Si la base no contesta (congelada, red colgada), cada consulta se rinde a los
ESPERA_CONSULTA segundos (6) sin reintentar, y durante PAUSA_TRAS_FALLA segundos (3) las
siguientes fallan al instante: así un webhook no se queda 25 s esperando ni se forma fila.
Si no puede conectar, lanza ErrorPG con un mensaje claro: dónde intentó (sin usuario ni
contraseña), por qué falló y que revises DATABASE_URL.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import socket
import ssl
import struct
import time
import urllib.parse


class ErrorPG(RuntimeError):
    pass


ENTEROS = {20, 21, 23}  # int8, int2, int4
ESPERA_CONEXION = 10  # segundos para conectar al arrancar; si PostgreSQL no responde en eso, avisamos
ESPERA_CONSULTA = 6   # segundos máximos por consulta (las nuestras tardan milisegundos)
PAUSA_TRAS_FALLA = 3  # segundos en que, tras un tiempo agotado, ni se intenta: falla al instante


def _cadena(texto: str) -> bytes:
    return texto.encode("utf-8") + b"\0"


def _mensaje(tipo: bytes, cuerpo: bytes) -> bytes:
    return tipo + struct.pack("!i", len(cuerpo) + 4) + cuerpo


# --- SCRAM-SHA-256 (RFC 5802 / RFC 7677) ----------------------------------------
class Scram:
    def __init__(self, clave: str, usuario: str = "", nonce: str | None = None):
        self.clave = clave
        self.nonce = nonce or base64.b64encode(os.urandom(18)).decode()
        self.primero_cliente = f"n={usuario},r={self.nonce}"

    def inicial(self) -> str:
        return "n,," + self.primero_cliente

    def final(self, primero_servidor: str) -> str:
        campos = dict(p.split("=", 1) for p in primero_servidor.split(","))
        if not campos["r"].startswith(self.nonce):
            raise ErrorPG("SCRAM: el servidor respondió con otro nonce")
        sal = hashlib.pbkdf2_hmac("sha256", self.clave.encode(), base64.b64decode(campos["s"]), int(campos["i"]))
        llave_cliente = hmac.new(sal, b"Client Key", hashlib.sha256).digest()
        sin_prueba = f"c=biws,r={campos['r']}"
        self.mensaje_auth = f"{self.primero_cliente},{primero_servidor},{sin_prueba}".encode()
        firma = hmac.new(hashlib.sha256(llave_cliente).digest(), self.mensaje_auth, hashlib.sha256).digest()
        prueba = bytes(a ^ b for a, b in zip(llave_cliente, firma))
        self._llave_servidor = hmac.new(sal, b"Server Key", hashlib.sha256).digest()
        return f"{sin_prueba},p={base64.b64encode(prueba).decode()}"

    def comprobar(self, final_servidor: str) -> None:
        esperada = base64.b64encode(
            hmac.new(self._llave_servidor, self.mensaje_auth, hashlib.sha256).digest()).decode()
        recibida = dict(p.split("=", 1) for p in final_servidor.split(",")).get("v", "")
        if not hmac.compare_digest(recibida.encode(), esperada.encode()):
            raise ErrorPG("SCRAM: el servidor no demostró conocer la contraseña")


# --- conexión ------------------------------------------------------------------------
class Conexion:
    def __init__(self, url: str, timeout: float = ESPERA_CONSULTA, espera_conexion: float = ESPERA_CONEXION):
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ("postgres", "postgresql"):
            raise ErrorPG("DATABASE_URL debe empezar con postgresql://")
        q = dict(urllib.parse.parse_qsl(u.query))
        self.host, self.puerto = u.hostname or "localhost", u.port or 5432
        self.usuario = urllib.parse.unquote(u.username or "postgres")
        self.clave = urllib.parse.unquote(u.password or "")
        self.base = urllib.parse.unquote(u.path.lstrip("/")) or self.usuario
        self.sslmode = q.get("sslmode", "prefer")
        self.timeout = timeout
        self.espera_conexion = espera_conexion
        self.sock: socket.socket | ssl.SSLSocket | None = None
        self._caida_hasta, self._caida_motivo = 0.0, ""
        self._conectar()

    def descripcion(self) -> str:
        return f"PostgreSQL {self.host}:{self.puerto}/{self.base}"  # sin usuario ni contraseña

    # bajo nivel
    def _leer(self, n: int) -> bytes:
        datos = b""
        while len(datos) < n:
            trozo = self.sock.recv(n - len(datos))
            if not trozo:
                raise ConnectionError("PostgreSQL cerró la conexión")
            datos += trozo
        return datos

    def _recibir(self) -> tuple[bytes, bytes]:
        tipo = self._leer(1)
        (largo,) = struct.unpack("!i", self._leer(4))
        return tipo, self._leer(largo - 4)

    @staticmethod
    def _error(cuerpo: bytes) -> str:
        campos = {c[:1]: c[1:].decode("utf-8", "replace") for c in cuerpo.split(b"\0") if c}
        return f"{campos.get(b'S', 'ERROR')}: {campos.get(b'M', '')}"

    def _conectar(self, espera: float | None = None) -> None:
        espera = self.espera_conexion if espera is None else espera
        try:
            self._abrir(espera)
        except (OSError, ErrorPG, struct.error, ValueError, KeyError) as e:
            self.cerrar()
            raise ErrorPG(f"No pude conectar con PostgreSQL en {self.host}:{self.puerto}/{self.base}: "
                          f"{_motivo(e, espera)}. Revisa DATABASE_URL.") from None

    def _abrir(self, espera: float) -> None:
        crudo = socket.create_connection((self.host, self.puerto), timeout=espera)
        self.sock = crudo
        if self.sslmode != "disable":
            crudo.sendall(struct.pack("!ii", 8, 80877103))  # SSLRequest
            if crudo.recv(1) == b"S":
                ctx = ssl.create_default_context()
                if self.sslmode != "verify-full":  # como libpq: require cifra pero no valida el certificado
                    ctx.check_hostname = False
                    ctx.verify_mode = ssl.CERT_NONE
                self.sock = ctx.wrap_socket(crudo, server_hostname=self.host)
            elif self.sslmode in ("require", "verify-ca", "verify-full"):
                raise ErrorPG("El servidor de PostgreSQL no acepta TLS y sslmode lo exige")
        crudo.settimeout(espera)
        inicio = (struct.pack("!i", 196608) + _cadena("user") + _cadena(self.usuario)
                  + _cadena("database") + _cadena(self.base) + _cadena("client_encoding") + _cadena("UTF8") + b"\0")
        self.sock.sendall(struct.pack("!i", len(inicio) + 4) + inicio)
        scram = None
        while True:
            tipo, cuerpo = self._recibir()
            if tipo == b"E":
                raise ErrorPG(self._error(cuerpo))
            if tipo == b"Z":
                self.sock.settimeout(self.timeout)  # ya entró: las consultas tienen su propio tiempo
                return
            if tipo != b"R":
                continue  # ParameterStatus, BackendKeyData, avisos
            (codigo,) = struct.unpack("!i", cuerpo[:4])
            if codigo == 0:
                continue
            if codigo == 3:
                self.sock.sendall(_mensaje(b"p", _cadena(self.clave)))
            elif codigo == 5:
                interno = hashlib.md5((self.clave + self.usuario).encode()).hexdigest()
                self.sock.sendall(_mensaje(b"p", _cadena(
                    "md5" + hashlib.md5(interno.encode() + cuerpo[4:8]).hexdigest())))
            elif codigo == 10:
                if b"SCRAM-SHA-256\0" not in cuerpo[4:]:
                    raise ErrorPG("El servidor pide un método de acceso que no conozco")
                scram = Scram(self.clave)
                datos = scram.inicial().encode()
                self.sock.sendall(_mensaje(b"p", _cadena("SCRAM-SHA-256") + struct.pack("!i", len(datos)) + datos))
            elif codigo == 11:
                self.sock.sendall(_mensaje(b"p", scram.final(cuerpo[4:].decode()).encode()))
            elif codigo == 12:
                scram.comprobar(cuerpo[4:].decode())
            else:
                raise ErrorPG(f"Método de acceso de PostgreSQL no soportado ({codigo})")

    def _esperar_listo(self) -> tuple[list[dict], int]:
        nombres, tipos, filas, cuantas, error = [], [], [], -1, None
        while True:
            tipo, cuerpo = self._recibir()
            if tipo == b"T":
                (n,), pos = struct.unpack("!h", cuerpo[:2]), 2
                nombres, tipos = [], []
                for _ in range(n):
                    fin = cuerpo.index(b"\0", pos)
                    nombres.append(cuerpo[pos:fin].decode())
                    tipos.append(struct.unpack("!i", cuerpo[fin + 7:fin + 11])[0])
                    pos = fin + 19
            elif tipo == b"D":
                (n,), pos, fila = struct.unpack("!h", cuerpo[:2]), 2, {}
                for i in range(n):
                    (largo,) = struct.unpack("!i", cuerpo[pos:pos + 4])
                    pos += 4
                    valor = None
                    if largo >= 0:
                        valor = cuerpo[pos:pos + largo].decode("utf-8")
                        pos += largo
                        if tipos[i] in ENTEROS:
                            valor = int(valor)
                    fila[nombres[i]] = valor
                filas.append(fila)
            elif tipo == b"C":
                etiqueta = cuerpo.rstrip(b"\0").decode().split()
                if etiqueta and etiqueta[-1].isdigit():
                    cuantas = int(etiqueta[-1])
            elif tipo == b"E":
                error = self._error(cuerpo)
            elif tipo == b"Z":
                if error:
                    raise ErrorPG(error)
                return filas, cuantas

    def _consulta(self, sql: str, params: tuple) -> tuple[list[dict], int]:
        valores = b""
        for v in params:
            if v is None:
                valores += struct.pack("!i", -1)
            else:
                b = str(v).encode("utf-8")
                valores += struct.pack("!i", len(b)) + b
        self.sock.sendall(
            _mensaje(b"P", _cadena("") + _cadena(sql) + struct.pack("!h", 0))
            + _mensaje(b"B", _cadena("") + _cadena("") + struct.pack("!h", 0)
                       + struct.pack("!h", len(params)) + valores + struct.pack("!h", 0))
            + _mensaje(b"D", b"P" + _cadena(""))
            + _mensaje(b"E", _cadena("") + struct.pack("!i", 0))
            + _mensaje(b"S", b""))
        return self._esperar_listo()

    # lo que usa la memoria
    def consulta(self, sql: str, params: tuple = ()) -> tuple[list[dict], int]:
        """Corre una consulta con parámetros. Devuelve (filas como dicts, filas afectadas)."""
        return self._con_plazo(lambda: self._consulta(sql, params), self.timeout)

    def ping(self, espera: float = 2) -> None:
        """SELECT 1 con un tiempo corto (para /salud). Si no contesta, ErrorPG con el porqué (sin contraseña)."""
        self._con_plazo(lambda: self._consulta("SELECT 1", ()), espera)

    def _con_plazo(self, hacer, espera: float):
        if time.monotonic() < self._caida_hasta:  # acaba de fallar: no hacemos esperar a nadie más
            raise ErrorPG(self._caida_motivo)
        try:
            if self.sock is None:  # se cerró antes: abrimos de nuevo (con el plazo corto, no el del arranque)
                self._conectar(min(self.espera_conexion, espera))
            self.sock.settimeout(espera)
            try:
                return hacer()
            except socket.timeout:
                raise  # congelada: reintentar solo duplicaría la espera
            except (ConnectionError, OSError):
                self.cerrar()
                self._conectar(min(self.espera_conexion, espera))  # se reinició o se cortó la red: un reintento
                self.sock.settimeout(espera)
                return hacer()
        except (socket.timeout, ErrorPG, OSError, struct.error) as e:
            if isinstance(e, ErrorPG) and self.sock is not None:
                raise  # error de SQL normal: la conexión sigue sana
            self.cerrar()  # a medio protocolo no se puede reusar
            motivo = str(e) if isinstance(e, ErrorPG) else (
                f"falló PostgreSQL en {self.host}:{self.puerto}/{self.base} ({_motivo(e, espera)})")
            self._caida_hasta, self._caida_motivo = time.monotonic() + PAUSA_TRAS_FALLA, motivo
            raise ErrorPG(motivo) from None
        finally:
            if self.sock is not None:
                try:
                    self.sock.settimeout(self.timeout)
                except OSError:
                    pass

    def script(self, sql: str) -> None:
        """Varias sentencias sin parámetros (para crear las tablas)."""
        self.sock.sendall(_mensaje(b"Q", _cadena(sql)))
        self._esperar_listo()

    def cerrar(self) -> None:
        try:
            if self.sock:
                self.sock.sendall(_mensaje(b"X", b""))
        except OSError:
            pass
        try:
            if self.sock:
                self.sock.close()
        except OSError:
            pass
        self.sock = None


def _motivo(e: Exception, espera: float) -> str:
    """El porqué en palabras, sin rutas internas ni datos de la URL."""
    if isinstance(e, ErrorPG):
        return str(e)
    if isinstance(e, socket.gaierror):
        return "no encontré ese host (¿está bien escrito?)"
    if isinstance(e, (socket.timeout, TimeoutError)):
        return f"no respondió en {espera:g} s"
    if isinstance(e, ConnectionRefusedError):
        return "rechazó la conexión (¿está prendido y en ese puerto?)"
    if isinstance(e, ssl.SSLError):
        return f"falló el cifrado TLS ({getattr(e, 'reason', None) or e})"
    if isinstance(e, OSError):
        return e.strerror or type(e).__name__
    return f"respuesta que no entiendo ({type(e).__name__})"
