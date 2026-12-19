FROM python:3.12-slim
WORKDIR /app
# Un usuario sin privilegios: si alguien encontrara un hueco en el agente, no sería root.
# /app/datos (la memoria) es suya; el código y el negocio son de root y él solo los lee.
RUN useradd --system --uid 10001 --home-dir /app --shell /usr/sbin/nologin agente \
    && mkdir -p /app/datos && chown agente:agente /app/datos && chmod 700 /app/datos
# Sin dependencias: solo el código y la info del negocio. Las llaves llegan como variables de entorno.
COPY agente/ agente/
COPY negocio/ negocio/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 CEREBRO=api PUERTO=8080
USER agente
# La memoria de los clientes vive en /app/datos: móntale un volumen o se borra en cada despliegue.
# (Sin la instrucción VOLUME: Railway rechaza los Dockerfile que la traen.)
EXPOSE 8080
# Sano solo si /salud contesta 200 con "estado": "ok". Con "revisar" (falta una llave, la firma, la conexión,
# o la memoria/PostgreSQL no responde) contesta 503: se lee el porqué del cuerpo y sale unhealthy.
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s CMD ["python3", "-c", "import json,os,sys,urllib.error,urllib.request\nu='http://127.0.0.1:'+(os.environ.get('PORT') or os.environ.get('PUERTO','8080'))+'/salud'\ntry: r=json.load(urllib.request.urlopen(u, timeout=4))\nexcept urllib.error.HTTPError as e: r=json.load(e)\nprint(r.get('estado'), r.get('problemas') or ''); sys.exit(0 if r.get('estado') == 'ok' else 1)"]
# Forma shell para que Railway/Render puedan pasar su $PORT
CMD ["sh", "-c", "PUERTO=${PORT:-$PUERTO} exec python3 -m agente servidor"]
