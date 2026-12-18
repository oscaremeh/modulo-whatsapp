"""Uso:  python3 -m agente [--negocio carpeta] <orden>

Para empezar
    revisar                 Revisa que todo esté listo (Python, Claude Code, .env, negocio)
    chat                    Platica con tu agente en la terminal (sin WhatsApp)
    modelos                 Haiku, Sonnet y Opus: cuánto costaría cada uno con tu negocio

WhatsApp (Zernio o Meta, según PROVEEDOR en .env)
    conexion                Comprueba que tus llaves de WhatsApp funcionan
    servidor                Contesta WhatsApp por webhook (producción; Zernio o Meta)

Solo con Zernio
    numeros                 Tus números y el número de prueba de Zernio
    sandbox +525500000000   Activa el número de prueba para TU teléfono
    abrir +525500000000     Abre el chat del número de prueba con tu teléfono (ya activado)
    escuchar                Contesta revisando cada 4 segundos (sin URL pública, ideal para probar)
    webhook https://...     Registra tu URL pública en Zernio y guarda el secreto en .env

Día a día
    registros               Últimos pedidos, citas y contactos que confirmaron tus clientes
    humano <cliente> on|off Le quitas (on) o le devuelves (off) un cliente al agente
    olvidar <cliente>       Borra la plática y las notas de un cliente (sus pedidos se quedan)

--negocio carpeta: usa otro negocio (su info, su .env y su memoria viven en esa carpeta).
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import sys
import time
from zoneinfo import ZoneInfo

from . import config
from .atender import Agente
from .memoria import Memoria
from .pg import ErrorPG

log = logging.getLogger("agente")


def _ahora_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def chat(cfg: config.Config) -> None:
    """Platica en la terminal. Ctrl+C o Ctrl+D (o la entrada cerrada, p. ej. `</dev/null`)
    terminan limpio, sin traceback y con código 0, en cualquier momento."""
    try:
        _chat(cfg)
    except (EOFError, KeyboardInterrupt):
        print()


def _chat(cfg: config.Config) -> None:
    agente = Agente(cfg)
    nombre = input("¿Cómo te llamas (como cliente de prueba)? ").strip() or "prueba"
    cid = f"local:{nombre.lower()}"
    print("Escribe como si fueras un cliente. «limpiar» borra esta plática. Ctrl+C para salir.\n")
    while True:
        texto = input("Tú: ").strip()
        if texto.lower() in ("limpiar", "/limpiar"):
            agente.memoria.olvidar(cid)
            agente.memoria.pasar_a_humano(cid, False)
            print("(plática y notas borradas: empiezas de cero)\n")
        elif texto:
            r = agente.recibir(cid, [texto])
            print(f"Agente: {r}\n" if r else "(lo está atendiendo una persona)\n")


def escuchar(cfg: config.Config, cada: int = 4) -> None:
    """Revisa la bandeja de Zernio cada pocos segundos y contesta. No necesita URL pública."""
    from .proveedores.zernio import clave_idempotencia
    zernio, agente = _zernio(cfg), Agente(cfg)
    if not cfg.zernio_account_id:
        raise SystemExit("Falta ZERNIO_ACCOUNT_ID en .env (corre: python3 -m agente numeros)")
    arranque = _ahora_iso()
    desde = arranque
    print(f"Escuchando WhatsApp (cuenta {cfg.zernio_account_id}). Ctrl+C para parar.")
    while True:
        try:
            revision = _ahora_iso()
            for conv in zernio.conversaciones(cfg.zernio_account_id, desde):
                # En algunas conversaciones (p. ej. el sandbox) Zernio deja `id` en null
                # y el id va en platformConversationId.
                cid = conv.get("id") or conv.get("platformConversationId")
                if not cid:
                    continue
                nuevos = [m for m in zernio.mensajes(cid)
                          if m.get("direction") == "incoming" and m.get("message")
                          and m.get("createdAt", "") >= arranque
                          and not agente.memoria.ya_procesado(f"zernio:{m['id']}")]
                if not nuevos:
                    continue
                textos = [m["message"] for m in nuevos]
                print(f"← {conv.get('participantName') or conv.get('participantId')}: {' / '.join(textos)}")
                # Un id por mensaje: si el envío falla y la siguiente vuelta los reintenta,
                # no se duplican en el historial y se manda la misma respuesta.
                evento = ",".join(f"zernio:{m['id']}" for m in nuevos)
                r = agente.recibir(cid, textos, telefono=conv.get("participantId", ""),
                                   nombre=conv.get("participantName") or "",
                                   evento_id=evento)
                if r:
                    try:
                        # Misma Idempotency-Key en cada reintento: Zernio no lo manda dos veces.
                        zernio.enviar(cid, r, clave=clave_idempotencia(evento, cid, r[:4096]))
                    except Exception:
                        # No salió: se desmarcan para que la siguiente vuelta los vuelva a atender.
                        for m in nuevos:
                            agente.memoria.liberar(f"zernio:{m['id']}")
                        raise
                    print(f"→ {r}")
            desde = revision
        except KeyboardInterrupt:
            return
        except Exception as e:  # noqa: BLE001 -- un error de red no debe tumbar al agente
            log.error("Error al revisar: %s", e)
        time.sleep(cada)


def _zernio(cfg: config.Config):
    from .proveedores.zernio import Zernio
    return Zernio(cfg.zernio_api_key)


class _AvisosParaPersonas(logging.Formatter):
    """En el chat: «Aviso: …» y «Error: …», sin fecha ni WARNING (que parece que algo tronó)."""

    def format(self, registro: logging.LogRecord) -> str:
        return f"{'Aviso' if registro.levelno < logging.ERROR else 'Error'}: {registro.getMessage()}"


def _configurar_logs(orden: str) -> None:
    manejador = logging.StreamHandler()
    if orden == "chat":
        manejador.setFormatter(_AvisosParaPersonas())
        nivel = logging.WARNING  # los INFO (quién escribió, qué se mandó) no hacen falta: ya los ves
    else:
        manejador.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        nivel = logging.INFO
    logging.basicConfig(level=nivel, handlers=[manejador], force=True)


AYUDA = ("ayuda", "help", "-h", "--help")


def _ayuda(argv: list[str]) -> None:
    """Muestra la ayuda. Sale con 0 si la pediste y con 2 si la orden no existe o le faltan datos."""
    print(__doc__)
    if argv and argv[0] not in AYUDA and not any(a in AYUDA for a in argv[1:]):
        print(f"No entendí: python3 -m agente {' '.join(argv)}", file=sys.stderr)
        sys.exit(2)
    sys.exit(0)


def main(argv: list[str]) -> None:
    negocio = None
    if len(argv) >= 2 and argv[0] == "--negocio":
        negocio, argv = argv[1], argv[2:]
    orden = argv[0] if argv else "ayuda"
    _configurar_logs(orden)
    # Un argumento que empieza con «-» (p. ej. olvidar --help) nunca es un cliente ni un número:
    # se muestra la ayuda en vez de borrar o cambiar algo.
    if orden in AYUDA or any(a.startswith("-") for a in argv[1:]):
        _ayuda(argv)
    cfg = config.cargar(negocio)
    try:
        _orden(cfg, orden, argv)
    except ErrorPG as e:
        # PostgreSQL caído o mal configurado: una línea clara, sin traceback ni contraseña.
        print(f"✗ {e}", file=sys.stderr)
        sys.exit(1)


def _orden(cfg: config.Config, orden: str, argv: list[str]) -> None:

    if orden == "revisar":
        from .revisar import revisar
        sys.exit(0 if revisar(cfg) else 1)
    elif orden == "modelos":
        from .revisar import tabla_modelos
        print(tabla_modelos(cfg))
    elif orden == "chat":
        chat(cfg)
    elif orden == "conexion":
        from .proveedores import elegir
        p = elegir(cfg)
        ok, detalle = p.revisar_conexion()
        print(("✓ " if ok else "✗ ") + detalle)
        listo, firma = p.listo_para_webhook()
        print(("✓ " if listo else "· ") + firma)
        sys.exit(0 if ok else 1)
    elif orden == "servidor":
        from .proveedores import elegir
        from .servidor import servir
        servir(cfg, elegir(cfg), Agente(cfg))
    elif orden == "numeros":
        print(json.dumps(_zernio(cfg).numeros(), indent=2, ensure_ascii=False))
    elif orden == "sandbox" and len(argv) == 2:
        print(json.dumps(_zernio(cfg).activar_sandbox(argv[1]), indent=2, ensure_ascii=False))
        print("\nTe llegó un WhatsApp del número de prueba. Contéstale cualquier cosa para activarlo.")
    elif orden == "abrir" and len(argv) == 2:
        z = _zernio(cfg)
        sb = z.numeros().get("sandbox") or {}
        t = sb.get("template") or {"name": "sandbox_start", "language": "en"}
        r = z.abrir_conversacion(cfg.zernio_account_id or sb.get("accountId"), argv[1], t["name"], t["language"])
        print(json.dumps(r, indent=2, ensure_ascii=False))
        print("\nListo. Contesta ese WhatsApp y el agente ya te responde.")
    elif orden == "escuchar":
        escuchar(cfg)
    elif orden == "webhook" and len(argv) == 2:
        r = _zernio(cfg).crear_webhook(argv[1], cfg.zernio_account_id)
        print(f"Webhook creado ({r.get('id')}).")
        secreto = r.get("secret")
        if secreto:
            config.guardar_en_env(cfg.archivo_env, "ZERNIO_WEBHOOK_SECRET", secreto)
            print(f"El secreto para verificar la firma ya quedó en {cfg.archivo_env}.")
    elif orden == "registros":
        filas = Memoria.de(cfg).registros()
        if not filas:
            print("Todavía no hay pedidos, citas ni contactos confirmados.")
        for f in filas:
            cuando = dt.datetime.fromisoformat(f["cuando"].replace("Z", "+00:00"))
            if cuando.tzinfo:
                cuando = cuando.astimezone(ZoneInfo(cfg.zona_horaria))
            print(f"{cuando:%Y-%m-%d %H:%M}  {f['tipo']:<9} {f['cliente']}: {f['resumen']}")
    elif orden == "humano" and len(argv) == 3 and argv[2] in ("on", "off"):
        Memoria.de(cfg).pasar_a_humano(argv[1], argv[2] == "on")
        print("Listo: " + ("ese cliente lo atiendes tú." if argv[2] == "on" else "el agente vuelve a contestarle."))
    elif orden == "olvidar" and len(argv) == 2:
        n = Memoria.de(cfg).olvidar(argv[1])
        print(f"Listo: borré {n} mensajes y las notas de {argv[1]}. Sus pedidos registrados se quedan.")
    else:
        _ayuda(argv)


if __name__ == "__main__":
    main(sys.argv[1:])
