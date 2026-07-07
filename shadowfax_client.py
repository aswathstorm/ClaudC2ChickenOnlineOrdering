"""
shadowfax_client.py
-------------------
Client for Shadowfax's hyperlocal ("Flash") delivery API, exposing the SAME
interface as BorzoClient so app.py can treat couriers interchangeably:

    get_delivery_price(address, customer_phone=, latitude=, longitude=)
    create_delivery_order(name, phone, address, order_id=, latitude=, longitude=)
    get_order_status(provider_order_id)

⚠️ IMPORTANT — VERIFY AGAINST YOUR SHADOWFAX API DOCUMENT.
Shadowfax's hyperlocal API docs are not fully public; the exact base URL,
paths and field names are provided by Shadowfax when they issue your token.
This client follows their known hyperlocal marketplace conventions
(token auth via the `Authorization` header, order create/track/cancel with
pickup/drop lat-long), but the constants in ShadowfaxConfig below and the
payload keys in _build_order_payload MUST be checked against the PDF/portal
docs Shadowfax shared with your test token. Everything you might need to
change is isolated in this file.

Money is integer paise internally, converted at the boundary.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import requests

logger = logging.getLogger("shadowfax")


class ShadowfaxConfig:
    # ⚠️ The REAL base URLs are in the onboarding email/document Shadowfax
    # sent with your API token — they are not public. Set them via env vars:
    #   SHADOWFAX_BASE_URL_SANDBOX / SHADOWFAX_BASE_URL_PROD
    # The defaults below are placeholders and WILL fail DNS until replaced.
    SANDBOX_BASE = os.environ.get(
        "SHADOWFAX_BASE_URL_SANDBOX", "https://hlbackend-staging.shadowfax.in")
    PRODUCTION_BASE = os.environ.get(
        "SHADOWFAX_BASE_URL_PROD", "https://hlbackend.shadowfax.in")

    # ⚠️ VERIFY: endpoint paths from your doc.
    PATH_SERVICEABILITY = "/api/v1/stores/serviceability/"
    PATH_CREATE_ORDER = "/api/v1/orders/"
    PATH_ORDER_STATUS = "/api/v1/orders/{order_id}/"
    PATH_CANCEL_ORDER = "/api/v1/orders/{order_id}/cancel/"

    DEFAULT_TIMEOUT = 20

    # Fixed pickup location (same outlet as Borzo config).
    PICKUP_NAME = "C2 Chicken"
    PICKUP_ADDRESS = ("C2 Chicken, 3/5, Kamarajar Salai, Sakthi Nagar, "
                      "Ramapuram, Chennai, Tamil Nadu 600089")
    PICKUP_LANDMARK = "Opposite Indian Oil petrol bunk, near Arasamaram junction"
    PICKUP_PHONE = "918610524897"
    PICKUP_LAT = float(os.environ.get("SHOP_LAT", "13.0316"))
    PICKUP_LNG = float(os.environ.get("SHOP_LNG", "80.1795"))

    def __init__(self, auth_token: str, sandbox: bool = True):
        if not auth_token:
            raise ValueError("Shadowfax auth token is required.")
        self.auth_token = auth_token
        self.sandbox = sandbox

    @property
    def base_url(self) -> str:
        return self.SANDBOX_BASE if self.sandbox else self.PRODUCTION_BASE

    def endpoint(self, path: str, **fmt) -> str:
        return self.base_url + path.format(**fmt)


# Same result dataclasses shape as borzo_client, so app.py code is agnostic.
@dataclass
class PriceQuote:
    ok: bool
    delivery_fee_paise: int = 0
    currency: str = "INR"
    eta_text: Optional[str] = None
    raw: dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None


@dataclass
class DeliveryResult:
    ok: bool
    borzo_order_id: Optional[str] = None   # kept name for app compatibility
    tracking_url: Optional[str] = None
    status: Optional[str] = None
    eta_text: Optional[str] = None
    delivery_fee_paise: int = 0
    raw: dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None


@dataclass
class OrderStatus:
    ok: bool
    status: Optional[str] = None
    delivery_status: Optional[str] = None
    tracking_url: Optional[str] = None
    eta_text: Optional[str] = None
    courier_name: Optional[str] = None
    courier_phone: Optional[str] = None
    courier_lat: Optional[str] = None
    courier_lng: Optional[str] = None
    raw: dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None


def _rupees_to_paise(value: Any) -> int:
    if value is None:
        return 0
    try:
        return int((Decimal(str(value)) * 100).to_integral_value())
    except (InvalidOperation, ValueError, TypeError):
        logger.warning("Could not parse money value: %r", value)
        return 0


def _digits(phone: Any) -> str:
    return "".join(ch for ch in str(phone or "") if ch.isdigit())


class ShadowfaxClient:
    def __init__(self, auth_token: str, sandbox: bool = True,
                 session: Optional[requests.Session] = None):
        self.config = ShadowfaxConfig(auth_token=auth_token, sandbox=sandbox)
        self.session = session or requests.Session()
        self.session.headers.update({
            # ⚠️ VERIFY: some Shadowfax integrations use "Authorization: Token <t>",
            # others a custom header. Check your onboarding doc.
            "Authorization": f"Token {self.config.auth_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        })

    # -- request helpers ---------------------------------------------------- #
    def _request(self, method: str, url: str, payload: Optional[dict] = None
                 ) -> tuple[bool, dict, Optional[str]]:
        try:
            resp = self.session.request(
                method, url, json=payload, timeout=self.config.DEFAULT_TIMEOUT)
        except requests.exceptions.Timeout:
            return False, {}, "Shadowfax request timed out."
        except requests.exceptions.ConnectionError as exc:
            if "getaddrinfo" in str(exc) or "NameResolution" in str(exc):
                return False, {}, (
                    "Shadowfax API host not found — the base URL is wrong. "
                    "Set SHADOWFAX_BASE_URL_SANDBOX to the staging URL from "
                    "your Shadowfax onboarding email/document.")
            logger.exception("Shadowfax network error")
            return False, {}, f"Network error contacting Shadowfax: {exc}"
        except requests.exceptions.RequestException as exc:
            logger.exception("Shadowfax network error")
            return False, {}, f"Network error contacting Shadowfax: {exc}"

        try:
            data = resp.json()
        except ValueError:
            return False, {}, f"Shadowfax returned non-JSON (HTTP {resp.status_code})."

        if resp.status_code >= 400:
            msg = (data.get("message") or data.get("detail")
                   or data.get("error") or f"Shadowfax error HTTP {resp.status_code}")
            return False, data, str(msg)
        return True, data, None

    # -- payload ------------------------------------------------------------ #
    def _build_order_payload(
        self,
        delivery_address: str,
        *,
        customer_name: str = "Customer",
        customer_phone: str = "",
        order_id: Optional[int] = None,
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
    ) -> dict:
        """⚠️ VERIFY every key below against your Shadowfax API document."""
        payload: dict[str, Any] = {
            "client_order_id": f"C2-{order_id}" if order_id is not None else None,
            "order_details": {
                "order_value": 0,          # COD value; 0 = prepaid food order
                "paid": True,
            },
            "pickup_details": {
                "name": self.config.PICKUP_NAME,
                "contact_number": _digits(self.config.PICKUP_PHONE),
                "address": self.config.PICKUP_ADDRESS,
                "landmark": self.config.PICKUP_LANDMARK,
                "latitude": self.config.PICKUP_LAT,
                "longitude": self.config.PICKUP_LNG,
            },
            "drop_details": {
                "name": customer_name or "Customer",
                "contact_number": _digits(customer_phone),
                "address": delivery_address,
                "latitude": latitude,
                "longitude": longitude,
            },
        }
        return payload

    # -- public: price / serviceability -------------------------------------- #
    def get_delivery_price(self, delivery_address: str,
                           customer_phone: str = "",
                           latitude: Optional[float] = None,
                           longitude: Optional[float] = None) -> PriceQuote:
        """
        Shadowfax's hyperlocal flow is serviceability-led rather than
        quote-led: it confirms a rider can serve the pickup->drop pair and
        returns the delivery cost/SLA. ⚠️ VERIFY response keys.
        """
        if not delivery_address or not delivery_address.strip():
            return PriceQuote(ok=False, error="Delivery address is required.")

        payload = {
            "pickup_latitude": self.config.PICKUP_LAT,
            "pickup_longitude": self.config.PICKUP_LNG,
            "drop_latitude": latitude,
            "drop_longitude": longitude,
            "drop_address": delivery_address,
        }
        ok, data, err = self._request(
            "POST", self.config.endpoint(self.config.PATH_SERVICEABILITY), payload)
        if not ok:
            return PriceQuote(ok=False, raw=data, error=err)

        # ⚠️ VERIFY: fee/SLA field names.
        fee = _rupees_to_paise(data.get("delivery_charge")
                               or data.get("total_amount"))
        sla_min = data.get("sla") or data.get("eta_minutes")
        eta = f"~{int(sla_min)} min" if sla_min else None
        serviceable = data.get("serviceable", True)
        if not serviceable:
            return PriceQuote(ok=False, raw=data,
                              error="Shadowfax has no riders for this route right now.")
        return PriceQuote(ok=True, delivery_fee_paise=fee, eta_text=eta, raw=data)

    # -- public: create ------------------------------------------------------ #
    def create_delivery_order(
        self,
        customer_name: str,
        customer_phone: str,
        customer_address: str,
        order_id: Optional[int] = None,
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
    ) -> DeliveryResult:
        if not customer_address or not customer_address.strip():
            return DeliveryResult(ok=False, error="Delivery address is required.")

        payload = self._build_order_payload(
            customer_address, customer_name=customer_name,
            customer_phone=customer_phone, order_id=order_id,
            latitude=latitude, longitude=longitude)

        ok, data, err = self._request(
            "POST", self.config.endpoint(self.config.PATH_CREATE_ORDER), payload)
        if not ok:
            return DeliveryResult(ok=False, raw=data, error=err)

        # ⚠️ VERIFY: id/tracking field names.
        sfx_id = data.get("sfx_order_id") or data.get("order_id") or data.get("id")
        return DeliveryResult(
            ok=True,
            borzo_order_id=str(sfx_id) if sfx_id is not None else None,
            tracking_url=data.get("tracking_url"),
            status=data.get("status", "created"),
            delivery_fee_paise=_rupees_to_paise(data.get("delivery_charge")),
            raw=data,
        )

    # -- public: status ------------------------------------------------------ #
    def get_order_status(self, provider_order_id: str) -> OrderStatus:
        if not provider_order_id:
            return OrderStatus(ok=False, error="Missing Shadowfax order id.")

        url = self.config.endpoint(self.config.PATH_ORDER_STATUS,
                                   order_id=provider_order_id)
        ok, data, err = self._request("GET", url)
        if not ok:
            return OrderStatus(ok=False, raw=data, error=err)

        # ⚠️ VERIFY: rider/status field names.
        rider = data.get("rider") or data.get("rider_details") or {}
        return OrderStatus(
            ok=True,
            status=data.get("status"),
            delivery_status=data.get("status"),
            tracking_url=data.get("tracking_url"),
            courier_name=rider.get("name"),
            courier_phone=rider.get("contact_number") or rider.get("phone"),
            courier_lat=rider.get("latitude"),
            courier_lng=rider.get("longitude"),
            raw=data,
        )
