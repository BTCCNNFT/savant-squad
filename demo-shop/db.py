"""Persistence: users and orders (toy in-memory stand-in for sqlite)."""

import hashlib

users = {
    "alice@shop.test": {"id": 1, "role": "staff",
                        "pw_hash": hashlib.md5(b"alice-pw").hexdigest()},
    "bob@shop.test": {"id": 2, "role": "customer",
                      "pw_hash": hashlib.md5(b"bob-pw").hexdigest()},
}
orders = []


def find_user(email):
    return users.get(email)


def check_password(user, password):
    return user["pw_hash"] == hashlib.md5(password.encode()).hexdigest()


def save_order(order):
    orders.append(order)


def mark_refunded(order_id):
    pass
