"""Proveedores de WhatsApp: Zernio o Meta Cloud API directo.

Los dos cumplen el mismo contrato (clase Proveedor), así el servidor no sabe
ni le importa cuál usas. Se elige con PROVEEDOR=zernio o PROVEEDOR=meta en .env.
"""
from __future__ import annotations

import hmac
from dataclasses import dataclass, field


def iguales(recibido: str, esperado: str) -> bool:
    """Compara una firma o token en tiempo constante, sin caerse con basura.

    hmac.compare_digest truena (TypeError) si un texto trae caracteres no ASCII,
    como un header `sha256=éé`. Aquí se comparan como bytes y cualquier cosa rara es False.
    """
    try:
        return hmac.compare_digest(str(recibido).encode("utf-8"), str(esperado).encode("utf-8"))
    except Exception:  # noqa: BLE001 -- una firma rara nunca es válida
        return False


# Un webhook firmado puede traer formas raras (una lista donde va un objeto, un texto
# donde va una lista...). Estos dos ayudantes devuelven algo vacío en vez de tronar.
def como_dict(x) -> dict:
    return x if isinstance(x, dict) else {}


def como_lista(x) -> list:
    return x if isinstance(x, list) else []


def como_texto(x) -> str | None:
    """El texto si de verdad es texto; si no (número, lista, null...), None."""
    return x if isinstance(x, str) and x else None


# WhatsApp no deja mandar textos más largos: se cortan al enviar, con Meta y con Zernio.
LIMITE_TEXTO = 4096

# Foto, video o documento CON pie de foto: el texto sí se contesta (como cualquier mensaje),
# pero con esta marca delante para que el agente sepa que hubo un archivo que no puede ver.
ADJUNTOS = {"image": "una foto", "video": "un video", "document": "un documento",
            "audio": "un audio", "sticker": "un sticker"}


def con_adjunto(texto: str, tipo) -> str:
    return f"[Mandó {ADJUNTOS.get(tipo, 'un archivo')} que no puedo ver] {texto}"


# Lo que contesta el agente cuando le mandan una foto, audio, sticker, etc.
SOLO_TEXTO = ("Por ahora solo puedo leer mensajes de texto. "
              "¿Me lo escribes, porfa? Si prefieres, te paso con una persona.")


@dataclass
class Entrante:
    """Un mensaje de un cliente, ya traducido a un formato común."""
    evento_id: str            # para no procesar dos veces la misma entrega
    cliente_id: str           # con esto se guarda su memoria
    destino: str              # a dónde se manda la respuesta (conversación o teléfono)
    texto: str | None         # None si no es texto (foto, audio...) o si hay que pedirlo completo
    telefono: str = ""
    nombre: str = ""
    es_texto: bool = True     # False: foto, audio, sticker... se contesta SOLO_TEXTO
    extra: dict = field(default_factory=dict)


class Proveedor:
    """Contrato común. Cada proveedor implementa estos métodos."""
    nombre = "base"

    def listo_para_webhook(self) -> tuple[bool, str]:
        """¿Tiene lo necesario para verificar firmas? (ok, explicación)."""
        raise NotImplementedError

    def verificar_url(self, parametros: dict[str, str]) -> tuple[int, str]:
        """Respuesta al GET del webhook (Meta lo usa para comprobar que la URL es tuya)."""
        return 200, "ok"

    def firma_valida(self, headers: dict[str, str], cuerpo: bytes) -> bool:
        raise NotImplementedError

    def leer_webhook(self, evento: dict) -> list[Entrante]:
        """Traduce el evento. Nunca lanza por una forma rara: devuelve [] y ya."""
        raise NotImplementedError

    def completar(self, e: Entrante) -> Entrante:
        """Si el webhook llegó sin texto, lo pide al proveedor. Por omisión no hace nada."""
        return e

    def enviar(self, e: Entrante, texto: str) -> None:
        raise NotImplementedError

    def revisar_conexion(self) -> tuple[bool, str]:
        raise NotImplementedError


def elegir(cfg) -> Proveedor:
    if cfg.proveedor == "meta":
        from .meta import Meta
        return Meta(cfg)
    if cfg.proveedor == "zernio":
        from .zernio import ProveedorZernio
        return ProveedorZernio(cfg)
    raise SystemExit(f"PROVEEDOR={cfg.proveedor!r} no existe. Usa zernio o meta en .env.")
