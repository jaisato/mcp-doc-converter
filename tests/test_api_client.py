"""Tests de la API REST (api_client.main).

El agente habla con el servidor MCP por HTTP: aqui se le inyecta un transporte
ASGI hacia mcp_server.app para recorrer el camino real API -> agente -> MCP sin
levantar servidores ni abrir puertos.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import Field
from starlette import formparsers

import agent.document_agent as agent_mod
import api_client.main as api
import mcp_server.main as srv
import shared.converter as conv

BOUNDARY = "limite-de-subida"
MULTIPART_CONTENT_TYPE = f"multipart/form-data; boundary={BOUNDARY}"


@pytest.fixture
def client(tmp_path: Path, monkeypatch) -> TestClient:
    monkeypatch.setattr(srv, "OUTPUT_DIR", tmp_path)
    transport = httpx.ASGITransport(app=srv.app)

    def in_process_client(*args, **kwargs):
        kwargs.setdefault("transport", transport)
        return httpx.AsyncClient(*args, **kwargs)

    monkeypatch.setattr(agent_mod, "httpx", SimpleNamespace(AsyncClient=in_process_client))
    return TestClient(api.app, raise_server_exceptions=False)


@pytest.fixture
def forbid_conversion(monkeypatch) -> None:
    """Falla si la peticion llega al agente/conversor: debe rechazarse antes."""

    async def never(self, **kwargs):
        raise AssertionError("the request reached the conversion agent")

    monkeypatch.setattr(agent_mod.DocumentConversionAgent, "convert", never)


@pytest.fixture
def forbid_multipart_parsing(monkeypatch) -> None:
    """Falla si Starlette llega a parsear el multipart (y a crear su temporal)."""

    async def never_parse(self):
        raise AssertionError("the multipart body was parsed")

    def never_spool(*args, **kwargs):
        raise AssertionError("a temporary file was created for the upload")

    monkeypatch.setattr(formparsers.MultiPartParser, "parse", never_parse)
    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", never_spool)


def multipart_body(file_bytes: bytes, fmt: str = "markdown", name: str = "big.txt") -> bytes:
    head = (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="format"\r\n\r\n{fmt}\r\n'
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
        "Content-Type: text/plain\r\n\r\n"
    )
    return head.encode() + file_bytes + f"\r\n--{BOUNDARY}--\r\n".encode()


def test_upload_within_limit_is_converted(client: TestClient, tmp_path: Path):
    r = client.post(
        api.UPLOAD_PATH,
        files={"file": ("notas.md", b"# Hola\n\nTexto", "text/markdown")},
        data={"format": "markdown"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["filename"].startswith("notas-") and body["filename"].endswith(".md")
    assert (tmp_path / body["filename"]).exists()


def test_upload_with_utf8_bom_keeps_the_first_heading(client: TestClient, tmp_path: Path):
    # "UTF-8 con BOM" (Bloc de notas): el BOM llegaba al texto y "# Titulo" dejaba de
    # ser un encabezado.
    contenido = "\ufeff# Título\n\nTexto con **negrita**.".encode()
    r = client.post(
        api.UPLOAD_PATH,
        files={"file": ("notas.md", contenido, "text/markdown")},
        data={"format": "html"},
    )
    assert r.status_code == 200, r.text
    html = (tmp_path / r.json()["filename"]).read_text(encoding="utf-8")
    assert "<h1>Título</h1>" in html
    assert "\ufeff" not in html


def test_oversized_upload_is_rejected_before_reading_the_body(
    client: TestClient, forbid_conversion, forbid_multipart_parsing
):
    big = b"a" * (api.MAX_UPLOAD_BYTES * 2)
    r = client.post(api.UPLOAD_PATH, files={"file": ("big.txt", big, "text/plain")}, data={"format": "markdown"})
    assert r.status_code == 413
    assert r.json() == {"detail": api.UPLOAD_LIMIT_DETAIL}


def test_oversized_chunked_upload_is_cut_while_streaming(forbid_conversion):
    # Sin Content-Length el middleware no puede decidir por la cabecera: se
    # ejecuta la app ASGI a mano para comprobar que corta el cuerpo a medias.
    body = multipart_body(b"a" * (api.MAX_UPLOAD_BYTES * 2))
    chunk_size = 256 * 1024
    chunks = [body[i : i + chunk_size] for i in range(0, len(body), chunk_size)]
    delivered = 0
    sent: list[dict] = []

    async def receive() -> dict:
        nonlocal delivered
        if chunks:
            chunk = chunks.pop(0)
            delivered += len(chunk)
            return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": api.UPLOAD_PATH,
        "raw_path": api.UPLOAD_PATH.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"host", b"testserver"),
            (b"transfer-encoding", b"chunked"),
            (b"content-type", MULTIPART_CONTENT_TYPE.encode()),
        ],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }
    asyncio.run(api.app(scope, receive, send))

    start = next(m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == 413
    payload = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    assert json.loads(payload) == {"detail": api.UPLOAD_LIMIT_DETAIL}
    # Se corto en cuanto se paso del tope: ni se consumio el cuerpo entero ni el
    # parser recibio mas que el limite (mas el margen y el chunk que lo cruza).
    assert delivered < len(body)
    assert delivered <= api.MAX_UPLOAD_BYTES + api.MULTIPART_OVERHEAD_BYTES + chunk_size


def test_upload_limit_middleware_ignores_other_routes(client: TestClient, forbid_conversion):
    big = "a" * (api.MAX_UPLOAD_BYTES + api.MULTIPART_OVERHEAD_BYTES + 1)
    r = client.post("/api/v1/convert", json={"message": "x", "text": big, "format": "markdown"})
    # El JSON grande lo rechaza la validacion del modelo (422), no el middleware (413).
    assert r.status_code == 422


def test_empty_upload_returns_422(client: TestClient, forbid_conversion):
    r = client.post(api.UPLOAD_PATH, files={"file": ("vacio.txt", b"", "text/plain")}, data={"format": "markdown"})
    assert r.status_code == 422
    assert r.json() == {"detail": "Uploaded file is empty"}


def test_upload_over_text_limit_returns_422(client: TestClient, forbid_conversion, monkeypatch):
    # Como si MAX_TEXT_CHARS estuviera por debajo del tope de subida: el modelo
    # rechaza el texto dentro del endpoint y antes eso salia como 500.
    class SmallRequest(api.ConvertRequest):
        text: str = Field(min_length=1, max_length=10)

    monkeypatch.setattr(api, "ConvertRequest", SmallRequest)
    r = client.post(api.UPLOAD_PATH, files={"file": ("n.txt", b"a" * 11, "text/plain")}, data={"format": "markdown"})
    assert r.status_code == 422
    assert r.json()["detail"].startswith("Invalid upload: ")
    assert "at most 10 characters" in r.json()["detail"]


def test_json_text_over_limit_is_rejected_by_the_api(client: TestClient, forbid_conversion):
    text = "a" * (conv.MAX_TEXT_CHARS + 1)
    r = client.post("/api/v1/convert", json={"message": "x", "text": text, "format": "markdown"})
    assert r.status_code == 422
    errors = r.json()["detail"]
    assert errors[0]["type"] == "string_too_long" and errors[0]["loc"] == ["body", "text"]


JSON_ROUTES = [(api.app, "/api/v1/convert"), (srv.app, "/mcp/tools/call"), (srv.app, "/mcp")]


def post_json_stream(app, path: str, chunks: list[bytes], *, declared: int | None = None) -> tuple[int, int]:
    """POST directo a la app ASGI: (status, bytes del cuerpo que la app llego a leer).

    Con ``declared`` se envia Content-Length; sin el, el cuerpo va por trozos (chunked).
    """
    pending = list(chunks)
    delivered = 0
    sent: list[dict] = []

    async def receive() -> dict:
        nonlocal delivered
        if pending:
            chunk = pending.pop(0)
            delivered += len(chunk)
            return {"type": "http.request", "body": chunk, "more_body": bool(pending)}
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        sent.append(message)

    framing = (b"content-length", str(declared).encode()) if declared is not None else (b"transfer-encoding", b"chunked")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"testserver"), (b"content-type", b"application/json"), framing],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }
    asyncio.run(app(scope, receive, send))
    return next(m["status"] for m in sent if m["type"] == "http.response.start"), delivered


@pytest.mark.parametrize(("app", "path"), JSON_ROUTES, ids=[path for _, path in JSON_ROUTES])
def test_oversized_json_body_is_rejected_before_reading_it(app, path, forbid_conversion, monkeypatch):
    # FastAPI no acota el cuerpo y MAX_TEXT_CHARS solo se mira con el JSON ya parseado: un cuerpo de 200 MiB se
    # leia entero en cada uno de estos endpoints (400 MB mas de memoria por peticion). Con Content-Length por
    # encima del tope se responde 413 sin leer nada.
    monkeypatch.setattr(conv, "convert_document", lambda **kwargs: pytest.fail("reached the converter"))
    monkeypatch.setattr(srv, "convert_document", lambda **kwargs: pytest.fail("reached the converter"))
    status, delivered = post_json_stream(app, path, [b'{"text": "aaaa"}'], declared=conv.MAX_JSON_BODY_BYTES + 1)
    assert status == 413
    assert delivered == 0


@pytest.mark.parametrize(("app", "path"), JSON_ROUTES, ids=[path for _, path in JSON_ROUTES])
def test_oversized_chunked_json_body_is_cut_while_streaming(app, path, forbid_conversion):
    chunk = b"a" * (1024 * 1024)
    count = conv.MAX_JSON_BODY_BYTES // len(chunk) + 8
    status, delivered = post_json_stream(app, path, [b'{"text": "', *([chunk] * count)])
    assert status == 413
    # Se corta en cuanto se pasa del tope, no al final del cuerpo.
    assert delivered <= conv.MAX_JSON_BODY_BYTES + len(chunk)


def test_json_body_limit_fits_the_longest_text_in_the_worst_escaping():
    # El tope no puede rechazar una peticion valida: cada caracter de `text` ocupa como mucho 12 bytes en el
    # JSON (un emoji escapado como par suplente) y el resto de campos cabe en el margen.
    sample = {"message": "Convierte este texto a PDF" * 20, "text": "😀" * 1000, "format": "pdf", "filename": "x" * 200}
    assert len(json.dumps(sample)) <= 12 * 1000 + (conv.MAX_JSON_BODY_BYTES - 12 * conv.MAX_TEXT_CHARS)
    assert conv.MAX_JSON_BODY_BYTES >= 12 * conv.MAX_TEXT_CHARS


def test_mcp_validation_error_is_relayed_as_422(client: TestClient, monkeypatch):
    # El tope del MCP (otro proceso en produccion) puede ser mas bajo que el de la
    # API: su 422 debe llegar como 422, no como 502 "Agent/MCP conversion failed".
    monkeypatch.setattr(conv, "MAX_TEXT_CHARS", 10)
    r = client.post("/api/v1/convert", json={"message": "x", "text": "a" * 11, "format": "markdown"})
    assert r.status_code == 422
    assert r.json() == {"detail": "Text exceeds the 10-character limit"}


def test_mcp_server_errors_stay_502(client: TestClient, monkeypatch):
    async def failing_convert(self, **kwargs):
        request = httpx.Request("POST", "http://mcp-server:8001/mcp/tools/call")
        response = httpx.Response(500, json={"detail": "Internal error while converting the document"}, request=request)
        raise httpx.HTTPStatusError("server error", request=request, response=response)

    monkeypatch.setattr(agent_mod.DocumentConversionAgent, "convert", failing_convert)
    r = client.post("/api/v1/convert", json={"message": "x", "text": "ok", "format": "markdown"})
    assert r.status_code == 502
    assert r.json()["detail"].startswith("Agent/MCP conversion failed")


def test_bad_gateway_does_not_leak_internal_details(client: TestClient, monkeypatch):
    async def unreachable(self, **kwargs):
        raise httpx.ConnectError("[Errno 111] Connection refused: http://mcp-server:8001/mcp/tools")

    monkeypatch.setattr(agent_mod.DocumentConversionAgent, "convert", unreachable)
    r = client.post("/api/v1/convert", json={"message": "x", "text": "ok", "format": "markdown"})
    assert r.status_code == 502
    assert r.json() == {"detail": api.BAD_GATEWAY_DETAIL}
    assert "mcp-server" not in r.text


def test_busy_mcp_is_relayed_as_503(client: TestClient, monkeypatch):
    async def busy_convert(self, **kwargs):
        request = httpx.Request("POST", "http://mcp-server:8001/mcp/tools/call")
        response = httpx.Response(503, json={"detail": "All Markdown converters are busy; retry later"}, request=request)
        raise httpx.HTTPStatusError("busy", request=request, response=response)

    monkeypatch.setattr(agent_mod.DocumentConversionAgent, "convert", busy_convert)
    r = client.post("/api/v1/convert", json={"message": "x", "text": "ok", "format": "html"})
    assert r.status_code == 503
    assert r.json() == {"detail": api.MCP_BUSY_DETAIL}
    assert "mcp-server" not in r.text


@pytest.mark.parametrize(
    "body",
    [
        # `json.loads` acepta NaN y escapes \ud800 sin pareja; el 422 por defecto de
        # FastAPI repetia ese valor en "input" y no se podia serializar: 500.
        '{"message": "x", "text": NaN, "format": "markdown"}',
        '{"message": "x", "text": Infinity, "format": "markdown"}',
        # Un literal que desborda el float tambien acaba en inf, sin ser una constante.
        '{"message": "x", "text": 1e999, "format": "markdown"}',
        '{"message": "x", "text": "hola \\ud800 mundo", "format": "markdown"}',
        '{"message": "x", "text": "hola", "format": "markdown", "filename": "\\udc80"}',
    ],
)
def test_json_that_cannot_be_answered_is_422_not_500(client: TestClient, forbid_conversion, body: str):
    r = client.post("/api/v1/convert", content=body, headers={"content-type": "application/json"})
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["type"] == "json_invalid"


def test_paired_surrogate_escape_is_still_valid_text(client: TestClient, tmp_path: Path):
    # Un par de surrogates bien formado es un caracter normal (U+1F600) y se convierte.
    body = '{"message": "x", "text": "hola \\ud83d\\ude00", "format": "markdown"}'
    r = client.post("/api/v1/convert", content=body, headers={"content-type": "application/json"})
    assert r.status_code == 200, r.text
    assert (tmp_path / r.json()["filename"]).read_text(encoding="utf-8") == "hola \U0001f600\n"
