"""Client for the new Body Chief system (bodychief.pl since November 2026).

The new shop is a Next.js storefront on top of a Medusa backend, reached
through one API gateway. Customers sign in with Clerk. Nothing here is
documented by Body Chief; it was derived from the storefront's public
JavaScript bundles and confirmed against the live public endpoints.

* ``{GATEWAY}/server/store/...`` - Medusa store routes (products, orders, carts)
* ``{GATEWAY}/dietary/...``      - the menu service (dishes, nutrition, allergens)
* authenticated calls carry the Clerk session JWT twice, as
  ``Authorization: Bearer <jwt>`` and ``x-access-token: Bearer <jwt>``

Clerk is driven through its Frontend API in "native" mode (``_is_native=1``),
the mode Clerk provides for apps without browser cookies: the client token
travels in the ``Authorization`` header instead of a cookie. The token is
long-lived and is persisted by the integration, so the password is only sent
again when Clerk forgets the client.

This module has no Home Assistant imports so it can be exercised standalone.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

GATEWAY = "https://bodychief-api-gateway-fhqo2.ondigitalocean.app"
CLERK_FAPI = "https://clerk.bodychief.pl"
SHOP_URL = "https://bodychief.pl"

USER_AGENT = "HomeAssistant-BodyChief/0.3 (+https://github.com/Uszanowanko/body-chief-assistant)"
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=45)

# Refresh the short-lived session JWT this long before it expires.
TOKEN_SKEW_SECONDS = 15


class GatewayError(Exception):
    """Any failure talking to the new Body Chief system."""


class GatewayAuthError(GatewayError):
    """Credentials were rejected, or the session can no longer be renewed."""


class GatewayCodeRequired(GatewayAuthError):
    """Clerk wants a one-time code (sent by e-mail) to trust this client.

    ``sign_in_id`` and ``client_token`` must be handed back to
    :meth:`ClerkSession.async_submit_code` together with the code.
    """

    def __init__(self, sign_in_id: str, client_token: str, strategy: str, hint: str | None):
        super().__init__(f"Clerk requires a {strategy} code")
        self.sign_in_id = sign_in_id
        self.client_token = client_token
        self.strategy = strategy
        self.hint = hint


def _jwt_exp(token: str) -> float:
    """Expiry of a JWT, without verifying it (we only use it as a cache hint)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except (IndexError, KeyError, ValueError):
        return 0.0


@dataclass
class ClerkState:
    """What has to survive a restart so the password is not re-sent."""

    client_token: str | None = None
    session_id: str | None = None


class ClerkSession:
    """Signs in with e-mail + password and mints session JWTs on demand.

    ``on_state_change`` is called whenever the client token or session id
    changes, so the caller can persist them (the config entry, in HA).
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
        state: ClerkState | None = None,
        on_state_change: Callable[[ClerkState], Awaitable[None] | None] | None = None,
    ) -> None:
        self._http = session
        self._username = username
        self._password = password
        self.state = state or ClerkState()
        self._on_state_change = on_state_change
        self._jwt: str | None = None
        self._jwt_exp = 0.0
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------ transport

    async def _fapi(
        self, path: str, form: dict[str, str] | None = None, *, client_token: str | None = None
    ) -> tuple[dict[str, Any], str | None, int]:
        url = f"{CLERK_FAPI}/v1{path}"
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        token = client_token if client_token is not None else self.state.client_token
        if token:
            headers["Authorization"] = token
        try:
            async with self._http.post(
                url,
                params={"_is_native": "1"},
                data=form or {},
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                status = resp.status
                new_token = resp.headers.get("Authorization")
                try:
                    body = await resp.json(content_type=None)
                except ValueError:
                    body = {}
        except (TimeoutError, aiohttp.ClientError) as err:
            raise GatewayError(f"Clerk request {path} failed: {err}") from err
        return body if isinstance(body, dict) else {}, new_token, status

    async def _set_state(self, client_token: str | None, session_id: str | None) -> None:
        changed = (client_token, session_id) != (self.state.client_token, self.state.session_id)
        self.state = ClerkState(client_token, session_id)
        if changed and self._on_state_change is not None:
            result = self._on_state_change(self.state)
            if asyncio.iscoroutine(result):
                await result

    # --------------------------------------------------------------- sign-in

    async def async_sign_in(self) -> None:
        """Sign in with the password; raises GatewayCodeRequired for new devices."""
        body, client_token, status = await self._fapi(
            "/client/sign_ins",
            {"strategy": "password", "identifier": self._username, "password": self._password},
            client_token="",
        )
        await self._finish_sign_in(body, client_token, status)

    async def async_submit_code(self, sign_in_id: str, client_token: str, strategy: str, code: str):
        """Complete a sign-in that needed a one-time code."""
        body, new_token, status = await self._fapi(
            f"/client/sign_ins/{sign_in_id}/attempt_second_factor",
            {"strategy": strategy, "code": code},
            client_token=client_token,
        )
        await self._finish_sign_in(body, new_token or client_token, status)

    async def _finish_sign_in(self, body: dict[str, Any], client_token: str | None, status: int):
        errors = body.get("errors") or []
        if status >= 400 or errors:
            code = (errors[0].get("code") if errors else "") or ""
            msg = (errors[0].get("long_message") or errors[0].get("message")) if errors else ""
            if status == 429 or code in ("user_locked", "too_many_requests"):
                raise GatewayAuthError(f"Account temporarily locked by Clerk: {msg or code}")
            if status >= 500:
                raise GatewayError(f"Clerk sign-in failed ({status}): {msg or code}")
            raise GatewayAuthError(msg or code or f"Sign-in rejected ({status})")

        sign_in = body.get("response") or {}
        state = sign_in.get("status")
        if state == "complete" and sign_in.get("created_session_id"):
            await self._set_state(client_token, sign_in["created_session_id"])
            self._jwt = None
            return

        if state in ("needs_second_factor", "needs_client_trust", "needs_first_factor"):
            factors = sign_in.get("supported_second_factors") or []
            email = next((f for f in factors if f.get("strategy") == "email_code"), None)
            if email is not None and client_token:
                prep, _, _ = await self._fapi(
                    f"/client/sign_ins/{sign_in['id']}/prepare_second_factor",
                    {
                        "strategy": "email_code",
                        **(
                            {"email_address_id": email["email_address_id"]}
                            if email.get("email_address_id")
                            else {}
                        ),
                    },
                    client_token=client_token,
                )
                raise GatewayCodeRequired(
                    sign_in["id"], client_token, "email_code", email.get("safe_identifier")
                )
            strategies = ", ".join(f.get("strategy", "?") for f in factors) or state
            raise GatewayAuthError(f"Sign-in needs an unsupported extra step: {strategies}")

        raise GatewayAuthError(f"Unexpected sign-in state: {state}")

    # ---------------------------------------------------------------- tokens

    async def async_token(self) -> str:
        """A valid session JWT, signing in again only when Clerk forgot us."""
        async with self._lock:
            if self._jwt and self._jwt_exp - TOKEN_SKEW_SECONDS > time.time():
                return self._jwt
            if self.state.client_token and self.state.session_id:
                body, new_token, status = await self._fapi(
                    f"/client/sessions/{self.state.session_id}/tokens"
                )
                if new_token and new_token != self.state.client_token:
                    await self._set_state(new_token, self.state.session_id)
                if status < 400 and body.get("jwt"):
                    self._jwt = body["jwt"]
                    self._jwt_exp = _jwt_exp(self._jwt)
                    return self._jwt
                if status >= 500:
                    raise GatewayError(f"Clerk token refresh failed ({status})")
                _LOGGER.debug("Clerk session gone (%s), signing in again", status)
            await self.async_sign_in()
            body, _, status = await self._fapi(f"/client/sessions/{self.state.session_id}/tokens")
            if status >= 400 or not body.get("jwt"):
                raise GatewayAuthError(f"Could not mint a session token ({status})")
            self._jwt = body["jwt"]
            self._jwt_exp = _jwt_exp(self._jwt)
            return self._jwt

    def invalidate_token(self) -> None:
        self._jwt = None


class Gateway:
    """HTTP access to the Body Chief API gateway, public or as the customer."""

    def __init__(self, session: aiohttp.ClientSession, auth: ClerkSession | None = None) -> None:
        self._http = session
        self.auth = auth

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | list[tuple[str, Any]] | None = None,
        json_body: Any = None,
        authenticated: bool = False,
        retry_on_disconnect: bool | None = None,
    ) -> Any:
        """Call the gateway and return decoded JSON.

        Reads are retried once on a stale pooled connection; writes are not,
        because a dropped write cannot be told apart from an accepted one.
        """
        if retry_on_disconnect is None:
            retry_on_disconnect = method == "GET"
        for attempt in (1, 2, 3):
            headers = {
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
                "x-medusa-locale": "pl",
            }
            if authenticated:
                if self.auth is None:
                    raise GatewayAuthError("No account configured")
                jwt = await self.auth.async_token()
                headers["Authorization"] = f"Bearer {jwt}"
                headers["x-access-token"] = f"Bearer {jwt}"
            try:
                async with self._http.request(
                    method,
                    GATEWAY + path,
                    params=params,
                    json=json_body,
                    headers=headers,
                    timeout=REQUEST_TIMEOUT,
                ) as resp:
                    status = resp.status
                    text = await resp.text()
            except aiohttp.ServerDisconnectedError as err:
                if attempt >= 2 or not retry_on_disconnect:
                    raise GatewayError(f"{method} {path} failed: {err}") from err
                continue
            except (TimeoutError, aiohttp.ClientError) as err:
                raise GatewayError(f"{method} {path} failed: {err}") from err

            if status == 401 and authenticated and attempt == 1 and self.auth is not None:
                # The JWT lives about a minute; a clock skew can expire it early.
                self.auth.invalidate_token()
                continue
            try:
                body = json.loads(text) if text else None
            except ValueError as err:
                raise GatewayError(f"{method} {path}: non-JSON response ({status})") from err
            if status == 401:
                raise GatewayAuthError(f"{method} {path} unauthorized")
            if status >= 400:
                msg = body.get("message") if isinstance(body, dict) else None
                raise GatewayError(f"{method} {path} failed ({status}): {msg or text[:200]}")
            return body
        raise GatewayError(f"{method} {path} failed after retries")

    async def get(self, path: str, **kw: Any) -> Any:
        return await self.request("GET", path, **kw)

    async def post(self, path: str, body: Any = None, **kw: Any) -> Any:
        return await self.request("POST", path, json_body=body, **kw)

    async def patch(self, path: str, body: Any = None, **kw: Any) -> Any:
        return await self.request("PATCH", path, json_body=body, **kw)
