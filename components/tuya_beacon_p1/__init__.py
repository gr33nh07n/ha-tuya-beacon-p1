"""A bounded, encrypted native API action for Tuya Beacon P1 bursts."""

from base64 import b64encode

import esphome.codegen as cg
import esphome.config_validation as cv
import esphome.final_validate as fv
from esphome.components import esp32_ble
from esphome.const import (
    CONF_ACTION,
    CONF_ACTIONS,
    CONF_API,
    CONF_ENCRYPTION,
    CONF_ID,
    CONF_KEY,
)

DEPENDENCIES = ["esp32", "api", "esp32_ble_tracker"]
CONFLICTS_WITH = ["esp32_ble_beacon", "esp32_ble_server"]
CONF_BULBS = "bulbs"
Transmitter = cg.esphome_ns.namespace("tuya_beacon_p1").class_("Transmitter", cg.Component)

CONFIG_SCHEMA = cv.Schema(
    {
        cv.GenerateID(): cv.declare_id(Transmitter),
        cv.GenerateID(esp32_ble.CONF_BLE_ID): cv.use_id(esp32_ble.ESP32BLE),
        cv.Required(CONF_BULBS): cv.All(cv.ensure_list(cv.mac_address), cv.Length(min=1)),
    }
).extend(cv.COMPONENT_SCHEMA)


def _validate(config):
    full = fv.full_config.get()
    api = full[CONF_API]
    if not api.get(CONF_ENCRYPTION, {}).get(CONF_KEY):
        raise cv.Invalid("Set a private api.encryption.key before enabling P1 transmission")
    if full["esp32_ble"][esp32_ble.CONF_ADVERTISING]:
        raise cv.Invalid("P1 transmission needs exclusive use of legacy BLE advertising")
    if any(action[CONF_ACTION] == "tuya_beacon_p1_send" for action in api.get(CONF_ACTIONS, [])):
        raise cv.Invalid("The component already provides the tuya_beacon_p1_send action")
    return config


FINAL_VALIDATE_SCHEMA = _validate


async def to_code(config):
    # Register a response-bearing service alongside any YAML actions.
    cg.add_define("USE_API_USER_DEFINED_ACTIONS")
    cg.add_define("USE_API_CUSTOM_SERVICES")
    cg.add_define("USE_API_USER_DEFINED_ACTION_RESPONSES")
    var = cg.new_Pvariable(config[CONF_ID])
    await cg.register_component(var, config)
    parent = await cg.get_variable(config[esp32_ble.CONF_BLE_ID])
    esp32_ble.register_gap_event_handler(parent, var)
    for address in config[CONF_BULBS]:
        cg.add(var.allow_name(b64encode(bytes(address.parts)).decode("ascii")))
