// Pentair UltraTemp on/off and mode control
// Board: Waveshare ESP32-S3-RS485-CAN  (Arduino core esp32 3.x, board "ESP32S3 Dev Module",
//        USB CDC On Boot: Enabled)   Library: ArduinoJson 7
#include <WiFi.h>
#include <WiFiMulti.h>
#include <NetworkClientSecure.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include "config.h"
#include "ultratemp.h"

static const int PIN_TX = 17, PIN_RX = 18, PIN_EN = 21;   // Waveshare RS485 pins
static const uint32_t SEND_EVERY_MS = 3000;
static const uint32_t SYNC_EVERY_MS = 10000;
static const uint32_t HEATER_LOST_MS = 20000;

extern const uint8_t ca_start[] asm("_binary_x509_crt_bundle_start");
extern const uint8_t ca_end[]   asm("_binary_x509_crt_bundle_end");

struct Shared {
  Request  req;
  uint32_t reqAtMs = 0;
  HeaterMode commanded = MODE_OFF;
  HeaterMode reported = MODE_OFF;
  bool     heaterOnline = false;
  const char *reason = "starting";
} shared;
SemaphoreHandle_t lock_;
volatile int lastHttp = 0;   // last server reply: 200 = good, 0 = none yet

ReplyParser parser(HEATER_ADDRESS);
Thermostat  thermostat;

const char *modeName(HeaterMode m) { return m == MODE_HEAT ? "heat" : m == MODE_COOL ? "cool" : "off"; }
HeaterMode modeFrom(const char *s) {
  if (s && !strcmp(s, "heat")) return MODE_HEAT;
  if (s && !strcmp(s, "cool")) return MODE_COOL;
  return MODE_OFF;
}

void syncOnce() {
  Shared s;
  xSemaphoreTake(lock_, portMAX_DELAY); s = shared; xSemaphoreGive(lock_);

  JsonDocument out;
  out["commanded"] = modeName(s.commanded);
  out["heater_reports"] = modeName(s.reported);
  out["heater_online"] = s.heaterOnline;
  out["reason"] = s.reason;
  out["rssi"] = WiFi.RSSI();
  out["uptime_s"] = millis() / 1000;
  String body; serializeJson(out, body);

  NetworkClientSecure net;
  net.setCACertBundle(ca_start, ca_end - ca_start);
  HTTPClient http;
  http.setConnectTimeout(8000);
  http.setTimeout(8000);
  if (!http.begin(net, API_URL)) return;
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-Device-Key", DEVICE_KEY);
  int code = http.POST(body);
  lastHttp = code;
  if (code != 200) { Serial.printf("sync failed: %d\n", code); http.end(); return; }

  JsonDocument in;
  DeserializationError err = deserializeJson(in, http.getString());
  http.end();
  if (err) { Serial.println("sync: bad reply"); return; }

  Request r;
  r.mode = modeFrom(in["mode"] | "off");
  r.targetF = in["target_f"] | 0.0f;
  if (!in["water_f"].isNull() && !in["water_age_s"].isNull()) {
    r.waterF = in["water_f"].as<float>();
    float age = in["water_age_s"].as<float>();
    r.waterAgeMs = (age < 0 || age > 86400) ? 0xFFFFFFFF : (uint32_t)(age * 1000);
  }
  xSemaphoreTake(lock_, portMAX_DELAY);
  shared.req = r; shared.reqAtMs = millis();
  xSemaphoreGive(lock_);
}

// Lists nearby 2.4 GHz networks when we can't connect. Brackets show stray spaces in a name.
void printScan() {
  int n = WiFi.scanNetworks();
  Serial.printf("scan: %d networks, looking for [%s] or [%s]\n", n, WIFI_SSID, WIFI2_SSID);
  for (int i = 0; i < n; i++) Serial.printf("  [%s] %d dBm ch%d\n", WiFi.SSID(i).c_str(), (int)WiFi.RSSI(i), (int)WiFi.channel(i));
  WiFi.scanDelete();
}

void netTask(void *) {
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFiMulti multi;                       // joins whichever saved network is in range
  multi.addAP(WIFI_SSID, WIFI_PASS);
  if (strlen(WIFI2_SSID)) multi.addAP(WIFI2_SSID, WIFI2_PASS);
  uint32_t downSince = millis();
  for (;;) {
    if (WiFi.status() == WL_CONNECTED) { downSince = millis(); syncOnce(); }
    else if (multi.run(15000) == WL_CONNECTED) { Serial.printf("joined [%s]\n", WiFi.SSID().c_str()); continue; }
    else if (millis() - downSince > 30000) { printScan(); downSince = millis(); }
    vTaskDelay(pdMS_TO_TICKS(SYNC_EVERY_MS));
  }
}

void setup() {
  Serial.begin(115200);
  lock_ = xSemaphoreCreateMutex();
  Serial1.begin(9600, SERIAL_8N1, PIN_RX, PIN_TX);
  Serial1.setPins(PIN_RX, PIN_TX, -1, PIN_EN);
  Serial1.setMode(UART_MODE_RS485_HALF_DUPLEX);
  xTaskCreatePinnedToCore(netTask, "net", 12288, nullptr, 1, nullptr, 0);
}

void loop() {
  static uint32_t lastSend = 0, lastReply = 0;
  static bool everReplied = false;
  uint32_t now = millis();

  while (Serial1.available()) {
    if (parser.feed(Serial1.read())) { lastReply = now; everReplied = true; }
  }

  if (now - lastSend >= SEND_EVERY_MS) {
    lastSend = now;
    xSemaphoreTake(lock_, portMAX_DELAY);
    Request r = shared.req;
    // Age the temperature locally, so a dead internet link also ends in OFF.
    if (r.waterAgeMs != 0xFFFFFFFF) {
      uint64_t age = (uint64_t)r.waterAgeMs + (now - shared.reqAtMs);
      r.waterAgeMs = age > 0xFFFFFFFE ? 0xFFFFFFFF : (uint32_t)age;
    }
    HeaterMode m = thermostat.update(r, now);
    shared.commanded = m;
    shared.reason = thermostat.reason;
    shared.reported = parser.reported;
    shared.heaterOnline = everReplied && now - lastReply < HEATER_LOST_MS;
    bool online = shared.heaterOnline;
    xSemaphoreGive(lock_);

    uint8_t f[FRAME_LEN];
    buildCommand(f, HEATER_ADDRESS, m);
    Serial1.write(f, FRAME_LEN);
    Serial.printf("send=%s heater=%s online=%d (%s) wifi=%s rssi=%d server=%d\n", modeName(m), modeName(parser.reported), online, thermostat.reason,
                  WiFi.status() == WL_CONNECTED ? "ok" : "DOWN", (int)WiFi.RSSI(), (int)lastHttp);
  }
  delay(5);
}
