from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


class OutputFormat(str, Enum):
    html = "html"
    markdown = "markdown"
    pdf = "pdf"


class ConvertRequest(BaseModel):
    message: str = Field(..., description="User instruction in natural language")
    text: str = Field(..., min_length=1, description="Plain text or markdown-like source")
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
