// UltraTemp RS-485 frames and thermostat rules. No Arduino dependencies, so it can be tested on a PC.
// Frame layout follows the reverse-engineering notes in nodejs-poolController (not published by Pentair).
#pragma once
#include <stdint.h>
#include <stddef.h>

enum HeaterMode : uint8_t { MODE_OFF = 0, MODE_HEAT = 1, MODE_COOL = 2 };

static const uint8_t CONTROLLER_ADDR = 16;
static const size_t  FRAME_LEN = 21;   // 3 preamble + 6 header + 10 payload + 2 checksum

// menuAddress is the INTELL ADDRESS set on the heater keypad (1-16)
inline uint8_t busAddress(uint8_t menuAddress) { return 111 + menuAddress; }

inline void buildCommand(uint8_t *f, uint8_t menuAddress, HeaterMode m) {
  const uint8_t head[11] = {255, 0, 255, 165, 0, busAddress(menuAddress), CONTROLLER_ADDR, 114, 10, 144, (uint8_t)m};
  for (size_t i = 0; i < FRAME_LEN; i++) f[i] = i < 11 ? head[i] : 0;
  uint16_t sum = 0;
  for (size_t i = 3; i < 19; i++) sum += f[i];
  f[19] = sum >> 8;
  f[20] = sum & 0xFF;
}

// Feed bytes one at a time. Returns true when a valid reply from our heater has arrived.
class ReplyParser {
 public:
  explicit ReplyParser(uint8_t menuAddress) : addr(busAddress(menuAddress)) {}
  HeaterMode reported = MODE_OFF;
  bool feed(uint8_t b) {
    for (size_t i = 0; i < FRAME_LEN - 1; i++) w[i] = w[i + 1];
    w[FRAME_LEN - 1] = b;
    if (w[0] != 255 || w[1] != 0 || w[2] != 255 || w[3] != 165) return false;
    if (w[5] != CONTROLLER_ADDR || w[6] != addr || w[7] != 115 || w[8] != 10) return false;
    uint16_t sum = 0;
    for (size_t i = 3; i < 19; i++) sum += w[i];
    if (w[19] != (sum >> 8) || w[20] != (sum & 0xFF)) return false;
    if (w[11] > 2) return false;
    reported = (HeaterMode)w[11];
    return true;
  }
 private:
  uint8_t addr;
  uint8_t w[FRAME_LEN] = {0};
};

struct Rules {
  float    maxHeatF  = 104.0f;             // hard cap, whatever the dashboard asks for
  float    minCoolF  = 45.0f;
  float    deadbandF = 2.0f;
  uint32_t maxTempAgeMs = 10UL * 60 * 1000; // no fresh water temp for this long = off
  uint32_t minOffMs     = 5UL * 60 * 1000;  // compressor rest between runs
};

struct Request { HeaterMode mode = MODE_OFF; float targetF = 0; float waterF = 0; uint32_t waterAgeMs = 0xFFFFFFFF; };

// Decides what to tell the heater right now. The heater's own setpoint is ignored in RS-485 mode,
// so this is the thermostat.
class Thermostat {
 public:
  Rules rules;
  const char *reason = "starting";
  HeaterMode out = MODE_OFF;

  HeaterMode update(const Request &r, uint32_t nowMs) {
    HeaterMode want = MODE_OFF;
    if (r.mode == MODE_OFF) reason = "turned off";
    else if (r.waterAgeMs > rules.maxTempAgeMs) reason = "no fresh water temp";
    else if (!(r.waterF > 25.0f && r.waterF < 150.0f)) reason = "bad water temp";
    else if (r.mode == MODE_HEAT) {
      float t = r.targetF < rules.maxHeatF ? r.targetF : rules.maxHeatF;
      if (r.waterF >= t) reason = "at target";
      else if (out == MODE_HEAT || r.waterF <= t - rules.deadbandF) { want = MODE_HEAT; reason = "heating"; }
      else reason = "at target";
    } else {
      float t = r.targetF > rules.minCoolF ? r.targetF : rules.minCoolF;
      if (r.waterF <= t) reason = "at target";
      else if (out == MODE_COOL || r.waterF >= t + rules.deadbandF) { want = MODE_COOL; reason = "cooling"; }
      else reason = "at target";
    }
    // Rest the compressor after any stop, after power-up, and when swapping heat/cool.
    if (want != MODE_OFF && out == MODE_OFF && nowMs - offSinceMs < rules.minOffMs) { want = MODE_OFF; reason = "compressor rest"; }
    if (want != MODE_OFF && out != MODE_OFF && want != out) { want = MODE_OFF; reason = "compressor rest"; }
    if (want == MODE_OFF && out != MODE_OFF) offSinceMs = nowMs;
    out = want;
    return out;
  }
 private:
  uint32_t offSinceMs = 0;
};
