"""supervisor 控制面客户端（FastAPI/任务 handler 使用）。

只做 HTTP 转发，不碰共享内存与进程：所有起停动作都由 supervisor 执行（D6/D10）。
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Mapping, Optional

DEFAULT_URL = "http://127.0.0.1:8765"


class SupervisorClientError(RuntimeError):
    def __init__(self, message: str, *, status: Optional[int] = None) -> None:
        self.status = status
        super().__init__(message)


class SupervisorClient:
    def __init__(
        self,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        *,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = (
            base_url or os.getenv("QSG_SUPERVISOR_URL") or DEFAULT_URL
        ).rstrip("/")
        resolved = token if token is not None else os.getenv("QSG_SUPERVISOR_TOKEN")
        self.token = resolved or ""
        self.timeout = timeout
        if not self.token:
            raise SupervisorClientError("缺少 QSG_SUPERVISOR_TOKEN")

    def _request(
        self,
        method: str,
        path: str,
        payload: Optional[Mapping[str, Any]] = None,
        *,
        timeout: Optional[float] = None,
    ) -> Any:
        data = None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            f"{self.base_url}{path}", data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self.timeout if timeout is None else timeout
            ) as response:
                body = response.read()
        except TimeoutError as exc:
            wait = self.timeout if timeout is None else timeout
            raise SupervisorClientError(
                f"supervisor {method} {path} 超时（{wait:g}s）",
                status=None,
            ) from exc
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            raise SupervisorClientError(
                f"supervisor {method} {path} 失败（{exc.code}）：{detail}",
                status=exc.code,
            ) from exc
        except urllib.error.URLError as exc:
            raise SupervisorClientError(
                f"supervisor 不可达（{self.base_url}）：{exc.reason}"
            ) from exc
        if not body:
            return None
        return json.loads(body.decode("utf-8"))

    def health(self) -> dict:
        return self._request("GET", "/status")

    def start_chain(self, spec: Mapping[str, Any], *, timeout: float = 60.0) -> dict:
        # 服务端要等因子进程就绪（最多 timeout 秒）。HTTP 读超时必须比它长，
        # 否则客户端先断开，任务被误判为 TimeoutError，而服务端还在起链路。
        return self._request(
            "POST",
            "/chains/start",
            {"spec": dict(spec), "timeout": timeout},
            timeout=timeout + 15.0,
        )

    def stop_chain(self, task_id: str, role: str, *, purge: bool = False) -> dict:
        payload: dict[str, Any] = {"task_id": task_id, "role": role}
        if purge:
            payload["purge"] = True
        return self._request("POST", "/chains/stop", payload)

    def rotate_score(self, task_id: str, role: str) -> dict:
        return self._request(
            "POST", "/chains/rotate-score", {"task_id": task_id, "role": role}
        )

    def promote(self, task_id: str, *, release_id: Optional[str] = None) -> dict:
        """候选转正（停候选 Runner → 以 role=main 重启，因子宿主不重启）。"""
        payload: dict[str, Any] = {"task_id": task_id}
        if release_id:
            payload["release_id"] = release_id
        return self._request("POST", "/chains/promote", payload, timeout=60.0)

    def validate_factor(
        self, path: str, *, sha256: Optional[str] = None, abi_version: int = 1
    ) -> dict:
        return self._request(
            "POST",
            "/validate/factor",
            {"path": path, "sha256": sha256, "abi_version": abi_version},
        )

    def validate_score(self, path: str, *, sha256: str) -> dict:
        return self._request(
            "POST", "/validate/score", {"path": path, "sha256": sha256}
        )

    def stop_role(self, role: str) -> list[str]:
        return self._request(
            "POST", "/chains/stop-role", {"role": role}
        ).get("stopped", [])

    def list_chains(self) -> list[dict]:
        return self._request("GET", "/chains").get("chains", [])

    def reap(self) -> list[dict]:
        return self._request("POST", "/chains/reap").get("reaped", [])
