"""Client de l'edge. Le lab appelle l'edge, jamais l'inverse."""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

import httpx

from vigie_lab.config import LabSettings


def sign(archive: bytes, key: str) -> str:
    return hmac.new(key.encode(), archive, hashlib.sha256).hexdigest()


class EdgeClient:
    def __init__(self, cfg: LabSettings, http: httpx.Client | None = None) -> None:
        """`http` : client déjà configuré (tests) ; sinon construit depuis la configuration."""
        self.cfg = cfg
        self.http = http or httpx.Client(
            base_url=cfg.edge_url.rstrip("/") + "/api/v1",
            headers={"Authorization": f"Bearer {cfg.edge_token}"},
            timeout=120.0,
        )

    def export(self) -> dict[str, Any]:
        response = self.http.get("/export/dataset")
        response.raise_for_status()
        data: dict[str, Any] = response.json()
        return data

    def training_state(self) -> dict[str, Any]:
        response = self.http.get("/mlops/training-state")
        response.raise_for_status()
        data: dict[str, Any] = response.json()
        return data

    def push_bundle(self, archive: bytes, version: str, mode: str) -> dict[str, Any]:
        """`mode` : active (champion) ou shadow (challenger, score sans alerter)."""
        if not self.cfg.bundle_hmac_key:
            raise RuntimeError("VIGIE_LAB_BUNDLE_HMAC_KEY n'est pas configuré : bundle non signé")
        response = self.http.post(
            "/models/bundles",
            params={"mode": mode},
            headers={"X-Vigie-Signature": sign(archive, self.cfg.bundle_hmac_key)},
            files={"archive": (f"{version}.tar.gz", archive, "application/gzip")},
        )
        if response.status_code >= 400:
            raise RuntimeError(f"l'edge a refusé le bundle : {response.text[:300]}")
        data: dict[str, Any] = response.json()
        return data

    def post_report(self, report: dict[str, Any]) -> None:
        response = self.http.post("/mlops/reports", json=report)
        response.raise_for_status()
