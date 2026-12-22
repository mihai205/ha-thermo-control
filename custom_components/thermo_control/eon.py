"""Minimal client for the E.ON Romania customer portal (Myline).

This is the private API behind eon.ro, not a documented one: it can change without
notice, so everything here is optional for the gas estimate.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout

_LOGGER = logging.getLogger(__name__)

BASE = "https://api2.eon.ro"
# Public key the eon.ro website sends with every request; it does not identify a user.
HEADERS = {
    "Accept": "application/json",
    "Ocp-Apim-Subscription-Key": "674e9032df9d456fa371e17a4097a5b8",
    "x-client-source": "mylineWeb",
}
TIMEOUT = ClientTimeout(total=30)
CODE_SECOND_FACTOR = "6054"
CODE_BAD_CREDENTIALS = "6101"
UTILITY_GAS = "02"


class EonError(Exception):
    """E.ON could not be reached or answered unexpectedly."""


class EonAuthError(EonError):
    """E.ON rejected the e-mail or password."""


class EonSecondFactorRequired(EonError):
    """E.ON sent a code that must be entered to finish signing in."""

    def __init__(self, session_id: str, recipient: str) -> None:
        """Keep what is needed to finish."""
        super().__init__("second factor required")
        self.session_id = session_id
        self.recipient = recipient


class EonClient:
    """Talk to E.ON with a session token that is renewed when needed."""

    def __init__(
        self,
        session: ClientSession,
        email: str,
        password: str,
        token: dict[str, Any] | None = None,
    ) -> None:
        """Create a client, optionally resuming a saved token."""
        self._session = session
        self._email = email
        self._password = password
        self.token: dict[str, Any] = dict(token or {})

    async def _send(
        self, method: str, path: str, payload: Any = None, auth: bool = False
    ) -> tuple[int, Any]:
        headers = dict(HEADERS)
        if auth:
            headers["Authorization"] = f"Bearer {self.token.get('access', '')}"
        try:
            async with self._session.request(
                method, f"{BASE}{path}", json=payload, headers=headers, timeout=TIMEOUT
            ) as response:
                try:
                    data = await response.json(content_type=None)
                except ValueError:
                    data = None
                return response.status, data
        except (ClientError, TimeoutError) as err:
            raise EonError(f"Cannot reach E.ON: {type(err).__name__}") from err

    def _accept(self, data: Any) -> bool:
        if not isinstance(data, dict):
            return False
        access = data.get("accessToken") or data.get("access_token") or data.get("token")
        if not access:
            return False
        lifetime = data.get("expiresIn") or data.get("expires_in") or 3600
        self.token = {
            "access": access,
            "expires": time.time() + float(lifetime),
            "second_factor": self.token.get("second_factor", False),
        }
        return True

    async def login(self) -> None:
        """Sign in with e-mail and password."""
        status, data = await self._send(
            "POST",
            "/users/v1/userauth/login",
            {"username": self._email, "password": self._password, "rememberMe": True},
        )
        if status == 200 and self._accept(data):
            return
        code = str(data.get("code") or "") if isinstance(data, dict) else ""
        if code == CODE_SECOND_FACTOR:
            raise EonSecondFactorRequired(
                str(data.get("description") or ""), str(data.get("secondFactorRecipient") or "")
            )
        if code == CODE_BAD_CREDENTIALS or status == 401:
            raise EonAuthError("E.ON rejected the e-mail or password")
        raise EonError(f"E.ON sign-in failed (HTTP {status}, code {code or 'none'})")

    async def finish_login(self, session_id: str, code: str) -> None:
        """Complete a sign-in with the code E.ON sent."""
        status, data = await self._send(
            "POST", "/users/v1/second-factor-auth/login", {"uuid": session_id, "code": code}
        )
        if status != 200 or not self._accept(data):
            raise EonAuthError("E.ON rejected the code")
        self.token["second_factor"] = True

    async def _renew(self) -> None:
        if self.token.get("access"):
            status, data = await self._send(
                "POST", "/users/v1/userauth/refresh-token", {"token": self.token["access"]}
            )
            if status == 200 and self._accept(data):
                return
        if self.token.get("second_factor"):
            # Signing in now would only send the user a code nobody asked for.
            raise EonAuthError("The E.ON session expired and needs a new code")
        await self.login()

    async def _get(self, path: str) -> Any:
        if self.token.get("expires", 0) < time.time() + 300:
            await self._renew()
        status, data = await self._send("GET", path, auth=True)
        if status == 401:
            await self._renew()
            status, data = await self._send("GET", path, auth=True)
        if status != 200:
            raise EonError(f"E.ON answered HTTP {status} for {path.split('/')[1]}")
        return data

    async def gas_contracts(self) -> dict[str, str]:
        """Return gas contracts as {code: label}."""
        data = await self._get("/partners/v2/account-contracts/list")
        if isinstance(data, dict):
            data = data.get("list")
        contracts: dict[str, str] = {}
        for item in data if isinstance(data, list) else []:
            if not isinstance(item, dict) or str(item.get("utilityType")) != UTILITY_GAS:
                continue
            if code := str(item.get("accountContract") or "").strip():
                contracts[code] = code
        return contracts

    async def contract(self, code: str) -> Any:
        """Return contract details, including price and PCS."""
        return await self._get(f"/partners/v2/account-contracts/{code}")

    async def meter_history(self, code: str) -> Any:
        """Return past meter readings."""
        return await self._get(f"/meterreadings/v1/meter-reading/{code}/history")

    async def reading_period(self, code: str) -> Any:
        """Return the self-reading period and current index."""
        return await self._get(f"/meterreadings/v1/meter-reading/{code}/index")

    async def invoices(self, code: str) -> Any:
        """Return invoices from the last 12 months."""
        return await self._get(f"/invoices/v1/invoices/list?accountContract={code}")
