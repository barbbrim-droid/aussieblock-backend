// ── Aussieblock mixer sensor box — per-truck settings ───────────────────────
// Edit this file for each board you flash, then upload mixer-esp32c3.ino.
#pragma once

// Which truck this box rides on. Must match the truck's label on the dispatch
// board EXACTLY (Manage trucks), e.g. "RTS 7329".
#define TRUCK_LABEL        "RTS 4111"

// Wi-Fi the box joins. On the road this is normally the driver tablet's hotspot
// or an in-cab hotspot; the box reconnects on its own whenever it drops.
#define WIFI_SSID          "your-hotspot-name"
#define WIFI_PASSWORD      "your-hotspot-password"

// The dispatch API and the shared device secret (MIXER_DEVICE_KEY on Render —
// ask the office; the dev default is "ab-mixer-change-me").
#define API_BASE           "https://aussieblock-api.onrender.com"
#define DEVICE_KEY         "ab-mixer-change-me"

// ── Drum counter + rotation direction ───────────────────────────────────────
// Two Hall-effect switches on the frame beside the drum shell, a few inches
// apart along the direction the drum turns, and ONE magnet bolted to the drum.
// Each time the magnet passes sensor A the drum has made one turn; which sensor
// it passed first tells the direction. Set DRUM_ENABLED 0 on a box with no sensors.
#define DRUM_ENABLED       1
// Sensors: 3-wire Hall magnetic pickups (supply, ground, signal). Power them from
// the board's 5V pin; the signal goes straight to the GPIO ONLY if the pickup is
// NPN / open-collector (signal sits at 0 V or floats with no magnet). A pickup
// whose signal sits at its supply voltage (PNP / push-pull) needs a divider
// (10 kΩ from signal to GPIO, 4.7 kΩ from GPIO to GND for a 5 V supply) — see README.
#define DRUM_A_PIN         5      // sensor A signal
#define DRUM_B_PIN         6      // sensor B signal
#define DRUM_PULSES_PER_REV 1     // magnets on the drum (1 = one magnet)
#define DRUM_DEBOUNCE_MS   40     // ignore repeat edges closer than this (a pass lasts ~20–80 ms)
#define DRUM_STOP_MS       20000  // no pulse for this long = drum stopped
// Which order means CHARGING (mixing). 1 = magnet reaches A then B while
// charging; 0 = B then A. Run the drum in charge and read the Serial Monitor:
// if it says "discharge" while charging, flip this.
#define DRUM_CHARGE_A_THEN_B 1

// ── Water flow meter ────────────────────────────────────────────────────────
// Hall-effect pulse flow meter in the water line to the drum (YF-B series brass,
// 3/4" or 1"). Pulses per gallon depends on the meter — calibrate: run exactly
// 5 gallons into a bucket, read "[water] ... pulses" on the Serial Monitor,
// divide by 5. 450 pulses per litre (common for the YF series) = 1703 per gallon.
#define WATER_ENABLED      0      // 0 until the meters are fitted — the code is ready, nothing is counted
#define WATER_PIN          7      // meter signal (open-collector, pulled up to 3V3 by the chip)
#define WATER_PULSES_PER_GAL 1703.0f
#define WATER_MIN_PULSE_US 300    // pulses closer than this are noise (a meter never exceeds ~1 kHz)
#define WATER_IDLE_MS      3000   // no pulse for this long = flow stopped (closes a "fill" in the log)

// ── Concrete temperature probe (off for now) ────────────────────────────────
// Set 1 to read a DS18B20 on ONEWIRE_PIN (needs the OneWire + DallasTemperature
// libraries and a 4.7 kΩ pull-up to 3V3 on the data line).
#define TEMP_ENABLED       0
#define ONEWIRE_PIN        4
#define SAMPLE_SECONDS     15     // how often to read the probe while loaded

// ── Power / status ──────────────────────────────────────────────────────────
#define BATT_ADC_PIN       -1     // battery sense via divider; -1 when powered from the truck
#define BATT_DIVIDER       2.0f   // (R1+R2)/R2 — 2.0 for two equal resistors
#define BATT_EMPTY_V       3.30f  // 0 %
#define BATT_FULL_V        4.20f  // 100 % (single-cell LiPo)
#define STATUS_LED_PIN     8      // on-board LED on the ESP32-C3-DevKitM-1 (XIAO C3 has none: set -1)

// ── Timing ──────────────────────────────────────────────────────────────────
#define POLL_SECONDS       30     // how often to ask dispatch "is this truck loaded?"
#define STATUS_SECONDS     5      // serial "[drum] / [water]" line this often while something moves
#define WIFI_TIMEOUT_SEC   20

// Set to 1 to post one fake load on boot (then delete it) to prove the key,
// Wi-Fi and API work from the bench: it gives you 20 s to pass the magnet over
// the sensors and blow through the meter, and posts what it counted. Leave 0 on the truck.
#define BENCH_TEST         0
