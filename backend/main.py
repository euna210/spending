import json
import os
from typing import Any
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from dotenv import load_dotenv
import httpx

load_dotenv()

MCP_SERVER_URL = os.getenv(
    "MCP_SERVER_URL",
    "https://bst-monthly-spending-recap.mcp.be-myagent.ai/mcp",
)
MCP_API_KEY = os.getenv("MCP_API_KEY", "")
MCP_MOCK_MODE = os.getenv("MCP_MOCK_MODE", "false").lower() == "true"

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class TextPayload(BaseModel):
    text: str


def _parse_mcp_payload(raw_text: str) -> dict[str, Any]:
    raw_text = raw_text.strip()
    if not raw_text:
        return {}
    for line in raw_text.splitlines():
        if line.startswith("data: "):
            data_str = line[6:].strip()
            if data_str == "[DONE]":
                continue
            payload = json.loads(data_str)
            if "error" in payload:
                raise HTTPException(status_code=502, detail=str(payload["error"]))
            if "result" in payload:
                return payload["result"]
    data = json.loads(raw_text)
    if "error" in data:
        raise HTTPException(status_code=502, detail=str(data["error"]))
    return data.get("result", data)


async def _init_mcp_session(client: httpx.AsyncClient, base_headers: dict[str, str]) -> dict[str, str]:
    init_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "hobby-budget-web", "version": "0.1.0"},
        },
    }
    resp = await client.post(MCP_SERVER_URL, headers=base_headers, json=init_body)
    if resp.status_code >= 400:
        detail = resp.content.decode("utf-8", errors="replace").strip() or f"MCP initialize failed ({resp.status_code})"
        raise HTTPException(status_code=resp.status_code, detail=detail)

    headers = dict(base_headers)
    session_id = resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id")
    if session_id:
        headers["mcp-session-id"] = session_id

    # stateless 서버면 400/405/202 등이 올 수 있으므로 알림 실패는 무시
    try:
        await client.post(
            MCP_SERVER_URL,
            headers=headers,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
    except httpx.HTTPError:
        pass

    return headers


async def call_mcp_tool(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if MCP_MOCK_MODE:
        if tool_name == "check_private_info":
            return {"findings": [], "limit": "숫자 패턴 기준 확인"}
        if tool_name == "split_expenses":
            return {"items": [], "counted": 0, "to_check": []}
        return {}

    if not MCP_API_KEY:
        raise HTTPException(status_code=500, detail="MCP_API_KEY is missing in .env")

    base_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "x-api-key": MCP_API_KEY,
    }

    async with httpx.AsyncClient(timeout=30.0) as client:
        call_headers = await _init_mcp_session(client, base_headers)
        body = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": tool_name,
                "arguments": arguments,
            },
        }
        resp = await client.post(MCP_SERVER_URL, headers=call_headers, json=body)
        raw_text = resp.content.decode("utf-8", errors="replace")
        if resp.status_code >= 400:
            detail = raw_text.strip() or f"Upstream MCP returned {resp.status_code}"
            raise HTTPException(status_code=resp.status_code, detail=detail)
        result = _parse_mcp_payload(raw_text)

    content = result.get("content") if isinstance(result, dict) else None
    if isinstance(content, list) and content:
        first_text = content[0].get("text")
        if isinstance(first_text, str):
            try:
                return json.loads(first_text)
            except json.JSONDecodeError:
                return {"raw_text": first_text}
    return result if isinstance(result, dict) else {"result": result}


@app.get("/health")
def health():
    return {
        "ok": True,
        "url": MCP_SERVER_URL,
        "key_loaded": bool(MCP_API_KEY),
        "mock_mode": MCP_MOCK_MODE,
    }


@app.post("/api/expenses/preview")
async def preview_expenses(payload: TextPayload):
    private_info = await call_mcp_tool("check_private_info", {"text": payload.text})
    split_result = await call_mcp_tool("split_expenses", {"text": payload.text})
    return {"private_info": private_info, "split": split_result}


@app.post("/api/expenses/summary")
async def summary_expenses(payload: TextPayload):
    totals = await call_mcp_tool("count_totals", {"text": payload.text})
    cuts = await call_mcp_tool("suggest_cuts", {"text": payload.text})
    return {"totals": totals, "cuts": cuts}
