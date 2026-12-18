"""WhatsApp directo con la Cloud API de Meta (https://developers.facebook.com/docs/whatsapp/cloud-api).

Sin intermediarios: tú creas la app en Meta y le pasas al agente 4 datos:
  META_ACCESS_TOKEN      token de acceso (de preferencia de un usuario del sistema, no caduca)
  META_PHONE_NUMBER_ID   el id del número (no es el teléfono: es un número largo de Meta)
  META_APP_SECRET        para comprobar que cada webhook lo firmó Meta
  META_VERIFY_TOKEN      una palabra secreta que inventas tú; Meta la repite al registrar la URL

Cómo habla Meta con el agente:
  * GET  /webhook?hub.mode=subscribe&hub.verify_token=...&hub.challenge=...  (una vez, al registrarlo)
  * POST /webhook  con header X-Hub-Signature-256: sha256=<hex>  (cada mensaje)
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import urllib.error
import urllib.request

from . import LIMITE_TEXTO, Entrante, Proveedor, como_dict, como_lista, como_texto, con_adjunto, iguales

log = logging.getLogger("agente")

GRAPH = "https://graph.facebook.com"
NO_TEXTO = {"image", "audio", "video", "document", "sticker", "location", "contacts"}
CON_PIE = {"image", "video", "document"}  # los que pueden traer pie de foto (caption)


class ErrorMeta(RuntimeError):
    pass


class Meta(Proveedor):
    nombre = "meta"

    def __init__(self, cfg):
        self.cfg = cfg
        self.version = cfg.meta_api_version
        # Si faltan llaves NO se cae: el servidor arranca y lo dice en /salud y en el log.
        faltan = [n for n, v in (("META_ACCESS_TOKEN", cfg.meta_access_token),
                                 ("META_PHONE_NUMBER_ID", cfg.meta_phone_number_id)) if not v]
        self.falta = ("falta " + " y ".join(faltan) + " en .env (corre /conecta-whatsapp)") if faltan else ""

    # --- llamadas a la Graph API --------------------------------------------
    def _llamar(self, metodo: str, ruta: str, cuerpo: dict | None = None) -> dict:
        if self.falta:
            raise ErrorMeta(self.falta)
        req = urllib.request.Request(
            f"{GRAPH}/{self.version}/{ruta}", method=metodo,
            data=json.dumps(cuerpo).encode() if cuerpo is not None else None,
            headers={"Authorization": f"Bearer {self.cfg.meta_access_token}",
                     "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            with e:
                detalle = e.read().decode(errors="replace")[:300]
            raise ErrorMeta(f"Meta respondió {e.code}: {detalle}") from None

    # --- webhook ------------------------------------------------------------
    def listo_para_webhook(self) -> tuple[bool, str]:
        faltan = [n for n, v in (("META_APP_SECRET", self.cfg.meta_app_secret),
                                 ("META_VERIFY_TOKEN", self.cfg.meta_verify_token)) if not v]
        if faltan:
            return False, "falta " + " y ".join(faltan)
        return True, "firma de Meta activada"

    def verificar_url(self, parametros: dict[str, str]) -> tuple[int, str]:
        token = parametros.get("hub.verify_token", "")
        if (parametros.get("hub.mode") == "subscribe" and self.cfg.meta_verify_token
                and iguales(token, self.cfg.meta_verify_token)):
            return 200, parametros.get("hub.challenge", "")
        if parametros.get("hub.mode") == "subscribe":
            log.warning("Meta intentó registrar el webhook con otro verify token: rechazado.")
            return 403, "verify token incorrecto"
        return 200, "ok"

    def firma_valida(self, headers: dict[str, str], cuerpo: bytes) -> bool:
        recibida = headers.get("x-hub-signature-256", "")
        if not (self.cfg.meta_app_secret and recibida.startswith("sha256=")):
            return False
        esperada = hmac.new(self.cfg.meta_app_secret.encode(), cuerpo, hashlib.sha256).hexdigest()
        return iguales(recibida[7:].strip().lower(), esperada)

    def leer_webhook(self, evento: dict) -> list[Entrante]:
        # Todo pasa por como_dict / como_lista: un `entry` que es texto, un `value` que es
        # lista o un `null` en cualquier lado se ignoran en vez de tronar.
        evento = como_dict(evento)
        if evento.get("object") != "whatsapp_business_account":
            return []
        salida: list[Entrante] = []
        for entrada in como_lista(evento.get("entry")):
            for cambio in como_lista(como_dict(entrada).get("changes")):
                cambio = como_dict(cambio)
                if cambio.get("field") != "messages":
                    continue
                valor = como_dict(cambio.get("value"))
                numero = como_dict(valor.get("metadata")).get("phone_number_id")
                if numero and numero != self.cfg.meta_phone_number_id:
                    continue  # mensaje para otro número de tu cuenta
                nombres = {}
                for c in como_lista(valor.get("contacts")):
                    c = como_dict(c)
                    if como_texto(c.get("wa_id")):
                        nombres[c["wa_id"]] = como_texto(como_dict(c.get("profile")).get("name")) or ""
                # `statuses` (entregado, leído) no traen `messages`: se ignoran solos.
                for m in como_lista(valor.get("messages")):
                    e = self._traducir(como_dict(m), nombres)
                    if e:
                        salida.append(e)
        return salida

    def _traducir(self, m: dict, nombres: dict) -> Entrante | None:
        quien = como_texto(m.get("from"))
        mid = como_texto(m.get("id"))
        if not quien or not mid:
            return None
        tipo = m.get("type")
        texto = None
        if tipo == "text":
            texto = como_dict(m.get("text")).get("body")
        elif tipo == "button":                       # botón de una plantilla
            texto = como_dict(m.get("button")).get("text")
        elif tipo == "interactive":                  # botón o lista de un mensaje interactivo
            i = como_dict(m.get("interactive"))
            texto = como_dict(i.get("button_reply") or i.get("list_reply")).get("title")
        elif tipo in CON_PIE:
            # Foto con pie («¿tienen este en talla M?»): se contesta lo escrito, como hace Zernio con
            # un adjunto que trae texto, avisando al agente que hubo una foto que no ve.
            # Sin pie, texto queda None y se contesta SOLO_TEXTO.
            pie = como_texto(como_dict(m.get(tipo)).get("caption"))
            texto = con_adjunto(pie, tipo) if pie and pie.strip() else None
        elif tipo not in NO_TEXTO:
            return None                              # reacciones, avisos del sistema, etc.
        texto = como_texto(texto)
        return Entrante(
            evento_id=f"meta:{mid}", cliente_id=f"meta:{quien}", destino=quien,
            texto=texto, telefono=f"+{quien}", nombre=nombres.get(quien, ""),
            es_texto=bool(texto), extra={"mensaje_id": mid},
        )

    # --- mandar ---------------------------------------------------------------
    def enviar(self, e: Entrante, texto: str) -> None:
        self._marcar_leido(e)
        self._llamar("POST", f"{self.cfg.meta_phone_number_id}/messages", {
            "messaging_product": "whatsapp", "recipient_type": "individual", "to": e.destino,
            "type": "text", "text": {"preview_url": False, "body": texto[:LIMITE_TEXTO]},
        })

    def _marcar_leido(self, e: Entrante) -> None:
        """Palomitas azules. Si falla no pasa nada: lo importante es la respuesta."""
        mid = e.extra.get("mensaje_id")
        if not mid:
            return
        try:
            self._llamar("POST", f"{self.cfg.meta_phone_number_id}/messages",
                         {"messaging_product": "whatsapp", "status": "read", "message_id": mid})
        except Exception as ex:  # noqa: BLE001
            log.info("No se pudo marcar como leído: %s", str(ex)[:120])

    def revisar_conexion(self) -> tuple[bool, str]:
        if self.falta:
            return False, self.falta
        try:
            d = self._llamar("GET", f"{self.cfg.meta_phone_number_id}?fields=display_phone_number,verified_name")
        except Exception as ex:  # noqa: BLE001
            return False, f"Meta no respondió bien: {str(ex)[:150]}"
        return True, f"Meta conectado: {d.get('verified_name', '')} {d.get('display_phone_number', '')}".strip()
