# Hardware

The Dialog variant of the LYWSD02 (`miaomiaoce.sensor_ht.t1`), PCB silk `BJMMCBSLP24PCB 2018.12`,
label `HW: F2 / EINK: WF`. Read from one unit with stock 1.1.2_0097 unless noted.

![Component side of the board](images/pcb-front.jpg)

The code on the sticker is covered: it holds the unit's address. The back of the board, with the test
pads numbered, is in [`debug-access.md`](debug-access.md).

## Chips

| Ref | Part | Role | How it was identified |
|---|---|---|---|
| U5 | Dialog/Renesas [**DA14585**](https://www.renesas.com/en/products/da14585), QFN40, revision A | Cortex-M0 16 MHz, 96 KB RAM, BLE 5.0 | marking, chip ID registers |
| U2 | Sensirion **SHTC3**, I²C `0x70` | temperature and humidity | package, a [public teardown](https://habr.com/ru/post/452558/), it answers the SHTC3 commands |
| U3 | **BM8563**, I²C `0x51` (PCF8563-compatible), 32.768 kHz crystal | clock | marking |
| U4 | Fudan SPI NOR, JEDEC `A1 28 13`, **4 Mbit** | firmware and settings | JEDEC ID; FM25W04 is a guess |
| – | segment e-ink panel type `WF`, FPC marking `DEP0192 R…` | display, 136 lines | other clocks have other types: [`eink-controller.md`](eink-controller.md) §1 |

The chip has no internal flash. The boot ROM loads a bootloader from U4, which copies the application
to RAM. The OTP of our unit is blank, so nothing is locked and SWD works.

## Pins

| Pin | Function |
|---|---|
| P0_0, P0_3, P0_5, P0_6 | SPI flash CLK, CS, MISO, MOSI (SUOTA `GPIO_MAP` = `0x05060300`, sent as `00 03 06 05`) |
| P0_1, P0_2 | sensor I²C SCL, SDA |
| P1_2, P1_3 | RTC I²C SCL, SDA (the same I²C block, re-muxed) |
| P2_1 | driven high before a measurement; may be the sensor supply, but a published schematic puts the sensor on the battery rail |
| P1_0, P2_2, P2_3, P2_4 | e-ink CS, RST, data, clock (panel type A1 uses these pins and P1_1 in other roles: [`eink-controller.md`](eink-controller.md) §8) |
| P1_1 | e-ink strap or enable, held high |
| P0_7 | e-ink BUSY (low while refreshing) |
| P0_4 | UART2 TX, debug log |
| P2_0 | boot strap, never touch |
| P1_4, P1_5 | SWCLK, SWDIO, on pads: [`debug-access.md`](debug-access.md) |

The BM8563 INT and CLKOUT pins are not connected (published schematic), and no external I²C
pull-ups are fitted on the RTC bus: R3 and R4 next to U3 are empty.

## Power

Two CR2032 cells (B1, B2) are joined through diodes and feed everything. A third, smaller cell (B3)
inside the case feeds only the RTC: with both CR2032 out, the radio stops and the clock keeps the time.
So pulling the CR2032 cells is a full power-on reset of the chip.

## Flash layout

| Range | Content |
|---|---|
| `0x00000–0x018AF` | Xiaomi's build of the Dialog secondary bootloader |
| `0x04000–0x1EFFF` | bank 1: 64-byte image header (`70 51`) and code |
| `0x1F000–0x35FFF` | bank 2 |
| `0x36000–0x37FFF` | Mi Home binding data |
| `0x38000` | product header (`70 52`) with both bank offsets. **A damaged header hangs the bootloader for good** |
| `0x38400` | hardware record: board revision, display type, serial number |
| `0x49000`, `0x4A000` | stock settings, bond list |
| `0x4B000` | 13-byte factory record |
| `0x4C000–0x5EFFF` | stock history, one 16-byte record per hour |

The SDK's default layout puts the banks elsewhere (`0x8000`, `0x20000`). The firmware reads the offsets
from the product header and accepts either. How a bank is chosen: [`behaviour.md`](behaviour.md),
"Secondary bootloader".

An image is `70 51`, valid flag `AA`, image id, code size, CRC32, version, timestamp, then the code.
The bootloader checks the CRC. There is **no signature**.

## Datasheets

[DA14585](https://www.renesas.com/en/products/da14585) ·
[SHTC3](https://sensirion.com/products/catalog/SHTC3) ·
[PCF8563, compatible with the BM8563](https://www.nxp.com/products/PCF8563) ·
pvvx's photos of a second unit: <https://pvvx.github.io/LYWSD02/>
