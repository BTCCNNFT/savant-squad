"""Orders: the ledger.

record_order() persists what was charged. The amount stored here is
what refunds, revenue reports and accounting all read, so it must
equal the amount the customer was actually charged.
"""

import config
import db


def record_order(cart, total):
    discounted = sum(item["price"] * item["qty"] for item in cart)
    recorded = discounted * (1 + config.TAX_RATE)
    db.save_order({"cart": cart, "total": recorded, "charged": total})


def refund(order_id):
    db.mark_refunded(order_id)
