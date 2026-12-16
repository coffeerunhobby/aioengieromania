"""Async client for the MyENGIE România mobile-app API (gwss.engie.ro).

A form POST to ``/v1/login`` returns a bearer token that authorises every other
call; the token is renewed transparently when the gateway answers 401 or 403.
Every request carries the mobile app's device headers, which the gateway
requires. The caller owns the :class:`aiohttp.ClientSession`; when none is
given, the client creates one and closes it in :meth:`EngieClient.close`.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, timedelta
from typing import Any

import aiohttp

from .const import (
    BALANCE_PATH,
    BASE_URL,
    CONSUMPTION_LOOKBACK_DAYS,
    CONSUMPTION_PATH,
    DEVICE_HEADERS,
    DIVISIONS_PATH,
    INDEX_PATH,
    INVOICE_LOOKBACK_DAYS,
    INVOICES_PATH,
    LOGIN_PATH,
    PAYMENT_LOOKBACK_DAYS,
    PAYMENTS_PATH,
    PLACES_PATH,
    REQUEST_TIMEOUT,
    SUBMIT_INDEX_PATH,
)
from .exceptions import (
    EngieAlreadyReadError,
    EngieAuthError,
    EngieConnectionError,
    EngieError,
    EngieRejectedError,
)
from .models import Invoice, Meter, Payment, Place, PointData
from .parser import (
    apply_index,
    parse_balance,
    parse_consumption,
    parse_divisions,
    parse_invoices,
    parse_payments,
    parse_places,
)


def _unreachable(err: aiohttp.ClientError) -> EngieConnectionError:
    """A fixed message: aiohttp's own text can quote the URL, which carries
    place and client numbers."""
    return EngieConnectionError(f"MyENGIE could not be reached ({type(err).__name__})")


@asynccontextmanager
async def _together() -> AsyncIterator[asyncio.TaskGroup]:
    """Run independent requests at the same time; the first failure cancels the rest.

    The failure is raised as itself rather than wrapped in an ExceptionGroup.
    """
    try:
        async with asyncio.TaskGroup() as group:
            yield group
    except ExceptionGroup as failed:
        auth = [err for err in failed.exceptions if isinstance(err, EngieAuthError)]
        raise (auth or failed.exceptions)[0]  # noqa: B904 - the group adds nothing


def _window(days: int) -> dict[str, str]:
    today = date.today()
    return {"startDate": (today - timedelta(days=days)).isoformat(), "endDate": today.isoformat()}


# "Pentru acest loc de consum avem deja un index citit înregistrat."
ALREADY_READ = "deja un index"


def rejection_reason(body: Any) -> str:
    """ENGIE's validation messages from an ``error: true`` envelope."""
    found: list[str] = []

    def collect(value: Any) -> None:
        if isinstance(value, str) and value.strip():
            found.append(value.strip())
        elif isinstance(value, list):
            for item in value:
                collect(item)
        elif isinstance(value, dict):
            for item in value.values():
                collect(item)

    if isinstance(body, dict):
        collect(body.get("errors"))
        if not found:
            collect(body.get("description"))
    # Whole sentences: ENGIE explains a refusal in about 300 characters.
    reason = " ".join("; ".join(dict.fromkeys(found)).split())[:1000]
    return reason or "no reason given"


def index_form(
    poc: str, pa: str, division: str, installation: str, serial: str | None, index: int
) -> dict[str, str]:
    """The form fields the app sends to report a meter index."""
    form = {
        "poc_number": poc,
        "pa": pa,
        "installation_number": installation,
        "division": division,
        "index": str(index),
    }
    if serial:
        form["serie_contor"] = serial
    return form


class EngieClient:
    """Talks to the MyENGIE API and returns this library's models."""

    def __init__(
        self,
        username: str,
        password: str,
        device_id: str,
        session: aiohttp.ClientSession | None = None,
        *,
        request_timeout: float = REQUEST_TIMEOUT,
        base_url: str = BASE_URL,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._username = username
        self._password = password
        self._headers = {**DEVICE_HEADERS, "Device-Id": device_id}
        self._timeout = aiohttp.ClientTimeout(total=request_timeout)
        self._session = session
        self._owns_session = session is None
        self._token: str | None = None
        self._login_lock = asyncio.Lock()
        self._logins = 0

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self) -> None:
        """Close the session if this client created it."""
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()

    # ── Auth ────────────────────────────────────────────────────────────────
    async def async_login(self) -> None:
        """Authenticate and keep the bearer token."""
        form = {"username": self._username, "password": self._password}
        try:
            async with self._get_session().post(
                self._base_url + LOGIN_PATH, data=form, headers=self._headers, timeout=self._timeout
            ) as resp:
                if resp.status >= 500:
                    raise EngieConnectionError(f"MyENGIE login failed: HTTP {resp.status}")
                body = await self._decode(resp)
                status = resp.status
        except aiohttp.ClientError as err:
            raise _unreachable(err) from err
        except TimeoutError as err:
            raise EngieConnectionError("MyENGIE did not answer the login in time") from err

        data = body.get("data") if isinstance(body, dict) else None
        token = data.get("token") if isinstance(data, dict) else None
        refused = status in (400, 401, 403, 422)
        if status >= 400 and not refused:
            # Throttled or moved: that says nothing about the password.
            raise EngieConnectionError(f"MyENGIE login failed: HTTP {status}")
        if refused or (isinstance(body, dict) and body.get("error")):
            raise EngieAuthError("Invalid e-mail or password")
        if not token:
            raise EngieAuthError("MyENGIE login returned no token")
        self._token = str(token)
        self._logins += 1

    async def _renew_token(self, login: int) -> None:
        """Log in again, once for all the requests that ran on login number ``login``."""
        async with self._login_lock:
            if self._logins == login:
                await self.async_login()

    @staticmethod
    async def _decode(resp: aiohttp.ClientResponse) -> Any:
        """Decode JSON; the gateway serves an HTML page during maintenance."""
        try:
            return await resp.json(content_type=None)
        except (aiohttp.ContentTypeError, ValueError):
            raise EngieConnectionError(
                f"MyENGIE returned a non-JSON response (HTTP {resp.status})"
            ) from None

    # ── Core request helper ─────────────────────────────────────────────────
    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        form: dict[str, str] | None = None,
    ) -> Any:
        """Issue an authenticated request, logging in again once on 401/403.

        ``form`` sends a urlencoded body instead of JSON; such requests are
        submissions, so a refusal raises :class:`EngieRejectedError` with ENGIE's
        reason rather than a bare status.
        """
        if self._token is None:
            await self._renew_token(self._logins)
        for attempt in (1, 2):
            login = self._logins
            try:
                async with self._get_session().request(
                    method,
                    self._base_url + path,
                    params={k: v for k, v in (params or {}).items() if v is not None},
                    json=payload,
                    data=form,
                    headers={**self._headers, "Authorization": f"Bearer {self._token}"},
                    timeout=self._timeout,
                ) as resp:
                    if resp.status in (401, 403) and attempt == 1:
                        await self._renew_token(login)
                        continue
                    if resp.status in (401, 403):
                        raise EngieAuthError("Session rejected by MyENGIE")
                    if form is not None and resp.status < 500:
                        body = await self._decode(resp)
                        if resp.status >= 400 or (isinstance(body, dict) and body.get("error")):
                            reason = rejection_reason(body)
                            if ALREADY_READ in reason.lower():
                                raise EngieAlreadyReadError(reason)
                            raise EngieRejectedError(reason)
                        # Only ENGIE's own envelope saying ``error: false`` confirms it.
                        if not (isinstance(body, dict) and body.get("error") is False):
                            raise EngieConnectionError("MyENGIE did not confirm the submission")
                        return body
                    if resp.status == 404:
                        return None
                    if resp.status >= 400:
                        # The path is not named: it carries account and place numbers.
                        raise EngieError(f"MyENGIE API error: HTTP {resp.status}")
                    return await self._decode(resp)
            except aiohttp.ClientError as err:
                raise _unreachable(err) from err
            except TimeoutError as err:
                raise EngieConnectionError("MyENGIE did not answer in time") from err
        raise EngieAuthError("Could not authenticate with MyENGIE")

    # ── Endpoints ───────────────────────────────────────────────────────────
    async def async_get_places(self) -> list[Place]:
        """Places of consumption on the account — the entry point for everything else."""
        return parse_places(await self._request("GET", PLACES_PATH))

    async def async_get_meters(self, poc: str, pa: str) -> list[Meter]:
        """Metered services at a place, with their last index and self-reading window."""
        meters = parse_divisions(
            await self._request("GET", DIVISIONS_PATH.format(poc=poc), {"pa": pa})
        )
        async with _together() as group:
            for meter in meters:
                group.create_task(self._fill_index(poc, pa, meter))
        return meters

    async def _fill_index(self, poc: str, pa: str, meter: Meter) -> None:
        apply_index(
            [meter],
            await self._request(
                "GET",
                INDEX_PATH.format(poc=poc),
                {
                    "division": meter.division,
                    "pa": pa,
                    "installation_number": meter.installation_number,
                    "serie_contor": meter.serial,
                },
            ),
        )

    async def async_get_consumption_payload(self, poc: str, pa: str) -> Any:
        """Billed monthly consumption, raw; see :func:`parse_consumption`."""
        return await self._request(
            "GET",
            CONSUMPTION_PATH.format(poc=poc),
            {**_window(CONSUMPTION_LOOKBACK_DAYS), "pa": pa},
        )

    async def async_get_invoices(self, poc: str, pa: str) -> list[Invoice]:
        return parse_invoices(
            await self._request(
                "GET", INVOICES_PATH.format(poc=poc), {**_window(INVOICE_LOOKBACK_DAYS), "pa": pa}
            )
        )

    async def async_get_payments(self, pa: str) -> list[Payment]:
        """Payments, per client (``pa``) rather than per place."""
        return parse_payments(
            await self._request("GET", PAYMENTS_PATH.format(pa=pa), _window(PAYMENT_LOOKBACK_DAYS))
        )

    async def async_get_balance(
        self, contract_accounts: list[str]
    ) -> tuple[float | None, dict[str, float]]:
        """(total, per-division) balance; negative means credit."""
        return parse_balance(
            await self._request(
                "POST",
                BALANCE_PATH,
                payload={"contract_account": [int(c) for c in contract_accounts]},
            )
        )

    async def async_get_point(self, place: Place) -> PointData:
        """Everything for one place of consumption except payments (shared per client).

        The independent requests run at the same time.
        """
        async with _together() as group:
            meters = group.create_task(self.async_get_meters(place.poc, place.pa))
            consumption = group.create_task(self.async_get_consumption_payload(place.poc, place.pa))
            invoices = group.create_task(self.async_get_invoices(place.poc, place.pa))
            balance = group.create_task(self._balance(place, meters))
        total, by_division = balance.result()
        return PointData(
            poc=place.poc,
            pa=place.pa,
            address=place.address,
            balance=total,
            balance_by_division=by_division,
            meters=meters.result(),
            invoices=invoices.result(),
            consumption={
                m.division: parse_consumption(consumption.result(), m.division) for m in meters.result()
            },
        )

    async def _balance(
        self, place: Place, meters: asyncio.Task[list[Meter]]
    ) -> tuple[float | None, dict[str, float]]:
        """The balance; the accounts come from the meters only when the place lists none."""
        accounts = place.contract_accounts or sorted(
            {m.contract_account for m in await meters if m.contract_account}
        )
        return await self.async_get_balance(accounts) if accounts else (None, {})

    async def async_submit_index(self, point: PointData, meter: Meter, index: int) -> None:
        """Report a self-read meter index.

        Returns only when ENGIE confirms it. Raises :class:`EngieRejectedError`
        when refused (:class:`EngieAlreadyReadError` when ENGIE already has a
        reading for the period), and :class:`EngieConnectionError` when the answer is missing
        or unconfirmed: the reading may still have arrived.
        """
        await self._request(
            "POST",
            SUBMIT_INDEX_PATH,
            form=index_form(
                point.poc, point.pa, meter.division, meter.installation_number, meter.serial, index
            ),
        )
