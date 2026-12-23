#include "tuya_beacon_p1.h"

#include <cstring>
#include "esphome/core/hal.h"
#include "esphome/core/helpers.h"

namespace esphome::tuya_beacon_p1 {

static constexpr uint32_t GAP_TIMEOUT_MS = 1000;

static void respond(uint32_t id, const char *error) {
  auto *server = api::global_api_server;
  server->send_action_response(id, error == nullptr, StringRef(error ? error : ""));
  server->unregister_active_action_call(id);
}

void Transmitter::setup() { api::global_api_server->register_user_service(this); }

api::ListEntitiesServicesResponse Transmitter::encode_list_service_response() {
  auto descriptor = SendAction::encode_list_service_response();
  descriptor.supports_response = api::enums::SUPPORTS_RESPONSE_STATUS;
  return descriptor;
}

bool Transmitter::decode_(StringRef frame) {
  if (frame.size() != sizeof(this->data_) * 2 ||
      parse_hex(frame.c_str(), frame.size(), this->data_, sizeof(this->data_)) != frame.size())
    return false;
  // Flags, eight-byte Complete Local Name, one 128-bit UUID. The UUID
  // carries ciphertext. The Beacon key never leaves Home Assistant.
  static constexpr uint8_t header[] = {0x02, 0x01, 0x01, 0x09, 0x09};
  if (memcmp(this->data_, header, sizeof(header)) || this->data_[13] != 0x11 || this->data_[14] != 0x07)
    return false;
  for (auto *name : this->names_) {
    if (memcmp(this->data_ + 5, name, 8) == 0)
      return true;
  }
  return false;
}

void Transmitter::execute(uint32_t call_id, bool, StringRef frame, int32_t duration_ms) {
  if (call_id == 0)
    return;  // Never accept fire-and-forget writes.
  if (this->phase_ != Phase::IDLE)
    return respond(call_id, "p1_busy");
  if (duration_ms < 300 || duration_ms > 1500 || !this->decode_(frame))
    return respond(call_id, "p1_invalid");
  if (!esp32_ble::global_ble->is_active() ||
      esp_ble_gap_config_adv_data_raw(this->data_, sizeof(this->data_)) != ESP_OK)
    return respond(call_id, "p1_unavailable");
  this->call_id_ = call_id;
  this->duration_ms_ = duration_ms;
  this->phase_ = Phase::CONFIGURING;
  this->deadline_ = millis() + GAP_TIMEOUT_MS;
}

void Transmitter::finish_(const char *error) {
  this->phase_ = Phase::IDLE;
  if (this->call_id_ != 0) {
    respond(this->call_id_, error);
    this->call_id_ = 0;
  }
}

void Transmitter::stop_() {
  // Only called after our own start was accepted. Retain exclusive ownership
  // until the controller confirms a stop, even if the caller disconnected.
  this->deadline_ = millis() + GAP_TIMEOUT_MS;
  this->phase_ = Phase::STOPPING;
  if (esp_ble_gap_stop_advertising() != ESP_OK && this->call_id_ != 0) {
    respond(this->call_id_, "p1_uncertain");
    this->call_id_ = 0;
  }
}

void Transmitter::gap_event_handler(esp_gap_ble_cb_event_t event, esp_ble_gap_cb_param_t *param) {
  if (event == ESP_GAP_BLE_ADV_DATA_RAW_SET_COMPLETE_EVT) {
    if (this->phase_ == Phase::DRAINING)
      return this->finish_("p1_unavailable");
    if (this->phase_ != Phase::CONFIGURING)
      return;
    esp_ble_adv_params_t params{};
    params.adv_int_min = 0x00a0;  // 100 ms
    params.adv_int_max = 0x00c0;  // 120 ms
    params.adv_type = ADV_TYPE_NONCONN_IND;
    params.own_addr_type = BLE_ADDR_TYPE_PUBLIC;
    params.channel_map = ADV_CHNL_ALL;
    params.adv_filter_policy = ADV_FILTER_ALLOW_SCAN_ANY_CON_ANY;
    if (param->adv_data_raw_cmpl.status != ESP_BT_STATUS_SUCCESS || esp_ble_gap_start_advertising(&params) != ESP_OK)
      return this->finish_("p1_unavailable");
    this->phase_ = Phase::STARTING;
    this->deadline_ = millis() + GAP_TIMEOUT_MS;
  } else if (event == ESP_GAP_BLE_ADV_START_COMPLETE_EVT && this->phase_ == Phase::STARTING) {
    if (param->adv_start_cmpl.status != ESP_BT_STATUS_SUCCESS)
      return this->finish_("p1_unavailable");
    this->phase_ = Phase::ON_AIR;
    this->deadline_ = millis() + this->duration_ms_;
  } else if (event == ESP_GAP_BLE_ADV_STOP_COMPLETE_EVT && this->phase_ == Phase::STOPPING) {
    if (param->adv_stop_cmpl.status == ESP_BT_STATUS_SUCCESS)
      this->finish_(nullptr);
    else if (this->call_id_ != 0) {
      respond(this->call_id_, "p1_uncertain");
      this->call_id_ = 0;
    }
  }
}

void Transmitter::loop() {
  if (this->phase_ == Phase::IDLE || this->phase_ == Phase::DRAINING ||
      static_cast<int32_t>(millis() - this->deadline_) < 0)
    return;
  if (this->phase_ == Phase::CONFIGURING) {
    // A delayed callback must not start a different request.
    this->finish_("p1_unavailable");
    this->phase_ = Phase::DRAINING;
    return;
  }
  if (this->phase_ != Phase::ON_AIR && this->call_id_ != 0) {
    respond(this->call_id_, "p1_uncertain");
    this->call_id_ = 0;
  }
  this->stop_();
}

void Transmitter::on_shutdown() {
  if (this->phase_ == Phase::ON_AIR || this->phase_ == Phase::STARTING)
    this->stop_();
  this->finish_("p1_uncertain");
}

}  // namespace esphome::tuya_beacon_p1
