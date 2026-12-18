"""WhatsApp a través de Zernio (https://docs.zernio.com).

Zernio se encarga de la parte difícil con Meta: el número, los permisos y el
webhook. Aquí está el cliente de su API (leer, mandar, número de prueba,
webhooks) y el adaptador que cumple el contrato común de proveedores.

Zernio tiene dos versiones de webhook y aceptamos las dos:
  * v2 (las que crea `python3 -m agente webhook`): firma Standard Webhooks
    en los headers webhook-id / webhook-timestamp / webhook-signature.
  * v1 (las del panel de Zernio): firma X-Zernio-Signature, HMAC-SHA256 en hex
    del cuerpo, con el secreto que tú escribiste al crearla.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from ..memoria import DIAS_PROCESADOS
from . import LIMITE_TEXTO, Entrante, Proveedor, como_dict, como_lista, como_texto, con_adjunto, iguales

log = logging.getLogger("agente")

# Anti-replay de v1: su firma no trae un timestamp aparte y los ids vistos se borran a los
# DIAS_PROCESADOS días. La fecha del evento sí va dentro del cuerpo firmado, así que un evento
# v1 más viejo que esto se ignora (un día de margen antes de que se borre su id). Un v1 SIN fecha
# legible también se ignora: no hay con qué saber si es un replay, y los eventos reales de Zernio
# siempre la traen (`timestamp` es obligatorio en su esquema de message.received, y `message.sentAt`
# también; https://docs.zernio.com/webhooks/inbox/message-received.md). El sondeo (`escuchar`) no
# pasa por aquí: lee la API, no webhooks.
EDAD_MAXIMA_V1 = (DIAS_PROCESADOS - 1) * 86400  # segundos

# Todo va por la API v2. La v1 (https://zernio.com/api/v1) es «legacy»: recibe arreglos
# hasta el 7 de marzo de 2027 y ya no tiene cosas nuevas. Los dos únicos usos que quedaban
# (lista de números y abrir conversación con plantilla) tienen equivalente en v2, según
# https://docs.zernio.com/resources/migrations/v1-to-v2/channels.md y .../v1-to-v2/inbox.md
API = "https://api.zernio.com/v2"


class ErrorZernio(RuntimeError):
    pass


def clave_idempotencia(*partes: str) -> str:
    """Idempotency-Key estable: el mismo mensaje da la misma llave en cada intento.

    Así, si Zernio sí lo mandó pero contestó 5xx o se acabó el tiempo, el reintento
    devuelve el primer resultado en vez de mandarlo otra vez. Zernio responde 422 si
    la misma llave llega con otro cuerpo, por eso el texto va dentro del hash.
    """
    return "agente-" + hashlib.sha256("\x1f".join(partes).encode("utf-8")).hexdigest()[:48]


class Zernio:
    """Cliente mínimo de la API de Zernio."""

    def __init__(self, api_key: str):
        if not api_key:
            raise ErrorZernio("Falta ZERNIO_API_KEY en .env")
        self.api_key = api_key

    def _llamar(self, metodo: str, url: str, cuerpo: dict | None = None, idempotente: bool = False,
                clave: str = "") -> dict:
        headers = {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}
        datos = None
        if cuerpo is not None:
            datos = json.dumps(cuerpo).encode()
            headers["Content-Type"] = "application/json"
        if idempotente:
            # Con `clave` la llave es estable entre reintentos; sin ella, una nueva por llamada.
            headers["Idempotency-Key"] = clave or str(uuid.uuid4())
        req = urllib.request.Request(url, data=datos, method=metodo, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                texto = r.read().decode()
                return json.loads(texto) if texto else {}
        except urllib.error.HTTPError as e:
            raise ErrorZernio(f"{metodo} {url} -> {e.code}: {e.read().decode()[:400]}") from None

    # --- números ----------------------------------------------------------
    def numeros(self) -> dict:
        """Tus números (`data`) y el número de prueba compartido de Zernio (`sandbox`)."""
        return self._llamar("GET", f"{API}/phone-numbers")

    def activar_sandbox(self, telefono: str) -> dict:
        """Manda la plantilla de bienvenida del sandbox a TU teléfono. Contestas y queda activo 7 días."""
        return self._llamar("POST", f"{API}/channels/whatsapp/sandbox/sessions", {"phone": telefono})

    def abrir_conversacion(self, account_id: str, telefono: str, plantilla: str, idioma: str) -> dict:
        """Abre la conversación con una plantilla aprobada (en el sandbox, la única: sandbox_start).

        En v2 es POST /messages con accountId + to + template; contesta conversationId y messageId.
        """
        return self._llamar("POST", f"{API}/messages", {
            "accountId": account_id, "to": "+" + "".join(c for c in telefono if c.isdigit()),
            "template": {"name": plantilla, "language": idioma},
        }, idempotente=True)

    def sesiones_sandbox(self) -> dict:
        return self._llamar("GET", f"{API}/channels/whatsapp/sandbox/sessions")

    # --- conversaciones -----------------------------------------------------
    def conversaciones(self, account_id: str, desde: str | None = None) -> list[dict]:
        q = {"accountId": account_id, "limit": 50}
        if desde:
            q["updatedSince"] = desde
        return self._llamar("GET", f"{API}/conversations?{urllib.parse.urlencode(q)}").get("data", [])

    def mensajes(self, conversation_id: str, limite: int = 20) -> list[dict]:
        q = urllib.parse.urlencode({"limit": limite, "sort": "sent-desc"})
        datos = self._llamar("GET", f"{API}/conversations/{conversation_id}/messages?{q}").get("data", [])
        return list(reversed(datos))  # del más viejo al más nuevo

    def enviar(self, conversation_id: str, texto: str, clave: str = "") -> dict:
        """Manda texto a la conversación. Se corta a 4096 caracteres, como en Meta.

        `clave`: Idempotency-Key estable para los reintentos del mismo mensaje.
        """
        return self._llamar("POST", f"{API}/messages",
                            {"conversationId": conversation_id, "message": texto[:LIMITE_TEXTO]},
                            idempotente=True, clave=clave)

    # --- webhooks -----------------------------------------------------------
    def crear_webhook(self, url: str, account_id: str) -> dict:
        """Webhook SOLO para este número (accountIds), así no recibe mensajes de tus otras cuentas."""
        return self._llamar("POST", f"{API}/webhooks", {
            "name": "agente-whatsapp", "url": url, "events": ["message.received"],
            # /v2/webhooks ya crea webhooks v2 (Standard Webhooks, whsec_); no lleva payloadVersion.
            "accountIds": [account_id],
        }, idempotente=True)


# --- firmas ------------------------------------------------------------------
def firma_v2_valida(secreto: str, headers: dict, cuerpo: bytes, tolerancia: int = 300) -> bool:
    """Standard Webhooks: base64(HMAC-SHA256(llave, "id.timestamp.cuerpo")), con límite de tiempo."""
    wid = headers.get("webhook-id", "")
    ts = headers.get("webhook-timestamp", "")
    firmas = headers.get("webhook-signature", "")
    if not (secreto and wid and ts and firmas):
        return False
    try:
        if abs(time.time() - int(ts)) > tolerancia:
            return False
    except ValueError:
        return False
    try:
        llave = base64.b64decode(secreto[6:]) if secreto.startswith("whsec_") else secreto.encode()
    except ValueError:
        log.error("ZERNIO_WEBHOOK_SECRET no es un secreto whsec_ válido.")
        return False
    esperada = base64.b64encode(
        hmac.new(llave, f"{wid}.{ts}.".encode() + cuerpo, hashlib.sha256).digest()
    ).decode()
    for f in firmas.split():
        version, _, valor = f.partition(",")
        if version == "v1" and iguales(valor, esperada):
            return True
    return False


def firma_v1_valida(secreto: str, headers: dict, cuerpo: bytes) -> bool:
    """X-Zernio-Signature: HMAC-SHA256 en hex del cuerpo tal como llegó."""
    recibida = headers.get("x-zernio-signature", "").strip().lower()
    if not (secreto and recibida):
        return False
    esperada = hmac.new(secreto.encode(), cuerpo, hashlib.sha256).hexdigest()
    return iguales(recibida, esperada)


def _segundos(valor) -> float | None:
    """Una fecha de Zernio (ISO 8601 o epoch en s o ms) en segundos epoch; None si no se entiende."""
    if isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float)):
        return valor / 1000 if valor > 1e11 else float(valor)
    if not isinstance(valor, str) or not valor.strip():
        return None
    texto = valor.strip()
    if texto.isdigit():
        return _segundos(int(texto))
    try:
        t = dt.datetime.fromisoformat(texto.replace("Z", "+00:00"))  # 3.9 no entiende la Z
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t.timestamp()


def fecha_v1(evento: dict, msg: dict) -> float | None:
    """La fecha del evento v1 (firmada: va en el cuerpo) en segundos epoch, o None si no trae ninguna legible."""
    for valor in (evento.get("timestamp"), evento.get("createdAt"), msg.get("createdAt"),
                  msg.get("sentAt"), msg.get("timestamp")):
        t = _segundos(valor)
        if t is not None:
            return t
    return None


def evento_v1_viejo(evento: dict, msg: dict, ahora: float | None = None) -> bool:
    """True si el evento v1 se debe ignorar por fecha: más viejo que EDAD_MAXIMA_V1, o SIN fecha legible.

    Sin fecha no se puede descartar un replay (sus ids vistos se borran a los DIAS_PROCESADOS días),
    así que se ignora; Zernio siempre manda `timestamp` en los eventos reales.
    """
    t = fecha_v1(evento, msg)
    if t is None:
        return True
    return (ahora if ahora is not None else time.time()) - t > EDAD_MAXIMA_V1


def _marcar_adjunto(texto: str | None, msg: dict) -> str | None:
    """Adjunto con texto (pie de foto): se contesta el texto, con la marca de que hubo un archivo."""
    adjuntos = como_lista(msg.get("attachments"))
    if not texto or not adjuntos:
        return texto
    return con_adjunto(texto, como_dict(adjuntos[0]).get("type"))


def firma_valida(secreto: str, headers: dict, cuerpo: bytes) -> bool:
    if "webhook-signature" in headers:
        return firma_v2_valida(secreto, headers, cuerpo)
    return firma_v1_valida(secreto, headers, cuerpo)


# --- adaptador ---------------------------------------------------------------
class ProveedorZernio(Proveedor):
    nombre = "zernio"

    def __init__(self, cfg):
        self.cfg = cfg
        # Sin llave NO se cae: el servidor arranca y lo dice en /salud y en el log.
        self.falta = "" if cfg.zernio_api_key else "falta ZERNIO_API_KEY en .env (corre /conecta-whatsapp)"
        self._api = Zernio(cfg.zernio_api_key) if cfg.zernio_api_key else None

    @property
    def api(self) -> Zernio:
        if self._api is None:
            raise ErrorZernio(self.falta)
        return self._api

    def listo_para_webhook(self) -> tuple[bool, str]:
        if self.cfg.zernio_webhook_secret:
            return True, "firma de Zernio activada"
        return False, "falta ZERNIO_WEBHOOK_SECRET (lo guarda solo `python3 -m agente webhook <url>`)"

    def firma_valida(self, headers: dict[str, str], cuerpo: bytes) -> bool:
        return firma_valida(self.cfg.zernio_webhook_secret, headers, cuerpo)

    def _cuenta_ajena(self, cuenta: str | None) -> bool:
        return bool(self.cfg.zernio_account_id and cuenta and cuenta != self.cfg.zernio_account_id)

    def leer_webhook(self, evento: dict) -> list[Entrante]:
        # Todo pasa por como_dict / como_lista / como_texto: un `data` que es texto,
        # un `object` que es lista o un `null` se ignoran en vez de tronar.
        evento = como_dict(evento)
        if evento.get("test"):
            return []
        if evento.get("type") == "message.received":          # webhook v2
            datos = como_dict(evento.get("data"))
            msg = como_dict(datos.get("object"))
            conv = como_dict(datos.get("conversation"))
            if self._cuenta_ajena(msg.get("accountId")) or msg.get("direction", "incoming") != "incoming":
                return []
            if msg.get("platform") not in (None, "whatsapp"):
                return []  # otra red social conectada a la misma llave
            cid = como_texto(msg.get("conversationId")) or como_texto(conv.get("id"))
            mid = como_texto(datos.get("zernioMessageId")) or como_texto(msg.get("id")) or como_texto(evento.get("id"))
            if not cid or not mid:
                return []
            texto = _marcar_adjunto(como_texto(msg.get("message")), msg)
            # Foto, audio, sticker...: llegan en `attachments` y sin texto. Se contesta SOLO_TEXTO.
            # Si Zernio recortó el evento (dataTruncated) no hay adjuntos a la vista:
            # `completar` pide el mensaje a la API y decide ahí.
            return [Entrante(
                evento_id=f"zernio:{mid}", cliente_id=cid, destino=cid, texto=texto,
                telefono=como_texto(msg.get("senderPhoneNumber")) or "",
                nombre=como_texto(conv.get("participantName")) or como_texto(msg.get("senderName")) or "",
                es_texto=bool(texto) or not como_lista(msg.get("attachments")),
                extra={"mensaje_id": como_texto(msg.get("id")) or ""},
            )]
        if evento.get("event") == "message.received":         # webhook v1
            msg = como_dict(evento.get("message"))
            cuenta = como_dict(evento.get("account"))
            if self._cuenta_ajena(cuenta.get("id") or cuenta.get("accountId")) or msg.get("direction") != "incoming":
                return []
            if msg.get("platform") not in (None, "whatsapp") or como_dict(evento.get("metadata")).get("standby"):
                return []  # otra red social, o la plática la está atendiendo otra app
            if evento_v1_viejo(evento, msg):
                if fecha_v1(evento, msg) is None:
                    log.warning("Webhook v1 sin fecha legible (timestamp): ignorado, no se puede descartar "
                                "un replay. Zernio siempre la manda; pásate al webhook v2.")
                else:
                    log.warning("Webhook v1 con fecha de hace más de %s días: ignorado (posible replay).",
                                DIAS_PROCESADOS - 1)
                return []
            cid = como_texto(msg.get("conversationId"))
            mid = como_texto(msg.get("id")) or como_texto(evento.get("id"))
            if not cid or not mid:
                return []
            remitente = como_dict(msg.get("sender"))
            texto = _marcar_adjunto(como_texto(msg.get("text")), msg)
            return [Entrante(
                evento_id=f"zernio:{mid}", cliente_id=cid, destino=cid, texto=texto,
                telefono=como_texto(remitente.get("phoneNumber")) or "",
                nombre=como_texto(remitente.get("name")) or "",
                es_texto=bool(texto) or not como_lista(msg.get("attachments")),
            )]
        return []

    def completar(self, e: Entrante) -> Entrante:
        if e.texto or not e.es_texto:
            return e
        # El webhook v2 a veces llega sin el texto (o recortado): lo pedimos a la conversación.
        # De preferencia el mismo mensaje por su id; si no aparece, el último que mandó el cliente.
        recibidos = [como_dict(m) for m in self.api.mensajes(e.destino, 5)]
        recibidos = [m for m in recibidos if m.get("direction") == "incoming"]
        mid = e.extra.get("mensaje_id")
        mismo = [m for m in recibidos if mid and m.get("id") == mid]
        m = (mismo or recibidos[-1:] or [{}])[-1]
        e.texto = como_texto(m.get("message"))
        if not e.texto and como_lista(m.get("attachments")):
            e.es_texto = False  # era foto, audio o sticker: se contesta SOLO_TEXTO
        return e

    def enviar(self, e: Entrante, texto: str) -> None:
        texto = texto[:LIMITE_TEXTO]
        # Misma llave en los 3 intentos de servidor._enviar y en una re-entrega del
        # mismo evento con la misma respuesta: Zernio no lo manda dos veces.
        self.api.enviar(e.destino, texto, clave=clave_idempotencia(e.evento_id, e.destino, texto))

    def revisar_conexion(self) -> tuple[bool, str]:
        if self.falta:
            return False, self.falta
        try:
            datos = como_dict(self.api.numeros())
        except Exception as ex:  # noqa: BLE001
            return False, f"Zernio no respondió bien: {str(ex)[:150]}"
        # v2 siempre trae `sandbox` (el número compartido); `data` son los números tuyos.
        if not como_lista(datos.get("data")) and datos.get("sandbox"):
            return True, "Zernio conectado (con número de prueba)"
        return True, "Zernio conectado"
