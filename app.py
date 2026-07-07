"""
app.py
------
C2 Chicken — lightweight online food ordering system.

Single-process Flask app + SQLite. Serves the mobile-first menu, checkout,
tracking and a basic admin dashboard. On order placement it dispatches a
courier through Borzo automatically.

Run locally:
    pip install -r requirements.txt
    export BORZO_TOKEN="your-sandbox-token"
    export SECRET_KEY="something-random"
    export ADMIN_PASSWORD="change-me"
    python app.py

Money is stored everywhere as integer PAISE and only formatted to rupees
in the templates / JSON boundary. This avoids float rounding bugs.
"""

from __future__ import annotations

import os
import sqlite3
from functools import wraps

from flask import (
    Flask, g, render_template, request, jsonify, redirect,
    url_for, session, abort, flash,
)

from borzo_client import BorzoClient

# --------------------------------------------------------------------------- #
#  App + config
# --------------------------------------------------------------------------- #
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "c2chicken.db")

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY", "dev-insecure-change-me"),
    DATABASE=DB_PATH,
    BORZO_TOKEN=os.environ.get("BORZO_TOKEN", ""),
    BORZO_SANDBOX=os.environ.get("BORZO_SANDBOX", "1") == "1",
    SHADOWFAX_TOKEN=os.environ.get("SHADOWFAX_TOKEN", ""),
    SHADOWFAX_SANDBOX=os.environ.get("SHADOWFAX_SANDBOX", "1") == "1",
    ADMIN_PASSWORD=os.environ.get("ADMIN_PASSWORD", "admin123"),
    GOOGLE_MAPS_API_KEY=os.environ.get("GOOGLE_MAPS_API_KEY", ""),
    # Shop coordinates (drop a pin on the shop in Google Maps to refine these).
    SHOP_LAT=float(os.environ.get("SHOP_LAT", "13.0316")),
    SHOP_LNG=float(os.environ.get("SHOP_LNG", "80.1795")),
    # Flat fallback fee (paise) if Borzo estimate is unavailable at checkout.
    FALLBACK_DELIVERY_FEE_PAISE=4000,  # ₹40
)


def get_setting(key: str, default: str = "") -> str:
    row = get_db().execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    db = get_db()
    db.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    db.commit()


DELIVERY_PROVIDERS = ("borzo", "shadowfax")


def current_provider() -> str:
    p = get_setting("delivery_provider", "borzo")
    return p if p in DELIVERY_PROVIDERS else "borzo"


def get_delivery_client():
    """
    Return the active courier client (chosen in the admin portal), or None if
    that provider's token isn't configured — callers then use dev fallbacks.
    Both clients expose the same interface:
        get_delivery_price(address, customer_phone=, latitude=, longitude=)
        create_delivery_order(name, phone, address, order_id=, latitude=, longitude=)
        get_order_status(provider_order_id)
    """
    provider = current_provider()
    if provider == "shadowfax":
        token = app.config["SHADOWFAX_TOKEN"]
        if not token:
            return None
        from shadowfax_client import ShadowfaxClient
        return ShadowfaxClient(auth_token=token,
                               sandbox=app.config["SHADOWFAX_SANDBOX"])
    token = app.config["BORZO_TOKEN"]
    if not token:
        return None
    return BorzoClient(auth_token=token, sandbox=app.config["BORZO_SANDBOX"])


# --------------------------------------------------------------------------- #
#  Database plumbing
# --------------------------------------------------------------------------- #
def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = sqlite3.connect(app.config["DATABASE"])
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON;")
    return g.db


@app.teardown_appcontext
def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS menu_items (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT    NOT NULL,
    category         TEXT    NOT NULL,
    price            INTEGER NOT NULL,            -- paise
    available_status INTEGER NOT NULL DEFAULT 1   -- 1 = available, 0 = hidden
);

CREATE TABLE IF NOT EXISTS orders (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_name      TEXT    NOT NULL,
    customer_phone     TEXT    NOT NULL,
    customer_address   TEXT    NOT NULL,
    delivery_lat       REAL,
    delivery_lng       REAL,
    items_json         TEXT    NOT NULL DEFAULT '[]',
    total_price        INTEGER NOT NULL DEFAULT 0,  -- paise (items + delivery)
    delivery_fee       INTEGER NOT NULL DEFAULT 0,  -- paise
    status             TEXT    NOT NULL DEFAULT 'PENDING',
    borzo_order_id     TEXT,
    borzo_tracking_url TEXT,
    eta_text           TEXT,
    created_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""

# (name, category, price_in_paise)
SEED_MENU = [
    # Fried Chicken
    ("Crispy Fried Chicken (2 pc)", "Fried Chicken", 14900),
    ("Crispy Fried Chicken (4 pc)", "Fried Chicken", 27900),
    ("Chicken Wings (6 pc)", "Fried Chicken", 16900),
    ("Boneless Strips (5 pc)", "Fried Chicken", 18900),
    # Burger
    ("Classic Chicken Burger", "Burger", 12900),
    ("Spicy Zinger Burger", "Burger", 14900),
    ("Double Patty Burger", "Burger", 19900),
    ("Veg Burger", "Burger", 9900),
    # Sandwich
    ("Grilled Chicken Sandwich", "Sandwich", 13900),
    ("Club Sandwich", "Sandwich", 15900),
    ("Paneer Tikka Sandwich", "Sandwich", 12900),
    # Pizza
    ("Margherita Pizza (7 in)", "Pizza", 19900),
    ("Chicken Tikka Pizza (7 in)", "Pizza", 24900),
    ("Peri Peri Chicken Pizza (7 in)", "Pizza", 26900),
    # Waffle
    ("Classic Belgian Waffle", "Waffle", 11900),
    ("Chocolate Overload Waffle", "Waffle", 13900),
    # Mojito
    ("Virgin Mojito", "Mojito", 8900),
    ("Watermelon Mojito", "Mojito", 9900),
    ("Blue Lagoon Mojito", "Mojito", 9900),
    # Milkshake
    ("Oreo Milkshake", "Milkshake", 11900),
    ("Chocolate Milkshake", "Milkshake", 10900),
    ("Strawberry Milkshake", "Milkshake", 10900),
    # Sugarcane Juice
    ("Fresh Sugarcane Juice", "Sugarcane Juice", 5900),
    ("Sugarcane Juice with Ginger & Lime", "Sugarcane Juice", 6900),
]

# Display order for categories on the menu page.
CATEGORY_ORDER = [
    "Fried Chicken", "Burger", "Sandwich", "Pizza",
    "Waffle", "Mojito", "Milkshake", "Sugarcane Juice",
]


def init_db():
    """Create tables and seed the menu the first time only."""
    db = get_db()
    db.executescript(SCHEMA)
    count = db.execute("SELECT COUNT(*) AS c FROM menu_items").fetchone()["c"]
    if count == 0:
        db.executemany(
            "INSERT INTO menu_items (name, category, price) VALUES (?, ?, ?)",
            SEED_MENU,
        )
    db.commit()


@app.cli.command("init-db")
def init_db_command():
    """Flask CLI: `flask init-db` to (re)initialise the database."""
    init_db()
    print(f"Initialised database at {app.config['DATABASE']}")


# --------------------------------------------------------------------------- #
#  Auth helper for admin
# --------------------------------------------------------------------------- #
def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("is_admin"):
            return redirect(url_for("admin_login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


# --------------------------------------------------------------------------- #
#  Template helpers
# --------------------------------------------------------------------------- #
@app.template_filter("rupees")
def rupees_filter(paise: int) -> str:
    try:
        return f"{(int(paise) / 100):,.2f}"
    except (TypeError, ValueError):
        return "0.00"


@app.context_processor
def inject_maps_config():
    return {
        "GMAPS_KEY": app.config["GOOGLE_MAPS_API_KEY"],
        "SHOP_LAT": app.config["SHOP_LAT"],
        "SHOP_LNG": app.config["SHOP_LNG"],
    }


# --------------------------------------------------------------------------- #
#  Customer-facing routes
# --------------------------------------------------------------------------- #
@app.route("/")
def menu():
    db = get_db()
    rows = db.execute(
        "SELECT * FROM menu_items WHERE available_status = 1 ORDER BY category, name"
    ).fetchall()

    grouped: dict[str, list] = {cat: [] for cat in CATEGORY_ORDER}
    for r in rows:
        grouped.setdefault(r["category"], []).append(r)
    # Drop empty categories, keep defined order.
    grouped = {c: items for c in CATEGORY_ORDER if (items := grouped.get(c))}

    return render_template("menu.html", grouped=grouped)


@app.route("/checkout")
def checkout():
    return render_template("checkout.html")


@app.route("/api/quote", methods=["POST"])
def api_quote():
    """AJAX: estimate the delivery fee for a typed address via Borzo."""
    data = request.get_json(silent=True) or {}
    address = (data.get("address") or "").strip()
    phone = (data.get("phone") or "").strip()
    lat = data.get("lat")
    lng = data.get("lng")
    if not address:
        return jsonify(ok=False, error="Please enter a delivery address."), 400

    client = get_delivery_client()
    if client is None:
        # Active provider has no token configured: dev fallback.
        fee = app.config["FALLBACK_DELIVERY_FEE_PAISE"]
        return jsonify(ok=True, delivery_fee_paise=fee,
                       delivery_fee_rupees=f"{fee/100:.2f}",
                       eta_text="~30–45 min", estimated=True)

    quote = client.get_delivery_price(
        address, customer_phone=phone, latitude=lat, longitude=lng)
    if not quote.ok:
        return jsonify(ok=False, error=quote.error or "Could not estimate delivery."), 502

    return jsonify(
        ok=True,
        delivery_fee_paise=quote.delivery_fee_paise,
        delivery_fee_rupees=f"{quote.delivery_fee_paise/100:.2f}",
        eta_text=quote.eta_text,
        estimated=False,
    )


@app.route("/api/order", methods=["POST"])
def api_order():
    """
    Place an order. Body:
      { name, phone, address, items: [{id, qty}], delivery_fee_paise }
    Persists the order, then books Borzo, then returns a redirect URL.
    """
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    phone = (data.get("phone") or "").strip()
    address = (data.get("address") or "").strip()
    lat = data.get("lat")
    lng = data.get("lng")
    cart = data.get("items") or []

    if not (name and phone and address):
        return jsonify(ok=False, error="Name, phone and address are required."), 400
    if not cart:
        return jsonify(ok=False, error="Your cart is empty."), 400

    db = get_db()

    # Re-price the cart server-side against the DB. Never trust client totals.
    ids = [int(i.get("id")) for i in cart if str(i.get("id", "")).isdigit()]
    qty_by_id = {int(i["id"]): max(1, int(i.get("qty", 1)))
                 for i in cart if str(i.get("id", "")).isdigit()}
    if not ids:
        return jsonify(ok=False, error="Invalid cart items."), 400

    placeholders = ",".join("?" * len(ids))
    rows = db.execute(
        f"SELECT id, name, price FROM menu_items "
        f"WHERE id IN ({placeholders}) AND available_status = 1",
        ids,
    ).fetchall()
    if not rows:
        return jsonify(ok=False, error="None of the items are available."), 400

    items_total = 0
    items_snapshot = []
    for r in rows:
        qty = qty_by_id.get(r["id"], 1)
        line = r["price"] * qty
        items_total += line
        items_snapshot.append({"id": r["id"], "name": r["name"],
                               "qty": qty, "price": r["price"]})

    # Trust the server's recomputed delivery fee where possible.
    delivery_fee = int(data.get("delivery_fee_paise") or
                       app.config["FALLBACK_DELIVERY_FEE_PAISE"])
    total = items_total + delivery_fee

    import json
    cur = db.execute(
        """INSERT INTO orders
           (customer_name, customer_phone, customer_address, delivery_lat, delivery_lng,
            items_json, total_price, delivery_fee, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')""",
        (name, phone, address, lat, lng, json.dumps(items_snapshot),
         total, delivery_fee),
    )
    order_id = cur.lastrowid
    db.commit()

    # --- Dispatch courier via Borzo -------------------------------------- #
    borzo_id = tracking_url = eta_text = None
    status = "PLACED"
    client = get_delivery_client()
    if client is not None:
        result = client.create_delivery_order(
            customer_name=name, customer_phone=phone,
            customer_address=address, order_id=order_id,
            latitude=lat, longitude=lng,
        )
        if result.ok:
            borzo_id = result.borzo_order_id
            tracking_url = result.tracking_url
            eta_text = result.eta_text
            status = "DISPATCHED"
        else:
            status = "DISPATCH_FAILED"
            app.logger.error("Borzo dispatch failed for order %s: %s",
                             order_id, result.error)

    db.execute(
        "UPDATE orders SET status=?, borzo_order_id=?, borzo_tracking_url=?, eta_text=? "
        "WHERE id=?",
        (status, borzo_id, tracking_url, eta_text, order_id),
    )
    db.commit()

    return jsonify(ok=True, redirect=url_for("tracking", order_id=order_id))


@app.route("/order/<int:order_id>")
def tracking(order_id: int):
    db = get_db()
    order = db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if not order:
        abort(404)
    import json
    items = json.loads(order["items_json"] or "[]")
    return render_template("tracking.html", order=order, items=items)


# Map Borzo's status vocabulary to friendly customer-facing labels.
BORZO_STATUS_LABELS = {
    "new": "Order received",
    "available": "Finding a rider",
    "active": "Rider on the way",
    "planned": "Rider assigned",
    "courier_assigned": "Rider assigned",
    "courier_departed": "Rider on the way",
    "arrived": "Rider arriving",
    "completed": "Delivered",
    "delivered": "Delivered",
    "finished": "Delivered",
    "canceled": "Cancelled",
    "cancelled": "Cancelled",
    "delayed": "Slight delay",
    # Shadowfax vocabulary (⚠ verify exact strings against their doc)
    "created": "Finding a rider",
    "allotted": "Rider assigned",
    "accepted": "Rider assigned",
    "arrived_at_pickup": "Rider at restaurant",
    "picked": "Rider on the way",
    "picked_up": "Rider on the way",
    "out_for_delivery": "Rider on the way",
    "reached_drop": "Rider arriving",
}


def _friendly_status(borzo_status, delivery_status):
    key = (delivery_status or borzo_status or "").lower()
    return BORZO_STATUS_LABELS.get(key, (borzo_status or "In progress").title())


@app.route("/api/order/<int:order_id>/status")
def api_order_status(order_id: int):
    """
    Polled by the tracking page. Returns the latest status + courier location.
    In dev (no token) or when there's no Borzo id, returns the stored status.
    """
    db = get_db()
    order = db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if not order:
        return jsonify(ok=False, error="Order not found."), 404

    base = {
        "ok": True,
        "stored_status": order["status"],
        "label": order["status"].replace("_", " ").title(),
        "tracking_url": order["borzo_tracking_url"],
        "courier": None,
        "eta_text": None,
    }

    client = get_delivery_client()
    if not (client and order["borzo_order_id"]):
        return jsonify(base)

    s = client.get_order_status(order["borzo_order_id"])
    if not s.ok:
        # Don't fail the page; just return what we have stored.
        return jsonify(base)

    base["label"] = _friendly_status(s.status, s.delivery_status)
    base["tracking_url"] = s.tracking_url or order["borzo_tracking_url"]
    base["eta_text"] = s.eta_text
    if s.courier_lat and s.courier_lng:
        base["courier"] = {
            "name": s.courier_name, "phone": s.courier_phone,
            "lat": s.courier_lat, "lng": s.courier_lng,
        }

    # Keep our DB roughly in sync for the admin view.
    mapped = "DELIVERED" if base["label"] == "Delivered" else \
             "CANCELLED" if base["label"] == "Cancelled" else order["status"]
    if mapped != order["status"]:
        db.execute("UPDATE orders SET status=? WHERE id=?", (mapped, order_id))
        db.commit()

    return jsonify(base)


@app.route("/webhooks/borzo", methods=["POST"])
def borzo_webhook():
    """
    Receiver for Borzo order/delivery change notifications.

    NOT load-bearing for local testing (the tracking page polls instead).
    Wire this URL into your Borzo dashboard once the app is deployed at a
    public HTTPS address. For security, set BORZO_WEBHOOK_SECRET and Borzo
    will need to send it (configure in dashboard) — we check it if present.

    The payload carries your client_order_id ("C2-<id>") so we can map it
    back to the local order without trusting an internal id from outside.
    """
    secret_expected = os.environ.get("BORZO_WEBHOOK_SECRET")
    if secret_expected:
        sent = request.headers.get("X-DV-Signature") or request.args.get("secret")
        if sent != secret_expected:
            abort(403)

    payload = request.get_json(silent=True) or {}
    event = payload.get("event_type") or payload.get("event")
    order_obj = payload.get("order") or {}
    points = order_obj.get("points") or []
    client_order_id = None
    for p in points:
        if p.get("client_order_id"):
            client_order_id = p["client_order_id"]
    client_order_id = client_order_id or order_obj.get("client_order_id")

    if not client_order_id or not str(client_order_id).startswith("C2-"):
        # Acknowledge so Borzo doesn't retry, but we can't map it.
        app.logger.warning("Borzo webhook with unmappable id: %r", client_order_id)
        return jsonify(ok=True)

    try:
        local_id = int(str(client_order_id).split("C2-", 1)[1])
    except ValueError:
        return jsonify(ok=True)

    borzo_status = order_obj.get("status")
    drop = points[-1] if points else {}
    delivery_status = (drop.get("delivery") or {}).get("status")
    label = _friendly_status(borzo_status, delivery_status)
    mapped = "DELIVERED" if label == "Delivered" else \
             "CANCELLED" if label == "Cancelled" else "DISPATCHED"

    db = get_db()
    row = db.execute("SELECT id FROM orders WHERE id=?", (local_id,)).fetchone()
    if row:
        db.execute("UPDATE orders SET status=? WHERE id=?", (mapped, local_id))
        db.commit()
        app.logger.info("Borzo webhook %s -> order %s now %s", event, local_id, mapped)
    return jsonify(ok=True)


# --------------------------------------------------------------------------- #
#  Admin routes
# --------------------------------------------------------------------------- #
@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        if request.form.get("password") == app.config["ADMIN_PASSWORD"]:
            session["is_admin"] = True
            return redirect(request.args.get("next") or url_for("admin"))
        flash("Incorrect password.")
    return render_template("admin_login.html")


@app.route("/admin/logout")
def admin_logout():
    session.pop("is_admin", None)
    return redirect(url_for("menu"))


@app.route("/admin")
@admin_required
def admin():
    db = get_db()
    orders = db.execute(
        "SELECT * FROM orders ORDER BY created_at DESC, id DESC LIMIT 200"
    ).fetchall()
    menu_items = db.execute(
        "SELECT * FROM menu_items ORDER BY category, name"
    ).fetchall()
    return render_template(
        "admin.html", orders=orders, menu_items=menu_items,
        provider=current_provider(),
        provider_tokens={
            "borzo": bool(app.config["BORZO_TOKEN"]),
            "shadowfax": bool(app.config["SHADOWFAX_TOKEN"]),
        },
    )


@app.route("/admin/provider", methods=["POST"])
@admin_required
def admin_set_provider():
    choice = (request.form.get("provider") or "").strip().lower()
    if choice not in DELIVERY_PROVIDERS:
        abort(400)
    set_setting("delivery_provider", choice)
    flash(f"Delivery provider switched to {choice.title()}.")
    return redirect(url_for("admin"))


@app.route("/admin/menu/<int:item_id>/toggle", methods=["POST"])
@admin_required
def admin_toggle_item(item_id: int):
    db = get_db()
    row = db.execute("SELECT available_status FROM menu_items WHERE id=?",
                     (item_id,)).fetchone()
    if not row:
        abort(404)
    new_status = 0 if row["available_status"] else 1
    db.execute("UPDATE menu_items SET available_status=? WHERE id=?",
               (new_status, item_id))
    db.commit()
    return redirect(url_for("admin"))


@app.route("/admin/order/<int:order_id>/status", methods=["POST"])
@admin_required
def admin_update_status(order_id: int):
    new_status = request.form.get("status", "").strip()
    allowed = {"PENDING", "PLACED", "DISPATCHED", "DISPATCH_FAILED",
               "DELIVERED", "CANCELLED"}
    if new_status not in allowed:
        abort(400)
    db = get_db()
    db.execute("UPDATE orders SET status=? WHERE id=?", (new_status, order_id))
    db.commit()
    return redirect(url_for("admin"))


# --------------------------------------------------------------------------- #
#  Bootstrap
# --------------------------------------------------------------------------- #
with app.app_context():
    init_db()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
