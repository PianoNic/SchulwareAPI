import json
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import HTTPException, Response
from fastapi.responses import JSONResponse
from mediatorx import IQuery, IQueryHandler

from src.api.url_guard import SafeAsyncHTTPTransport
from src.application.services.app_config_service import app_config
from src.application.services.test_token_config import get_mock_data, is_test_token
from src.infrastructure.logging_config import get_logger
from src.infrastructure.monitoring import add_breadcrumb, capture_exception, monitor_performance

logger = get_logger("mobile_proxy")

_ENDPOINT_MAP = {
    "/rest/v1/me": "user_info",
    "/rest/v1/config/settings": "settings",
    "/rest/v1/me/events": "events",
    "/rest/v1/me/absences": "absences",
    "/rest/v1/me/absencenotices": "absencenotices",
    "/rest/v1/config/lists/absenceNoticeStatus": "absencenoticestatus",
    "/rest/v1/me/exams": "exams",
    "/rest/v1/me/grades": "grades",
    "/rest/v1/me/notifications/push": "notifications",
    "/rest/v1/me/notifications/topics": "topics",
    "/rest/v1/me/lateness": "lateness",
}


@dataclass
class ProxyMobileRestQuery(IQuery[Any]):
    token: str
    target_url_path: str
    method: str
    base_url: str = ""
    query_params: list[tuple] | None = None
    body: Any = None


class ProxyMobileRestHandler(IQueryHandler[ProxyMobileRestQuery, Any]):
    @monitor_performance("mobile.proxy.request")
    async def handle(self, query: ProxyMobileRestQuery) -> Any:
        token = query.token
        method = query.method
        target_url_path = query.target_url_path
        query_params = query.query_params

        # Test-token shortcut: return mock data (never in production).
        if not app_config.is_production() and is_test_token(token):
            logger.info(f"Test token detected - returning mock data for: {target_url_path}")
            normalized_path = f"/rest/v1/{target_url_path.lstrip('/')}"
            data_type = _ENDPOINT_MAP.get(normalized_path)

            if not data_type:
                if "/me/cockpitReport/" in normalized_path:
                    parts = normalized_path.split("/")
                    report_id = int(parts[-1]) if parts[-1].isdigit() else 1
                    return JSONResponse(content=get_mock_data("cockpitreport", report_id=report_id), status_code=200)
                # Default to events for unknown endpoints
                data_type = "events"

            return JSONResponse(content=get_mock_data(data_type), status_code=200)

        target_url_path = f"/rest/v1/{target_url_path.lstrip('/')}"
        target_url = f"{query.base_url.rstrip('/')}{target_url_path}"

        add_breadcrumb(
            message=f"Mobile API proxy: {method} {target_url_path}",
            category="mobile.proxy",
            level="info",
            data={"method": method, "path": target_url_path},
        )

        request_headers = {
            "Referer": "https://schulnetz.web.app/",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36 OPR/120.0.0.0",
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
        }

        params_to_forward = {name: value for name, value in (query_params or []) if value is not None}

        try:
            async with httpx.AsyncClient(
                transport=SafeAsyncHTTPTransport(),
                trust_env=False,
                follow_redirects=False,
            ) as client:
                response = await client.request(
                    method,
                    target_url,
                    headers=request_headers,
                    params=params_to_forward,
                    json=query.body,
                )
            response.raise_for_status()
            content_type = response.headers.get("content-type", "")
            if "application/json" in content_type:
                return JSONResponse(
                    content=response.json(),
                    status_code=response.status_code,
                    headers={"Content-Type": content_type},
                )
            return Response(
                content=response.content,
                status_code=response.status_code,
                headers={"Content-Type": content_type},
            )
        except httpx.HTTPStatusError as e:
            capture_exception(
                e,
                context={
                    "api_type": "mobile_proxy",
                    "method": method,
                    "path": target_url_path,
                    "status_code": e.response.status_code,
                },
                level="warning",
            )
            raise HTTPException(
                status_code=e.response.status_code,
                detail=f"Mobile API error ({e.response.status_code}): {e.response.text}",
            )
        except httpx.RequestError as e:
            capture_exception(
                e,
                context={
                    "api_type": "mobile_proxy",
                    "method": method,
                    "path": target_url_path,
                    "error_type": "network_error",
                },
                level="error",
            )
            raise HTTPException(
                status_code=500,
                detail=f"Network error or mobile API service unavailable: {e}",
            )
        except json.JSONDecodeError as e:
            capture_exception(
                e,
                context={
                    "api_type": "mobile_proxy",
                    "method": method,
                    "path": target_url_path,
                    "error_type": "json_decode_error",
                },
                level="error",
            )
            raise HTTPException(
                status_code=500,
                detail="Mobile API returned malformed or non-JSON response.",
            )
        except Exception as e:
            capture_exception(
                e,
                context={
                    "api_type": "mobile_proxy",
                    "method": method,
                    "path": target_url_path,
                    "error_type": type(e).__name__,
                },
                level="error",
            )
            raise HTTPException(
                status_code=500,
                detail=f"An unexpected mobile API error occurred: {e}",
            )
