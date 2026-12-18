"""Pruebas de la experiencia de uso: lo que ve una persona que no programa.

    python3 -m unittest pruebas.test_ux

- `revisar` cierra un .env abierto (644 → 600).
- Sus mensajes no se leen al revés (nada de «✗ ZERNIO_API_KEY puesta»).
- El README dice la verdad: URL del repo, instalador oficial de Claude Code y precios
  iguales a los que calcula `modelos` (tabla_modelos).
- La auditoría del repo pasa.

Sin red y compatibles con Python 3.9.
"""
from __future__ import annotations

import collections
import contextlib
import dataclasses
import io
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from pruebas.test_agente import Prueba

from agente import config
from agente.revisar import revisar, tabla_modelos

RAIZ = config.RAIZ
README = (RAIZ / "README.md").read_text(encoding="utf-8")
COMANDOS = {p.name: p.read_text(encoding="utf-8") for p in (RAIZ / ".claude" / "commands").glob("*.md")}
TAQUERIA = RAIZ / "ejemplos" / "taqueria-el-guero"


def correr_revisar(cfg: config.Config) -> str:
    salida = io.StringIO()
    with contextlib.redirect_stdout(salida):
        revisar(cfg)
    return salida.getvalue()


def cfg_en(carpeta: Path, **cambios) -> config.Config:
    """Config de un negocio en `carpeta`, sin depender de lo que tenga el .env real."""
    base = config.cargar(carpeta)
    valores = dict(carpeta_negocio=TAQUERIA, archivo_env=carpeta / ".env", cerebro="claude-code",
                   modelo=config.MODELO_POR_OMISION)
    valores.update(cambios)
    return dataclasses.replace(base, **valores)


class Revisar(Prueba):
    @unittest.skipIf(os.name == "nt", "En Windows los permisos no van con chmod")
    def test_env_644_queda_en_600(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / ".env"
            env.write_text("PROVEEDOR=zernio\n", encoding="utf-8")
            env.chmod(0o644)
            salida = correr_revisar(cfg_en(Path(tmp)))
            self.assertEqual(stat.S_IMODE(env.stat().st_mode), 0o600)
            self.assertIn("644", salida)
            self.assertIn("600", salida)
            # Una segunda vez ya no hay nada que cerrar ni que avisar.
            self.assertNotIn("Cerré los permisos de .env", correr_revisar(cfg_en(Path(tmp))))

    @unittest.skipIf(os.name == "nt", "En Windows los permisos no van con chmod")
    def test_avisos_log_644_queda_en_600(self):
        with tempfile.TemporaryDirectory() as tmp:
            datos = Path(tmp) / "datos"
            datos.mkdir()
            avisos = datos / "avisos.log"
            avisos.write_text("aviso viejo\n", encoding="utf-8")
            avisos.chmod(0o644)
            salida = correr_revisar(cfg_en(Path(tmp), carpeta_datos=datos))
            self.assertEqual(stat.S_IMODE(avisos.stat().st_mode), 0o600)
            self.assertIn("avisos.log", salida)
            self.assertIn("644", salida)

    @unittest.skipIf(os.name == "nt", "En Windows los permisos no van con chmod")
    def test_revisar_con_negocio_crea_su_env_en_600(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / ".env"
            salida = correr_revisar(cfg_en(Path(tmp)))
            self.assertTrue(env.is_file())
            self.assertEqual(stat.S_IMODE(env.stat().st_mode), 0o600)
            self.assertEqual(env.read_text(encoding="utf-8"),
                             (RAIZ / ".env.ejemplo").read_text(encoding="utf-8"))
            self.assertIn("Creé", salida)
            self.assertNotIn("falta el archivo", salida)

    @unittest.skipIf(os.name == "nt", "En Windows los permisos no van con chmod")
    def test_python_m_agente_negocio_revisar_crea_el_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            negocio = Path(tmp) / "mi-negocio"
            negocio.mkdir()
            (negocio / "negocio.md").write_text("# Mi negocio\nAbrimos de 9 a 5.\n", encoding="utf-8")
            r = subprocess.run([sys.executable, "-m", "agente", "--negocio", str(negocio), "revisar"],
                               capture_output=True, text=True, timeout=60, cwd=RAIZ,
                               env={"PATH": os.environ.get("PATH", ""), "HOME": tmp})
            env = negocio / ".env"
            self.assertTrue(env.is_file(), r.stdout + r.stderr)
            self.assertEqual(stat.S_IMODE(env.stat().st_mode), 0o600)
            self.assertNotIn("falta el archivo", r.stdout)
            self.assertNotIn("Traceback", r.stderr)

    def test_env_vacio_del_negocio_no_esconde_el_de_la_raiz(self):
        with tempfile.TemporaryDirectory() as raiz, tempfile.TemporaryDirectory() as negocio, \
                unittest.mock.patch.object(config, "RAIZ", Path(raiz)), \
                unittest.mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True):
            (Path(raiz) / ".env").write_text("ZERNIO_ACCOUNT_ID=cuenta-raiz\nMODELO=claude-opus-5-5\n")
            (Path(negocio) / ".env").write_text("ZERNIO_ACCOUNT_ID=\nMODELO=claude-sonnet-5-5\n")
            cfg = config.cargar(negocio)
        self.assertEqual(cfg.zernio_account_id, "cuenta-raiz")  # vacío en el negocio: no borra
        self.assertEqual(cfg.modelo, "claude-sonnet-5-5")       # con valor en el negocio: gana

    @unittest.skipIf(os.name == "nt", "En Windows los permisos no van con chmod")
    def test_cerrar_permisos(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / ".env"
            env.write_text("X=1\n", encoding="utf-8")
            env.chmod(0o600)
            self.assertEqual(config.cerrar_permisos(env), "")
            env.chmod(0o640)
            self.assertEqual(config.cerrar_permisos(env), "640")
            self.assertEqual(stat.S_IMODE(env.stat().st_mode), 0o600)
            self.assertEqual(config.cerrar_permisos(Path(tmp) / "no-existe"), "")

    def _sin_frases_al_reves(self, salida: str) -> None:
        for linea in salida.splitlines():
            if "✗" in linea:
                self.assertNotRegex(linea, r"puest[ao]|instalado", f"Se lee al revés: {linea!r}")

    def test_zernio_sin_llaves(self):
        with tempfile.TemporaryDirectory() as tmp:
            salida = correr_revisar(cfg_en(Path(tmp), proveedor="zernio", zernio_api_key="",
                                           zernio_account_id="", zernio_webhook_secret=""))
        self.assertIn("✗ falta ZERNIO_API_KEY", salida)
        self.assertIn("✗ falta ZERNIO_ACCOUNT_ID", salida)
        self._sin_frases_al_reves(salida)

    def test_zernio_con_llaves(self):
        with tempfile.TemporaryDirectory() as tmp:
            salida = correr_revisar(cfg_en(Path(tmp), proveedor="zernio", zernio_api_key="llave-de-prueba",
                                           zernio_account_id="cuenta-de-prueba", zernio_webhook_secret=""))
        self.assertIn("✓ ZERNIO_API_KEY", salida)
        self.assertIn("✓ ZERNIO_ACCOUNT_ID", salida)
        self.assertNotIn("falta ZERNIO", salida)
        self.assertNotIn("llave-de-prueba", salida)  # la llave nunca se imprime

    def test_meta_y_api_sin_llaves(self):
        with tempfile.TemporaryDirectory() as tmp:
            salida = correr_revisar(cfg_en(Path(tmp), proveedor="meta", cerebro="api", anthropic_api_key="",
                                           meta_access_token="", meta_phone_number_id="",
                                           meta_app_secret="", meta_verify_token=""))
        for clave in ("ANTHROPIC_API_KEY", "META_ACCESS_TOKEN", "META_PHONE_NUMBER_ID",
                      "META_APP_SECRET", "META_VERIFY_TOKEN"):
            self.assertIn(f"✗ falta {clave}", salida)
        self._sin_frases_al_reves(salida)

    def test_sin_claude_code_sugiere_instalador_oficial(self):
        with tempfile.TemporaryDirectory() as tmp, \
                unittest.mock.patch("agente.revisar.shutil.which", return_value=None):
            salida = correr_revisar(cfg_en(Path(tmp)))
        self.assertIn("✗ falta Claude Code", salida)
        self.assertRegex(salida, r"claude\.ai/install\.(sh|ps1)")
        self.assertNotIn("npm", salida)
        self._sin_frases_al_reves(salida)

    def test_python_39_alcanza(self):
        # El Python que trae la Mac (3.9) debe pasar la revisión.
        Version = collections.namedtuple("Version", "major minor micro releaselevel serial")
        with tempfile.TemporaryDirectory() as tmp, \
                unittest.mock.patch.object(sys, "version_info", Version(3, 9, 6, "final", 0)):
            salida = correr_revisar(cfg_en(Path(tmp)))
        self.assertIn("✓ Python 3.9", salida)
        self.assertNotIn("✗ Python", salida)


class Readme(Prueba):
    def test_url_del_repo(self):
        for viejo in ("oscarm" + "m91", "oscar" + "m91"):  # partido para que un grep del repo no lo encuentre
            self.assertNotIn(viejo, README)
        self.assertIn("git clone https://github.com/oscaremeh/modulo-whatsapp", README)

    def test_instalador_oficial_de_claude_code(self):
        for nombre, texto in [("README.md", README)] + list(COMANDOS.items()):
            self.assertNotIn("npm install -g @anthropic-ai/claude-code", texto, nombre)
        self.assertIn("curl -fsSL https://claude.ai/install.sh | bash", README)
        self.assertIn("irm https://claude.ai/install.ps1 | iex", README)

    def test_python_minimo(self):
        self.assertNotIn("3.10", README)
        self.assertIn("Python 3.9 o más nuevo", README)

    def test_precios_salen_de_modelos(self):
        cfg = dataclasses.replace(config.cargar(), carpeta_negocio=TAQUERIA)
        tabla = tabla_modelos(cfg)
        costos = re.findall(r"~\$([\d,]+\.\d\d) USD", tabla)
        self.assertEqual(len(costos), len(config.MODELOS))
        permitidas = set(costos)
        for _, entrada, salida in config.MODELOS.values():
            for precio in (entrada, salida):
                permitidas.add(f"{precio:.2f}")
                if precio == int(precio):
                    permitidas.add(str(int(precio)))
        en_readme = re.findall(r"\$(\d[\d,]*(?:\.\d+)?)", README)
        self.assertTrue(en_readme)
        for cifra in en_readme:
            self.assertIn(cifra, permitidas, f"${cifra} en el README no sale de `modelos`")
        for costo in costos:  # y los tres costos de la taquería sí aparecen
            self.assertIn(f"${costo}", README)

    def test_telefonos_de_ejemplo_ficticios(self):
        patron = re.compile(r"\+52[\s\d]{8,}")
        for nombre, texto in [("README.md", README)] + list(COMANDOS.items()):
            for numero in patron.findall(texto):
                digitos = re.sub(r"\D", "", numero)[2:]
                self.assertRegex(digitos, r"^(55|1)?0+$", f"{nombre}: {numero.strip()} parece real")


class Auditoria(Prueba):
    def test_auditar_pasa(self):
        r = subprocess.run([sys.executable, str(RAIZ / "scripts" / "auditar.py")],
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
