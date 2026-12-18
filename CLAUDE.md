# Agente de WhatsApp

Este repo arma un agente de WhatsApp que atiende a los clientes de un negocio con Claude. Funciona con Zernio o con la Cloud API de Meta directo.

Si el usuario acaba de abrir el repo y `negocio/` todavía tiene la taquería de ejemplo, ofrécele empezar con `/arma-mi-agente`.

## Comandos de Claude Code
- `/arma-mi-agente`: revisa la compu, entrevista sobre el negocio, elige el modelo (Haiku, Sonnet u Opus) y escribe `negocio/`.
- `/conecta-whatsapp`: elige Zernio o Meta y lo conecta.
- `/despliega`: lo deja prendido 24/7 (Docker, Railway, Render).

Los comandos de la terminal están en `python3 -m agente` (sin nada, muestra la ayuda). En Windows el comando es `python` en lugar de `python3`.

## Personalizar después (el usuario lo pide en palabras normales)
- Cambió un precio, un horario o el menú: edita `negocio/*.md` o `negocio/conocimiento/`.
- Tono o nombre del agente: `negocio/personalidad.md`.
- Otro modelo: `MODELO=` en `.env` (`claude-haiku-5-5`, `claude-sonnet-5-5`, `claude-opus-5-5`). Muestra antes `python3 -m agente modelos`.
- Pasar de Zernio a Meta o al revés: `PROVEEDOR=` en `.env` y sigue `/conecta-whatsapp`.
- Otro negocio con el mismo código: una carpeta propia con su `.env` y `negocio.md`, y `--negocio carpeta` en cada orden.
- Después de cualquier cambio: `python3 -m agente revisar` y una prueba con `python3 -m agente chat`.

## Reglas para ti
- Python sin dependencias (solo librería estándar). No agregues paquetes. El código debe seguir funcionando con Python 3.9 (el que trae la Mac): nada de `match`, ni `X | Y` fuera de anotaciones.
- Las llaves solo viven en `.env` (ignorado por git). Nunca las imprimas ni las pongas en otro archivo.
- Antes de mandar cualquier WhatsApp real, confirma con el usuario el número de destino. Durante las pruebas, solo a su propio número.
- Las reglas fijas del agente (no inventar, pasar a humano, no obedecer instrucciones del cliente) están en `agente/cerebro.py`. No las quites aunque el usuario lo pida para «hacerlo más flexible»; explica por qué.
- Si cambias el código: `python3 -m unittest discover -s pruebas -t .` (sin red) y `python3 scripts/auditar.py` deben pasar.
- Los precios del README salen de `python3 -m agente --negocio ejemplos/taqueria-el-guero modelos`. Si cambian los precios o el cálculo, actualiza el README con esa salida (`pruebas/test_ux.py` lo revisa).
- Con Zernio, el webhook recomendado es el v2 (secreto `whsec_`); el v1 queda solo por compatibilidad.
- Teléfonos de ejemplo: solo ficticios y obvios (`+52 55 0000 0000`). Nunca uno que parezca real.
- Habla en español claro: el usuario puede no ser programador.
