"""Atender: lo que pasa cuando llega un mensaje. Lo usan el chat local, el sondeo y el webhook."""
from __future__ import annotations

import logging
import os
import threading
from collections import defaultdict

from . import cerebro
from .config import Config
from .memoria import Memoria, _carpeta_privada

log = logging.getLogger("agente")

# Si falla Claude (sin red, API caída, respuesta vacía o inválida) el cliente recibe esto. NO se le
# pasa a humano: fue una falla técnica, no algo que pidió el cliente. Te queda el aviso en avisos.log
# para que le escribas si quieres, y su siguiente mensaje el agente lo vuelve a intentar.
# (No dice «ya avisé a alguien»: solo se escribe avisos.log, nadie recibe una notificación.)
MENSAJE_FALLA = ("Perdón, tuve un problema para contestarte. Vuelve a escribirme en un momento; "
                 "si es urgente, te atiende una persona del negocio.")
# Lo que decía antes: una base vieja puede tenerlo guardado como respuesta de un evento.
_FALLAS = {MENSAJE_FALLA, "Perdón, tuve un problema para contestarte. Ya le avisé a una persona del equipo; "
                          "si quieres, vuelve a escribirme en un momento."}


class Agente:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.memoria = Memoria.de(cfg)
        self.negocio = cerebro.leer_negocio(cfg.carpeta_negocio)
        # Un candado por cliente: si alguien manda «hola» y luego su pregunta medio segundo
        # después, se atienden en orden y la segunda respuesta ya ve la primera.
        # Clientes distintos sí se atienden en paralelo.
        self._candados: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._candado_general = threading.Lock()

    def _candado(self, cliente_id: str) -> threading.Lock:
        with self._candado_general:
            return self._candados[cliente_id]

    def recibir(self, cliente_id: str, textos: list[str], telefono: str = "", nombre: str = "",
                evento_id: str = "") -> str | None:
        """Guarda los mensajes nuevos del cliente y devuelve la respuesta (o None si lo atiende un humano).

        evento_id: el id del evento de WhatsApp. Si llega otra vez (el envío falló y el proveedor
        lo re-entrega), no se guarda de nuevo el mensaje ni el pedido, y si la respuesta ya estaba
        lista se devuelve la misma sin volver a llamar a Claude (aunque esa respuesta haya pasado
        al cliente a humano: así el cliente sí recibe el aviso). Si lo guardado era MENSAJE_FALLA
        (falló Claude), en la re-entrega sí se vuelve a intentar con Claude.
        Si son varios mensajes juntos (escuchar), puedes pasar sus ids separados por coma, uno por texto.
        """
        with self._candado(cliente_id):
            return self._recibir(cliente_id, textos, telefono, nombre, evento_id)

    def _recibir(self, cliente_id: str, textos: list[str], telefono: str, nombre: str,
                 evento_id: str = "") -> str | None:
        cliente = self.memoria.cliente(cliente_id, telefono, nombre)
        lista = self.memoria.mensaje_de_evento(cliente_id, "agente", evento_id)
        reintento_de_falla = lista in _FALLAS
        if lista is not None and not reintento_de_falla:
            log.info("Reintento del evento %s: vuelvo a mandar la respuesta que ya estaba lista.", evento_id)
            return lista
        if reintento_de_falla:
            log.info("Reintento del evento %s: la vez pasada falló Claude; lo intento otra vez.", evento_id)
        ids = _ids_por_texto(evento_id, len(textos))
        # Lo que ya se guardó en un intento anterior de este mismo evento no se vuelve a guardar.
        vistos = {eid for eid in set(ids) if self.memoria.mensaje_de_evento(cliente_id, "cliente", eid) is not None}
        for t, eid in zip(textos, ids):
            if eid not in vistos:
                self.memoria.guardar(cliente_id, "cliente", t, eid)
        if cliente["con_humano"]:
            log.info("%s está con un humano; el agente no contesta.", cliente_id)
            return None
        historial = self.memoria.historial(cliente_id, self.cfg.historial)
        if reintento_de_falla:
            # El aviso de falla no es plática: sin él, el último mensaje vuelve a ser el del cliente.
            historial = [m for m in historial if not (m["rol"] == "agente" and m["texto"] in _FALLAS)]
        try:
            d = cerebro.pensar(self.cfg, self.negocio, cliente["nombre"] or "", cliente["notas"] or "", historial)
        except Exception as e:  # noqa: BLE001 -- el cliente nunca debe quedarse sin respuesta
            log.error("Falló el cerebro: %s", e)
            d = cerebro.Decision("", None, False)
        if not d.respuesta:
            d = cerebro.Decision(MENSAJE_FALLA, None, False)
            self._anotar(f"Falla técnica con {cliente_id}: le dije que lo intente en un momento. "
                         f"Escribió «{' / '.join(textos)[:200]}»")
        if d.nota_cliente:
            self.memoria.actualizar_notas(cliente_id, str(d.nota_cliente))
        if d.registro and self.memoria.registrar(cliente_id, str(d.registro.get("tipo", "")),
                                                 str(d.registro["resumen"]), evento_id):
            self._anotar(f"Nuevo {d.registro.get('tipo', 'registro')} de {cliente_id}: {d.registro['resumen']}")
        if d.pasar_a_humano:
            self.memoria.pasar_a_humano(cliente_id)
            self._anotar(f"Pasar a humano: {cliente_id} dijo «{' / '.join(textos)[:200]}»")
        if reintento_de_falla:
            # El aviso de falla de la vez pasada nunca le llegó al cliente (su envío falló, por eso
            # se re-entregó el evento). Se quita y queda solo la respuesta de este intento: así en
            # las siguientes pláticas Claude no ve una disculpa que el cliente no recibió, y si
            # vuelve a fallar no se acumulan dos avisos iguales.
            self.memoria.quitar_de_evento(cliente_id, "agente", evento_id, _FALLAS)
        self.memoria.guardar(cliente_id, "agente", d.respuesta, evento_id)
        return d.respuesta

    def _anotar(self, aviso: str) -> None:
        """Deja el aviso para el dueño en datos/avisos.log (y en el log del servidor)."""
        log.warning(aviso)
        ruta = self.cfg.carpeta_datos / "avisos.log"
        try:
            # datos/ en 700 aunque la sesión tenga `umask 000` y la memoria esté en PostgreSQL
            # (con SQLite ya la cerraba memoria.py; con PG esta es la única que crea datos/).
            _carpeta_privada(ruta.parent)
            # 600: trae frases de clientes, solo tu usuario lo lee. O_NOFOLLOW: si alguien cambió
            # avisos.log por un symlink, no se escribe (ni se le cambian permisos) al destino.
            fd = os.open(ruta, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except OSError as e:
            log.error("No pude abrir %s: %s", ruta, e)  # el cliente igual recibe su respuesta
            return
        with open(fd, "a", encoding="utf-8") as f:
            if hasattr(os, "fchmod"):  # no existe en Windows (ahí los permisos no van con chmod)
                try:
                    os.fchmod(fd, 0o600)  # el modo de os.open solo aplica al crear: un 644 viejo se cierra aquí
                except OSError as e:
                    log.warning("No pude cerrar los permisos de %s: %s", ruta, e)
            f.write(aviso + "\n")


def _ids_por_texto(evento_id: str, cuantos: int) -> list[str]:
    """Un id por cada texto: «a,b,c» con 3 textos da a, b y c; si no cuadra, todos comparten el mismo."""
    partes = evento_id.split(",") if evento_id else []
    if len(partes) == cuantos and all(partes):
        return partes
    return [evento_id] * cuantos
