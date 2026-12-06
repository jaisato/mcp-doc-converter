from __future__ import annotations

import logging
import os
from pathlib import Path

import httpx
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import ValidationError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agent.document_agent import DocumentConversionAgent
from shared.converter import MAX_JSON_BODY_BYTES
from shared.schemas import ConvertRequest, ConvertResponse, OutputFormat
from shared.strict_json import StrictJSONRoute

logger = logging.getLogger(__name__)

OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR", "/app/outputs"))
MAX_UPLOAD_MB = max(1, int(os.getenv("MAX_UPLOAD_MB") or "5"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
UPLOAD_PATH = "/api/v1/convert-file"
UPLOAD_LIMIT_DETAIL = f"File exceeds {MAX_UPLOAD_MB} MB limit"
# Margen para la envoltura multipart (limites, cabeceras de cada parte y los
# campos cortos message/format/filename): el middleware acota la peticion entera
# y el endpoint sigue midiendo el fichero exacto, asi un fichero de justo
# MAX_UPLOAD_MB se sigue aceptando.
MULTIPART_OVERHEAD_BYTES = 64 * 1024
# Codigos con los que el servidor MCP describe un fallo de la entrada (texto
# demasiado largo, formato no soportado...). Se devuelven tal cual: no son un
# fallo del agente ni del MCP, que es lo que significa el 502.
MCP_CLIENT_ERROR_CODES = frozenset({413, 422})


class UploadSizeLimitMiddleware:
    """Rechaza con 413 las subidas que superan el tope antes de leer el cuerpo.

    El endpoint ya comprobaba el tamano, pero solo despues de que Starlette
    hubiera parseado el multipart entero y volcado el fichero a un temporal: una
    subida de 12 MB recibia 413 con los 12 MB ya escritos en disco. Con
    ``Content-Length`` se responde sin consumir nada del cuerpo; sin esa cabecera
    (chunked) se cuentan los bytes segun llegan y se corta en cuanto se pasa del
    tope, asi el temporal nunca crece mas alla del limite.
    """

    def __init__(self, app: ASGIApp, *, path: str, max_bytes: int, detail: str) -> None:
        self.app = app
        self.path = path
        self.max_bytes = max_bytes
        self.detail = detail

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or _route_path(scope) != self.path:
            await self.app(scope, receive, send)
            return

        declared = _content_length(scope)
        if declared is not None and declared > self.max_bytes:
            response = JSONResponse({"detail": self.detail}, status_code=413)
            await response(scope, receive, send)
            return

        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    # FastAPI relanza las HTTPException que un middleware provoca
                    # mientras lee el cuerpo y el router las convierte en la
                    # respuesta 413 sin que el endpoint llegue a ejecutarse.
                    raise HTTPException(status_code=413, detail=self.detail)
            return message

        await self.app(scope, limited_receive, send)


def _route_path(scope: Scope) -> str:
    """Ruta sin el root_path (p. ej. uvicorn --root-path detras de un proxy)."""
    path: str = scope.get("path", "")
    root_path: str = scope.get("root_path", "")
    if root_path and path.startswith(root_path):
        return path[len(root_path) :]
    return path


def _content_length(scope: Scope) -> int | None:
    for name, value in scope.get("headers", []):
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


def _mcp_error_detail(response: httpx.Response) -> str:
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    return detail if isinstance(detail, str) else "The MCP server rejected the request"


BAD_GATEWAY_DETAIL = "Agent/MCP conversion failed"
MCP_BUSY_DETAIL = "The converter is busy; retry later"


def _bad_gateway(exc: Exception) -> HTTPException:
    # El texto de la excepcion lleva la URL interna del servidor MCP
    # (http://mcp-server:8001/...), el cuerpo de su respuesta o el repr del
    # payload: se registra aqui y al cliente solo le llega un mensaje generico,
    # igual que hace el servidor MCP con sus errores internos.
    logger.error("Agent/MCP conversion failed: %r", exc)
    return HTTPException(status_code=502, detail=BAD_GATEWAY_DETAIL)


app = FastAPI(
    title="Document Converter Agent API",
    version="0.1.0",
    description="REST API where users submit text/files; an agent calls an MCP server tool to convert documents.",
)
# Antes de declarar las rutas: NaN/Infinity y surrogates sueltos dan 422 (ver shared.strict_json).
app.router.route_class = StrictJSONRoute
app.add_middleware(
    UploadSizeLimitMiddleware,
    path=UPLOAD_PATH,
    max_bytes=MAX_UPLOAD_BYTES + MULTIPART_OVERHEAD_BYTES,
    detail=UPLOAD_LIMIT_DETAIL,
)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "agent-api"}


@app.post("/api/v1/convert", response_model=ConvertResponse, max_body_size=MAX_JSON_BODY_BYTES)
async def convert(payload: ConvertRequest) -> ConvertResponse:
    agent = DocumentConversionAgent()
    try:
        result = await agent.convert(
            message=payload.message,
            text=payload.text,
            target_format=payload.format.value,
            filename=payload.filename,
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 503:
            # Los conversores del MCP estan todos ocupados: es temporal y el cliente
            # puede reintentar, no un fallo del agente (502).
            raise HTTPException(status_code=503, detail=MCP_BUSY_DETAIL) from exc
        if exc.response.status_code not in MCP_CLIENT_ERROR_CODES:
            raise _bad_gateway(exc) from exc
        raise HTTPException(status_code=exc.response.status_code, detail=_mcp_error_detail(exc.response)) from exc
    except Exception as exc:
        raise _bad_gateway(exc) from exc

    return ConvertResponse(
        format=OutputFormat(result.format),
        filename=result.filename,
        download_url=f"/api/v1/download/{result.filename}",
        preview=result.preview,
        agent_trace=result.trace,
    )


@app.post(UPLOAD_PATH, response_model=ConvertResponse)
async def convert_file(
    file: UploadFile = File(...),
    message: str = Form("Convert this document"),
    format: OutputFormat = Form(...),
    filename: str | None = Form(None),
) -> ConvertResponse:
    # UploadSizeLimitMiddleware ya ha cortado las peticiones que superan el tope
    # (por Content-Length o contando el cuerpo chunked); aqui se mide el fichero exacto.
    raw = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=UPLOAD_LIMIT_DETAIL)
    if not raw:
        raise HTTPException(status_code=422, detail="Uploaded file is empty")
    try:
        # utf-8-sig quita el BOM inicial que dejan el Bloc de notas y otros editores de
        # Windows ("UTF-8 con BOM"). Con "utf-8" llegaba como U+FEFF al principio del
        # texto: el "# Titulo" de la primera linea ya no era un encabezado y el HTML
        # mostraba "<p>\ufeff# Titulo</p>".
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=422, detail="Only UTF-8 plain text/markdown files are supported in this MVP") from exc

    try:
        request = ConvertRequest(
            message=message, text=text, format=format, filename=filename or Path(file.filename or "document").stem
        )
    except ValidationError as exc:
        # P. ej. texto por encima de MAX_TEXT_CHARS cuando el operador lo fija por
        # debajo del tope de subida: antes el modelo fallaba dentro del endpoint y
        # al cliente le llegaba un 500.
        reasons = "; ".join(str(err.get("msg", "")) for err in exc.errors())
        raise HTTPException(status_code=422, detail=f"Invalid upload: {reasons}") from exc
    return await convert(request)


@app.get("/api/v1/download/{filename}")
def download(filename: str) -> FileResponse:
    safe_name = Path(filename).name
    path = OUTPUT_DIR / safe_name
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(path=path, filename=safe_name)
