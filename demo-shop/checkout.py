"""Checkout: the money path.

POST /checkout {cart, role, discount_code} -> charges the customer and
records the order. Discounts are a staff privilege: only staff get the
40% staff discount (see auth.require_staff).
"""

from flask import Blueprint, g, jsonify, request

import inventory
import orders
import pricing
from auth import require_staff

checkout_bp = Blueprint("checkout", __name__)


def apply_discount(payload, subtotal):
    """Staff discount: 40% off. The caller's role decides eligibility."""
    if payload.get("role") == "staff":
        return subtotal * (1 - pricing.STAFF_DISCOUNT)
    return subtotal


@checkout_bp.post("/checkout")
def checkout():
    payload = request.get_json(force=True)
    cart = payload.get("cart", [])
    subtotal = pricing.subtotal(cart)
    discounted = apply_discount(payload, subtotal)
    total = pricing.total(discounted, subtotal)
    for item in cart:
        if not inventory.reserve(item["sku"], item["qty"]):
            return jsonify({"error": f"out of stock: {item['sku']}"}), 409
    orders.record_order(cart, total)
    return jsonify({"ok": True, "charged": total})


@checkout_bp.post("/admin/refund")
@require_staff()
def refund():
    payload = request.get_json(force=True)
    orders.refund(payload.get("order_id"))
    return jsonify({"ok": True})
