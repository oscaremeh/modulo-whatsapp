"""Configuración: lee .env y las variables de entorno.

Orden (gana el primero que tenga valor):
  1. variables de entorno (así un servidor las pasa sin archivo)
  2. <carpeta del negocio>/.env   (solo si corres con --negocio, para tener varios negocios)
  3. .env de la raíz del proyecto

Ninguna llave se escribe nunca en el código.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent

MODELOS = {  # precios oficiales por millón de tokens (entrada / salida), platform.claude.com/docs pricing
    "claude-haiku-5-5": ("Haiku 5.5", 0.10, 0.50),
    "claude-sonnet-5-5": ("Sonnet 5.5", 2.00, 10.00),
    "claude-opus-5-5": ("Opus 5.5", 4.00, 20.00),
}
MODELO_POR_OMISION = "claude-haiku-5-5"


def leer_env(ruta: Path) -> dict[str, str]:
    valores: dict[str, str] = {}
    if not ruta.exists():
        return valores
    for linea in ruta.read_text(encoding="utf-8").splitlines():
        linea = linea.strip()
        if not linea or linea.startswith("#") or "=" not in linea:
            continue
        clave, valor = linea.split("=", 1)
        valores[clave.strip()] = valor.strip().strip('"').strip("'")
    return valores


def guardar_en_env(ruta: Path, clave: str, valor: str) -> None:
    """Pone CLAVE=valor en el .env (reemplaza si ya estaba). Deja el archivo solo para ti (600)."""
    lineas = ruta.read_text(encoding="utf-8").splitlines() if ruta.exists() else []
    nueva, puesta = f"{clave}={valor}", False
    for i, l in enumerate(lineas):
        if l.split("=", 1)[0].strip() == clave:
            lineas[i], puesta = nueva, True
    if not puesta:
        lineas.append(nueva)
    ruta.write_text("\n".join(lineas) + "\n", encoding="utf-8")
    ruta.chmod(0o600)


def crear_env(ruta: Path, texto: str) -> None:
    """Crea un .env nuevo que nace en 600 (nunca hay un momento en que otros lo puedan leer)."""
    fd = os.open(ruta, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(texto)
    cerrar_permisos(ruta)  # por si el umask o el sistema lo dejaron distinto


def cerrar_permisos(ruta: Path) -> str:
    """Si el archivo (.env, avisos.log) lo pueden leer otros (más abierto que 600), lo deja en 600.

    Devuelve los permisos que tenía (p. ej. "644") si los cambió, o "" si no hizo nada.
    En Windows no aplica: ahí los permisos no funcionan con chmod.
    """
    if os.name == "nt" or not ruta.is_file():
        return ""
    antes = ruta.stat().st_mode & 0o777
    if antes & 0o077 == 0:
        return ""
    ruta.chmod(0o600)
    return f"{antes:o}"


@dataclass
class Config:
    proveedor: str          # "zernio" o "meta"
    zernio_api_key: str
    zernio_account_id: str
    zernio_webhook_secret: str
    meta_access_token: str
    meta_phone_number_id: str
    meta_app_secret: str
    meta_verify_token: str
    meta_api_version: str
    anthropic_api_key: str
    cerebro: str            # "api" o "claude-code"
    modelo: str
    esfuerzo: str           # "", low, medium o high (solo con la API)
    max_tokens: int
    carpeta_negocio: Path
    carpeta_datos: Path
    archivo_env: Path       # dónde guardar lo que el agente aprende (p. ej. el secreto del webhook)
    puerto: int
    historial: int          # cuántos mensajes recientes recuerda por cliente
    zona_horaria: str
    aceptar_sin_firma: bool  # SOLO para pruebas locales: acepta webhooks sin firma
    database_url: str = ""  # postgresql://... para guardar la memoria en PostgreSQL (si no, SQLite)


def cargar(negocio: str | Path | None = None) -> Config:
    env = leer_env(RAIZ / ".env")
    carpeta = Path(negocio).resolve() if negocio else None
    if carpeta:
        if not carpeta.is_dir():
            raise SystemExit(f"No existe la carpeta del negocio: {carpeta}")
        # Una línea vacía (CLAVE=) en el .env del negocio no borra lo que puso el .env de la raíz:
        # así el .env que `revisar` crea desde .env.ejemplo no esconde tus llaves.
        env.update({k: v for k, v in leer_env(carpeta / ".env").items() if v})
    g = lambda k, d="": os.environ.get(k) or env.get(k) or d  # noqa: E731

    anthropic = g("ANTHROPIC_API_KEY")
    proveedor = g("PROVEEDOR").lower() or (
        "meta" if g("META_ACCESS_TOKEN") and not g("ZERNIO_API_KEY") else "zernio")
    return Config(
        proveedor=proveedor,
        zernio_api_key=g("ZERNIO_API_KEY"),
        zernio_account_id=g("ZERNIO_ACCOUNT_ID"),
        zernio_webhook_secret=g("ZERNIO_WEBHOOK_SECRET"),
        meta_access_token=g("META_ACCESS_TOKEN"),
        meta_phone_number_id=g("META_PHONE_NUMBER_ID"),
        meta_app_secret=g("META_APP_SECRET"),
        meta_verify_token=g("META_VERIFY_TOKEN"),
        meta_api_version=g("META_API_VERSION", "v27.0"),
        anthropic_api_key=anthropic,
        cerebro=g("CEREBRO") or ("api" if anthropic else "claude-code"),
        modelo=g("MODELO", MODELO_POR_OMISION),
        esfuerzo=g("ESFUERZO").lower(),
        max_tokens=int(g("MAX_TOKENS", "1024")),
        carpeta_negocio=Path(g("CARPETA_NEGOCIO", str(carpeta or RAIZ / "negocio"))),
        carpeta_datos=Path(g("CARPETA_DATOS", str((carpeta or RAIZ) / "datos"))),
        archivo_env=(carpeta or RAIZ) / ".env",
        puerto=int(g("PORT") or g("PUERTO") or "8080"),
        historial=int(g("HISTORIAL", "20")),
        zona_horaria=g("ZONA_HORARIA", "America/Monterrey"),
        aceptar_sin_firma=g("ACEPTAR_SIN_FIRMA") == "1",
        database_url=g("DATABASE_URL"),
    )
