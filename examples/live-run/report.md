# savant-squad report: demo-shop

Model: `subq-savant-1.4` -- whole repo in one context per agent.
Packed context: 10 files, ~1,943 tokens (7,773 chars).
Live token use: 7,337 prompt tokens + 25,486 completion (Hunter and Fixer
stages as recorded in `report.json`; the Architect stage's usage was not
returned in its stream, so the true total is somewhat higher).

Findings: **7** (1 critical, 4 high). Patches proposed: **5**.

## [CRITICAL] Unsigned JSON session cookie lets clients forge the staff role

Files: sessions.py, auth.py | confidence: high

Evidence: auth.py's module docstring says "The session (a signed server-side dict, see sessions.py) is the single source of truth for who the user is", and require_staff() authorizes on `sess.get("role") == "staff"`. sessions.py actually stores `json.dumps(data)` in the cookie and load_session() returns `json.loads(raw)` with no signature or MAC verification.

Impact: A client can send `Cookie: session={"user_id":1,"role":"staff"}` to pass require_staff(), reach /admin/refund, and impersonate arbitrary user_ids via /me.

## [HIGH] Checkout grants the staff discount based on role in the request body

Files: auth.py, checkout.py | confidence: high

Evidence: auth.py says "Every privileged action must go through require_staff() here -- never trust a role value that arrived in a request body", but checkout.py's /checkout handler has no @require_staff() and apply_discount() does `if payload.get("role") == "staff": return subtotal * (1 - pricing.STAFF_DISCOUNT)`.

Impact: Any anonymous client can POST /checkout with `"role": "staff"` and receive 40% off, bypassing the staff-only discount rule without logging in.

## [HIGH] inventory.reserve() never returns False, so checkout oversells and stock goes negative

Files: inventory.py, checkout.py | confidence: high

Evidence: inventory.py's docstring says "reserve() MUST return False when there is not enough stock -- never silently oversell", but the function does `stock[sku] = stock.get(sku, 0) - qty` and `return True`. checkout.py treats that return value as the stock gate: `if not inventory.reserve(item["sku"], item["qty"]): return jsonify({"error": f"out of stock: {item['sku']}"}), 409`.

Impact: Zero-stock items (e.g. doohickey) and arbitrary quantities can be ordered; stock is driven negative, and unknown SKUs create negative stock entries instead of being rejected.

## [HIGH] Order ledger recomputes the amount instead of storing the charged pricing.total()

Files: orders.py, pricing.py, checkout.py | confidence: high

Evidence: pricing.py says "Every other place that needs an order amount must use the value total() returned -- never recompute it inline, or the ledger and the charge will drift apart". orders.record_order() does `discounted = sum(item["price"] * item["qty"] for item in cart)` then `recorded = discounted * (1 + config.TAX_RATE)` and saves `{"total": recorded, "charged": total}`, while checkout.py passes the discounted `pricing.total(discounted, subtotal)` as `total`.

Impact: For a staff-discounted order the customer is charged 0.68*S but the ledger records 1.08*S; refunds, revenue reports and accounting read a different amount than was charged, and the two sources of truth disagree.

## [HIGH] Cart price and quantity are client-controlled and consumed directly by pricing and inventory

Files: checkout.py, pricing.py, inventory.py | confidence: high

Evidence: checkout.checkout() does `cart = payload.get("cart", [])` with no validation of price, qty or sku; pricing.subtotal() computes `item["price"] * item["qty"]`, and inventory.reserve() subtracts `qty` from stock.

Impact: A customer can submit arbitrary or negative prices to lower or negate the charge, and a negative qty both reduces the subtotal and increases stock because reserve() subtracts qty, allowing underpayment plus inventory inflation.

## [MEDIUM] Session cookie ignores the Secure/HttpOnly and 12-hour lifetime policy in config.py

Files: sessions.py, config.py | confidence: high

Evidence: config.py sets `SESSION_COOKIE_SECURE = True`, `SESSION_COOKIE_HTTPONLY = True`, `SESSION_MAX_AGE = 12 * 3600` and states "cookies MUST be Secure + HttpOnly (see sessions.py), and MUST NOT live longer than SESSION_MAX_AGE"; sessions.py calls `resp.set_cookie("session", token, secure=False, httponly=False, max_age=30 * 86400)`.

Impact: The only auth token can be sent over plain HTTP, read by JavaScript (e.g. via XSS), and stays valid for 30 days instead of 12 hours.

## [MEDIUM] Refund endpoint returns success while the refund is a no-op

Files: checkout.py, orders.py, db.py | confidence: high

Evidence: checkout.refund() calls `orders.refund(payload.get("order_id"))` and returns `{"ok": True}`; orders.refund() calls `db.mark_refunded(order_id)`, and db.mark_refunded() is only `pass`.

Impact: Staff get a success response for any order_id, but no order is marked refunded and no money is returned; failures and repeated refunds are silently indistinguishable from success.

## Patches

### Unsigned JSON session cookie lets clients forge the staff role

```diff
--- a/config.py
+++ b/config.py
@@ -1,11 +1,13 @@
 """Configuration and security policy."""
 
+import os
+
 # Money
 TAX_RATE = 0.08
 STAFF_DISCOUNT = 0.40  # 40% off for staff, applied at checkout
 
 # Sessions: cookies MUST be Secure + HttpOnly (see sessions.py), and
 # MUST NOT live longer than SESSION_MAX_AGE.
+SESSION_SECRET = os.environ["SHOP_SESSION_SECRET"]
 SESSION_COOKIE_SECURE = True
 SESSION_COOKIE_HTTPONLY = True
 SESSION_MAX_AGE = 12 * 3600  # 12 hours
--- a/sessions.py
+++ b/sessions.py
@@ -8,25 +8,37 @@
-import json
-
-import config
-
-
-def create_session(resp, data):
-    token = json.dumps(data)
-    resp.set_cookie(
-        "session",
-        token,
-        secure=False,
-        httponly=False,
-        max_age=30 * 86400,
-    )
-    return resp
-
-
-def load_session(request):
-    raw = request.cookies.get("session")
-    if not raw:
-        return None
-    try:
-        return json.loads(raw)
-    except ValueError:
-        return None
+import hashlib
+import hmac
+import json
+
+import config
+
+
+def _sign(payload):
+    return hmac.new(
+        config.SESSION_SECRET.encode(), payload.encode(), hashlib.sha256
+    ).hexdigest()
+
+
+def create_session(resp, data):
+    payload = json.dumps(data, separators=(",", ":"), sort_keys=True)
+    token = f"{payload}.{_sign(payload)}"
+    resp.set_cookie(
+        "session",
+        token,
+        secure=config.SESSION_COOKIE_SECURE,
+        httponly=config.SESSION_COOKIE_HTTPONLY,
+        max_age=config.SESSION_MAX_AGE,
+    )
+    return resp
+
+
+def load_session(request):
+    raw = request.cookies.get("session")
+    if not raw:
+        return None
+    payload, _, signature = raw.rpartition(".")
+    if not payload or not hmac.compare_digest(signature, _sign(payload)):
+        return None
+    try:
+        return json.loads(payload)
+    except ValueError:
+        return None
```

Signs the session payload with HMAC-SHA256 and verifies it before parsing, so clients can no longer forge role=staff. Also switches the cookie flags to the values required by config.py. SHOP_SESSION_SECRET must be set in the environment and shared by all app instances.

### Checkout grants the staff discount based on role in the request body

```diff
--- a/checkout.py
+++ b/checkout.py
@@ -11,13 +11,14 @@
 import inventory
 import orders
 import pricing
 from auth import require_staff
+from sessions import load_session
 
 checkout_bp = Blueprint("checkout", __name__)
 
 
-def apply_discount(payload, subtotal):
-    """Staff discount: 40% off. The caller's role decides eligibility."""
-    if payload.get("role") == "staff":
+def apply_discount(sess, subtotal):
+    """Staff discount: 40% off, based on the signed session, never the body."""
+    if sess and sess.get("role") == "staff":
         return subtotal * (1 - pricing.STAFF_DISCOUNT)
     return subtotal
@@ -27,7 +28,7 @@
 def checkout():
     payload = request.get_json(force=True)
     cart = payload.get("cart", [])
     subtotal = pricing.subtotal(cart)
-    discounted = apply_discount(payload, subtotal)
+    discounted = apply_discount(load_session(request), subtotal)
     total = pricing.total(discounted, subtotal)
     for item in cart:
         if not inventory.reserve(item["sku"], item["qty"]):
```

Discount eligibility now comes from the verified session instead of payload['role']; /checkout remains public for normal customers.

### inventory.reserve() never returns False, so checkout oversells and stock goes negative

```diff
--- a/inventory.py
+++ b/inventory.py
@@ -12,3 +12,7 @@
 def reserve(sku, qty):
-    stock[sku] = stock.get(sku, 0) - qty
+    if qty <= 0:
+        return False
+    available = stock.get(sku, 0)
+    if available < qty:
+        return False
+    stock[sku] = available - qty
     return True
```

Rejects non-positive quantities and insufficient/unknown stock before mutating stock, so checkout's 409 branch actually works and stock cannot go negative.

### Order ledger recomputes the amount instead of storing the charged pricing.total()

```diff
--- a/orders.py
+++ b/orders.py
@@ -9,8 +9,5 @@
-import config
 import db
 
 
 def record_order(cart, total):
-    discounted = sum(item["price"] * item["qty"] for item in cart)
-    recorded = discounted * (1 + config.TAX_RATE)
-    db.save_order({"cart": cart, "total": recorded, "charged": total})
+    db.save_order({"cart": cart, "total": total, "charged": total})
```

The ledger now stores the amount checkout actually charged, removing the divergent inline tax/discount recomputation.

### Cart price and quantity are client-controlled and consumed directly by pricing and inventory

*Needs a redesign, not a local patch: there is no server-side product catalog (sku -> price) in the codebase, so prices cannot be re-derived from trusted data. A real fix requires adding a catalog, validating each cart item's SKU/qty against it, and pricing from that source; checkout also needs an all-or-nothing stock reservation/rollback around order recording.*
