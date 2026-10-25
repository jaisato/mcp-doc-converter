from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

from shared.converter import OutputFormat, convert_document

OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR", "/app/outputs"))
logger = logging.getLogger(__name__)

mcp = FastMCP("mcp-doc-converter")


@mcp.tool(
    name="convert_document",
    description="Convert plain text or markdown-like text to markdown, HTML, or PDF.",
)
def convert_document_mcp(
    text: str,
    format: OutputFormat = "markdown",
    filename: str | None = None,
) -> dict[str, Any]:
    return convert_document(
        text=text,
        target_format=format,
        output_dir=OUTPUT_DIR,
        filename=filename,
    )

app = FastAPI(
    title="MCP Document Converter Server",
    version="0.1.0",
    description="Minimal MCP-style server exposing document conversion tools over HTTP/JSON-RPC-like endpoints.",
)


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


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "mcp-server"}


@app.get("/mcp/tools")
def list_tools_rest() -> dict[str, Any]:
    return {"tools": TOOLS}


@app.post("/mcp/tools/call")
def call_tool_rest(payload: dict[str, Any]) -> dict[str, Any]:
    name = payload.get("name")
    arguments = payload.get("arguments", {})
    if name != "convert_document":
        raise HTTPException(status_code=404, detail=f"Unknown tool: {name}")

    try:
        result = convert_document(
            text=arguments["text"],
            target_format=arguments["format"],
            output_dir=OUTPUT_DIR,
            filename=arguments.get("filename"),
        )
    except KeyError as exc:
        raise HTTPException(status_code=422, detail=f"Missing argument: {exc.args[0]}") from exc
    except ValueError as exc:
        # Entrada invalida (formato no soportado, texto demasiado largo...).
        raise HTTPException(status_code=422, detail=str(exc)) from exc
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


@app.post("/mcp")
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
