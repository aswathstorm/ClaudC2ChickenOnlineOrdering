# CLAUDE.md — Project context for Claude Code

## What this is
Online food-ordering system for **C2 Chicken**, a real fast-food outlet in
Ramapuram, Chennai (3/5 Kamarajar Salai, Sakthi Nagar; owner phone in
borzo_client.py). Flask + SQLite monorepo, Tailwind (CDN) templates,
auto-dispatch of delivery riders via courier APIs. Owner: Aswath (new to git;
prefers simple steps and minimal manual work). Volume: 1–2 orders/day, so
keep infrastructure light and cost near zero.

## Architecture (read README.md for details)
- `app.py` — all routes + inline SQLite schema/seeding (24 menu items, 8
  categories). Tables: settings, menu_items, orders. Money is INTEGER PAISE
  everywhere internally; rupees only at display. Cart is re-priced
  server-side; client totals are never trusted.
- `borzo_client.py` — Borzo courier API v1.8 (India cluster). Verified against
  their public docs. Sends lat/long on both pickup and drop points.
- `shadowfax_client.py` — Shadowfax hyperlocal courier, SAME interface as
  BorzoClient. ⚠️ Base URL + field names are UNVERIFIED guesses (their docs
  are private; real values are in the onboarding email Shadowfax sent with
  the token). Base URLs configurable: SHADOWFAX_BASE_URL_SANDBOX / _PROD.
- Admin portal (`/admin`) has a provider switch (Borzo/Shadowfax) persisted in
  the settings table. If the active provider's token is missing or dispatch
  fails, orders still save (status DISPATCH_FAILED / PLACED) — never lose an
  order.
- Tracking page polls `/api/order/<id>/status` every 20s: status timeline,
  rider name/phone, live Google map (shop=red, drop=green, rider=black).
- Checkout has a Google Maps draggable pin + Places autocomplete; pin lat/lng
  is stored on the order and sent to the courier.
- `/webhooks/borzo` exists but is dormant until deployed at a public URL.

## Environment variables (never hardcode secrets)
SECRET_KEY, ADMIN_PASSWORD (default admin123 — change in prod), BORZO_TOKEN,
BORZO_SANDBOX (1/0), SHADOWFAX_TOKEN, SHADOWFAX_SANDBOX,
SHADOWFAX_BASE_URL_SANDBOX, SHADOWFAX_BASE_URL_PROD, GOOGLE_MAPS_API_KEY,
SHOP_LAT, SHOP_LNG (refine to exact shop pin), BORZO_WEBHOOK_SECRET.

## Current state / next steps
1. NOT yet pushed to GitHub. Repo exists (empty):
   https://github.com/aswathstorm/ClaudC2ChickenOnlineOrdering.git
   FIRST TASK: create .gitignore (exclude *.db, .env, __pycache__/, venv/),
   verify no secrets in tracked files, then init/commit/push. Walk Aswath
   through any GitHub sign-in prompts.
2. Shadowfax live test blocked on the real base URL from their onboarding
   email. When Aswath provides their doc's endpoints/payloads, align
   shadowfax_client.py (all assumptions marked with ⚠️ VERIFY).
3. Google Maps needs key from Google Cloud project "c2projects" with Maps
   JavaScript API + Places API + Geocoding API enabled and billing on.
4. Owner's earlier Borzo + Shadowfax tokens were pasted in a chat and should
   be treated as exposed; encourage rotation, and never commit tokens.
5. If schema changes, delete local c2chicken.db (it recreates on start) or
   write a migration.

## Testing conventions used so far
- Flask test client for route-level end-to-end tests.
- Courier clients tested against mocked/fake HTTP servers (see chat history
  pattern): fake server asserts payload shape, returns canned JSON.
- Run everything with tokens unset to exercise dev fallbacks (flat ₹40 fee).

## Style
- Python: type hints, dataclasses for API results, defensive JSON parsing,
  errors returned as values (ok/error), not exceptions, for courier calls.
- Keep both courier clients interface-identical so app.py stays agnostic.
- Templates: Tailwind CDN, mobile-first, brand colors in base.html
  (ember red #D7263D, charcoal, cream, butter, leaf green).
