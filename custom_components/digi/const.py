"""Constants for the Digi (RCS & RDS) integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "digi"

MANUFACTURER: Final = "Digi România (RCS & RDS)"
MODEL: Final = "Digi - cont online"
ATTRIBUTION: Final = "Date furnizate de www.digi.ro"

# ── Config / option keys ────────────────────────────────────────────────────
# CONF_USERNAME and CONF_PASSWORD come from homeassistant.const; only keys
# specific to this integration are defined here.
CONF_COOKIES: Final = "cookies"
CONF_2FA_METHOD: Final = "twofa_method"
CONF_2FA_TARGET: Final = "twofa_target"
CONF_2FA_CODE: Final = "twofa_code"
CONF_SELECTED_ACCOUNT_ID: Final = "selected_account_id"
CONF_SELECTED_ACCOUNT_LABEL: Final = "selected_account_label"
CONF_CLIENT_CODE: Final = "client_code"
CONF_ADDRESS_MAP: Final = "address_map"
CONF_HISTORY_LIMIT: Final = "history_limit"
CONF_UPDATE_INTERVAL: Final = "update_interval"

# ── Defaults / bounds ───────────────────────────────────────────────────────
DEFAULT_HISTORY_LIMIT: Final = 6
MIN_HISTORY_LIMIT: Final = 1
MAX_HISTORY_LIMIT: Final = 24

# Update interval is stored in hours in the config entry.
DEFAULT_UPDATE_INTERVAL_HOURS: Final = 6
MIN_UPDATE_INTERVAL_HOURS: Final = 1
MAX_UPDATE_INTERVAL_HOURS: Final = 24

CURRENCY_RON: Final = "RON"

# ── Connection-logs cache ───────────────────────────────────────────────────
# Each poll only queries Digi for the most recent window, but a longer history
# is kept locally so monthly traffic graphs can span ~6 months without hitting
# the site repeatedly.
LOGS_WINDOW_DAYS: Final = 30
LOGS_RETENTION_DAYS: Final = 190
# Persistent store (homeassistant.helpers.storage.Store) for the session cache.
STORAGE_VERSION: Final = 1
STORAGE_KEY_SESSIONS: Final = f"{DOMAIN}_sessions"
# Fernet key for the credentials at rest; deliberately a separate file from the
# ciphertext in core.config_entries (see crypto.py).
STORAGE_KEY_SECRET: Final = f"{DOMAIN}_key"
