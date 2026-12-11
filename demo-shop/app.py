"""Demo shop: a tiny store API used to demo savant-squad.

This is a deliberately small but realistic codebase: auth, sessions,
checkout, pricing, orders and inventory live in separate files, and the
interesting bugs are the ones that only show up when you read two files
together. The seeded issues are NOT listed here -- run the squad and
see what it finds.
"""

from flask import Flask

from auth import auth_bp
from checkout import checkout_bp


def create_app():
    app = Flask(__name__)
    app.register_blueprint(auth_bp)
    app.register_blueprint(checkout_bp)
    return app


if __name__ == "__main__":
    create_app().run(port=5000)
