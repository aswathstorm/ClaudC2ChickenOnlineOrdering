"""
borzo_client.py
---------------
A thin, well-behaved wrapper around the Borzo (formerly WeFast) Delivery API.

Borzo exposes a JSON REST API. Authentication is a single token sent in the
`X-DV-Auth-Token` header. The two endpoints we care about:

  * POST /api/business/1.5/calculate-order   -> price estimate (does NOT create an order)
  * POST /api/business/1.5/create-order       -> actually books a courier

Both take the same "order" shape: a list of `points` (point 1 = pickup,
point 2 = drop-off) plus matter/contact details.

Sandbox base URL : https://robotapitest-in.borzodelivery.com
Production base  : https://robotapi-in.borzodelivery.com

NOTE: Borzo runs region-specific clusters (in / ru / br / ...). The `-in`
cluster above is the India region, which is correct for Chennai. Confirm
your exact base URL + token in your Borzo client dashboard, because the
token is bound to a specific region and environment.

All monetary values returned by Borzo are decimal strings of rupees
(e.g. "49.00"). We convert to integer paise at the boundary so the rest of
the app never touches floats.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import requests

logger = logging.getLogger("borzo")


# --------------------------------------------------------------------------- #
#  Configuration
# --------------------------------------------------------------------------- #
class BorzoConfig:
    """Holds environment-specific settings. Swap `sandbox=False` for prod."""

    SANDBOX_BASE = "https://robotapitest-in.borzodelivery.com"
    PRODUCTION_BASE = "https://robot-in.borzodelivery.com"

    API_VERSION = "1.8"
    DEFAULT_TIMEOUT = 20  # seconds

    # Fixed pickup location for the outlet.
    PICKUP_ADDRESS = ("C2 Chicken, 3/5, Kamarajar Salai, Sakthi Nagar, "
                      "Ramapuram, Chennai, Tamil Nadu 600089")
    # Landmark helps the courier find the pickup; sent as a note on point 1.
    PICKUP_NOTE = "Opposite Indian Oil petrol bunk, near Arasamaram junction"
    PICKUP_CONTACT_NAME = "C2 Chicken"
    PICKUP_PHONE = "918610524897"  # +91 86105 24897
    # Shop coordinates — refine by dropping a pin on the shop in Google Maps.
    PICKUP_LAT = float(os.environ.get("SHOP_LAT", "13.0316"))
    PICKUP_LNG = float(os.environ.get("SHOP_LNG", "80.1795"))

    def __init__(self, auth_token: str, sandbox: bool = True):
        if not auth_token:
            raise ValueError("Borzo auth token is required.")
        self.auth_token = auth_token
        self.sandbox = sandbox

    @property
    def base_url(self) -> str:
        return self.SANDBOX_BASE if self.sandbox else self.PRODUCTION_BASE

    def endpoint(self, path: str) -> str:
        return f"{self.base_url}/api/business/{self.API_VERSION}/{path.lstrip('/')}"


# --------------------------------------------------------------------------- #
#  Result objects
# --------------------------------------------------------------------------- #
@dataclass
class PriceQuote:
    ok: bool
    delivery_fee_paise: int = 0
    currency: str = "INR"
    eta_text: Optional[str] = None          # human-friendly ETA, e.g. "~35 min"
    raw: dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None


@dataclass
class DeliveryResult:
    ok: bool
    borzo_order_id: Optional[str] = None
    tracking_url: Optional[str] = None
    status: Optional[str] = None
    eta_text: Optional[str] = None
    delivery_fee_paise: int = 0
    raw: dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None


@dataclass
class OrderStatus:
    ok: bool
    status: Optional[str] = None            # Borzo order status, e.g. "active"
    delivery_status: Optional[str] = None   # drop-point delivery status
    tracking_url: Optional[str] = None
    eta_text: Optional[str] = None
    courier_name: Optional[str] = None
    courier_phone: Optional[str] = None
    courier_lat: Optional[str] = None
    courier_lng: Optional[str] = None
    raw: dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None


# --------------------------------------------------------------------------- #
#  Helpers
# --------------------------------------------------------------------------- #
def _rupees_to_paise(value: Any) -> int:
    """Convert Borzo's decimal-string rupees to integer paise, safely."""
    if value is None:
        return 0
    try:
        return int((Decimal(str(value)) * 100).to_integral_value())
    except (InvalidOperation, ValueError, TypeError):
        logger.warning("Could not parse money value: %r", value)
        return 0


def _eta_from_iso(iso_str: Any) -> Optional[str]:
    """
    Turn an ISO-8601 arrival timestamp into a short, human ETA relative to now,
    e.g. "~35 min". Returns None if it can't be parsed or is in the past.
    """
    if not iso_str:
        return None
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(str(iso_str))
    except ValueError:
        return None
    now = datetime.now(dt.tzinfo or timezone.utc)
    minutes = int((dt - now).total_seconds() // 60)
    if minutes < 0:
        return None
    if minutes < 60:
        return f"~{max(minutes, 1)} min"
    h, m = divmod(minutes, 60)
    return f"~{h} hr {m} min" if m else f"~{h} hr"


def _drop_point(order: dict) -> dict:
    """Return the last point (drop-off) of an order, or {}."""
    points = order.get("points") or []
    return points[-1] if points else {}


def _normalize_phone(phone: Any) -> str:
    """Borzo expects digits (optionally with country code). Strip the rest."""
    if not phone:
        return ""
    digits = "".join(ch for ch in str(phone) if ch.isdigit())
    return digits


# --------------------------------------------------------------------------- #
#  Client
# --------------------------------------------------------------------------- #
class BorzoClient:
    """
    Usage:
        client = BorzoClient(auth_token="...", sandbox=True)
        quote = client.get_delivery_price("12 Foo St, Chennai")
        if quote.ok:
            result = client.create_delivery_order(name, phone, address, order_id=42)
    """

    def __init__(self, auth_token: str, sandbox: bool = True,
                 session: Optional[requests.Session] = None):
        self.config = BorzoConfig(auth_token=auth_token, sandbox=sandbox)
        self.session = session or requests.Session()
        self.session.headers.update({
            "X-DV-Auth-Token": self.config.auth_token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        })

    # -- internal request helper ------------------------------------------- #
    def _post(self, path: str, payload: dict) -> tuple[bool, dict, Optional[str]]:
        url = self.config.endpoint(path)
        try:
            resp = self.session.post(
                url, json=payload, timeout=self.config.DEFAULT_TIMEOUT
            )
        except requests.exceptions.Timeout:
            return False, {}, "Borzo request timed out."
        except requests.exceptions.RequestException as exc:
            logger.exception("Borzo network error")
            return False, {}, f"Network error contacting Borzo: {exc}"

        # Borzo returns JSON even on errors; parse defensively.
        try:
            data = resp.json()
        except ValueError:
            return False, {}, f"Borzo returned non-JSON (HTTP {resp.status_code})."

        if not data.get("is_successful", False):
            # Borzo nests errors under "errors" and/or "parameter_errors".
            errors = data.get("errors") or data.get("parameter_errors") or []
            msg = "; ".join(str(e) for e in errors) if errors else \
                  f"Borzo rejected the request (HTTP {resp.status_code})."
            return False, data, msg

        return True, data, None

    def _get(self, path: str, params: dict | None = None) -> tuple[bool, dict, Optional[str]]:
        url = self.config.endpoint(path)
        try:
            resp = self.session.get(
                url, params=params or {}, timeout=self.config.DEFAULT_TIMEOUT
            )
        except requests.exceptions.Timeout:
            return False, {}, "Borzo request timed out."
        except requests.exceptions.RequestException as exc:
            logger.exception("Borzo network error")
            return False, {}, f"Network error contacting Borzo: {exc}"

        try:
            data = resp.json()
        except ValueError:
            return False, {}, f"Borzo returned non-JSON (HTTP {resp.status_code})."

        if not data.get("is_successful", False):
            errors = data.get("errors") or []
            msg = "; ".join(str(e) for e in errors) if errors else \
                  f"Borzo request failed (HTTP {resp.status_code})."
            return False, data, msg
        return True, data, None
    def _build_order_payload(
        self,
        delivery_address: str,
        *,
        customer_name: str = "Customer",
        customer_phone: str = "",
        order_id: Optional[int] = None,
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
        matter: str = "Food order from C2 Chicken",
    ) -> dict:
        """
        Builds the two-point order body shared by calculate + create.
        Point 1 = pickup (the outlet), Point 2 = drop-off (the customer).
        If latitude/longitude are given for the drop, they are sent alongside
        the address — coordinates take priority and improve routing accuracy.
        """
        client_order_id = f"C2-{order_id}" if order_id is not None else None
        cust_phone = _normalize_phone(customer_phone) or _normalize_phone(self.config.PICKUP_PHONE)

        drop_point: dict[str, Any] = {
            "address": delivery_address,
            "contact_person": {
                "name": customer_name or "Customer",
                "phone": cust_phone,
            },
        }
        if latitude is not None and longitude is not None:
            drop_point["latitude"] = float(latitude)
            drop_point["longitude"] = float(longitude)

        payload: dict[str, Any] = {
            "matter": matter,
            "vehicle_type_id": 8,  # 8 = Motorbike (up to 20 kg) on the IN cluster
            "total_weight_kg": 1,
            "points": [
                {
                    "address": self.config.PICKUP_ADDRESS,
                    "note": self.config.PICKUP_NOTE,
                    "latitude": self.config.PICKUP_LAT,
                    "longitude": self.config.PICKUP_LNG,
                    "contact_person": {
                        "name": self.config.PICKUP_CONTACT_NAME,
                        "phone": _normalize_phone(self.config.PICKUP_PHONE),
                    },
                },
                drop_point,
            ],
        }
        if client_order_id:
            drop_point["client_order_id"] = client_order_id
        return payload

    # -- public: price estimate -------------------------------------------- #
    def get_delivery_price(self, delivery_address: str,
                           customer_phone: str = "",
                           latitude: Optional[float] = None,
                           longitude: Optional[float] = None) -> PriceQuote:
        """
        Ask Borzo what a delivery to `delivery_address` would cost.
        Does not create an order. Returns a PriceQuote.
        """
        if not delivery_address or not delivery_address.strip():
            return PriceQuote(ok=False, error="Delivery address is required.")

        payload = self._build_order_payload(delivery_address,
                                            customer_phone=customer_phone,
                                            latitude=latitude, longitude=longitude)
        ok, data, err = self._post("calculate-order", payload)
        if not ok:
            return PriceQuote(ok=False, raw=data, error=err)

        order = data.get("order", {}) or {}
        fee = _rupees_to_paise(order.get("delivery_fee_amount"))
        drop = _drop_point(order)
        eta = _eta_from_iso(drop.get("estimated_arrival_datetime"))
        return PriceQuote(
            ok=True,
            delivery_fee_paise=fee,
            currency="INR",
            eta_text=eta,
            raw=data,
        )

    # -- public: create order ---------------------------------------------- #
    def create_delivery_order(
        self,
        customer_name: str,
        customer_phone: str,
        customer_address: str,
        order_id: Optional[int] = None,
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
    ) -> DeliveryResult:
        """
        Book a courier with Borzo. Returns DeliveryResult containing the
        Borzo order id and a tracking URL on success.
        """
        if not customer_address or not customer_address.strip():
            return DeliveryResult(ok=False, error="Delivery address is required.")

        payload = self._build_order_payload(
            customer_address,
            customer_name=customer_name,
            customer_phone=customer_phone,
            order_id=order_id,
            latitude=latitude,
            longitude=longitude,
        )
        ok, data, err = self._post("create-order", payload)
        if not ok:
            return DeliveryResult(ok=False, raw=data, error=err)

        order = data.get("order", {}) or {}
        borzo_id = order.get("order_id") or order.get("order_name")
        drop = _drop_point(order)
        tracking_url = drop.get("tracking_url") or order.get("tracking_url")
        eta = (_eta_from_iso(drop.get("arrival_finish_datetime"))
               or _eta_from_iso(drop.get("arrival_start_datetime")))

        return DeliveryResult(
            ok=True,
            borzo_order_id=str(borzo_id) if borzo_id is not None else None,
            tracking_url=tracking_url,
            status=order.get("status"),
            eta_text=eta,
            delivery_fee_paise=_rupees_to_paise(order.get("delivery_fee_amount")),
            raw=data,
        )

    # -- public: poll order status + courier location ---------------------- #
    def get_order_status(self, borzo_order_id: str) -> OrderStatus:
        """
        Fetch the current status of an order, plus courier location/ETA when
        the courier is on the way. Backs the tracking page's polling.

        Uses the documented `orders` list method filtered by order id.
        """
        if not borzo_order_id:
            return OrderStatus(ok=False, error="Missing Borzo order id.")

        ok, data, err = self._get("orders", {"order_id": borzo_order_id})
        if not ok:
            return OrderStatus(ok=False, raw=data, error=err)

        orders = data.get("orders") or []
        if not orders:
            return OrderStatus(ok=False, raw=data, error="Order not found.")
        order = orders[0]

        drop = _drop_point(order)
        courier = order.get("courier") or {}
        delivery = (drop.get("delivery") or {})
        eta = (_eta_from_iso(drop.get("arrival_finish_datetime"))
               or _eta_from_iso(drop.get("estimated_arrival_datetime")))
        full_name = " ".join(
            p for p in [courier.get("name"), courier.get("surname")] if p
        ) or None

        return OrderStatus(
            ok=True,
            status=order.get("status"),
            delivery_status=delivery.get("status"),
            tracking_url=drop.get("tracking_url"),
            eta_text=eta,
            courier_name=full_name,
            courier_phone=courier.get("phone"),
            courier_lat=courier.get("latitude"),
            courier_lng=courier.get("longitude"),
            raw=data,
        )
