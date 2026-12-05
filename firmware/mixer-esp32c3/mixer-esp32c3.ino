/*
  Aussieblock mixer sensor box — ESP32-C3 firmware   (fw 2.0.0)
  Drum revolution counter with rotation direction + water flow meter.
  (Concrete temperature probe is still supported, switched off with TEMP_ENABLED.)

  What it does
  ────────────
  • Counts the drum. Two Hall switches (A, B) on the frame and one magnet on
    the drum: every pass of sensor A is one revolution; whether the magnet
    reached A or B first gives the direction (charge = mixing, discharge =
    pouring). Revolutions are split charge/discharge; RPM comes from the time
    between passes (max and average kept per load).
  • Meters the water. A pulse flow meter in the water line: pulses ÷
    WATER_PULSES_PER_GAL = gallons. Gallons are totalled per load and each
    separate fill is logged on the serial port.
  • Joins Wi-Fi (the cab hotspot), keeps the clock in sync with NTP, and every
    POLL_SECONDS asks dispatch whether THIS truck is carrying a confirmed load:
                      GET /api/mixer/active-load?truck=<label>
  • When the load ends (dispatch no longer shows it active) it posts ONE summary:
                      POST /api/mixer/load   {load_uid, truck_id, started_at,
                      ended_at, total_revs, charge_revs, discharge_revs, max_rpm,
                      avg_rpm, gallons, [mix_temp_c, mix_temp_f], batt_v, batt_pct, fw}
    The office sees revs, direction split, RPM and water on the Mixer screen;
    the water lands on the ticket as on-site water. Posts are retried and
    survive a reboot (kept in flash). Both calls carry the shared secret in the
    X-Device-Key header.
  • Counting never stops: the drum and water are counted with or without Wi-Fi,
    with or without a load (outside a load they only show on the serial log).

  Board:  "ESP32C3 Dev Module" (esp32 by Espressif ≥ 3.0), USB CDC On Boot: Enabled.
  Libraries: none for drum + water. OneWire + DallasTemperature only if TEMP_ENABLED.
  Settings live in config.h — edit it per truck before uploading.
*/
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <Preferences.h>
#include <time.h>
#include "config.h"
#if TEMP_ENABLED
#include <OneWire.h>
#include <DallasTemperature.h>
OneWire oneWire(ONEWIRE_PIN);
DallasTemperature probe(&oneWire);
#endif

static const char* FW_VERSION = "2.0.0";
Preferences prefs;                 // pending post survives a reboot

// ── load being tracked ──────────────────────────────────────────────────────
struct LoadStats {
  bool   active = false;
  String ref;                      // dispatch order ref, e.g. "AB-24840"
  int    loadSeq = 0;              // pour load number (0 = single delivery)
  time_t startedAt = 0;
  // drum
  uint32_t chargeRevs = 0, dischargeRevs = 0, unknownRevs = 0;
  float    maxRpm = 0; double sumRpm = 0; uint32_t nRpm = 0;
  // water
  uint32_t waterPulses = 0;
  // temperature (optional)
  double sumC = 0; int n = 0; float minC = 999, maxC = -999;
} load;

unsigned long lastPoll = 0, lastSample = 0, lastStatus = 0;

// ── helpers ─────────────────────────────────────────────────────────────────
static void led(bool on) { if (STATUS_LED_PIN >= 0) digitalWrite(STATUS_LED_PIN, on ? LOW : HIGH); }  // DevKitM LED is active-low

static bool wifiUp() {
  if (WiFi.status() == WL_CONNECTED) return true;
  Serial.printf("[wifi] joining %s", WIFI_SSID);
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  unsigned long t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < WIFI_TIMEOUT_SEC * 1000UL) { delay(250); Serial.print("."); }
  Serial.println();
  if (WiFi.status() == WL_CONNECTED) { Serial.printf("[wifi] up, ip %s\n", WiFi.localIP().toString().c_str()); return true; }
  Serial.println("[wifi] not connected — will retry");
  return false;
}

static bool clockOk() { return time(nullptr) > 1700000000; }   // past Nov 2023 = synced

static void syncClock() {
  if (clockOk()) return;
  configTime(0, 0, "pool.ntp.org", "time.google.com");
  for (int i = 0; i < 40 && !clockOk(); i++) delay(250);
  Serial.printf("[time] %s\n", clockOk() ? "synced" : "NOT synced yet");
}

static float readBatteryV() {
  if (BATT_ADC_PIN < 0) return -1;
  uint32_t mv = analogReadMilliVolts(BATT_ADC_PIN);
  return (mv / 1000.0f) * BATT_DIVIDER;
}

static float batteryPct(float v) {
  if (v < 0) return -1;
  float p = (v - BATT_EMPTY_V) / (BATT_FULL_V - BATT_EMPTY_V) * 100.0f;
  return p < 0 ? 0 : (p > 100 ? 100 : p);
}

#if TEMP_ENABLED
static float readTempC() {
  probe.requestTemperatures();
  float c = probe.getTempCByIndex(0);
  if (c == DEVICE_DISCONNECTED_C || c < -40 || c > 125) return NAN;
  return c;
}
#endif

// ── drum counter (interrupt-driven) ─────────────────────────────────────────
// The ISRs only stamp edges; everything else happens in drumService() from loop().
#if DRUM_ENABLED
volatile uint32_t isrLastA = 0, isrPrevA = 0, isrLastB = 0;   // millis() of clean edges
volatile uint32_t isrPulsesA = 0, isrPulsesB = 0;             // clean (debounced) edges seen

void IRAM_ATTR onDrumA() {
  uint32_t t = millis();
  if (t - isrLastA < DRUM_DEBOUNCE_MS) return;
  isrPrevA = isrLastA; isrLastA = t; isrPulsesA++;
}
void IRAM_ATTR onDrumB() {
  uint32_t t = millis();
  if (t - isrLastB < DRUM_DEBOUNCE_MS) return;
  isrLastB = t; isrPulsesB++;
}

struct Drum {
  uint32_t seenA = 0;              // A pulses already handled
  uint32_t pulseAcc = 0;           // A pulses not yet a whole revolution (DRUM_PULSES_PER_REV > 1)
  int      dir = 0;                // +1 charge, -1 discharge, 0 unknown / stopped
  float    rpm = 0;                // latest instantaneous rpm (0 = stopped)
  uint32_t lifetimeRevs = 0;       // since boot, for the serial log
  uint32_t lastEdgeA = 0;
} drum;

static const char* dirName(int d) { return d > 0 ? "charge" : d < 0 ? "discharge" : "stopped"; }

static void drumBegin() {
  pinMode(DRUM_A_PIN, INPUT_PULLUP);
  pinMode(DRUM_B_PIN, INPUT_PULLUP);
  attachInterrupt(digitalPinToInterrupt(DRUM_A_PIN), onDrumA, FALLING);   // open-collector: magnet present = LOW
  attachInterrupt(digitalPinToInterrupt(DRUM_B_PIN), onDrumB, FALLING);
  Serial.printf("[drum] counter on GPIO %d (A) / %d (B), %d pulse(s) per rev\n", DRUM_A_PIN, DRUM_B_PIN, DRUM_PULSES_PER_REV);
}

// Turns new A pulses into revolutions, decides the direction from the order the
// magnet reached the two sensors, and keeps the RPM stats.
static void drumService() {
  noInterrupts();
  uint32_t pa = isrPulsesA, la = isrLastA, prevA = isrPrevA, lb = isrLastB;
  interrupts();
  uint32_t now = millis();

  if (pa != drum.seenA) {
    uint32_t newA = pa - drum.seenA;
    drum.seenA = pa; drum.lastEdgeA = la;

    // Direction. B sits a few inches past A along the drum's travel, well under
    // half a turn away, so B fires once per turn either way — what differs is
    // WHEN. Going A -> B, the B edge lands just after the previous A edge; going
    // B -> A, it lands just before this one. So: is the B edge closer to the
    // previous A edge or to this one? (Needs two A edges; the first turn after
    // boot is counted but its direction is left unknown.)
    int order = 0;                                                  // +1 = A then B, -1 = B then A
    if (lb > la) order = +1;                                        // B already fired after this A edge
    else if (prevA && lb > prevA) order = ((lb - prevA) < (la - lb)) ? +1 : -1;
    if (order) drum.dir = ((order == +1) == (DRUM_CHARGE_A_THEN_B == 1)) ? +1 : -1;
    else if (!prevA) drum.dir = 0;                                  // first turn: unknown yet
    // (no B edge at all since the last turn: keep the last known direction)

    // RPM from the time between the last two A edges.
    if (prevA && la > prevA) {
      float periodS = (la - prevA) / 1000.0f;
      float rpm = 60.0f / (periodS * DRUM_PULSES_PER_REV);
      drum.rpm = (rpm > 40) ? 0 : rpm;   // a drum can't do 40+; treat as noise
    }

    drum.pulseAcc += newA;
    uint32_t revs = drum.pulseAcc / DRUM_PULSES_PER_REV; drum.pulseAcc %= DRUM_PULSES_PER_REV;
    drum.lifetimeRevs += revs;
    if (load.active && revs) {
      if (drum.dir > 0) load.chargeRevs += revs; else if (drum.dir < 0) load.dischargeRevs += revs; else load.unknownRevs += revs;
      if (drum.rpm > 0) { load.sumRpm += drum.rpm; load.nRpm++; if (drum.rpm > load.maxRpm) load.maxRpm = drum.rpm; }
    }
  }

  // No pulse for a while = the drum has stopped.
  if (drum.lastEdgeA && now - drum.lastEdgeA > DRUM_STOP_MS && (drum.rpm != 0 || drum.dir != 0)) {
    drum.rpm = 0; drum.dir = 0;
    Serial.printf("[drum] stopped  revs since boot %lu\n", (unsigned long)drum.lifetimeRevs);
  }
}
#else
static void drumBegin() {}
static void drumService() {}
#endif

// ── water flow meter (interrupt-driven) ─────────────────────────────────────
#if WATER_ENABLED
volatile uint32_t isrWaterPulses = 0;
volatile uint32_t isrWaterLastUs = 0, isrWaterLastMs = 0;

void IRAM_ATTR onWater() {
  uint32_t us = micros();
  if (us - isrWaterLastUs < WATER_MIN_PULSE_US) return;
  isrWaterLastUs = us; isrWaterLastMs = millis(); isrWaterPulses++;
}

struct Water {
  uint32_t seen = 0;               // pulses already handled
  uint32_t lifetimePulses = 0;     // since boot (serial log / calibration)
  uint32_t fillPulses = 0;         // this fill (continuous flow)
  uint32_t fillStartMs = 0;
  bool     flowing = false;
  uint32_t windowPulses = 0, windowStartMs = 0;   // for the gal/min figure
  float    gpm = 0;
} water;

static float gal(uint32_t pulses) { return pulses / WATER_PULSES_PER_GAL; }

static void waterBegin() {
  pinMode(WATER_PIN, INPUT_PULLUP);
  attachInterrupt(digitalPinToInterrupt(WATER_PIN), onWater, FALLING);
  Serial.printf("[water] meter on GPIO %d, %.0f pulses per gallon\n", WATER_PIN, WATER_PULSES_PER_GAL);
}

static void waterService() {
  noInterrupts();
  uint32_t p = isrWaterPulses, lastMs = isrWaterLastMs;
  interrupts();
  uint32_t now = millis();

  if (p != water.seen) {
    uint32_t fresh = p - water.seen; water.seen = p;
    water.lifetimePulses += fresh;
    if (load.active) load.waterPulses += fresh;
    if (!water.flowing) { water.flowing = true; water.fillPulses = 0; water.fillStartMs = now; water.windowPulses = 0; water.windowStartMs = now; Serial.println("[water] flow started"); }
    water.fillPulses += fresh; water.windowPulses += fresh;
  }
  if (water.flowing && now - water.windowStartMs >= 2000) {
    water.gpm = gal(water.windowPulses) * 60000.0f / (now - water.windowStartMs);
    water.windowPulses = 0; water.windowStartMs = now;
  }
  if (water.flowing && now - lastMs > WATER_IDLE_MS) {
    water.flowing = false; water.gpm = 0;
    Serial.printf("[water] fill done: %.2f gal (%lu pulses, %lu s)%s\n", gal(water.fillPulses), (unsigned long)water.fillPulses,
                  (unsigned long)((now - water.fillStartMs) / 1000), load.active ? "" : "  (no load active — not counted on a ticket)");
  }
}
#else
static void waterBegin() {}
static void waterService() {}
#endif

// One status line while anything is moving, so the Serial Monitor shows what
// the box sees (direction, rpm, water) on the bench and on the truck.
static void statusLine() {
  unsigned long now = millis();
  if (now - lastStatus < STATUS_SECONDS * 1000UL) return;
  bool busy = false;
#if DRUM_ENABLED
  if (drum.rpm > 0) { busy = true; Serial.printf("[drum] %s  %.1f rpm  revs since boot %lu  (this load: chg %lu / dis %lu)\n", dirName(drum.dir), drum.rpm, (unsigned long)drum.lifetimeRevs, (unsigned long)load.chargeRevs, (unsigned long)load.dischargeRevs); }
#endif
#if WATER_ENABLED
  if (water.flowing) { busy = true; Serial.printf("[water] flowing %.1f gal/min  this fill %.2f gal  this load %.2f gal  pulses since boot %lu\n", water.gpm, gal(water.fillPulses), gal(load.waterPulses), (unsigned long)water.lifetimePulses); }
#endif
  if (busy) lastStatus = now;
}

// Minimal URL-encoding for the truck label ("RTS 7329" -> "RTS%207329").
static String urlEncode(const String& s) {
  String out; char buf[4];
  for (size_t i = 0; i < s.length(); i++) {
    char c = s[i];
    if (isalnum((unsigned char)c) || c == '-' || c == '_' || c == '.') out += c;
    else { snprintf(buf, sizeof buf, "%%%02X", (unsigned char)c); out += buf; }
  }
  return out;
}

// One HTTPS call with the device key. Returns the HTTP status; body in `resp`.
static int apiCall(const char* method, const String& path, const String& body, String& resp) {
  WiFiClientSecure client;
  client.setInsecure();   // telemetry box: trust the server by its name; the device key is the credential
  HTTPClient http;
  http.setTimeout(15000);
  if (!http.begin(client, String(API_BASE) + path)) return -1;
  http.addHeader("X-Device-Key", DEVICE_KEY);
  http.addHeader("Content-Type", "application/json");
  int code = (strcmp(method, "POST") == 0) ? http.POST(body)
           : (strcmp(method, "DELETE") == 0) ? http.sendRequest("DELETE")
           : http.GET();
  resp = (code > 0) ? http.getString() : String("");
  http.end();
  return code;
}

// Crude JSON field pulls (the API's replies are small and flat).
static bool jsonBool(const String& j, const char* key) {
  int i = j.indexOf(String("\"") + key + "\""); if (i < 0) return false;
  int c = j.indexOf(':', i); return j.indexOf("true", c) == c + 1 || j.indexOf("true", c) == c + 2;
}
static String jsonStr(const String& j, const char* key) {
  int i = j.indexOf(String("\"") + key + "\""); if (i < 0) return "";
  int q1 = j.indexOf('"', j.indexOf(':', i) + 1); if (q1 < 0) return "";
  int q2 = j.indexOf('"', q1 + 1); return (q2 < 0) ? "" : j.substring(q1 + 1, q2);
}
static int jsonInt(const String& j, const char* key) {
  int i = j.indexOf(String("\"") + key + "\""); if (i < 0) return 0;
  return j.substring(j.indexOf(':', i) + 1).toInt();
}

// ── posting a finished load (with retry + flash-backed queue) ───────────────
static bool postJson(const String& body) {
  String resp; int code = apiCall("POST", "/api/mixer/load", body, resp);
  Serial.printf("[post] %d %s\n", code, resp.substring(0, 120).c_str());
  return code == 200;
}

static void queuePending(const String& body) { prefs.putString("pending", body); }
static void flushPending() {
  String body = prefs.getString("pending", "");
  if (body.length() == 0) return;
  if (postJson(body)) { prefs.remove("pending"); Serial.println("[post] pending load delivered"); }
}

static String buildLoadJson(time_t endedAt) {
  float bv = readBatteryV(), bp = batteryPct(bv);
  String uid = String(TRUCK_LABEL) + "-" + (load.ref.length() ? load.ref : "noref") + "-" + String((long)load.startedAt);
  uid.replace(" ", "");
  String j = "{";
  j += "\"load_uid\":\"" + uid + "\",";
  j += "\"truck_id\":\"" + String(TRUCK_LABEL) + "\",";
  j += "\"started_at\":" + String((long)load.startedAt) + ",";
  j += "\"ended_at\":" + String((long)endedAt) + ",";
#if DRUM_ENABLED
  uint32_t total = load.chargeRevs + load.dischargeRevs + load.unknownRevs;
  j += "\"total_revs\":" + String((unsigned long)total) + ",";
  j += "\"charge_revs\":" + String((unsigned long)load.chargeRevs) + ",";
  j += "\"discharge_revs\":" + String((unsigned long)load.dischargeRevs) + ",";
  if (load.nRpm) { j += "\"max_rpm\":" + String(load.maxRpm, 1) + ",\"avg_rpm\":" + String((float)(load.sumRpm / load.nRpm), 1) + ","; }
#endif
#if WATER_ENABLED
  j += "\"gallons\":" + String(gal(load.waterPulses), 2) + ",";
#endif
#if TEMP_ENABLED
  float avgC = load.n ? (float)(load.sumC / load.n) : NAN;
  if (!isnan(avgC)) { j += "\"mix_temp_c\":" + String(avgC, 1) + ",\"mix_temp_f\":" + String(avgC * 9.0f / 5.0f + 32.0f, 1) + ","; }
#endif
  if (bv >= 0) { j += "\"batt_v\":" + String(bv, 2) + ",\"batt_pct\":" + String(bp, 0) + ","; }
  j += "\"fw\":\"" + String(FW_VERSION) + "\"}";
  return j;
}

static void finishLoad() {
  time_t endedAt = time(nullptr);
  String body = buildLoadJson(endedAt);
  Serial.printf("[load] ended %s: drum chg %lu / dis %lu revs, max %.1f rpm; water %.2f gal\n",
                load.ref.c_str(), (unsigned long)load.chargeRevs, (unsigned long)load.dischargeRevs, load.maxRpm,
#if WATER_ENABLED
                gal(load.waterPulses));
#else
                0.0f);
#endif
  if (!postJson(body)) { queuePending(body); Serial.println("[post] failed — queued for retry"); }
  load = LoadStats();
}

// ── main ────────────────────────────────────────────────────────────────────
void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.printf("\nAussieblock mixer sensor fw %s — truck %s\n", FW_VERSION, TRUCK_LABEL);
  if (STATUS_LED_PIN >= 0) { pinMode(STATUS_LED_PIN, OUTPUT); led(false); }
  if (BATT_ADC_PIN >= 0) analogSetPinAttenuation(BATT_ADC_PIN, ADC_11db);
#if TEMP_ENABLED
  probe.begin();
  Serial.printf("[probe] %d DS18B20 found on GPIO %d\n", probe.getDeviceCount(), ONEWIRE_PIN);
#endif
  prefs.begin("mixer", false);
  drumBegin();
  waterBegin();
  wifiUp(); syncClock();

#if BENCH_TEST
  // Prove the whole chain from the bench: a fake load that counts for 20 s, is
  // posted, then removed. Pass the magnet over A then B a few times (= charge
  // turns) and blow or pour through the meter while it counts.
  load.active = true; load.ref = "BENCH"; load.startedAt = time(nullptr) - 300;
  Serial.println("[bench] counting for 20 s — pass the magnet A then B, run the meter...");
  for (int i = 0; i < 400; i++) { drumService(); waterService(); statusLine(); delay(50); }
  String body = buildLoadJson(time(nullptr));
  String uid = jsonStr(body, "load_uid");
  Serial.println("[bench] posting: " + body);
  if (postJson(body)) { String r; int code = apiCall("DELETE", "/api/mixer/readings/" + uid, "", r); Serial.printf("[bench] cleaned up: %d\n", code); }
  load = LoadStats();
#endif
}

void loop() {
  drumService();                     // counting never waits on Wi-Fi
  waterService();
  statusLine();
  if (!wifiUp()) { delay(500); return; }
  syncClock();
  flushPending();
  unsigned long now = millis();

  // Poll dispatch: is this truck loaded right now?
  if (now - lastPoll >= POLL_SECONDS * 1000UL || lastPoll == 0) {
    lastPoll = now;
    String resp; int code = apiCall("GET", "/api/mixer/active-load?truck=" + urlEncode(TRUCK_LABEL), "", resp);
    if (code == 200) {
      bool active = jsonBool(resp, "active");
      if (active && !load.active) {
        load = LoadStats(); load.active = true; load.ref = jsonStr(resp, "ref"); load.loadSeq = jsonInt(resp, "load_seq");
        load.startedAt = time(nullptr);
        Serial.printf("[load] started %s load %d (%s)\n", load.ref.c_str(), load.loadSeq, jsonStr(resp, "status").c_str());
        lastSample = 0;
      } else if (!active && load.active) {
        finishLoad();
      }
      led(load.active);
    } else {
      Serial.printf("[poll] failed (%d) — keeping current state\n", code);
    }
  }

#if TEMP_ENABLED
  if (load.active && (now - lastSample >= SAMPLE_SECONDS * 1000UL || lastSample == 0)) {
    lastSample = now;
    float c = readTempC();
    if (isnan(c)) Serial.println("[probe] no reading");
    else { load.sumC += c; load.n++; if (c < load.minC) load.minC = c; if (c > load.maxC) load.maxC = c; Serial.printf("[probe] %.1f °C (%.1f °F)\n", c, c * 9 / 5 + 32); }
  }
#endif
  delay(20);
}
