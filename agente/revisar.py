"""Revisa que todo esté listo y estima cuánto cuesta cada modelo con TU negocio.

    python3 -m agente revisar    → Python, Claude Code, .env, negocio, proveedor (sin red)
    python3 -m agente modelos    → Haiku, Sonnet y Opus con el costo aproximado para tu negocio
"""
from __future__ import annotations

import shutil
import sys

from . import cerebro
from .config import MODELOS, RAIZ, Config, cerrar_permisos, crear_env

# Supuestos del cálculo (aproximados, a propósito redondos):
CARACTERES_POR_TOKEN = 3.5   # español, en promedio
TOKENS_PLATICA = 450        # memoria del cliente + últimos mensajes de la plática
TOKENS_RESPUESTA = 150       # un WhatsApp corto en JSON


def tokens_por_mensaje(negocio: str) -> tuple[int, int]:
    entrada = int((len(negocio) + len(cerebro.REGLAS_FIJAS)) / CARACTERES_POR_TOKEN) + TOKENS_PLATICA
    return entrada, TOKENS_RESPUESTA


def costo_por_mil(modelo: str, entrada: int, salida: int) -> float:
    _, precio_in, precio_out = MODELOS[modelo]
    return 1000 * (entrada * precio_in + salida * precio_out) / 1_000_000


def tabla_modelos(cfg: Config) -> str:
    try:
        negocio = cerebro.leer_negocio(cfg.carpeta_negocio)
    except SystemExit:
        negocio = ""
    entrada, salida = tokens_por_mensaje(negocio)
    lineas = [f"Con tu negocio, cada mensaje de un cliente usa unos {entrada:,} tokens de entrada "
              f"y {salida} de salida (aprox.).", "",
              f"{'Modelo':<12}{'Precio oficial (por millón)':<30}{'1,000 mensajes':>16}", "-" * 58]
    for m, (nombre, pin, pout) in MODELOS.items():
        marca = "  ← el tuyo" if m == cfg.modelo else ""
        lineas.append(f"{nombre:<12}{f'${pin:.2f} entrada / ${pout:.2f} salida':<30}"
                      f"{f'~${costo_por_mil(m, entrada, salida):,.2f} USD':>16}{marca}")
    lineas += ["", "Es una estimación sin contar el descuento por caché (que lo baja). "
               "Precios: platform.claude.com/docs/en/about-claude/pricing",
               "En tu compu con Claude Code no pagas por mensaje: usa tu suscripción."]
    return "\n".join(lineas)


INSTALAR_CLAUDE = {
    "win32": "irm https://claude.ai/install.ps1 | iex",            # Windows (PowerShell)
    "otro": "curl -fsSL https://claude.ai/install.sh | bash",     # macOS y Linux
}


def instalar_claude() -> str:
    """El comando oficial para instalar Claude Code en esta compu (code.claude.com/docs/en/setup)."""
    if sys.platform == "win32":
        return f"Instálalo en PowerShell: {INSTALAR_CLAUDE['win32']} y luego corre `claude` una vez"
    return f"Instálalo: {INSTALAR_CLAUDE['otro']} y luego corre `claude` una vez"


def revisar(cfg: Config) -> bool:
    ok = {"base": True, "whatsapp": True}
    grupo = "base"

    def linea(bien: bool, si: str, no: str, arreglo: str = "") -> None:
        """`si` describe lo que hay (va con ✓); `no` describe lo que falta (va con ✗)."""
        ok[grupo] = ok[grupo] and bien
        print(f"  ✓ {si}" if bien else f"  ✗ {no}" + (f"\n      → {arreglo}" if arreglo else ""))

    print("Revisando tu agente…\n")
    v = sys.version_info
    linea(v >= (3, 9), f"Python {v.major}.{v.minor}", f"Python {v.major}.{v.minor} es muy viejo",
          "Instala Python 3.9 o más nuevo: python.org/downloads")
    if cfg.cerebro == "claude-code":
        linea(shutil.which("claude") is not None, "Claude Code instalado (el cerebro usa tu sesión)",
              "falta Claude Code (el cerebro usa tu sesión)", instalar_claude())
    else:
        linea(bool(cfg.anthropic_api_key), "ANTHROPIC_API_KEY (el cerebro usa la API)",
              "falta ANTHROPIC_API_KEY (el cerebro usa la API)",
              "Ponla en .env o quita CEREBRO=api para usar Claude Code")
    linea(cfg.modelo in MODELOS, f"Modelo: {cfg.modelo}", f"Modelo desconocido: {cfg.modelo}",
          "Usa claude-haiku-5-5, claude-sonnet-5-5 o claude-opus-5-5 en MODELO")

    env = cfg.archivo_env
    if not env.exists() and (RAIZ / ".env.ejemplo").exists() and env.parent.is_dir():
        # También con --negocio: el .env de esa carpeta nace de la misma plantilla, ya en 600.
        crear_env(env, (RAIZ / ".env.ejemplo").read_text(encoding="utf-8"))
        donde = env.name if env.parent == RAIZ else str(env)
        print(f"  ✓ Creé {donde} desde .env.ejemplo (todavía sin llaves)")
    else:
        linea(env.exists(), f"Archivo {env}", f"falta el archivo {env}", "Copia .env.ejemplo como .env")
    # Lo que solo debes leer tú: los .env y los avisos (traen nombres y mensajes de clientes).
    for archivo in dict.fromkeys((env, RAIZ / ".env", cfg.carpeta_datos / "avisos.log")):
        antes = cerrar_permisos(archivo)
        if antes:
            print(f"  ✓ Cerré los permisos de {archivo.name}: estaban en {antes} y ahora en 600 (solo tú lo lees)")

    try:
        n = len(cerebro.leer_negocio(cfg.carpeta_negocio))
        linea(True, f"Información del negocio: {n:,} caracteres en {cfg.carpeta_negocio}", "")
    except SystemExit:
        linea(False, "", f"falta la información del negocio en {cfg.carpeta_negocio}",
              "Corre /arma-mi-agente en Claude Code")

    grupo = "whatsapp"
    print(f"\n  WhatsApp por: {cfg.proveedor}")
    if cfg.proveedor == "zernio":
        linea(bool(cfg.zernio_api_key), "ZERNIO_API_KEY", "falta ZERNIO_API_KEY", "Corre /conecta-whatsapp")
        linea(bool(cfg.zernio_account_id), "ZERNIO_ACCOUNT_ID", "falta ZERNIO_ACCOUNT_ID",
              "python3 -m agente numeros")
        if cfg.zernio_webhook_secret:
            print("  ✓ ZERNIO_WEBHOOK_SECRET")
        else:
            print("  · sin ZERNIO_WEBHOOK_SECRET (solo hace falta con servidor/webhook)")
    elif cfg.proveedor == "meta":
        for clave, valor in (("META_ACCESS_TOKEN", cfg.meta_access_token),
                             ("META_PHONE_NUMBER_ID", cfg.meta_phone_number_id),
                             ("META_APP_SECRET", cfg.meta_app_secret),
                             ("META_VERIFY_TOKEN", cfg.meta_verify_token)):
            linea(bool(valor), clave, f"falta {clave}", "Corre /conecta-whatsapp y elige Meta")
    else:
        linea(False, "", f"PROVEEDOR={cfg.proveedor} no existe", "Usa zernio o meta")

    print()
    print("Platicar en la terminal: " + ("listo → python3 -m agente chat" if ok["base"] else "arregla lo marcado con ✗ arriba"))
    print("WhatsApp: " + ("listo → python3 -m agente conexion" if ok["whatsapp"] else "falta conectarlo → /conecta-whatsapp"))
    return ok["base"]
