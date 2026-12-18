"""The service's side of the proxy's admin API."""

from __future__ import annotations

from collections.abc import Sequence

import httpx

from tanuki.proxy.usage import Usage


class ProxyAdmin:
    def __init__(self, url: str, admin_token: str, http: httpx.Client | None = None):
        self.url = url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {admin_token}"}
        self._http = http or httpx.Client(timeout=30)

    def register(self, token: str, job_id: int, budget_usd: float, models: Sequence[str]) -> None:
        r = self._http.post(f"{self.url}/admin/jobs", headers=self._headers, json={
            "token": token, "job_id": job_id, "budget_usd": budget_usd, "models": list(models)})
        r.raise_for_status()

    def usage(self, token: str) -> Usage:
        r = self._http.get(f"{self.url}/admin/jobs/{token}", headers=self._headers)
        r.raise_for_status()
        return Usage.from_dict(r.json())

    def unregister(self, token: str) -> Usage:
        r = self._http.delete(f"{self.url}/admin/jobs/{token}", headers=self._headers)
        r.raise_for_status()
        return Usage.from_dict(r.json())
