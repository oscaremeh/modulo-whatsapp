---
description: Conecta tu agente a WhatsApp, con Zernio (fácil, número de prueba gratis) o directo con Meta
---

Conecta el agente del usuario a WhatsApp. Habla claro, sin tecnicismos.

Reglas para todo este comando:
- Las llaves solo van en `.env` (o en el `.env` de la carpeta del negocio si usa `--negocio`). Nunca las escribas en el chat, en el código ni en otro archivo. Si el usuario pega una en el chat, guárdala en `.env` y no la repitas.
- Antes de mandar cualquier WhatsApp, confirma el número de destino. Durante las pruebas, solo al celular del propio usuario.

## 1. Elegir el camino

Pregunta con opciones:

| | Zernio (Recomendado para empezar) | Meta directo |
|---|---|---|
| Para probar | Número de prueba gratis en 5 minutos | Número de prueba de Meta, tras crear una app |
| Trámite | Cuenta en zernio.com | Cuenta de Meta Business + app de desarrollador |
| Necesita URL pública para probar | No (`escuchar` revisa la bandeja) | Sí (Meta solo avisa por webhook) |
| Costo extra | El plan de Zernio | Solo lo que cobra Meta por conversación |

Guarda la elección: `PROVEEDOR=zernio` o `PROVEEDOR=meta` en `.env` (usa `config.guardar_en_env` como en `/arma-mi-agente`).

---

## Camino A: Zernio

### A1. Llave
Si `.env` no tiene `ZERNIO_API_KEY`: «Crea una cuenta en zernio.com, ve a Settings → API Keys, crea una y pégala en `.env` así: `ZERNIO_API_KEY=...`».

### A2. Número
Corre `python3 -m agente numeros`.
- **Para probar:** el número de prueba (`sandbox`). Gratis, sin trámite con Meta. Límites que publica Zernio: sirve para **un solo teléfono a la vez**, la activación **dura 7 días** (después se vuelve a activar con el paso A3) y hasta 50 mensajes al día. Díselo al usuario antes de activarlo.
- **Para clientes reales:** conecta tu número en el panel de Zernio (WhatsApp → Connect). Requiere WhatsApp Business de Meta.

Guarda el `accountId` en `.env` como `ZERNIO_ACCOUNT_ID=...`.

### A3. Activar el número de prueba
Pide el celular **del usuario** con lada internacional, sin espacios (el formato es como `+525500000000`, que es un ejemplo inventado: usa el suyo) y confirma antes, porque le llega un WhatsApp:

```bash
python3 -m agente sandbox +52TU_NUMERO
```

Que conteste ese WhatsApp con cualquier cosa. Luego abre la plática (le llega otro de bienvenida):

```bash
python3 -m agente abrir +52TU_NUMERO
```

### A4. Encenderlo
```bash
python3 -m agente conexion    # comprueba la llave
python3 -m agente escuchar    # revisa la bandeja cada 4 s y contesta
```
Pídele que escriba desde su celular al número de prueba y verifiquen juntos que llega la respuesta.

Para producción (24/7 con webhook en vez de revisar la bandeja), sigue con `/despliega`. Ahí se registra un webhook **v2** de Zernio con `python3 -m agente webhook <url>`: es el recomendado (secreto `whsec_`, firma Standard Webhooks con la hora de envío). Un webhook v1 creado a mano en el panel de Zernio también funciona, pero solo por compatibilidad: Zernio marca su API v1 como «legacy» hasta el 7 de marzo de 2027.

---

## Camino B: Meta Cloud API directo

Meta no tiene modo «revisar la bandeja»: avisa cada mensaje a una URL pública. Así que el agente corre como servidor (`python3 -m agente servidor`) y necesita una URL `https://` que llegue a él.

### B1. Crear la app en Meta
Guíalo paso a paso (los nombres de los menús pueden variar un poco):
1. Entra a developers.facebook.com → **Mis apps** → **Crear app** → tipo **Empresa (Business)**. Elige o crea su portafolio de Meta Business.
2. En la app, agrega el producto **WhatsApp** → **Configuración de la API**. Meta le da un **número de prueba** y deja agregar hasta 5 teléfonos destinatarios: agrega **su propio celular** y confirma el código que le llega.
3. En esa misma pantalla copia el **Phone number ID** (identificador del número; NO es el teléfono).

### B2. Las 4 llaves (todas en `.env`)
- `META_PHONE_NUMBER_ID`: el del paso anterior.
- `META_ACCESS_TOKEN`: el token temporal de esa pantalla sirve para probar, pero vence en 24 horas. Para dejarlo fijo: **Configuración del negocio → Usuarios del sistema → Agregar** (rol admin), asígnale la app y genera un token con los permisos `whatsapp_business_messaging` y `whatsapp_business_management`.
- `META_APP_SECRET`: en la app, **Configuración de la app → Básica → Clave secreta de la app**. Con ella el agente comprueba que cada mensaje de verdad lo mandó Meta.
- `META_VERIFY_TOKEN`: una contraseña que inventan ustedes. Genérala así y guárdala en `.env`:
  ```bash
  python3 -c "import secrets; print(secrets.token_urlsafe(24))"
  ```

Comprueba con `python3 -m agente conexion`: debe decir «Meta conectado» y «firma de Meta activada».

### B3. URL pública
- **Para probar en su compu:** un túnel que dé `https://`, por ejemplo `cloudflared tunnel --url http://localhost:8080` o `ngrok http 8080`. Arranca el agente en otra terminal: `python3 -m agente servidor`.
- **Para producción:** sigue `/despliega` y usa la URL del servidor.

### B4. Registrar el webhook en Meta
En la app: **WhatsApp → Configuración → Webhook → Editar**:
- **URL de devolución de llamada:** `https://SU-URL/webhook`
- **Token de verificación:** el mismo `META_VERIFY_TOKEN`.
- Guarda: Meta hace una llamada de verificación y el agente responde solo. Si falla, revisen que el servidor esté corriendo y que el token sea idéntico.
- Después, en **Campos del webhook**, suscribe **messages**.

### B5. Probar
1. `curl https://SU-URL/salud` debe dar `"estado": "ok"`.
2. Que escriba desde su celular al número de prueba de Meta. La respuesta llega en segundos.

Ojo: con Meta, el negocio solo puede escribir libremente dentro de las **24 horas** después del último mensaje del cliente. El agente siempre contesta dentro de esa ventana, así que no hace falta plantilla.

---

## Cambiar de proveedor después
Solo cambia `PROVEEDOR=` en `.env`, llena las llaves del otro camino y corre `python3 -m agente conexion`. La memoria de los clientes no se pierde, pero los clientes de Meta y de Zernio cuentan como distintos (cada proveedor los identifica a su manera).
