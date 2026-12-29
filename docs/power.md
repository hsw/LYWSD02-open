# Power: what the open firmware does, and the limits

We have measured no current yet, on stock or on ours. Our own energy figures are estimates, marked
[I]. The only measurements are [somebody else's](#measured-by-others), on the same board with another
display and other firmware.

## Compared with the stock firmware

| Nuance | Stock | Open firmware |
|---|---|---|
| sleep mode, RAM retention | extended sleep, all blocks | the same |
| wake-ups while idle | about 123 per minute (1 s tick + 1 s advertising) [I] | about 16 per minute [I] |
| advertising interval | 1000 ms | 5000 ms (100 ms for 10 s after every reset) |
| advertising data | rewritten every second | rewritten once a minute |
| panel on per partial update (WF) | about 2.6 s, fixed wait | about 1.3 s, ends on BUSY |
| SPI flash | never in deep power-down outside SUOTA | deep power-down after every access |
| RTC clock output | left at its power-on state | off |
| UART log | always on | only in `UART_LOG=1` debug builds |
| connection parameters | 30-40 ms | 10-20 ms: **worse, to fix** |
| panel pins between updates | driven | WF, W2, W3: floating inputs, **to fix**; LN, A1: driven |
| sensor and RTC bus pins | parked | floating inputs: **to fix** |

## Measured by others

[lywsd02-dialog-battery-saver](https://github.com/Rain92/lywsd02-dialog-battery-saver) changes the stock
firmware to save power. Its author measured two clocks with a Nordic PPK2 at 3.0 V and 25 °C
([method and error limits](https://github.com/Rain92/lywsd02-dialog-battery-saver/blob/main/TECHNICAL.md#where-the-current-goes)).
Average current in µA, display `LN`:

| | Stock | Battery saver |
|---|--:|--:|
| advertising | 13.4 (every 1 s) | 1.5 (every 10 s, at times 2 s) |
| program and sensor | 6.4 | 0.4 |
| asleep | 6.6 | 3.6 |
| display, every minute | 6.2 | 4.1 |
| full refresh, every half hour | 0.7 | 0.3 |
| **whole clock, measured directly** | **33.3** | **9.8** |

The clock with the display `A1` took 32.9 µA with stock and 8.3 µA with the battery saver.

What this says about our choices:

- One advertising event costs about 13.5 µC, so our interval of 5 s should cost about 2.7 µA [I].
- The flash in deep power-down saves 2.9 µA. We do that.
- The display is the largest part that is left, so switching the panel off as soon as BUSY says that the
  refresh is over, as we do on `WF` and `LN`, matters. If BUSY does not say so in time, a timer ends the
  wait. A panel that is still busy then may ignore the power-off and stay powered until the next update
  ([behaviour.md](behaviour.md), "Refresh wait on BUSY").
- Switching the debug output off made no difference that could be measured.
- Deep sleep of the display controller saved nothing or less than 1 %. The display type is not given.
- A connected client costs about 180 µA.

Put together, our firmware should take **about 11-12 µA** [I]: 3.6 asleep, 2.7 advertising, 0.4 for the
measurement each minute, 4.2 for the display, 0.3-0.9 for the full refreshes. This takes the display
figures from an `LN` clock, while ours has a `WF`, and assumes that the floating pins in the table above
leak nothing. Neither is known.

## Vendor guidance (datasheet 3v4 §3.3/§4.5, DA1458x Known Limitations)

Sources: the DA14585 datasheet rev 3.4 and "DA1458x Known Limitations" (19-Jan-18), both from
Renesas.

**Sleep currents** (datasheet, typical, buck, XTAL32K, `LDO_RET_TRIM = 0x9`):

| Mode | Retained | Wake source | I_BAT |
|---|---|---|---|
| extended sleep, 96 / 64 / 32 KB | RAM, BLE state | BLE timer or GPIO | 4 / 2.9 / 1.8 µA |
| deep sleep, 16 KB / none | that RAM only / nothing | external GPIO interrupt or POR only | 1.2 µA / 0.52 µA |

Startup from extended sleep to software is ≤ 1 ms (buck).

- **Deep sleep is not a periodic sleep.** The BLE timers are reset on entry (SDK `arch_set_deep_sleep`), nothing can
  wake it on time, the wake is a reset (cold boot from flash), and no BLE state survives. The datasheet
  suggests it as a shipping mode. Sleeping for a minute in deep sleep would require three things, none of
  which we have:
  - the BM8563 INT routed to a DA14585 GPIO: it is **not connected** (gary-hobson schematic);
  - a cold boot per minute: an estimated 0.2-0.4 s at 3-5 mA ≈ 1 mC, i.e. ≈ 15-20 µA average, far more
    than the ≈ 3.5 µA saved [I];
  - state kept outside RAM (flash wear).

  It would also make the boot guard count a boot every minute, and the clock would be off the air.
  **Not an option.**
- **Extended sleep can already last a minute or longer.** `CFG_MAX_SLEEP_DURATION_EXTERNAL_WAKEUP_MS`
  is 600 s. The sleep length is set only by the next BLE
  event or kernel timer.
- **Retention stays at all blocks**, so 4 µA is our floor. FULL uses every block. MINIMAL has nothing in
  the third one (16 KB), which costs about 0.55 µA by the table above, but it runs only for the time of
  an installation.
- **The radio dominates, not the sleep floor.** An advertising event on 3 channels costs a few ms at
  ≈ 5 mA, so at 1.5 s that was on the order of 10 µA average, more than the whole 4 µA floor [I]. The
  biggest lever is the advertising interval: ours is 5 s (≈ 2.5–4 µA [I]); a fixed
  interval was chosen over an adaptive scheme. Measure first.

**Known limitations that apply to this board:**

| KLL | Limitation | Here | Action |
|---|---|---|---|
| 95 | Toggling P1_2/P1_3 while XTAL16M runs can corrupt the clock and raise the packet error rate; these pins should only be used for wake-up | **P1_2/P1_3 are the BM8563 I2C bus** (stock and ours). Stock reads the RTC at boot and at :29/:59; ours reads it on every minute update, when a client connects and **every second while connected** | Minimise RTC traffic (derive time from kernel time, resync rarely) and never during a connection event |
| (1-Dec-14) | A GPIO configured as I2C SDA/SCL is automatically open-drain **with an internal 25 kΩ pull-up to VBAT3V** | The pull-up exists only while the pin is muxed as I2C. It doesn't tell whether the board has external pull-ups. Released pins (input, no pull) still float | Don't leave a line muxed as I2C and held low (25 kΩ → ≈ 120 µA); define the idle level when released |
| 104 | GP_ADC_DELAY_EN works only once; it must be cleared and set again before each conversion | SDK `adc_init` writes `GP_ADC_CTRL2_REG = 0` then `DELAY_EN` on every call, and `adc_get_vbat_sample` calls it before each conversion | none, compliant |
| (1-Dec-14) | Above 1.2 V the ADC pad scaler on P0_0..P0_3 reads 20-25 mV low; measure VBAT on the internal channel | We (and stock) use the internal VBAT3V channel | none |
| 101 | P0_0..P0_3 must never exceed VBAT3V or the ADC misreads | P0_0/P0_3 SPI flash, P0_1/P0_2 SHTC3 I2C, supplied from VBAT or P2.1 | none, as long as nothing pulls them above VBAT |
| (1-Dec-14) | A bouncing supply can lock the chip; only a reset pulse or a power cycle releases it. HW workaround: 1 µF between VBAT3V and RESET | Two CR2032 holders. The rollback **battery gesture** (quick power cycles) bounces the supply on purpose. Whether the board has the 1 µF cap is unknown | Accept: a lock is released by the next power cycle, which the gesture does anyway. It is not rare when the supply is gone for only 1-3 s: the battery saver's author saw it 3 times in about 120 with that firmware and once in 44 with stock, the clock then taking 100-140 µA. Asleep, the clock runs on its capacitors for 2-3 s, so the gesture's wait of 10 s matters. Mention it in the gesture instructions (if the clock looks dead, remove the batteries for a few seconds) |
| (1-Dec-14) | RCX can't be the LP clock in boost mode | buck, XTAL32K | n/a |
| 75 | PA/antenna mismatch, −0.7 dB TX | hardware | n/a |
