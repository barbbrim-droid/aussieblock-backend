# Mixer sensor box — ESP32-C3

Firmware for the box that rides on a mixer and reports each load's drum
revolutions, rotation direction and RPM (and, once the meters are fitted, water)
to the dispatch app (`/api/mixer/load`). One board per truck. The office sees it
on the truck's Mixer screen; water goes onto the ticket as on-site water.

The concrete temperature probe from fw 1.0 is still supported but switched off
(`TEMP_ENABLED 0`).

## Parts
- ESP32-C3 board (ESP32-C3-DevKitM-1 or Seeed XIAO ESP32C3), USB-C cable
- **2 × 3-wire magnetic pickups** (Hall-effect proximity switches: supply, ground, signal)
- **1 target** for the pickups on the drum. A pickup that only senses a magnet
  needs a bolt-on neodymium pot magnet (the kind with a countersunk hole, 20–30 mm).
  A gear-tooth style pickup (it has its own magnet inside and senses steel)
  takes a steel target instead: a 1/2" bolt head or a 1" square of 1/4" plate.
- Power: the truck's 12 V through a 5 V buck converter into the board's USB or
  5V pin. The pickups run off the board's 5V pin.
- Later, for water: a pulse flow meter in the water line (YF-B series brass,
  3/4" or 1", or an equivalent with a pulse output). Leave `WATER_ENABLED 0` until then.

## Wiring

Pickups (both the same):

| Pickup wire | Goes to |
|---|---|
| Supply (usually red or brown) | 5V |
| Ground (usually black or blue) | GND |
| Signal A (usually white, yellow or black) | GPIO 5 (`DRUM_A_PIN`) |
| Signal B | GPIO 6 (`DRUM_B_PIN`) |

The chip pulls the signal pins up to 3.3 V on its own, so an **NPN / open-collector**
pickup goes straight in. Check which type you have before wiring the signal to
the board: power the pickup, hold the meter from signal to ground with no target
near it.

- Reads **0 V or floats** (nothing) → open-collector. Wire signal straight to the GPIO.
- Reads **the supply voltage** (5 V) → PNP or push-pull. Add a divider so the GPIO
  never sees more than 3.3 V: 10 kΩ from signal to the GPIO pin, 4.7 kΩ from the
  GPIO pin to GND. (For a pickup you must run at 12 V: 27 kΩ and 10 kΩ.)

If the pickup's datasheet says 3.3 V is within its supply range, you can power
it from 3V3 instead and skip the divider either way.

Water meter (later): red → 5V, black → GND, signal (yellow) → GPIO 7
(`WATER_PIN`). The YF-series output is open-collector, so it needs no divider.

## Mounting the drum pickups
1. Pick a spot on the frame or pedestal where the drum shell passes within reach
   and nothing else moves: beside the drum rollers, or on the charge-hopper frame.
2. Fix the target to the drum shell so it passes the pickups once per turn:
   drill and tap, or weld a tab for it. Gap between target and pickup face
   **5–10 mm** for a magnet, **1–3 mm** for a steel target (gear-tooth pickup).
3. Mount pickup **A**, then pickup **B** about **4–8 inches** further along the
   drum's direction of travel, same gap. The spacing must be well under half a
   turn (it is: a drum is around 20 feet around). That spacing is how the
   direction is read: the target reaches A then B going one way, B then A the
   other.
4. Run the cables inside split loom along the frame to the box.

## Flashing (Arduino IDE)
1. Arduino IDE 2.x → File → Preferences → Additional boards manager URLs, add
   `https://espressif.github.io/arduino-esp32/package_esp32_index.json`
2. Tools → Board → Boards Manager → install **esp32 by Espressif Systems** (3.x).
   No libraries are needed for the drum and water counters.
3. Open `mixer-esp32c3.ino`. Edit `config.h`: `TRUCK_LABEL` (exactly as on the
   board, e.g. `RTS 4111`), Wi-Fi, and `DEVICE_KEY` (the `MIXER_DEVICE_KEY` set on
   Render — the office has it).
4. Tools → Board → **ESP32C3 Dev Module**; **USB CDC On Boot: Enabled**;
   Tools → Port → the board's COM/tty port. If no port shows, hold **BOOT**, tap
   **RESET**, release BOOT (download mode), then try again.
5. Sketch → Upload. Open Serial Monitor at 115200.

## Bench check before it goes on the truck
1. With the pickups wired and the board on USB, open the Serial Monitor. Pass the
   magnet (or the steel target) over pickup A, then B. You should see a `[drum]`
   line within a few seconds: `charge  N rpm  revs since boot 1`. Pass it A→B a
   few more times: the revs climb and it stays `charge`. Now pass it B→A: it
   flips to `discharge`. If nothing prints, swap which wire is signal, or add the
   divider as described above. If only one pickup ever counts, revs still climb
   but the direction never changes — check the other pickup's wiring.
2. Set `BENCH_TEST 1`, upload, and watch: it counts for 20 s while you pass the
   target over the pickups, posts a fake load with what you produced, prints
   `[post] 200`, then deletes it. Set `BENCH_TEST 0` and upload again.
   (`401` means the device key is wrong; `-1` means it can't reach the API.)

## On the truck: setting the direction
Run the drum in **charge** (mixing) with the box powered and the Serial Monitor
open (laptop on the USB cable, or just watch the first load on the Mixer screen).
If it reports `discharge` while the drum is charging, flip
`DRUM_CHARGE_A_THEN_B` in `config.h` (1 ↔ 0) and upload again. Do this once per
truck; swapping the A and B wires does the same thing.

## How it behaves on the truck
- Counts the drum all the time, with or without Wi-Fi. Polls dispatch every
  30 s; while the truck's order or load is **Loading at yard / En route / On
  site**, the turns are totalled for that load, split charge / discharge, with
  the RPM from the time between passes (max and average).
- When dispatch moves the truck past On site (returning / complete), it posts
  one summary. If the post fails (no signal at the site) it's kept in flash and
  retried, including after a power cycle. The LED is on while a load is active.
- Reboots, Wi-Fi drops and clock resyncs are handled on their own.
- Turns made outside a load (washing out at the yard, say) show on the serial
  log but are not posted.

## Water meter, when it arrives
Fit the meter in the line between the water tank and the drum so every gallon
that goes in passes through it, signal to GPIO 7, and set `WATER_ENABLED 1`.
Calibrate once: run exactly 5 gallons into a bucket, read the pulse count from
the `[water] fill done` line, divide by 5, and put that in `WATER_PULSES_PER_GAL`.
Water run while a load is active is totalled onto that load's post as `gallons`;
each separate fill is logged with its gallons and duration.

## Settings that matter
`config.h` — truck label, Wi-Fi, API base + device key, pins, direction
setting, pulses per revolution/gallon, timings. Change only `TRUCK_LABEL` (and
`DRUM_CHARGE_A_THEN_B` if that truck's pickups ended up the other way round)
when flashing a second board for another truck.
