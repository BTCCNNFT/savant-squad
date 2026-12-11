> **MOCK RUN** -- no live Savant call was made. Outputs below are canned examples for offline testing.

# savant-squad report: demo-shop

Model: `subq-savant-1.4` -- whole repo in one context per agent.
Packed context: 9 files, ~1,793 tokens (7,175 chars).

Findings: **4** (1 critical, 3 high). Patches proposed: **4**.

## [CRITICAL] Staff discount applied from client-supplied role, bypassing require_staff

Files: checkout.py, auth.py | confidence: high

Evidence: auth.py require_staff() checks the server-side session role, but checkout.py apply_discount() reads payload.get('role') from the client JSON body and grants the 40% staff discount when it says 'staff'.

Impact: Any shopper can set role=staff in the checkout request and take 40% off every order.

## [HIGH] Charged total and recorded total use different tax bases

Files: pricing.py, orders.py, checkout.py | confidence: high

Evidence: pricing.total() computes tax on the pre-discount subtotal, checkout.py charges that total, but orders.record_order() recomputes the total inline with tax on the post-discount subtotal, so the ledger never matches the charge.

Impact: Every discounted order is recorded for less than was charged; refunds and accounting drift on every sale.

## [HIGH] Session cookie ignores the Secure/HttpOnly policy in config.py

Files: sessions.py, config.py | confidence: high

Evidence: config.py sets SESSION_COOKIE_SECURE=True and the module docstring requires Secure+HttpOnly, but sessions.create_session() sets the cookie with secure=False, httponly=False and a 30-day expiry.

Impact: Session cookies can be stolen over plain HTTP or via XSS, giving full account takeover.

## [HIGH] inventory.reserve() never refuses an oversell, but checkout trusts its return

Files: inventory.py, checkout.py | confidence: high

Evidence: inventory.reserve() decrements stock without checking qty <= stock and always returns True; checkout.py treats a True return as 'stock secured'.

Impact: Stock goes negative and orders are accepted for items that do not exist.

## Patches

### Staff discount applied from client-supplied role, bypassing require_staff

```diff
--- a/checkout.py
+++ b/checkout.py
@@
-def apply_discount(payload, subtotal):
-    if payload.get('role') == 'staff':
+def apply_discount(session, subtotal):
+    if session.get('role') == 'staff':
         return subtotal * 0.60
     return subtotal
```

Discount now reads the server-side session role, never the client body.

### Charged total and recorded total use different tax bases

```diff
--- a/orders.py
+++ b/orders.py
@@
-def record_order(cart, total):
-    recorded = cart.discounted_subtotal * (1 + TAX_RATE)
+    recorded = total  # single source of truth: the amount actually charged
     db.save_order(cart, recorded)
```

The recorded amount is now the charged amount from pricing.total().

### Session cookie ignores the Secure/HttpOnly policy in config.py

```diff
--- a/sessions.py
+++ b/sessions.py
@@
-    resp.set_cookie('session', token, secure=False, httponly=False, max_age=30*86400)
+    resp.set_cookie('session', token, secure=config.SESSION_COOKIE_SECURE,
+                    httponly=True, max_age=config.SESSION_MAX_AGE)
```

Cookie flags now follow config.py instead of hardcoded insecure values.

### inventory.reserve() never refuses an oversell, but checkout trusts its return

```diff
--- a/inventory.py
+++ b/inventory.py
@@
 def reserve(sku, qty):
+    if stock[sku] < qty:
+        return False
     stock[sku] -= qty
     return True
```

Reserve now refuses when stock is insufficient, matching checkout's assumption.
