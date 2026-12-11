"""Configuration and security policy."""

# Money
TAX_RATE = 0.08
STAFF_DISCOUNT = 0.40  # 40% off for staff, applied at checkout

# Sessions: cookies MUST be Secure + HttpOnly (see sessions.py), and
# MUST NOT live longer than SESSION_MAX_AGE.
SESSION_COOKIE_SECURE = True
SESSION_COOKIE_HTTPONLY = True
SESSION_MAX_AGE = 12 * 3600  # 12 hours

# Persistence
DB_PATH = "shop.db"
