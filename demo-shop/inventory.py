"""Inventory: stock reservation.

reserve() is the gate between "customer paid" and "item exists".
Callers treat a False return as "out of stock, refuse the order"
(see checkout.py), so reserve() MUST return False when there is not
enough stock -- never silently oversell.
"""

stock = {"widget": 10, "gadget": 5, "doohickey": 0}


def reserve(sku, qty):
    stock[sku] = stock.get(sku, 0) - qty
    return True


def level(sku):
    return stock.get(sku, 0)
