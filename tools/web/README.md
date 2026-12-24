# tools/web: browser page for the clock

`lywsd02.html` is a single self-contained page (no dependencies, no network) that talks to
the clock over Web Bluetooth:

- **Check**: says whether the open firmware fits this clock, by the chip (the Dialog update service
  `0xFEF5`) and the display type (hardware revision `2a27`). For the Telink clock it links to pvvx's
  project. It only reads.
- **Screen**: a vector drawing of the panel, showing what the clock shows. The clock does not send its
  picture; the page builds it from the values it reads, with the firmware's rules and segment lines.
- **Time**: shows the clock's time and timezone next to this computer's, the offset in
  seconds, and syncs the clock (`ebe0ccb7`: UTC + whole-hour timezone), writing at the
  start of a second.
- **Readings**: temperature and humidity (`ebe0ccc1`, notifications), battery (`ebe0ccc4`),
  display units °C/°F (`ebe0ccbe`).
- **Open firmware** (only when the `6e440001` control service is present): running and
  other bank, rollback gesture, survived flag, guard state and the other bank's CRC from
  BOOT_STATUS; battery voltage, last reset, display, image type, firewall refusals,
  recovery mode and (DIAG format 4, not in MINIMAL) the e-ink refresh-wait counters (ended
  by BUSY, by the timer, not armed) from DIAG; `REBOOT` and `ROLLBACK` (with a confirmation).

Time, readings and units use the stock characteristics, so the page works with stock
firmware too; the firmware section stays hidden there.

## Use

Web Bluetooth needs Chrome or Edge (macOS, Windows, Linux, Android; not Safari or
Firefox) and a secure context. Open <https://hsw.github.io/LYWSD02-open/>, or serve the folder on localhost:

```sh
python3 -m http.server 8765 --bind 127.0.0.1 -d tools/web
# open http://localhost:8765/lywsd02.html
```

Press **Connect** and pick `LYWSD02…` in the browser's device list. On macOS the browser
needs the Bluetooth permission (System Settings → Privacy & Security → Bluetooth). Close
other BLE sessions to the clock first (`tools/ble` scripts): it accepts one connection. If the clock
is not in the list, move closer and close the Mi Home app.

Formats: `docs/behaviour.md` (GATT) and `docs/ble-api.md`.
