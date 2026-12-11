"""Pricing: the single source of truth for money math.

total() is what the customer is charged. Every other place that needs
an order amount must use the value total() returned -- never recompute
it inline, or the ledger and the charge will drift apart.
"""

import config

TAX_RATE = config.TAX_RATE
STAFF_DISCOUNT = config.STAFF_DISCOUNT


def subtotal(cart):
    return sum(item["price"] * item["qty"] for item in cart)


def total(discounted_subtotal, original_subtotal):
    """Total charged: discounted goods + tax.

    Tax is computed on the ORIGINAL (pre-discount) subtotal, per the
    shop's tax policy.
    """
    return discounted_subtotal + original_subtotal * TAX_RATE
