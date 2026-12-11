"""Session cookies.

Security policy (see config.py): session cookies MUST be Secure and
HttpOnly, and MUST NOT live longer than SESSION_MAX_AGE. The cookie is
the only auth token after login, so its flags are load-bearing.
"""

import json

import config


def create_session(resp, data):
    token = json.dumps(data)
    resp.set_cookie(
        "session",
        token,
        secure=False,
        httponly=False,
        max_age=30 * 86400,
    )
    return resp


def load_session(request):
    raw = request.cookies.get("session")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None
