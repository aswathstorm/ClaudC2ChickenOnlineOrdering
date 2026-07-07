# C2 Chicken — Online Ordering System

Lightweight Flask + SQLite food-ordering system for **C2 Chicken, Ramapuram, Chennai**,
with automatic delivery dispatch via the **Borzo** courier API.

## What's inside
```
c2chicken/
├── app.py              # Flask app: routes, SQLite init + menu seeding
├── borzo_client.py     # Borzo (WeFast) API wrapper — price + create order
├── requirements.txt
├── templates/
│   ├── base.html       # Shared layout (Tailwind via CDN)
│   ├── menu.html       # Mobile-first menu + localStorage cart drawer
│   ├── checkout.html   # Details form + delivery estimate + place order
│   ├── tracking.html   # Order status + Borzo live-tracking iframe
│   ├── admin_login.html
│   └── admin.html      # Orders dashboard + menu availability toggles
└── c2chicken.db        # Auto-created on first run
```

## Setup
```bash
cd c2chicken
python -m venv venv && source venv/bin/activate    # optional
pip install -r requirements.txt

# Configuration (all optional for local dev)
export SECRET_KEY="change-me-to-something-random"
export ADMIN_PASSWORD="pick-a-password"     # default: admin123
export BORZO_TOKEN="your-borzo-token"       # leave unset for dev mode
export BORZO_SANDBOX="1"                     # "1" sandbox, "0" production
export GOOGLE_MAPS_API_KEY="your-maps-key"  # enables pin-drop + live map
export SHOP_LAT="13.0316"                    # refine to your exact shop pin
export SHOP_LNG="80.1795"

python app.py
```
Open http://localhost:5000 — the database and menu seed themselves on first run.
Admin dashboard: http://localhost:5000/admin

## Maps (Google)
The checkout page shows a **draggable pin** + Chennai-biased address autocomplete;
the dragged pin's lat/long is sent to Borzo for accurate routing. The tracking
page shows a **live map** with restaurant, delivery, and rider markers.

To enable, in Google Cloud Console: create a project, enable **Maps JavaScript
API**, **Places API**, and **Geocoding API**, create an API key, enable billing,
then **restrict the key** (HTTP referrers = your domain + `localhost`, APIs =
those three). Put it in `GOOGLE_MAPS_API_KEY`. At 1–2 orders/day you'll almost
certainly stay within Google's free tier. Without the key, checkout still works
(typed address only) and the map area shows a hint.

Refine `SHOP_LAT`/`SHOP_LNG`: right-click your shop in Google Maps -> copy the
coordinates -> set the env vars.

## Testing the Borzo API directly (Postman)
The live API can't be exercised from a dev sandbox — test it from your machine.
1. New request -> POST `https://robotapitest-in.borzodelivery.com/api/business/1.8/calculate-order`
2. Header: `X-DV-Auth-Token: <your-token>` and `Content-Type: application/json`
3. Body (raw JSON): a `matter`, `vehicle_type_id`, and two `points` (see
   `borzo_client._build_order_payload` for the exact shape this app sends).
4. A `200` with `is_successful: true` and a `delivery_fee_amount` confirms your
   token + region. Swap to `create-order` to actually book a courier in sandbox.

## Webhooks (enable at deploy)
`POST /webhooks/borzo` receives Borzo status changes and updates the order
(matched via the `C2-<id>` client_order_id). It needs a public HTTPS URL, so it
only fires once deployed (or tunneled via ngrok). Until then the tracking page
**polls** `/api/order/<id>/status` every 20s, so live status works locally too.
Set `BORZO_WEBHOOK_SECRET` and configure the same secret in Borzo to authenticate
incoming calls.

## Dev mode without a Borzo token
If `BORZO_TOKEN` is unset, delivery quotes fall back to a flat ₹40 and orders
still save normally — so you can build and demo the whole flow before Borzo
onboarding is finished.

## Going to production
1. Set `BORZO_TOKEN` and `BORZO_SANDBOX="0"`.
2. In `borzo_client.py`, confirm against your Borzo dashboard docs:
   - the regional **base URL** (currently the `-in` India cluster),
   - `vehicle_type_id` (currently `8` = bike),
   - response field names (`delivery_fee_amount`, `tracking_url`),
   - the real outlet **pickup phone** (`PICKUP_PHONE`).
3. Run behind gunicorn:
   ```bash
   gunicorn -w 2 -b 0.0.0.0:8000 app:app
   ```

## Design notes
- **Money is integer paise** everywhere internally; rupees only at display.
- **Cart totals are re-priced server-side** in `/api/order` — client totals are never trusted.
- **Borzo failures don't lose orders**: a failed dispatch saves the order with
  status `DISPATCH_FAILED` for manual follow-up from the admin dashboard.
