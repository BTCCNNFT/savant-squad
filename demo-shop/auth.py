"""Authentication: login and role checks.

The session (a signed server-side dict, see sessions.py) is the single
source of truth for who the user is. Every privileged action must go
through require_staff() here -- never trust a role value that arrived
in a request body.
"""

from functools import wraps

from flask import Blueprint, g, jsonify, request

import db
from sessions import create_session, load_session

auth_bp = Blueprint("auth", __name__)


def require_staff():
    """Decorator: only logged-in staff may call the wrapped route."""
    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            sess = load_session(request)
            if not sess or sess.get("role") != "staff":
                return jsonify({"error": "staff only"}), 403
            g.session = sess
            return fn(*args, **kwargs)
        return wrapper
    return deco


@auth_bp.post("/login")
def login():
    data = request.get_json(force=True)
    user = db.find_user(data.get("email", ""))
    if not user or not db.check_password(user, data.get("password", "")):
        return jsonify({"error": "bad credentials"}), 401
    resp = jsonify({"ok": True, "role": user["role"]})
    create_session(resp, {"user_id": user["id"], "role": user["role"]})
    return resp


@auth_bp.get("/me")
def me():
    sess = load_session(request)
    if not sess:
        return jsonify({"error": "not logged in"}), 401
    return jsonify({"user_id": sess["user_id"], "role": sess["role"]})
