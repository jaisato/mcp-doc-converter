from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

import httpx

SUPPORTED_FORMATS = {"pdf", "html", "markdown"}


@dataclass
class AgentResult:
    format: str
    filename: str
    path: str
    preview: str | None
    trace: list[dict[str, Any]] = field(default_factory=list)


class DocumentConversionAgent:
    """Minimal deterministic agent that chooses and invokes MCP tools.

    This is intentionally model-free for local reliability. The agent interprets the
    user request, selects the MCP tool, sends a tool call to the MCP server, and
    returns structured output to the API layer. You can replace decide_format()
    with an LLM planner later without changing the MCP boundary.
    """

    def __init__(self, mcp_server_url: str | None = None):
        self.mcp_server_url = (mcp_server_url or os.getenv("MCP_SERVER_URL") or "http://localhost:8001").rstrip("/")

    def decide_format(self, message: str, explicit_format: str | None) -> str:
        if explicit_format:
            normalized = explicit_format.lower().strip()
            if normalized in SUPPORTED_FORMATS:
                return normalized
        msg = message.lower()
        if "pdf" in msg:
            return "pdf"
        if "html" in msg or "web" in msg:
            return "html"
        if "markdown" in msg or "md" in msg:
            return "markdown"
        return "markdown"

    async def convert(self, *, message: str, text: str, target_format: str | None, filename: str | None = None) -> AgentResult:
        trace: list[dict[str, Any]] = []

        async with httpx.AsyncClient(timeout=30.0) as client:
            tools_response = await client.get(f"{self.mcp_server_url}/mcp/tools")
            tools_response.raise_for_status()
            tools = tools_response.json()["tools"]
            trace.append({"step": "tools/list", "available_tools": [tool["name"] for tool in tools]})

            selected_format = self.decide_format(message, target_format)
            tool_name = "convert_document"
            arguments = {"text": text, "format": selected_format, "filename": filename}
            trace.append({"step": "plan", "tool": tool_name, "arguments": {"format": selected_format, "filename": filename}})

            tool_response = await client.post(
                f"{self.mcp_server_url}/mcp/tools/call",
                json={"name": tool_name, "arguments": arguments},
            )
            tool_response.raise_for_status()
            payload = tool_response.json()
            if payload.get("isError"):
                raise RuntimeError(payload)
            result = payload["content"][0]["json"]
            trace.append({"step": "tools/call", "tool": tool_name, "result_filename": result["filename"]})

        return AgentResult(
            format=result["format"],
            filename=result["filename"],
            path=result["path"],
            preview=result.get("preview"),
            trace=trace,
        )
