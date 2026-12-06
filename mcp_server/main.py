from __future__ import annotations

import functools
import logging
import os
from pathlib import Path
from typing import Any

import anyio
from fastapi import FastAPI, HTTPException
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

from shared.converter import (
    MAX_JSON_BODY_BYTES,
    ConverterBusyError,
    OutputFormat,
    convert_document,
)
from shared.strict_json import StrictJSONRoute

OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR", "/app/outputs"))
logger = logging.getLogger(__name__)

mcp = FastMCP("mcp-doc-converter")


@mcp.tool(
    name="convert_document",
    description="Convert plain text or markdown-like text to markdown, HTML, or PDF.",
)
async def convert_document_mcp(
    text: str,
    format: OutputFormat = "markdown",
    filename: str | None = None,
) -> dict[str, Any]:
    # FastMCP 1.x ejecuta las tools sincronas en el propio bucle de eventos: una
    # conversion larga (un PDF grande, un Markdown que agota su plazo) dejaba al
    # servidor sin atender pings ni cancelaciones. Se lleva a un hilo.
    convert = functools.partial(
        convert_document, text=text, target_format=format, output_dir=OUTPUT_DIR, filename=filename
    )
    try:
        return await anyio.to_thread.run_sync(convert)
    except (ValueError, ConverterBusyError):
        # Entrada invalida o conversores ocupados: el mensaje es util al cliente.
        raise
    except Exception as exc:
        # FastMCP devuelve str(exc) al cliente, y un fallo de E/S lleva la ruta de
        # OUTPUT_DIR: se registra aqui y al cliente le llega un mensaje generico.
        logger.exception("convert_document (MCP) failed")
        raise RuntimeError("Internal error while converting the document") from exc

app = FastAPI(
    title="MCP Document Converter Server",
    version="0.1.0",
    description="Minimal MCP-style server exposing document conversion tools over HTTP/JSON-RPC-like endpoints.",
)
# Antes de declarar las rutas: NaN/Infinity y surrogates sueltos dan 422 (ver shared.strict_json).
app.router.route_class = StrictJSONRoute


class JsonRpcRequest(BaseModel):
    jsonrpc: str = "2.0"
    id: str | int | None = None
    method: str
    params: dict[str, Any] = Field(default_factory=dict)


TOOLS = [
    {
        "name": "convert_document",
        "description": "Convert plain text or markdown-like text to markdown, HTML, or PDF.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "format": {"type": "string", "enum": ["markdown", "html", "pdf"]},
                "filename": {"type": "string"},
            },
            "required": ["text", "format"],
        },
    }
]


def _validated_arguments(arguments: Any) -> dict[str, Any]:
    """Comprueba la forma de ``arguments`` antes de convertir.

    Sin esto, un ``arguments`` que no es objeto (``[]``, ``"x"``) o un ``text``/
    ``filename`` que no es cadena reventaban dentro del conversor con TypeError y
    el cliente recibia un 500 "Internal error" (y una traza en el log) por lo que
    es un error de la peticion: aqui se responde 422 con el motivo.
    """
    if not isinstance(arguments, dict):
        raise HTTPException(status_code=422, detail="Tool arguments must be a JSON object")
    for key in ("text", "format"):
        if key not in arguments:
            raise HTTPException(status_code=422, detail=f"Missing argument: {key}")
    for key in ("text", "format", "filename"):
        value = arguments.get(key)
        if value is not None and not isinstance(value, str):
            raise HTTPException(status_code=422, detail=f"Argument '{key}' must be a string")
    if arguments["text"] is None or arguments["format"] is None:
        raise HTTPException(status_code=422, detail="Arguments 'text' and 'format' cannot be null")
    return {"text": arguments["text"], "format": arguments["format"], "filename": arguments.get("filename")}


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "mcp-server"}


@app.get("/mcp/tools")
def list_tools_rest() -> dict[str, Any]:
    return {"tools": TOOLS}


@app.post("/mcp/tools/call", max_body_size=MAX_JSON_BODY_BYTES)
def call_tool_rest(payload: dict[str, Any]) -> dict[str, Any]:
    name = payload.get("name")
    if name != "convert_document":
        raise HTTPException(status_code=404, detail=f"Unknown tool: {name}")
    arguments = _validated_arguments(payload.get("arguments", {}))

    try:
        result = convert_document(
            text=arguments["text"],
            target_format=arguments["format"],
            output_dir=OUTPUT_DIR,
            filename=arguments["filename"],
        )
    except ValueError as exc:
        # Entrada invalida (formato no soportado, texto demasiado largo, Markdown
        # que agota MARKDOWN_TIMEOUT_SECONDS...).
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ConverterBusyError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        # Un fallo interno (E/S, permisos) lleva rutas del servidor en su texto:
        # se registra y al cliente solo le llega un mensaje generico.
        logger.exception("convert_document failed")
        raise HTTPException(status_code=500, detail="Internal error while converting the document") from exc

    return {
        "content": [
            {
                "type": "json",
                "json": result,
            }
        ],
        "isError": False,
    }


@app.post("/mcp", max_body_size=MAX_JSON_BODY_BYTES)
def mcp_jsonrpc(request: JsonRpcRequest) -> dict[str, Any]:
    """Small JSON-RPC-like endpoint compatible with MCP concepts for this MVP.

    Supported methods:
    - initialize
    - tools/list
    - tools/call
    """
    try:
        if request.method == "initialize":
            result = {
                "protocolVersion": "2024-11-05",
                "serverInfo": {"name": "mcp-doc-converter", "version": "0.1.0"},
                "capabilities": {"tools": {}},
            }
        elif request.method == "tools/list":
            result = {"tools": TOOLS}
        elif request.method == "tools/call":
            result = call_tool_rest(request.params)
        else:
            return {"jsonrpc": "2.0", "id": request.id, "error": {"code": -32601, "message": "Method not found"}}
        return {"jsonrpc": "2.0", "id": request.id, "result": result}
    except HTTPException as exc:
        return {"jsonrpc": "2.0", "id": request.id, "error": {"code": exc.status_code, "message": str(exc.detail)}}


if __name__ == "__main__":
    mcp.run(transport="stdio")
