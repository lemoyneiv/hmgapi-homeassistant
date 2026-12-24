"""Constants for the Hyundai / Kia / Genesis Gen5W (HMG-API) Home Assistant integration."""

from __future__ import annotations

DOMAIN = "gen5w"
VERSION = "0.1.29"
GITHUB_REPO = "lemoyneiv/hmgapi-homeassistant"
MOD_ID = "hmgapi-homeassistant"
LEGACY_OPENLINK_MOD_ID = "hmgapi-openlink"

CONF_VEHICLE_ID = "vehicle_id"
CONF_VEHICLE_NAME = "vehicle_name"
CONF_HA_URL = "ha_url"
CONF_SCOPED_TOKEN = "scoped_token"
CONF_CAR_IP = "car_ip"
CONF_ADB_PORT = "adb_port"
CONF_UNLOCK_PIN = "unlock_pin"
CONF_QUICK_ACTIONS = "quick_actions"
CONF_ENABLE_DEV_ADB = "enable_dev_adb"
CONF_INCLUDE_PRERELEASES = "include_prereleases"
CONF_AUTO_INSTALL_STAGED = "auto_install_staged"
CONF_DISABLE_OPENLINK_ON_BOOTSTRAP = "disable_openlink"
CONF_GITHUB_LOGS_REPO = "github_logs_repo"
CONF_GITHUB_LOGS_BRANCH = "github_logs_branch"
CONF_GITHUB_LOGS_PREFIX = "github_logs_prefix"
CONF_GITHUB_LOGS_TOKEN = "github_logs_token"
CONF_GITHUB_LOGS_SCRUB = "github_logs_scrub"
CONF_ELECTRICITY_DELIVERY_CENTS = "electricity_delivery_cents"
CONF_PRICE_ENTITY = "price_entity"
CONF_EVSE_ENERGY_ENTITY = "evse_energy_entity"
CONF_SECONDARY_EVSE_ENERGY_ENTITY = "secondary_evse_energy_entity"
CONF_BATTERY_12V_TYPE = "battery_12v_type"

DEFAULT_ADB_PORT = 5555
DEFAULT_VEHICLE_NAME = "Ioniq 5"
DEFAULT_GITHUB_LOGS_BRANCH = "main"
DEFAULT_GITHUB_LOGS_PREFIX = "probes"
DEFAULT_ELECTRICITY_DELIVERY_CENTS = 7.5
DEFAULT_PRICE_ENTITY = "sensor.comed_current_hour_average_price"
DEFAULT_EVSE_ENERGY_ENTITY = "sensor.front_room_black_energy_today"
DEFAULT_SECONDARY_EVSE_ENERGY_ENTITY = "sensor.front_room_white_energy_today"
DEFAULT_BATTERY_12V_TYPE = "flooded"
BATTERY_12V_TYPES: tuple[str, ...] = ("flooded", "agm", "lifepo4")
COMMAND_QUEUE_TTL_SEC = 12 * 3600
MAX_QUEUED_COMMANDS = 25
MAX_MOD_UPLOAD_BYTES = 128 * 1024 * 1024
STAGING_SUBDIR = "staging"

EVENT_BUTTON_PRESSED = "gen5w_button_pressed"
EVENT_TRIP_UPLOADED = "gen5w_trip_uploaded"
EVENT_COMMAND_ACK = "gen5w_command_ack"

PLATFORMS: list[str] = [
    "sensor",
    "binary_sensor",
    "lock",
    "climate",
    "switch",
    "button",
    "number",
    "device_tracker",
    "update",
]
