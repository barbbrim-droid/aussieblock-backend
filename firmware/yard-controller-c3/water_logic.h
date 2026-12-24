// Decides the four outputs. No Arduino dependencies, so it can be tested on a PC.
#pragma once
#include <stdint.h>

struct Outputs { bool pump = false, agSuction = false, bgReturn = true, fillLock = false; };  // power-up / safe state

class WaterLogic {
 public:
  uint32_t linkLostMs   = 10UL * 60 * 1000;  // no server this long = back to the safe state
  uint32_t pumpMinOffMs = 30UL * 1000;       // rest between pump starts
  uint32_t valveLeadMs  = 3000;              // return valve must be open this long before the pump starts
  const char *note = "starting";
  Outputs out;

  Outputs update(const Outputs &want, bool haveCommand, uint32_t linkAgeMs, uint32_t now) {
    Outputs w;   // safe state
    note = "";
    if (!haveCommand) note = "waiting for server";
    else if (linkAgeMs > linkLostMs) note = "server lost, safe state";
    else w = want;

    if (w.bgReturn && !out.bgReturn) returnOpenAt = now;
    bool pump = w.pump;
    if (pump && !w.bgReturn) { pump = false; note = "return valve closed"; }
    else if (pump && !out.pump && now - returnOpenAt < valveLeadMs) { pump = false; note = "opening return valve"; }
    else if (pump && !out.pump && now - pumpOffAt < pumpMinOffMs) { pump = false; note = "pump resting"; }
    if (!pump && out.pump) pumpOffAt = now;

    out = w;
    out.pump = pump;
    return out;
  }

 private:
  uint32_t pumpOffAt = 0, returnOpenAt = 0;   // 0 = boot, so the pump also rests after power-up
};
