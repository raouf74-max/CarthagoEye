from __future__ import annotations

import os
from typing import Any

import httpx

#: The bridge binds only to loopback; inside Docker the host bridge is
#: reachable through ``host.docker.internal``. When the backend itself runs
#: natively on Windows (no Docker), the same loopback bridge answers here.
LOCAL_FALLBACK_URLS: tuple[str, ...] = ("http://127.0.0.1:8765",)


class DesktopBridgeError(Exception):
    """Bridge unavailability or bridge-reported failure."""

    def __init__(
        self,
        message: str,
        status_code: int = 502,
        connection_failed: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        #: True only when the request never reached the bridge (connect-level
        #: failure), so the coordinator may safely re-arm the execute gate.
        self.connection_failed = connection_failed


class DesktopBridgeClient:
    """HTTP client forwarding runner jobs to the Windows desktop bridge."""

    def __init__(
        self,
        base_url: str,
        token: str | None = None,
        fallback_urls: tuple[str, ...] = LOCAL_FALLBACK_URLS,
        timeout: float = 900.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token or None
        self.fallback_urls = fallback_urls
        self.timeout = timeout

    def _candidate_urls(self) -> list[str]:
        urls = [self.base_url]
        if os.name == "nt":
            urls.extend(
                url for url in self.fallback_urls if url != self.base_url
            )
        return urls

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.token:
            headers["X-Bridge-Token"] = self.token
        return headers

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        content: bytes | None = None,
        content_type: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        last_error: DesktopBridgeError | None = None
        for base_url in self._candidate_urls():
            url = f"{base_url}{path}"
            try:
                with httpx.Client(
                    timeout=httpx.Timeout(timeout or self.timeout, connect=5.0)
                ) as client:
                    response = client.request(
                        method,
                        url,
                        json=json_body,
                        content=content,
                        headers=self._headers()
                        | (
                            {"Content-Type": content_type}
                            if content_type
                            else {}
                        ),
                    )
            except httpx.ConnectTimeout:
                last_error = DesktopBridgeError(
                    f"The Windows desktop bridge at {base_url} did not accept "
                    "the connection in time.",
                    504,
                    connection_failed=True,
                )
                continue
            except httpx.ConnectError:
                last_error = DesktopBridgeError(
                    f"Could not reach the Windows desktop bridge at {base_url}. "
                    "Start desktop_bridge with start-bridge.bat.",
                    502,
                    connection_failed=True,
                )
                continue
            except httpx.TimeoutException:
                last_error = DesktopBridgeError(
                    f"The Windows desktop bridge at {base_url} timed out while "
                    "it may still be executing the job.",
                    504,
                )
                continue
            except httpx.RequestError:
                last_error = DesktopBridgeError(
                    f"Could not reach the Windows desktop bridge at {base_url}. "
                    "Start desktop_bridge with start-bridge.bat.",
                    502,
                    connection_failed=True,
                )
                continue

            if response.status_code >= 400:
                detail = f"The desktop bridge returned HTTP {response.status_code}."
                try:
                    payload = response.json()
                    if isinstance(payload, dict) and payload.get("detail"):
                        detail = str(payload["detail"])
                except ValueError:
                    pass
                raise DesktopBridgeError(detail, response.status_code)
            try:
                data = response.json()
            except ValueError as exc:
                raise DesktopBridgeError(
                    "The desktop bridge returned a non-JSON response.", 502
                ) from exc
            if not isinstance(data, dict):
                raise DesktopBridgeError(
                    "The desktop bridge returned an unexpected response.", 502
                )
            return data
        raise last_error or DesktopBridgeError(
            "The Windows desktop bridge is unavailable.", 502
        )

    # ------------------------------------------------------------ endpoints
    def get_status(self) -> dict[str, Any]:
        return self.request("GET", "/api/v1/runners/status", timeout=30.0)

    def prepare(self, engine: str, payload: bytes) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/api/v1/runners/{engine}/prepare",
            content=payload,
            content_type="application/octet-stream",
            timeout=120.0,
        )

    def execute(self, engine: str, job_id: str) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/api/v1/runners/{engine}/execute",
            json_body={"job_id": job_id},
            timeout=self.timeout,
        )
