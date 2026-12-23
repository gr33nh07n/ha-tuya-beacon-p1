#pragma once

#include "esphome/components/api/api_server.h"
#include "esphome/components/api/user_services.h"
#include "esphome/components/esp32_ble/ble.h"
#include "esphome/core/component.h"

#if defined(USE_API_PLAINTEXT) || !defined(USE_API_NOISE_PSK_FROM_YAML)
#error "Tuya Beacon P1 requires a private, fixed ESPHome API encryption key"
#endif
#ifdef USE_ESP32_BLE_ADVERTISING
#error "Tuya Beacon P1 needs exclusive use of legacy BLE advertising"
#endif

namespace esphome::tuya_beacon_p1 {

using SendAction = api::UserServiceDynamic<StringRef, int32_t>;

class Transmitter : public Component, public SendAction {
 public:
  Transmitter() : SendAction("tuya_beacon_p1_send", {"frame", "duration_ms"}) {}
  void allow_name(const char *name) { this->names_.push_back(name); }
  void setup() override;
  void loop() override;
  void on_shutdown() override;
  api::ListEntitiesServicesResponse encode_list_service_response() override;
  void gap_event_handler(esp_gap_ble_cb_event_t event, esp_ble_gap_cb_param_t *param);

 protected:
  void execute(uint32_t call_id, bool return_response, StringRef frame, int32_t duration_ms) override;

 private:
  enum class Phase : uint8_t { IDLE, CONFIGURING, STARTING, ON_AIR, STOPPING, DRAINING };
  bool decode_(StringRef frame);
  void finish_(const char *error);
  void stop_();

  std::vector<const char *> names_;
  uint8_t data_[31]{};
  Phase phase_{Phase::IDLE};
  uint32_t call_id_{0};
  uint32_t duration_ms_{0};
  uint32_t deadline_{0};
};

}  // namespace esphome::tuya_beacon_p1
