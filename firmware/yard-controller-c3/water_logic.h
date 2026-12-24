// Decides the four outputs. No Arduino dependencies, so it can be tested on a PC.
// Pump rule: the above-ground suction or the below-ground return must be open. While the pump
// runs, a valve is only allowed to close after the other one has had time to open.
#pragma once
#include <stdint.h>

struct Outputs { bool pump = false, agSuction = false, bgReturn = true, fillLock = false; };  // power-up / safe state

class WaterLogic {
 public:
  uint32_t linkLostMs   = 10UL * 60 * 1000;  // no server this long = back to the safe state
  uint32_t pumpMinOffMs = 30UL * 1000;       // rest between pump starts
  uint32_t valveLeadMs  = 3000;              // a valve counts as open this long after it is told to open
  const char *note = "starting";
  Outputs out;

  Outputs update(const Outputs &want, bool haveCommand, uint32_t linkAgeMs, uint32_t now) {
    Outputs w;   // safe state
    note = "";
    if (!haveCommand) note = "waiting for server";
    else if (linkAgeMs > linkLostMs) note = "server lost, safe state";
    else w = want;

    bool agReady = out.agSuction && now - agOpenAt >= valveLeadMs;
    bool bgReady = out.bgReturn && now - bgOpenAt >= valveLeadMs;
    bool pump = w.pump;
    if (pump && !w.agSuction && !w.bgReturn) { pump = false; note = "both valves closed"; }
    else if (pump && out.pump) {   // running: hold the old valve open until the new one is
      if (!w.bgReturn && out.bgReturn && !agReady) { w.bgReturn = true; note = "opening suction first"; }
      if (!w.agSuction && out.agSuction && !bgReady) { w.agSuction = true; note = "opening return first"; }
    } else if (pump) {
      if (!(agReady && w.agSuction) && !(bgReady && w.bgReturn)) { pump = false; note = "opening valve"; }
      else if (now - pumpOffAt < pumpMinOffMs) { pump = false; note = "pump resting"; }
    }
    if (!pump && out.pump) pumpOffAt = now;
    if (w.agSuction && !out.agSuction) agOpenAt = now;
    if (w.bgReturn && !out.bgReturn) bgOpenAt = now;

    out = w;
    out.pump = pump;
    return out;
  }

 private:
  uint32_t pumpOffAt = 0, agOpenAt = 0, bgOpenAt = 0;   // 0 = boot, so the pump also rests after power-up
};
