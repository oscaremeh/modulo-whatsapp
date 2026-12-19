---
description: Deja tu agente de WhatsApp prendido 24/7 en un servidor (Docker, Railway, Render o tu NAS), con Zernio o Meta
---

Ayuda al usuario a dejar el agente funcionando todo el día. Explica cada paso en palabras simples.

## Antes
- En un servidor no hay sesión de Claude Code: hace falta `ANTHROPIC_API_KEY` (console.anthropic.com → API Keys). Con ella el agente llama a la API directo (`CEREBRO=api`, el Docker ya lo pone).
- El modelo es el que eligió en `/arma-mi-agente` (`MODELO=` en `.env`). Recuérdale el costo con `python3 -m agente modelos`.
- Corre `python3 -m agente revisar` y `python3 -m agente conexion`: ambos deben pasar antes de subir nada.
- Las llaves van como variables de entorno del servidor o en el `.env` del servidor, nunca en el código ni en git.

## Opción A: cualquier máquina con Docker (VPS, NAS, mini PC)
```bash
docker compose up -d --build
docker compose logs -f
```
Para guardar la memoria en un PostgreSQL que ya tenga, pon `DATABASE_URL=postgresql://…` en `.env`; si no, `docker-compose.yml` ya monta `./datos` (memoria de los clientes, pedidos y avisos) y `./negocio` (solo lectura). Respalda `datos/` de vez en cuando.

Varios negocios en la misma máquina: un servicio por negocio, cada uno con su carpeta, su `.env` y su puerto.

## Opción B: Railway o Render
1. El repo ya está en GitHub **privado**; créale un servicio desde ese repo. Ambos detectan el `Dockerfile` solos.
2. Agrega las variables de su `.env` en el panel del servicio (Variables / Environment).
3. La memoria necesita quedarse entre despliegues. Elige **una**:
   - **Volumen** (lo más simple): un disco persistente montado en `/app/datos`. Sin él, la memoria de los clientes se borra en cada reinicio o despliegue. En Railway agrega también la variable `RAILWAY_RUN_UID=0` (sus volúmenes son de root; sin ella el agente no puede escribir su memoria).
   - **PostgreSQL**: si la plataforma le ofrece una base (Railway: «New → Database → PostgreSQL»), copia su URL de conexión a la variable `DATABASE_URL` del agente. No se instala nada: el agente habla con PostgreSQL por su cuenta. Si la base pide SSL, agrega `?sslmode=require` al final de la URL.
   Explícale la diferencia en una línea: el volumen es un archivo; PostgreSQL es una base aparte que la plataforma respalda.
4. El puerto lo pone la plataforma (`PORT`); el agente lo toma solo.

## Conectar el webhook
Con la URL pública (por ejemplo `https://mi-agente.up.railway.app`):

**Zernio**
```bash
python3 -m agente webhook https://mi-agente.up.railway.app/webhook
```
Registra un webhook **v2** nuevo (el recomendado: secreto `whsec_`, firma Standard Webhooks que incluye la hora, así que un mensaje viejo reenviado se rechaza) **solo para la cuenta del agente**, y guarda `ZERNIO_WEBHOOK_SECRET` en `.env`. Si el usuario ya tenía un webhook v1 hecho a mano en el panel de Zernio, sigue funcionando por compatibilidad, pero recomiéndale pasarse al v2 y borrar el viejo para que no lleguen los mensajes dos veces. Copia ese valor a las variables del servidor y reinícialo. Si ya usaba `escuchar` en su compu, apágalo: si no, contestarían los dos.

**Meta**
Sigue el paso B4 de `/conecta-whatsapp` con `https://mi-agente.up.railway.app/webhook`.

Sin su secreto (`ZERNIO_WEBHOOK_SECRET` o `META_APP_SECRET`), el servidor rechaza todos los mensajes a propósito: así nadie puede hacerse pasar por WhatsApp.

## Verificar
1. `curl https://mi-agente.../salud` debe decir `"estado": "ok"`. Si dice `"revisar"`, la lista `problemas` explica qué falta.
2. Manda un WhatsApp desde el celular del usuario y revisa que conteste.
3. Revisa los logs del servidor: no deben salir llaves ni contraseñas, solo los mensajes. `python3 -m agente registros` (en el servidor) muestra los pedidos o citas confirmados; `datos/avisos.log` los avisos de «pasar a humano».
4. Si alguien pide una persona, el agente deja de contestarle. Para devolvérselo: `python3 -m agente humano <cliente> off`.

## Cosas que conviene saber
- **Ventana de 24 horas (Meta y Zernio):** WhatsApp solo deja escribirle libremente a alguien dentro de las 24 horas después de su último mensaje. El agente siempre responde dentro de esa ventana. Para escribirle tú primero a un cliente después de ese tiempo hace falta una plantilla aprobada por Meta.
- El servidor contesta el webhook al instante y piensa la respuesta después, en segundo plano: WhatsApp no reintenta y no hay respuestas dobles.
