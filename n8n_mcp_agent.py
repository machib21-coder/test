import os
import json
import uuid
from typing import Any, Dict, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from dotenv import load_dotenv

from mcp.server.fastmcp import FastMCP


# Load .env if present
load_dotenv()


def _get_env(name: str, default: Optional[str] = None) -> str:
    value = os.getenv(name, default)
    if value is None or value == "":
        raise RuntimeError(
            f"Missing required environment variable: {name}. "
            "Please set it in your environment or .env file."
        )
    return value


def _build_session(api_key: str, verify_ssl: bool) -> requests.Session:
    session = requests.Session()

    retry = Retry(
        total=5,
        connect=3,
        read=3,
        status=5,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods={"GET", "POST", "PUT", "PATCH", "DELETE"},
        raise_on_status=False,
    )

    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)

    # Default headers for n8n Public API
    session.headers.update(
        {
            "X-N8N-API-KEY": api_key,
            "Accept": "application/json",
        }
    )

    session.verify = verify_ssl
    return session


class N8nClient:
    def __init__(self) -> None:
        base_url = _get_env("N8N_BASE_URL").rstrip("/")
        api_key = _get_env("N8N_API_KEY")

        timeout_env = os.getenv("N8N_TIMEOUT", "30")
        try:
            timeout = float(timeout_env)
        except ValueError:
            timeout = 30.0

        verify_ssl_env = os.getenv("N8N_VERIFY_SSL", "true").strip().lower()
        verify_ssl = verify_ssl_env not in {"0", "false", "no"}

        self.base_url: str = base_url
        self.session: requests.Session = _build_session(api_key, verify_ssl)
        self.timeout: float = timeout

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        try:
            response = self.session.request(
                method=method,
                url=url,
                params=params,
                json=json_body,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise RuntimeError(f"Request error {method} {path}: {exc}") from exc

        content_type = (response.headers.get("content-type") or "").lower()
        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            # Try to parse JSON error body for clarity
            body_repr: Any
            try:
                body_repr = response.json()
            except Exception:
                body_repr = (response.text or "")[:1000]
            raise RuntimeError(
                f"HTTP {response.status_code} {method} {path}: {body_repr}"
            ) from exc

        if response.content and content_type.startswith("application/json"):
            return response.json()  # type: ignore[no-any-return]
        return {"ok": True, "status": response.status_code}


mcp = FastMCP("n8n-agent")
client = N8nClient()


# ---------- TOOLS ----------


@mcp.tool(description="Список воркфлоу")
def list_workflows(limit: int = 50, cursor: Optional[str] = None) -> Dict[str, Any]:
    params: Dict[str, Any] = {}
    if limit:
        params["limit"] = limit
    if cursor:
        params["cursor"] = cursor
    return client._request("GET", "/api/v1/workflows", params=params)


@mcp.tool(description="Получить воркфлоу по ID")
def get_workflow(workflowId: str) -> Dict[str, Any]:
    return client._request("GET", f"/api/v1/workflows/{workflowId}")


@mcp.tool(description="Создать простой Echo workflow (Webhook -> Respond)")
def create_workflow(title: str = "Echo demo") -> Dict[str, Any]:
    node_id_webhook = str(uuid.uuid4())
    node_id_respond = str(uuid.uuid4())

    data: Dict[str, Any] = {
        "name": title,
        "settings": {},
        "nodes": [
            {
                "parameters": {
                    "httpMethod": "POST",
                    "path": "echo",
                    "responseMode": "responseNode",
                },
                "id": node_id_webhook,
                "name": "Webhook",
                "type": "n8n-nodes-base.webhook",
                "typeVersion": 2,
                "position": [300, 300],
            },
            {
                "parameters": {"responseBody": "{\"ok\": true, \"echo\": {{$json}}}"},
                "id": node_id_respond,
                "name": "Respond to Webhook",
                "type": "n8n-nodes-base.respondToWebhook",
                "typeVersion": 1,
                "position": [600, 300],
            },
        ],
        "connections": {
            "Webhook": {
                "main": [[{"node": "Respond to Webhook", "type": "main", "index": 0}]]
            }
        },
    }

    # POST: do not include readonly fields like active/meta/versionId
    return client._request("POST", "/api/v1/workflows", json_body=data)


@mcp.tool(
    description=(
        "Обновить воркфлоу (PUT): забирает текущий WF, мержит patch и отправляет "
        "целиком допустимые поля"
    )
)
def update_workflow(workflowId: str, patch: Dict[str, Any]) -> Dict[str, Any]:
    current = client._request("GET", f"/api/v1/workflows/{workflowId}")
    wf: Dict[str, Any] = current if "nodes" in current else current.get("data", current)

    allowed_keys = {
        "id",
        "versionId",
        "name",
        "nodes",
        "connections",
        "settings",
        "pinData",
        "staticData",
        "tags",
    }

    body: Dict[str, Any] = {k: v for k, v in wf.items() if k in allowed_keys}

    for k, v in (patch or {}).items():
        if k in allowed_keys:
            body[k] = v

    body.setdefault("settings", {})

    # Remove None values
    for k in list(body.keys()):
        if body[k] is None:
            del body[k]

    # Ensure forbidden/readonly keys are absent
    for k in [
        "active",
        "createdAt",
        "updatedAt",
        "isArchived",
        "triggerCount",
        "shared",
        "meta",
    ]:
        body.pop(k, None)

    return client._request("PUT", f"/api/v1/workflows/{workflowId}", json_body=body)


@mcp.tool(description="Включить/выключить воркфлоу")
def set_active(workflowId: str, active: bool = True) -> Dict[str, Any]:
    if active:
        return client._request("POST", f"/api/v1/workflows/{workflowId}/activate")
    return client._request("POST", f"/api/v1/workflows/{workflowId}/deactivate")


@mcp.tool(description="Удалить воркфлоу")
def delete_workflow(workflowId: str) -> Dict[str, Any]:
    return client._request("DELETE", f"/api/v1/workflows/{workflowId}")


if __name__ == "__main__":
    import asyncio
    from mcp.server import stdio

    asyncio.run(mcp.run(stdio.stdio_server()))

