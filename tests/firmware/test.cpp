// Exercise the production state machine without a controller or a bulb.
#include "fakes.h"
#include "tuya_beacon_p1.cpp"

using namespace esphome;
using api::server;

namespace {
const std::string FRAME = "020101090941414141414141411107000102030405060708090a0b0c0d0e0f";
constexpr auto CONFIGURED = ESP_GAP_BLE_ADV_DATA_RAW_SET_COMPLETE_EVT;
constexpr auto STARTED = ESP_GAP_BLE_ADV_START_COMPLETE_EVT;
constexpr auto STOPPED = ESP_GAP_BLE_ADV_STOP_COMPLETE_EVT;

struct Node : tuya_beacon_p1::Transmitter {
  Node() {
    radio = {};
    server = {};
    allow_name("AAAAAAAA");
    setup();
    assert(server.registered == 1);
    assert(encode_list_service_response().supports_response == api::enums::SUPPORTS_RESPONSE_STATUS);
  }
  void send(uint32_t id = 1, int ms = 500, const std::string &frame = FRAME) { execute(id, false, frame, ms); }
  void event(esp_gap_ble_cb_event_t event, int status = 0) {
    esp_ble_gap_cb_param_t param{{status}, {status}, {status}};
    gap_event_handler(event, &param);
  }
  void advance(uint32_t ms) {
    radio.now += ms;
    loop();
  }
  void expect(uint32_t id, std::string message) {
    assert(!server.replies.empty());
    assert(server.replies.back().first == id && server.replies.back().second == message);
  }
};
}  // namespace

int main() {
  {
    Node n;
    n.send(0);
    assert(server.replies.empty());
    for (auto ms : {-1, 0, 299, 1501, 1000000}) {
      n.send(1, ms);
      n.expect(1, "p1_invalid");
    }
    for (auto frame : {FRAME.substr(2), FRAME + "00", FRAME.substr(0, 61) + "z"}) {
      n.send(1, 500, frame);
      n.expect(1, "p1_invalid");
    }
    for (size_t i = 0; i < 30; ++i) {
      auto frame = FRAME;
      frame[i] = 'e';
      n.send(1, 500, frame);
      n.expect(1, "p1_invalid");
    }
    esp32_ble::ble.active = false;
    n.send();
    n.expect(1, "p1_unavailable");
    esp32_ble::ble.active = true;
    n.on_shutdown();
    assert(radio.configs == 0 && radio.starts == 0 && radio.stops == 0);
  }
  for (int ms : {300, 500, 600, 1500}) {
    Node n;
    radio.now = UINT32_MAX - 100;
    n.send(1, ms);
    assert(radio.packet[30] == 15 && radio.configs == 1);
    n.event(STARTED);  // A stale or unrelated event cannot advance the call.
    n.event(STOPPED);
    n.send(2);
    n.expect(2, "p1_busy");
    assert(!radio.starts && !radio.stops);
    n.event(CONFIGURED);
    assert(radio.starts == 1);
    n.event(STARTED);
    n.advance(ms - 1);
    assert(!radio.stops);
    n.advance(1);
    assert(radio.stops == 1 && server.replies.size() == 1);
    n.event(STOPPED);
    n.expect(1, "");
    n.event(STOPPED);
    n.on_shutdown();
    assert(server.replies.size() == 2 && radio.stops == 1);
  }
  {
    Node n;
    n.send();
    n.advance(1000);
    n.expect(1, "p1_unavailable");
    n.send(2);
    n.expect(2, "p1_busy");
    n.event(CONFIGURED);
    assert(!radio.starts && !radio.stops);
    n.send(3);
    n.event(CONFIGURED, 1);
    n.expect(3, "p1_unavailable");
    radio.configure_result = 1;
    n.send(4);
    n.expect(4, "p1_unavailable");
    radio.configure_result = 0;
    radio.start_result = 1;
    n.send(5);
    n.event(CONFIGURED);
    n.expect(5, "p1_unavailable");
    radio.start_result = 0;
    n.send(6);
    n.event(CONFIGURED);
    n.event(STARTED, 1);
    n.expect(6, "p1_unavailable");
    assert(!radio.stops);
  }
  for (int failure = 0; failure < 5; ++failure) {
    Node n;
    n.send();
    n.event(CONFIGURED);
    if (failure == 0) {
      n.advance(1000);  // Missing start completion.
      n.event(STARTED);
    } else {
      n.event(STARTED);
      if (failure == 1)
        radio.stop_result = 1;
      if (failure == 4)
        n.on_shutdown();
      else
        n.advance(500);
      if (failure == 2)
        n.event(STOPPED, 1);
      if (failure == 3)
        n.advance(1000);
    }
    n.expect(1, "p1_uncertain");
    assert(radio.stops >= 1 && server.replies.size() == 1);
    if (failure != 4) {
      n.send(2);
      n.expect(2, "p1_busy");
      radio.stop_result = 0;
      n.advance(1000);
      n.event(STOPPED);
      assert(server.replies.size() == 2 && radio.stops >= 2);
      n.send(3);
      assert(radio.configs == 2);
    }
  }
}
