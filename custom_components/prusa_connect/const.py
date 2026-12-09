"""Constants for the Prusa Connect integration."""
from __future__ import annotations

import os

DOMAIN = "prusa_connect"
MANUFACTURER = "Prusa Research"

# -- Config entry keys --------------------------------------------------------
CONF_CONNECTION_TYPE = "connection_type"
CONF_HOST = "host"
CONF_API_KEY = "api_key"
CONF_EMAIL = "email"
CONF_PASSWORD = "password"
CONF_REMEMBER = "remember_credentials"
CONF_OTP = "otp"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_ACCESS_TOKEN = "access_token"
CONF_PRINTERS = "printers"
CONF_PRINTER_UUID = "printer_uuid"  # v1 entries (cloud) / legacy
CONF_PRINTER_NAME = "printer_name"
CONF_PRINTER_TYPE = "printer_type"
CONF_SCAN_INTERVAL = "scan_interval"

CONNECTION_TYPE_LOCAL = "local"
CONNECTION_TYPE_CLOUD = "cloud"

DEFAULT_SCAN_INTERVAL = 30
MIN_SCAN_INTERVAL = 10

# -- Endpoints -----------------------------------------------------------------
# Overridable through environment variables for testing against a mock server.
CONNECT_URL = os.environ.get("PRUSA_CONNECT_URL", "https://connect.prusa3d.com").rstrip("/")
ACCOUNT_URL = os.environ.get("PRUSA_ACCOUNT_URL", "https://account.prusa3d.com").rstrip("/")
GRAPHQL_URL = os.environ.get(
    "PRUSA_GRAPHQL_URL", "https://connect-api.prusa3d.com/graphql"
)
# Socket.IO server relaying settings to Prusa cameras (CAMERA_SIGNALING_SERVER).
CAMERA_SIGNALING_URL = os.environ.get(
    "PRUSA_CAMERA_SIGNALING_URL", "wss://camera-signaling.prusa3d.com"
).rstrip("/")
# TURN/STUN servers for camera live view (CAMERA_WEBRTC_CONFIG_URL).
CAMERA_WEBRTC_CONFIG_URL = os.environ.get(
    "PRUSA_CAMERA_WEBRTC_CONFIG_URL",
    "https://camera-service-api.prusa3d.com/v1/camera-webrtc-config",
)
FIRMWARE_DOWNLOADS_URL = "https://help.prusa3d.com/downloads"

# OAuth2 (Authorization Code + PKCE) client of the Prusa Connect web app
# (window.ACCOUNT_CLIENT_ID in https://connect.prusa3d.com/environment.js).
OAUTH_CLIENT_ID = "MRHTlZhZqkNrrQ6FUPtjyusAz8nc59ErHXP8XkS4"
OAUTH_REDIRECT_URI = f"{CONNECT_URL}/login/auth-callback"
OAUTH_AUTHORIZE_URL = f"{ACCOUNT_URL}/o/authorize/"
OAUTH_TOKEN_URL = f"{ACCOUNT_URL}/o/token/"

USER_AGENT = "HomeAssistant-PrusaConnect/3.0"

# -- Platforms / frontend -------------------------------------------------------
PLATFORMS = [
    "binary_sensor",
    "button",
    "camera",
    "number",
    "select",
    "sensor",
    "switch",
    "update",
]

URL_BASE = "/prusa_connect"
CARD_FILENAME = "prusa-connect-card.js"
CARD_VERSION = "4.2.0"

# -- Printer states ------------------------------------------------------------
STATE_PRINTING = "PRINTING"
STATE_PAUSED = "PAUSED"
STATE_READY = "READY"
STATE_IDLE = "IDLE"
STATE_OFFLINE = "OFFLINE"
STATE_ATTENTION = "ATTENTION"
STATE_ERROR = "ERROR"

PRINTER_STATES = [
    "idle",
    "ready",
    "busy",
    "manipulating",
    "printing",
    "paused",
    "finished",
    "stopped",
    "attention",
    "error",
    "offline",
    "unknown",
]

FINISHED_JOB_STATES = ["FIN_OK", "FIN_ERROR", "FIN_STOPPED", "UNKNOWN"]

# Nozzle / bed presets used by the web app for "unload filament".
MATERIAL_TEMPERATURES: dict[str, tuple[int, int]] = {
    "PLA": (215, 60),
    "PETG": (230, 85),
    "ASA": (260, 100),
    "ABS": (255, 100),
    "PC": (275, 100),
    "FLEX": (240, 50),
    "HIPS": (220, 100),
    "PP": (240, 100),
}

# Refresh cadence (seconds) for data that changes slowly.
QUEUE_REFRESH = 60
HISTORY_REFRESH = 300
CAMERAS_REFRESH = 600
COMMANDS_REFRESH = 3600
JOB_DETAIL_REFRESH = 60
FIRMWARE_TRANSFER_TIMEOUT = 1800
FIRMWARE_INSTALL_TIMEOUT = 600

# Printer type id -> slug of the firmware download page (release notes).
FIRMWARE_PAGES: dict[str, str] = {
    "1.2.5": "mk2-5",
    "1.2.6": "mk2-5s",
    "1.3.0": "mk3",
    "1.3.1": "mk3s",
    "1.3.5": "mk3-5",
    "1.3.6": "mk3-5s",
    "1.3.9": "mk3-9",
    "1.3.10": "mk3-9s",
    "1.4.0": "mk4",
    "1.4.1": "mk4s",
    "2.1.0": "mini",
    "3.1.0": "xl",
    "3.1.1": "xl-plus",
    "5.1.0": "sl1",
    "7.1.0": "core-one",
    "7.2.0": "core-one",
    "8.1.0": "core-one-l",
}
