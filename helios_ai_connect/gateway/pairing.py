from __future__ import annotations

import secrets
import time
from typing import Any

from .authentication import generate_pairing_token
from .models import PairingOffer


class PairingManager:
    def __init__(self, service_name: str = "_HELIOS-AI._tcp.local.", ttl_seconds: int = 300):
        self.service_name = service_name
        self.ttl_seconds = max(60, int(ttl_seconds))
        self._offers: dict[str, PairingOffer] = {}
        self._code_index: dict[str, str] = {}
        self.max_code_attempts = 5
        self._failed_code_attempts = 0
        self._code_lockout_until = 0.0

    def _prune(self) -> None:
        now = time.time()
        stale = [token for token, offer in self._offers.items() if offer.expires_at <= now]
        for token in stale:
            offer = self._offers.pop(token, None)
            if offer is not None:
                self._code_index.pop(offer.pairing_code, None)

    def create_offer(self, host: str, port: int) -> PairingOffer:
        self._prune()
        token = generate_pairing_token()
        while token in self._offers:
            token = generate_pairing_token()
        code = f"{secrets.randbelow(1_000_000):06d}"
        while code in self._code_index:
            code = f"{secrets.randbelow(1_000_000):06d}"
        offer = PairingOffer(
            service=self.service_name,
            host=host,
            port=int(port),
            pairing_token=token,
            pairing_code=code,
            expires_at=time.time() + self.ttl_seconds,
        )
        self._offers[token] = offer
        self._code_index[code] = token
        return offer

    def get_offer(self, pairing_token: str) -> PairingOffer | None:
        self._prune()
        return self._offers.get(pairing_token)

    def get_offer_by_code(self, pairing_code: str) -> PairingOffer | None:
        self._prune()
        if time.time() < self._code_lockout_until:
            return None
        token = self._code_index.get(str(pairing_code or "").strip())
        offer = self._offers.get(token) if token else None
        if offer is None:
            self._failed_code_attempts += 1
            if self._failed_code_attempts >= self.max_code_attempts:
                # Too many guesses at a 6-digit code: kill outstanding
                # offers and lock code pairing briefly.
                self._offers.clear()
                self._code_index.clear()
                self._failed_code_attempts = 0
                self._code_lockout_until = time.time() + 60
            return None
        self._failed_code_attempts = 0
        return offer

    def consume(self, offer: PairingOffer) -> bool:
        """Atomically consume an offer so it can pair exactly one device."""
        return self.approve(offer.pairing_token) is not None

    def approve(self, pairing_token: str) -> PairingOffer | None:
        self._prune()
        offer = self._offers.pop(pairing_token, None)
        if offer is None:
            return None
        self._code_index.pop(offer.pairing_code, None)
        return offer

    def reject(self, pairing_token: str) -> bool:
        self._prune()
        offer = self._offers.pop(pairing_token, None)
        if offer is None:
            return False
        self._code_index.pop(offer.pairing_code, None)
        return True

    def to_qr_payload(self, offer: PairingOffer) -> dict[str, Any]:
        return offer.to_dict()
