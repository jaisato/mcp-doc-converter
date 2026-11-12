"""Los ajustes que documenta .env.example llegan a los contenedores de docker-compose.yml."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]

# Lo que cada servicio recibe sin valor: llega si esta definido en el entorno o en .env y, si
# no, no llega (ni vacio) y manda el valor por defecto del codigo.
PASSED = {
    "mcp-server": {
        "MAX_TEXT_CHARS",
        "MARKDOWN_TIMEOUT_SECONDS",
        "MARKDOWN_MAX_WORKERS",
        "MARKDOWN_MAX_HTML_CHARS",
        "PDF_TIMEOUT_SECONDS",
    },
    # La API no convierte: valida la subida y el mismo tope de texto que el servidor MCP.
    "api": {"MAX_UPLOAD_MB", "MAX_TEXT_CHARS"},
}
# Documentadas en .env.example que no se pasan, con su motivo.
NOT_PASSED = {
    "MCP_SERVER_URL": "la fija Compose: dentro de su red el servidor MCP es http://mcp-server:8001",
    "OUTPUT_DIR": "la fija Compose: es donde monta ./outputs en los dos contenedores",
    "API_HOST": "no la lee la aplicacion: el host va en el comando de uvicorn",
    "API_PORT": "no la lee la aplicacion: el puerto va en el comando de uvicorn",
}
GETENV = re.compile(r'os\.getenv\(\s*"([A-Z][A-Z0-9_]*)"')


def _documented() -> set[str]:
    """Las variables de .env.example, tambien las que van comentadas con su valor por defecto."""
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    return set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]*)=", text, flags=re.MULTILINE))


def _read_by(*sources: str) -> set[str]:
    return {name for source in sources for name in GETENV.findall((ROOT / source).read_text(encoding="utf-8"))}


def _environment(service: str) -> dict[str, str | None]:
    """El ``environment`` del servicio; None es una variable sin valor (paso directo)."""
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    entries = compose["services"][service]["environment"]
    if isinstance(entries, dict):
        return entries
    return {name: (value if sep else None) for name, sep, value in (entry.partition("=") for entry in entries)}


def test_every_documented_setting_is_passed_to_a_container_or_is_an_explained_exception():
    passed = set().union(*PASSED.values())
    assert not passed & set(NOT_PASSED)
    assert _documented() == passed | set(NOT_PASSED)
    for service, names in PASSED.items():
        without_value = {name for name, value in _environment(service).items() if value is None}
        assert without_value == names, service


def test_every_setting_the_code_reads_is_documented_and_reaches_the_service_that_reads_it():
    converter = _read_by("shared/converter.py")
    assert converter == PASSED["mcp-server"]
    read = converter | _read_by("mcp_server/main.py", "api_client/main.py", "agent/document_agent.py")
    assert read <= _documented()
    assert _read_by("api_client/main.py") <= PASSED["api"] | set(NOT_PASSED)


def test_a_setting_defined_empty_is_the_same_as_undefined():
    # Con el paso directo, una variable definida vacia (`MAX_TEXT_CHARS=` en .env) llega vacia al
    # contenedor, y `int("")` impedia arrancar a los dos servidores.
    names = sorted(set().union(*PASSED.values()))
    program = """\
import importlib, json, os, sys

names = sys.argv[1].split(",")
for name in names:
    os.environ.pop(name, None)
import api_client.main as api
import shared.converter as conv


def settings(value):
    for name in names:
        os.environ.pop(name, None)
        if value is not None:
            os.environ[name] = value
    importlib.reload(conv)
    importlib.reload(api)
    return [conv.MAX_TEXT_CHARS, conv.MARKDOWN_TIMEOUT_SECONDS, conv.MARKDOWN_MAX_WORKERS,
            conv.MARKDOWN_MAX_HTML_CHARS, conv.PDF_TIMEOUT_SECONDS, api.MAX_UPLOAD_MB]


print(json.dumps([settings(None), settings(""), settings("7")]))
"""
    done = subprocess.run(
        [sys.executable, "-B", "-c", program, ",".join(names)],
        cwd=ROOT,
        env=dict(os.environ),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-600:]
    undefined, empty, custom = json.loads(done.stdout)
    assert empty == undefined
    assert undefined[0] == 5 * 1024 * 1024 and undefined[3] == 2 * undefined[0] and undefined[5] == 5
    assert custom == [7, 7.0, 7, 7, 7.0, 7]
