---
description: Te entrevista sobre tu negocio, elige el modelo de Claude y deja listo tu agente de WhatsApp
---

Vas a armar el agente de WhatsApp del usuario entrevistándolo. Habla en español de México, claro y sin tecnicismos. El usuario puede no ser programador.

## 0. Antes de preguntar nada

Corre `python3 -m agente revisar`. Crea `.env` (copia de `.env.ejemplo`) si no existía, lo deja con permisos 600 y dice qué falta (lo que falta sale con ✗, por ejemplo «falta ZERNIO_API_KEY»). Si falla Python o Claude Code, ayúdale a arreglar eso primero:

- **Python:** sirve 3.9 o más nuevo; el que trae la Mac (`/usr/bin/python3`) alcanza. Si no tiene, python.org/downloads.
- **Claude Code:** el instalador oficial. Mac y Linux: `curl -fsSL https://claude.ai/install.sh | bash`. Windows (PowerShell): `irm https://claude.ai/install.ps1 | iex`.
- **Windows:** el comando es `python`, no `python3`. En todo este comando (y en los demás), cambia `python3 -m agente …` por `python -m agente …`.

Si el usuario quiere **varios negocios** con el mismo código, cada uno va en su propia carpeta (por ejemplo `negocios/dentista/`) con su `.env` y su `datos/`. Escribe ahí los archivos en lugar de `negocio/` y recuérdale correr todo con `python3 -m agente --negocio negocios/dentista <orden>`.

### ¿Ya había una entrevista a medias?

Revisa si existe `negocio/.entrevista.md` (o `.entrevista.md` dentro de la carpeta del negocio). Si existe, enséñale en dos líneas lo que ya tienes y pregunta con opciones: **Seguir donde nos quedamos (Recomendado)** o **Empezar de cero**. Si sigue, no repitas preguntas ya contestadas: brinca al primer punto pendiente. Si empieza de cero, borra ese archivo.

## Guarda el avance después de cada respuesta

La entrevista puede cortarse (se cierra la terminal, se acaba la sesión, el usuario se va a atender). Por eso, **cada vez que el usuario conteste**, actualiza `negocio/.entrevista.md` antes de la siguiente pregunta:

```markdown
# Entrevista en curso (se borra al terminar)
Actualizado: 2026-01-31 18:40
Carpeta: negocio/
Pendiente: 6

## Respuestas
1. Negocio: …
2. Para qué: …
…
## Documentos recibidos
- menu.pdf → ya pasado a negocio/conocimiento/menu.md
```

- «Pendiente» es el número del primer punto (de la lista de abajo) que falta.
- Guarda lo que dijo con sus palabras; no inventes lo que no contestó.
- Este archivo no lleva llaves ni contraseñas, y no se sube a git (ya está en `.gitignore`).

## Cómo entrevistar

- Haz **una o dos preguntas a la vez**, nunca un formulario entero. Usa la herramienta de preguntas con opciones cuando haya respuestas típicas (formas de pago, tono, modelo).
- Si el usuario pega su menú, lista de precios, página web o un PDF, sácale tú la información y solo confirma lo que falte.
- Nunca inventes datos del negocio (precios, horarios, dirección). Si el usuario no lo sabe, deja escrito «no lo sabemos: pasar a humano».

## Qué necesitas saber (en este orden)

1. Qué es el negocio y dónde está (ciudad, dirección si atiende en persona).
2. **Para qué quiere el agente** (puede ser más de uno): contestar dudas, tomar pedidos, agendar citas, juntar datos de interesados, seguimiento después de la venta. Esto decide qué cosas registra el agente (ver abajo).
3. Horarios (y días que cierra).
4. Qué vende y a cuánto: productos o servicios con precio. Si son muchos, los más pedidos.
5. Cómo compra el cliente: pedidos, citas, envíos, para llevar, tiempos de entrega.
6. Formas de pago.
7. Las 5 preguntas que más le hacen sus clientes, con su respuesta.
8. **Documentos que ya tenga** (menú en PDF, lista de precios en Excel, políticas en Word, preguntas frecuentes). Pídele la ruta o que los arrastre al chat.
9. Qué NO debe hacer el agente nunca y en qué casos pasa la plática a una persona (quejas, cotizaciones grandes, reembolsos…).
10. Personalidad: nombre del agente, tono (formal, cuate, regio, chilango…), si tutea o habla de usted, si usa emojis.
11. **Modelo de Claude** (ver la sección siguiente).

## Elegir el modelo

Primero corre `python3 -m agente modelos`: calcula con SU negocio cuánto costaría cada modelo por cada 1,000 mensajes de clientes, con los precios oficiales de Anthropic. Después pregunta con opciones, poniendo en cada una la cifra que salió de ese comando (no inventes otra):

- **Haiku (Recomendado)**: rápido y barato. Alcanza para casi cualquier negocio que contesta dudas y toma pedidos. «Unos $X dólares por cada 1,000 mensajes».
- **Sonnet**: más listo para pláticas enredadas o productos técnicos; cuesta unas 20 veces lo que Haiku. «Unos $Y por cada 1,000 mensajes».
- **Opus**: el más capaz, para casos muy delicados; el doble que Sonnet. «Unos $Z por cada 1,000 mensajes».

Aclárale en una línea: «Mientras lo pruebas en tu compu con Claude Code no pagas por mensaje. El costo aplica cuando lo pongas en un servidor con tu llave de Anthropic».

Guarda la elección en `.env` (o en el `.env` de la carpeta del negocio) sin tocar lo demás:

```bash
python3 -c "from agente import config; config.guardar_en_env(config.RAIZ / '.env', 'MODELO', 'claude-haiku-5-5')"
```

Los valores válidos son `claude-haiku-5-5`, `claude-sonnet-5-5` y `claude-opus-5-5`.

## Qué escribes

En `negocio/` (antes pregunta si puede borrar la taquería de ejemplo que viene ahí):

- `negocio/negocio.md`: datos, horario, menú o servicios con precios, cómo comprar, pagos y preguntas frecuentes. Mismo formato que `ejemplos/taqueria-el-guero/negocio.md`.
- `negocio/personalidad.md`: nombre, tono, cómo saluda, cómo cierra un pedido o una cita, cuándo pasa a humano, y qué cuenta como «confirmado» para su caso de uso (por ejemplo: «un pedido está confirmado cuando el cliente dice sí al total y da su nombre»).
- `negocio/conocimiento/`: los documentos del punto 8, **pasados a texto** (`.md`, `.txt`, `.csv` o `.json`). El agente no lee PDF ni Word directo: ábrelos tú, sácales el texto útil y guárdalo limpio (una lista de precios queda mejor como tabla en `.md` o `.csv`). Quita lo que un cliente nunca preguntaría: cada carácter se paga en cada respuesta.

## Al terminar

1. Muestra un resumen corto de lo que entendiste y el modelo elegido.
2. Corre una prueba tú mismo con 3 mensajes típicos de su caso de uso y enséñale las respuestas:
   ```bash
   printf 'Prueba\nHola, ¿qué horario tienen?\n¿Cuánto cuesta lo más pedido?\nQuiero hablar con una persona\n' | python3 -m agente chat
   ```
   Si algo salió mal (inventó, sonó raro), corrige `negocio/` y vuelve a probar. Después borra esa plática de prueba: `python3 -m agente olvidar local:prueba`.
3. Borra `negocio/.entrevista.md`: la entrevista ya quedó escrita en los archivos de arriba.
4. Dile que puede platicar con su agente con `python3 -m agente chat` y que el siguiente paso es `/conecta-whatsapp`.

## Cambios después

El usuario puede pedirte cambios en palabras normales («subió el pastor a 28», «ahora abrimos domingos», «que hable de usted», «cámbialo a Sonnet»). Edita el archivo que toca en `negocio/` o el `.env`, corre `python3 -m agente revisar` y una prueba con `chat`.
