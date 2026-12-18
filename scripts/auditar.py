#!/usr/bin/env python3
"""Auditoría del repo antes de subirlo: python3 scripts/auditar.py

Revisa 6 cosas (sin red, solo librería estándar):
  1. Todo el Python compila.
  2. Cada variable que lee agente/config.py está explicada en .env.ejemplo.
  3. Ningún archivo que iría a git trae una llave: Anthropic, Zernio (sk_ + hex), Meta (EAA…
     y el App Secret de 32 hex), GitHub, whsec_, o cualquier valor con pinta de llave puesto
     en una variable *_KEY, *_SECRET o *_TOKEN.
  4. Lo mismo en TODO el historial de git (`git log -p --all`): una llave que se subió y luego
     se borró sigue ahí. También avisa si algún commit trajo un .env o un .envrc.
  5. .env y datos/ están ignorados por git.
  6. Cada `python3 -m agente <orden>` que menciona el README existe de verdad.

Nunca imprime una llave: solo dice de qué tipo es y dónde está.
Sale con código 1 si algo falla.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
IGNORAR = {".git", "datos", "__pycache__", ".claude"}

PATRONES_LLAVE = {
    "Anthropic": re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"),
    # Zernio: sk_ + 64 hex. Y si alguien pega solo la parte hex en ZERNIO_API_KEY, también.
    "Zernio": re.compile(r"\bsk_[0-9a-fA-F]{32,}\b"),
    "Zernio (ZERNIO_API_KEY)": re.compile(r"ZERNIO_API_KEY[\"']?\s*[:=]\s*[\"']?(?:sk_)?[0-9a-fA-F]{32,}\b"),
    "Meta": re.compile(r"\bEAA[A-Za-z0-9]{40,}\b"),
    # El App Secret de Meta son 32 caracteres hex.
    "Meta (META_APP_SECRET)": re.compile(r"META_APP_SECRET[\"']?\s*[:=]\s*[\"']?[0-9a-fA-F]{32}\b"),
    "GitHub": re.compile(r"\b(ghp|gho|github_pat)_[A-Za-z0-9_]{20,}\b"),
    "Webhook": re.compile(r"\bwhsec_[A-Za-z0-9+/=]{20,}\b"),
}

# CUALQUIER_COSA_KEY = valor, CLAVE_SECRET: "valor", api_token='valor'…
ASIGNACION = re.compile(r"""\b([A-Za-z][A-Za-z0-9_]*_(?:KEY|SECRET|TOKEN))["']?[ \t]*[:=][ \t]*["']?"""
                        r"""([^\s"'`#,;()\[\]{}<>&?]+)""", re.I)
LARGO_MINIMO = 16  # las llaves de verdad son largas; los valores de prueba del repo, cortos
# Valores de relleno que no son llaves (en minúsculas; basta con que el valor los contenga).
NO_SON_LLAVES = ("...", "xxxx", "****", "<", "tu-llave", "tu_llave", "tullave", "pon-aqui", "aqui",
                 "ejemplo", "example", "placeholder", "changeme", "cambiame", "prueba", "falsa",
                 "falso", "fake", "dummy", "redacted", "enmascarad")
REFERENCIAS = ("$", "os.", "cfg.", "self.", "env.", "config.", "process.env", "secrets.")


def parece_llave(valor: str) -> bool:
    """¿Este valor asignado a *_KEY/*_SECRET/*_TOKEN tiene pinta de llave de verdad?"""
    v = valor.strip().rstrip(".")
    bajo = v.lower()
    if len(v) < LARGO_MINIMO or v.startswith(REFERENCIAS):
        return False
    if any(p in bajo for p in NO_SON_LLAVES) or len(set(bajo)) <= 3:  # 0000…, abab…
        return False
    return bool(re.search(r"[0-9]", v) and re.search(r"[A-Za-z]", v))


def llaves_en(texto: str) -> list[str]:
    """Los tipos de llave que aparecen en `texto` (sin el valor: nunca se imprime)."""
    encontradas = [nombre for nombre, patron in PATRONES_LLAVE.items() if patron.search(texto)]
    for m in ASIGNACION.finditer(texto):
        if parece_llave(m.group(2)):
            tipo = f"valor en {m.group(1)}"
            if tipo not in encontradas:
                encontradas.append(tipo)
    return encontradas


def _git(raiz: Path, *args: str) -> str | None:
    """Salida de git, o None si no hay git o no es un repo."""
    try:
        return subprocess.run(["git", *args], cwd=raiz, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", check=True).stdout
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return None


def archivos_para_git(raiz: Path = RAIZ) -> list[Path]:
    """Lo que git subiría. Si no hay repo git todavía, todo menos lo ignorado a mano."""
    salida = _git(raiz, "ls-files", "--cached", "--others", "--exclude-standard")
    if salida is not None:
        return [raiz / l for l in salida.splitlines() if l]
    return [p for p in raiz.rglob("*") if p.is_file()
            and not (IGNORAR & set(p.relative_to(raiz).parts)) and p.name != ".env"]


def revisar_archivos(raiz: Path = RAIZ) -> list[str]:
    errores: list[str] = []
    for archivo in archivos_para_git(raiz):
        if archivo.name in (".env", ".envrc"):
            errores.append(f"{archivo.relative_to(raiz)} iría a git")
            continue
        if not archivo.is_file():
            continue
        try:
            texto = archivo.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for nombre in llaves_en(texto):
            errores.append(f"Posible llave de {nombre} en {archivo.relative_to(raiz)}")
    return errores


def revisar_historial(raiz: Path = RAIZ) -> list[str]:
    """Busca los mismos patrones en cada línea que algún commit agregó (todas las ramas)."""
    errores: list[str] = []
    salida = _git(raiz, "log", "-p", "--all", "--no-color", "--no-ext-diff", "--format=commit %H")
    if salida is None:
        return errores  # sin git o sin commits: no hay historial que revisar
    commit, archivo, vistos = "", "", set()
    for linea in salida.splitlines():
        if linea.startswith("commit "):
            commit = linea[7:19]
        elif linea.startswith("+++ "):
            archivo = linea[6:] if linea.startswith("+++ b/") else linea[4:]
        elif linea.startswith("+"):
            for nombre in llaves_en(linea[1:]):
                clave = (commit, archivo, nombre)
                if clave not in vistos:
                    vistos.add(clave)
                    errores.append(f"Posible llave de {nombre} en el historial de git "
                                   f"(commit {commit}, {archivo})")
    agregados = _git(raiz, "log", "--all", "--diff-filter=A", "--name-only", "--format=commit %H") or ""
    for linea in agregados.splitlines():
        if linea.startswith("commit "):
            commit = linea[7:19]
        elif linea and Path(linea).name in (".env", ".envrc"):
            errores.append(f"El commit {commit} subió {linea} al historial de git")
    return errores


def auditar(raiz: Path = RAIZ) -> list[str]:
    errores: list[str] = []

    for py in raiz.rglob("*.py"):
        if IGNORAR & set(py.relative_to(raiz).parts):
            continue
        try:
            compile(py.read_text(encoding="utf-8"), str(py), "exec")
        except SyntaxError as e:
            errores.append(f"No compila: {py.relative_to(raiz)} línea {e.lineno}: {e.msg}")

    usadas = set(re.findall(r'g\("([A-Z_]+)"', (raiz / "agente" / "config.py").read_text(encoding="utf-8")))
    documentadas = set(re.findall(r"^#?\s*([A-Z_]+)=", (raiz / ".env.ejemplo").read_text(encoding="utf-8"), re.M))
    for v in sorted(usadas - documentadas):
        errores.append(f"{v} se usa en config.py pero no está en .env.ejemplo")

    errores += revisar_archivos(raiz)
    errores += revisar_historial(raiz)

    ignorado = (raiz / ".gitignore").read_text(encoding="utf-8").split()
    for debe in (".env", "datos/"):
        if debe not in ignorado:
            errores.append(f"{debe} no está en .gitignore")

    ayuda = (raiz / "agente" / "__main__.py").read_text(encoding="utf-8")
    for orden in sorted(set(re.findall(r"python3 -m agente (?:--negocio \S+ )?([a-z]+)",
                                       (raiz / "README.md").read_text(encoding="utf-8")))):
        if f'orden == "{orden}"' not in ayuda:
            errores.append(f"El README menciona `python3 -m agente {orden}` y no existe")
    return errores


if __name__ == "__main__":
    errores = auditar()
    for e in errores:
        print("✗", e)
    print("✓ Auditoría sin problemas" if not errores else f"\n{len(errores)} problema(s)")
    sys.exit(1 if errores else 0)
