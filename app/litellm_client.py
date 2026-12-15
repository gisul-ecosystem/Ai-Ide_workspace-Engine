"""Creates and removes the LiteLLM key each attempt's agent uses, and reads what it was used for."""
from typing import Any, Dict, List

import httpx

from app.config import get_settings


def _auth() -> Dict[str, str]:
    return {"Authorization": f"Bearer {get_settings().litellm_master_key}"}


async def create_key(session_id: str, budget_usd: float, rpm: int, minutes: int, model: str = "") -> str:
    """A key that may call only ``model`` (the LiteLLM model name; the Claude agent when empty)."""
    s = get_settings()
    body: Dict[str, Any] = {
        "models": [model or s.agent_model],
        "max_budget": budget_usd,
        "rpm_limit": rpm,
        "duration": f"{minutes}m",
        "key_alias": f"aiws-{session_id}",
        "metadata": {"aiws_session": session_id},
    }
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(f"{s.litellm_url}/key/generate", json=body, headers=_auth())
        r.raise_for_status()
        return r.json()["key"]


async def delete_key(session_id: str) -> None:
    s = get_settings()
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(f"{s.litellm_url}/key/delete", json={"key_aliases": [f"aiws-{session_id}"]}, headers=_auth())
        if r.status_code not in (200, 404):
            r.raise_for_status()


async def spend(key: str) -> Dict[str, Any]:
    """Spend so far and the cap for an attempt's key."""
    if not key:
        return {}
    s = get_settings()
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(f"{s.litellm_url}/key/info", params={"key": key}, headers=_auth())
        if r.status_code != 200:
            return {}
        info = r.json().get("info") or {}
        return {"spend_usd": info.get("spend", 0.0), "budget_usd": info.get("max_budget")}


async def prompts(key: str) -> List[Dict[str, Any]]:
    """Every request made with the key, oldest first: time, tokens, cost, and the messages and reply."""
    if not key:
        return []
    s = get_settings()
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.get(f"{s.litellm_url}/spend/logs", params={"api_key": key}, headers=_auth())
        r.raise_for_status()
        rows = r.json()
    out = []
    for row in rows if isinstance(rows, list) else []:
        # The full request is in proxy_server_request. Tool definitions are the same on every call,
        # so only their names are kept.
        request = row.get("proxy_server_request") or {}
        tools = [((t.get("function") or {}).get("name") or t.get("name")) for t in request.get("tools") or []]
        response = row.get("response") or {}
        out.append({
            "request_id": row.get("request_id"),
            "started_at": row.get("startTime"),
            "ended_at": row.get("endTime"),
            "model": row.get("model"),
            "prompt_tokens": row.get("prompt_tokens"),
            "completion_tokens": row.get("completion_tokens"),
            "cost_usd": row.get("spend"),
            "status": row.get("status"),
            "messages": request.get("messages") or row.get("messages"),
            "tools": tools,
            "reply": response.get("choices") or response,
        })
    out.sort(key=lambda x: x.get("started_at") or "")
    return out
