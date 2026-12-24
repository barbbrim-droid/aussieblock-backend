/* Aussieblock yard controller, ESP32-C3. One board that replaces fuel_meter_esp32 v1.2 and adds
   the plant water controls:
     1. Diesel meter: counts pulses, posts each fill
     2. Diesel pump relay: drivers turn it on with a PIN in the app
     3. Fill valve monitor: watches the float relay
     4. Plant water: circulating pump, two tank valves, fill valve lockout (dashboard)

   Arduino: board "ESP32C3 Dev Module", USB CDC On Boot: Enabled, Partition Scheme: Huge APP.
   Library: ArduinoJson 7. config.h is the same file the heater board uses.

   PINS (old board -> C3)
     Diesel meter signal (BLUE, 10k pull-up to 3.3V)   27 -> 3
     Float relay NO2 (COM2 to GND), LOW = valve closed 18 -> 1
     Diesel pump relay IN, HIGH = pump on              26 -> 10
     Above-ground suction valve relay                  new   4
     Below-ground return valve relay                   new   5
     Circulating pump relay (triggers SSR/contactor)   new   6
     Fill valve lockout relay                          new   7
   Do not use 2, 8, 9 (boot pins), 18, 19 (USB) or 20, 21 (serial).

   NEW RELAYS: second relay board, jumpers on H (high trigger), its own 5V supply, grounds tied together.
     Suction  COM = 120V hot, NO = valve   relay on = OPEN
     Return   COM = 120V hot, NC = valve   relay on = CLOSED (stays open if this board dies)
     Pump     COM = +5V, NO = SSR (+)      relay on = RUNS   (SSR (-) to 5V ground)
     Lockout  COM/NC in series with the fill valve hot wire, after the float relay
                                           relay on = LOCKED CLOSED (float keeps working if this board dies)

   On WIFI2 (the house) the board is in BENCH mode: it only syncs the plant water controls, so it
   can't overwrite what the live yard board reports.
   Bench relay test: type 1=suction 2=return 3=pump 4=lockout to flip one, 0=all back to normal.

   Serial 115200: f=test fill  c=calibrate  o=diesel relay on  x=diesel relay off */
#include <WiFi.h>
#include <WiFiMulti.h>
#include <NetworkClientSecure.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include "config.h"
#include "water_logic.h"

#define FW_VERSION "2.1-yard-c3"
static const char *API = "https://aussieblock-api.onrender.com";
static const char *DEVICE_ID = "yard_diesel_1";
static const char *VALVE_STATION = "Water fill valve";

static const int PIN_FUEL = 3, PIN_FLOAT = 1, PIN_DIESEL = 10;
static const int PIN_SUCTION = 4, PIN_RETURN = 5, PIN_PUMP = 6, PIN_FILL_LOCK = 7;

float PULSES_PER_GALLON = 21.0;
static const uint32_t DEBOUNCE_US = 2000, FILL_TIMEOUT_MS = 8000, FLOAT_DEBOUNCE_MS = 2000;
static const float    MIN_FILL_GALLONS = 0.30;
static const uint32_t DIESEL_POLL_MS = 3000, DIESEL_SAFE_OFF_MS = 60000, VALVE_POST_MS = 30000, PLANT_SYNC_MS = 4000;

extern const uint8_t ca_start[] asm("_binary_x509_crt_bundle_start");
extern const uint8_t ca_end[]   asm("_binary_x509_crt_bundle_end");

// ── Shared between loop() (never blocks) and netTask (all the web calls) ──
struct Fill { uint32_t pulses; float gallons; uint32_t atMs; };
static const int QUEUE_MAX = 24;
struct Shared {
  Outputs want, actual;
  bool haveCommand = false;
  bool manual = false;             // bench relay test is driving the outputs, not the server
  uint32_t cmdAtMs = 0;
  const char *note = "starting";
  bool dieselWant = false;
  uint32_t dieselGoodMs = 0;       // last good diesel poll
  bool valveClosed = false;
  uint32_t valveSeq = 1;           // goes up on every change, so a change during a post isn't lost
  Fill queue[QUEUE_MAX];
  int qHead = 0, qCount = 0;
} sh;
SemaphoreHandle_t lock_;
struct Guard { Guard() { xSemaphoreTake(lock_, portMAX_DELAY); } ~Guard() { xSemaphoreGive(lock_); } };

WaterLogic logic;
volatile int plantHttp = 0, dieselHttp = 0;
volatile bool bench = false;

// ── Diesel meter ──
volatile uint32_t pulseCount = 0, lastEdgeUs = 0, lastPulseMs = 0;
uint32_t fillBase = 0, lastFillPulses = 0;
bool fillActive = false, dieselOn = false;

void IRAM_ATTR onPulse() {
  uint32_t now = micros();
  if (now - lastEdgeUs < DEBOUNCE_US) return;
  lastEdgeUs = now;
  pulseCount = pulseCount + 1;
  lastPulseMs = millis();
}

void queueFill(uint32_t pulses, float gallons) {
  Guard g;
  if (sh.qCount >= QUEUE_MAX) { sh.qHead = (sh.qHead + 1) % QUEUE_MAX; sh.qCount--; }
  sh.queue[(sh.qHead + sh.qCount) % QUEUE_MAX] = {pulses, gallons, (uint32_t)millis()};
  sh.qCount++;
}

void detectFill() {
  noInterrupts(); uint32_t c = pulseCount, last = lastPulseMs; interrupts();
  if (!fillActive && c != fillBase) { fillActive = true; fillBase = c; }
  if (fillActive && millis() - last > FILL_TIMEOUT_MS) {
    uint32_t fp = c - fillBase;
    float gal = fp / PULSES_PER_GALLON;
    if (gal >= MIN_FILL_GALLONS) {
      lastFillPulses = fp;
      Serial.printf(">>> FILL: %lu pulses = %.2f gal\n", (unsigned long)fp, gal);
      queueFill(fp, gal);
    }
    fillActive = false;
    fillBase = c;
  }
}

void setDiesel(bool on) {
  if (on != dieselOn) Serial.printf("[diesel] pump %s\n", on ? "ON" : "OFF");
  dieselOn = on;
  digitalWrite(PIN_DIESEL, on ? HIGH : LOW);
}

void readFloat() {
  static bool lastRaw = true;
  static uint32_t since = 0;
  bool raw = digitalRead(PIN_FLOAT);
  if (raw != lastRaw) { lastRaw = raw; since = millis(); }
  Guard g;
  if (millis() - since > FLOAT_DEBOUNCE_MS && sh.valveClosed != !raw) {
    sh.valveClosed = !raw;
    sh.valveSeq++;
    Serial.printf("*** FILL VALVE %s ***\n", sh.valveClosed ? "CLOSED" : "OPEN (filling)");
  }
}

void applyWater(const Outputs &o) {
  digitalWrite(PIN_RETURN, o.bgReturn ? LOW : HIGH);
  digitalWrite(PIN_SUCTION, o.agSuction ? HIGH : LOW);
  digitalWrite(PIN_PUMP, o.pump ? HIGH : LOW);
  digitalWrite(PIN_FILL_LOCK, o.fillLock ? HIGH : LOW);
}

// ── Web calls: one reused connection, since every call goes to the same server ──
NetworkClientSecure net;
HTTPClient http;

int call(const char *path, const String *body, String *reply) {
  if (!http.begin(net, String(API) + path)) return -100;
  http.addHeader("X-Device-Key", DEVICE_KEY);
  int code;
  if (body) { http.addHeader("Content-Type", "application/json"); code = http.POST(*body); }
  else code = http.GET();
  if (code > 0) { String r = http.getString(); if (reply) *reply = r; }
  http.end();
  if (code <= 0) net.stop();
  return code;
}

void syncPlant() {
  JsonDocument out;
  {
    Guard g;
    out["pump"] = sh.actual.pump;
    out["ag_suction"] = sh.actual.agSuction;
    out["bg_return"] = sh.actual.bgReturn;
    out["fill_lock"] = sh.actual.fillLock;
    out["note"] = sh.note;
  }
  out["fw"] = bench ? FW_VERSION " (bench)" : FW_VERSION;
  String body, reply;
  serializeJson(out, body);
  plantHttp = call("/api/plant_water/device", &body, &reply);
  if (plantHttp != 200) return;
  JsonDocument in;
  // Ignore anything that isn't a complete command.
  if (deserializeJson(in, reply) || !in["pump"].is<bool>() || !in["ag_suction"].is<bool>() ||
      !in["bg_return"].is<bool>() || !in["fill_lock"].is<bool>()) return;
  Guard g;
  if (sh.manual) return;
  sh.want.pump = in["pump"];
  sh.want.agSuction = in["ag_suction"];
  sh.want.bgReturn = in["bg_return"];
  sh.want.fillLock = in["fill_lock"];
  sh.haveCommand = true;
  sh.cmdAtMs = millis();
}

void pollDiesel() {
  String reply;
  dieselHttp = call((String("/pump_state?device_id=") + DEVICE_ID).c_str(), nullptr, &reply);
  JsonDocument in;
  if (dieselHttp != 200 || deserializeJson(in, reply) || !in["relay"].is<const char *>()) return;
  Guard g;
  sh.dieselWant = !strcmp(in["relay"].as<const char *>(), "on");
  sh.dieselGoodMs = millis();
}

bool postValve(bool closed) {
  JsonDocument out;
  out["station"] = VALVE_STATION;
  out["valve_open"] = !closed;
  out["device_id"] = DEVICE_ID;
  out["fw"] = FW_VERSION;
  String body; serializeJson(out, body);
  int code = call("/api/mixer/water_valve", &body, nullptr);
  return code >= 200 && code < 300;
}

void postOneFill() {
  Fill f;
  { Guard g; if (!sh.qCount) return; f = sh.queue[sh.qHead]; }
  char b[160];
  snprintf(b, sizeof b, "{\"device_id\":\"%s\",\"gallons\":%.2f,\"pulses\":%lu,\"uptime_ms\":%lu}",
           DEVICE_ID, f.gallons, (unsigned long)f.pulses, (unsigned long)f.atMs);
  String body(b);
  int code = call("/fuel_fill", &body, nullptr);
  Serial.printf("[fuel] post %.2f gal -> %d\n", f.gallons, code);
  if (code < 200 || code >= 300) return;
  Guard g;
  if (sh.qCount && sh.queue[sh.qHead].atMs == f.atMs) { sh.qHead = (sh.qHead + 1) % QUEUE_MAX; sh.qCount--; }
}

void netTask(void *) {
  net.setCACertBundle(ca_start, ca_end - ca_start);
  http.setReuse(true);
  http.setConnectTimeout(8000);
  http.setTimeout(8000);
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.setAutoReconnect(true);
  WiFiMulti multi;
  multi.addAP(WIFI_SSID, WIFI_PASS);
#ifdef WIFI2_SSID
  if (strlen(WIFI2_SSID)) multi.addAP(WIFI2_SSID, WIFI2_PASS);
#endif
  uint32_t tDiesel = 0, tPlant = 0, tValve = 0, tFill = 0, sentSeq = 0;
  for (;;) {
    vTaskDelay(pdMS_TO_TICKS(100));
    if (WiFi.status() != WL_CONNECTED) {
      net.stop();
      if (multi.run(15000) != WL_CONNECTED) { vTaskDelay(pdMS_TO_TICKS(3000)); continue; }
#ifdef WIFI2_SSID
      bench = strlen(WIFI2_SSID) && WiFi.SSID() == WIFI2_SSID;
#endif
      Serial.printf("wifi: joined [%s]%s\n", WiFi.SSID().c_str(), bench ? "  BENCH mode" : "");
    }
    uint32_t now = millis();
    if (now - tPlant >= PLANT_SYNC_MS) { tPlant = now; syncPlant(); }
    if (bench) continue;
    if (millis() - tDiesel >= DIESEL_POLL_MS) { tDiesel = millis(); pollDiesel(); }
    uint32_t seq; bool closed;
    { Guard g; seq = sh.valveSeq; closed = sh.valveClosed; }
    // On a change right away (retry every 3 s), otherwise every 30 s. Waits 3 s after boot for the float to settle.
    if (millis() > 3000 + FLOAT_DEBOUNCE_MS && millis() - tValve >= (seq != sentSeq ? 3000 : VALVE_POST_MS)) {
      tValve = millis();
      if (postValve(closed)) sentSeq = seq;
    }
    if (millis() - tFill >= 2000) { tFill = millis(); postOneFill(); }
  }
}

void handleSerial() {
  if (!Serial.available()) return;
  char c = Serial.read();
  if (c == 'f') { Serial.println("[test] 1.00 gal fill queued"); queueFill((uint32_t)PULSES_PER_GALLON, 1.0f); }
  else if (c == 'o' || c == 'x') {
    // Test only: the next good poll from the server takes back over.
    Guard g; sh.dieselWant = c == 'o'; sh.dieselGoodMs = millis();
  } else if (bench && c >= '0' && c <= '4') {
    Guard g;
    if (!sh.manual) sh.want = Outputs();
    sh.manual = sh.haveCommand = c != '0';
    if (c == '0') sh.want = Outputs();
    if (c == '1') sh.want.agSuction = !sh.want.agSuction;
    if (c == '2') sh.want.bgReturn = !sh.want.bgReturn;
    if (c == '3') sh.want.pump = !sh.want.pump;
    if (c == '4') sh.want.fillLock = !sh.want.fillLock;
    Serial.printf("[bench] suction=%s return=%s pump=%s lockout=%s\n", sh.want.agSuction ? "OPEN" : "closed",
                  sh.want.bgReturn ? "OPEN" : "closed", sh.want.pump ? "ON" : "off", sh.want.fillLock ? "LOCKED" : "off");
  } else if (c == 'c') {
    if (!lastFillPulses) { Serial.println("[cal] do a fill first"); return; }
    Serial.printf("[cal] last fill = %lu pulses. Type actual gallons then Enter\n", (unsigned long)lastFillPulses);
    while (Serial.available()) Serial.read();
    Serial.setTimeout(10000);
    float actual = Serial.readStringUntil('\n').toFloat();
    if (actual > 0.1f) { PULSES_PER_GALLON = lastFillPulses / actual; Serial.printf("[cal] PULSES_PER_GALLON = %.2f (update the sketch and reflash)\n", PULSES_PER_GALLON); }
    else Serial.println("[cal] cancelled");
  }
}

void setup() {
  // Outputs first, already in the safe state, so nothing kicks on during boot.
  applyWater(Outputs());
  digitalWrite(PIN_DIESEL, LOW);
  for (int p : {PIN_SUCTION, PIN_RETURN, PIN_PUMP, PIN_FILL_LOCK, PIN_DIESEL}) pinMode(p, OUTPUT);
  applyWater(Outputs());
  digitalWrite(PIN_DIESEL, LOW);
  Serial.begin(115200);
  Serial.setTxTimeoutMs(0);   // never wait on USB when no computer is attached
  lock_ = xSemaphoreCreateMutex();
  pinMode(PIN_FUEL, INPUT_PULLUP);
  attachInterrupt(digitalPinToInterrupt(PIN_FUEL), onPulse, FALLING);
  pinMode(PIN_FLOAT, INPUT_PULLUP);
  xTaskCreate(netTask, "net", 12288, nullptr, 1, nullptr);
}

void loop() {
  static uint32_t lastPrint = 0;
  handleSerial();
  readFloat();
  detectFill();

  bool diesel, valveClosed; int queued; Outputs o; const char *note;
  {
    Guard g;
    uint32_t now = millis();
    o = logic.update(sh.want, sh.haveCommand, sh.manual ? 0 : now - sh.cmdAtMs, now);
    sh.actual = o;
    sh.note = note = logic.note;
    if (now - sh.dieselGoodMs > DIESEL_SAFE_OFF_MS) sh.dieselWant = false;   // server lost for 60 s = diesel off
    diesel = sh.dieselWant;
    valveClosed = sh.valveClosed;
    queued = sh.qCount;
  }
  applyWater(o);
  setDiesel(diesel);

  if (millis() - lastPrint >= 3000) {
    lastPrint = millis();
    Serial.printf("pump=%s suction=%s return=%s fill=%s (%s) | valve=%s diesel=%s pulses=%lu queued=%d | wifi=%s rssi=%d plant=%d diesel=%d%s\n",
                  o.pump ? "ON" : "off", o.agSuction ? "OPEN" : "closed", o.bgReturn ? "OPEN" : "closed", o.fillLock ? "LOCKED" : "auto", note,
                  valveClosed ? "closed" : "OPEN", diesel ? "ON" : "off", (unsigned long)pulseCount, queued,
                  WiFi.status() == WL_CONNECTED ? "ok" : "DOWN", (int)WiFi.RSSI(), (int)plantHttp, (int)dieselHttp, bench ? " BENCH" : "");
  }
  delay(20);
}
