// Test doubles for the small ESPHome and ESP-IDF surface used by the transmitter.
#pragma once

#include <cassert>
#include <charconv>
#include <cstdint>
#include <string>
#include <vector>

enum esp_gap_ble_cb_event_t {
  ESP_GAP_BLE_ADV_DATA_RAW_SET_COMPLETE_EVT,
  ESP_GAP_BLE_ADV_START_COMPLETE_EVT,
  ESP_GAP_BLE_ADV_STOP_COMPLETE_EVT
};
enum {
  ESP_OK = 0,
  ESP_BT_STATUS_SUCCESS = 0,
  ADV_TYPE_NONCONN_IND = 3,
  BLE_ADDR_TYPE_PUBLIC = 0,
  ADV_CHNL_ALL = 7,
  ADV_FILTER_ALLOW_SCAN_ANY_CON_ANY = 0
};
struct esp_ble_gap_cb_param_t {
  struct {
    int status;
  } adv_data_raw_cmpl, adv_start_cmpl, adv_stop_cmpl;
};
struct esp_ble_adv_params_t {
  int adv_int_min, adv_int_max, adv_type, own_addr_type, channel_map, adv_filter_policy;
};
struct {
  uint32_t now{0};
  int configs{0}, starts{0}, stops{0};
  int configure_result{0}, start_result{0}, stop_result{0};
  std::vector<uint8_t> packet;
} radio;

int esp_ble_gap_config_adv_data_raw(uint8_t *data, int length) {
  assert(length == 31);
  radio.packet.assign(data, data + length);
  radio.configs++;
  return radio.configure_result;
}
int esp_ble_gap_start_advertising(esp_ble_adv_params_t *params) {
  assert(params->adv_type == ADV_TYPE_NONCONN_IND && params->channel_map == ADV_CHNL_ALL);
  assert(params->adv_int_min == 160 && params->adv_int_max == 192);
  radio.starts++;
  return radio.start_result;
}
int esp_ble_gap_stop_advertising() {
  radio.stops++;
  return radio.stop_result;
}

namespace esphome {
uint32_t millis() { return radio.now; }
using StringRef = std::string;
size_t parse_hex(const char *s, size_t len, uint8_t *out, size_t n) {
  assert(len == n * 2);
  for (size_t i = 0; i < n; ++i) {
    if (std::from_chars(s, s + 2, out[i], 16).ptr != s + 2)
      return i * 2;
    s += 2;
  }
  return len;
}
struct Component {
  virtual void setup() = 0;
  virtual void loop() = 0;
  virtual void on_shutdown() = 0;
};
namespace esp32_ble {
struct BLE {
  bool active{true};
  bool is_active() const { return active; }
} ble;
auto *global_ble = &ble;
}  // namespace esp32_ble
namespace api {
namespace enums {
enum { SUPPORTS_RESPONSE_STATUS = 100 };
}
struct ListEntitiesServicesResponse {
  int supports_response{0};
};
template <typename... Ts>
struct UserServiceDynamic {
  UserServiceDynamic(std::string name, std::vector<std::string> args) {
    assert(name == "tuya_beacon_p1_send");
    assert((args == std::vector<std::string>{"frame", "duration_ms"}));
  }
  virtual ListEntitiesServicesResponse encode_list_service_response() { return {}; }
  virtual void execute(uint32_t, bool, Ts...) = 0;
};
struct Server {
  std::vector<std::pair<uint32_t, std::string>> replies;
  unsigned registered{0}, removed{0};
  void register_user_service(void *) { registered++; }
  void send_action_response(uint32_t id, bool ok, StringRef message) {
    assert(id && ok == message.empty());
    replies.emplace_back(id, message);
  }
  void unregister_active_action_call(uint32_t id) {
    assert(replies.back().first == id);
    assert(++removed == replies.size());
  }
} server;
auto *global_api_server = &server;
}  // namespace api
}  // namespace esphome
