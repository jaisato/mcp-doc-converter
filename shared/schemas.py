from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field

from shared.converter import MAX_TEXT_CHARS


class OutputFormat(str, Enum):
    html = "html"
    markdown = "markdown"
    pdf = "pdf"


class ConvertRequest(BaseModel):
    message: str = Field(..., description="User instruction in natural language")
    # El mismo tope que aplica el servidor MCP (shared.converter.MAX_TEXT_CHARS):
    # asi la API responde 422 en la validacion en vez de un 502 al recibir el 422
    # del MCP, y el limite aparece en el esquema OpenAPI.
    text: str = Field(
        ..., min_length=1, max_length=MAX_TEXT_CHARS, description="Plain text or markdown-like source"
    )
    format: OutputFormat = Field(..., description="Desired output format")
    filename: str | None = Field(default=None, description="Optional output basename without extension")


class ConvertResponse(BaseModel):
    status: Literal["ok"] = "ok"
    format: OutputFormat
    filename: str
    download_url: str
    preview: str | None = None
    agent_trace: list[dict[str, Any]] = Field(default_factory=list)


class MCPToolCall(BaseModel):
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class MCPToolResult(BaseModel):
    content: list[dict[str, Any]]
    isError: bool = False
