// Minimal SWD bridge: M5Stack ATOM Lite -> ARM Cortex-M (here: DA14585 in the Xiaomi LYWSD02).
//
// Bit-banged SWD (ARM ADIv5, SW-DP + AHB-AP) on the Grove port, driven by line-based ASCII
// commands over the USB serial port (115200 8N1). Several commands may share one line,
// separated by ';' — the replies come back on one line, separated by ';' as well.
//
//   I                 line reset + JTAG-to-SWD + read DPIDR, power up the debug domain
//   R32 addr          read a 32-bit word           -> hex value
//   R16 addr          read a 16-bit halfword       -> hex value
//   W32 addr value    write a 32-bit word          -> OK
//   W16 addr value    write a 16-bit halfword      -> OK
//   P clk dio         choose the GPIOs (default clk 32, dio 26: the ATOM Lite Grove pins)
//   D us              half-period delay in microseconds (default 2)
// Numbers are hex (0x optional). Errors: "E<n>" (1 no ACK/protocol, 2 WAIT timeout,
// 4 FAULT, 8 parity) — the bridge then clears sticky errors so the next command can run.
//
// Electrical: SWCLK and SWDIO only, plus GND. Never connect the Grove 5 V wire to the target.
#include <Arduino.h>

static int PIN_CLK = 32;
static int PIN_DIO = 26;
static uint32_t HALF_US = 2;

static void drive_clk();
static void release_pins();

static inline void clk_lo() { digitalWrite(PIN_CLK, LOW); }
static inline void clk_hi() { digitalWrite(PIN_CLK, HIGH); }
static inline void dly() { delayMicroseconds(HALF_US); }

static void dio_out() {
    pinMode(PIN_DIO, OUTPUT);
    gpio_set_drive_capability((gpio_num_t)PIN_DIO, GPIO_DRIVE_CAP_0);   // weakest: limits current on a wrong pad
}
static void dio_in() { pinMode(PIN_DIO, INPUT_PULLUP); }

// CMSIS-DAP style: data changes while SWCLK is low, the target samples on the rising edge.
static void write_bit(uint32_t b) {
    digitalWrite(PIN_DIO, b ? HIGH : LOW);
    clk_lo(); dly();
    clk_hi(); dly();
}
static uint32_t read_bit() {
    clk_lo(); dly();
    uint32_t b = digitalRead(PIN_DIO) ? 1u : 0u;
    clk_hi(); dly();
    return b;
}
static void turnaround() { clk_lo(); dly(); clk_hi(); dly(); }

static void write_bits(uint32_t v, int n) { for (int i = 0; i < n; i++) write_bit((v >> i) & 1u); }
static uint32_t read_bits(int n) {
    uint32_t v = 0;
    for (int i = 0; i < n; i++) v |= read_bit() << i;
    return v;
}

static void line_reset() {
    dio_out();
    for (int i = 0; i < 56; i++) write_bit(1);
}
static void idle(int n) { dio_out(); for (int i = 0; i < n; i++) write_bit(0); }

enum { ACK_OK = 1, ACK_WAIT = 2, ACK_FAULT = 4 };

// One SWD transfer. ap: 0 = DP, 1 = AP. a: register address bits [3:2] (0,4,8,C).
// Returns 0 on success, else E-code.
static int xfer_once(int ap, int rnw, uint32_t a, uint32_t *data) {
    uint32_t a23 = (a >> 2) & 3u;
    uint32_t par = (ap + rnw + (a23 & 1) + (a23 >> 1)) & 1u;
    uint32_t req = 1u | (ap << 1) | (rnw << 2) | (a23 << 3) | (par << 5) | (0u << 6) | (1u << 7);
    dio_out();
    write_bits(req, 8);
    dio_in();
    turnaround();
    uint32_t ack = read_bits(3);
    if (ack == ACK_OK) {
        if (rnw) {
            uint32_t v = read_bits(32);
            uint32_t p = read_bit();
            turnaround();
            dio_out();
            if ((uint32_t)(__builtin_popcount(v) & 1) != p) { idle(8); return 8; }
            *data = v;
        } else {
            turnaround();
            dio_out();
            write_bits(*data, 32);
            write_bit(__builtin_popcount(*data) & 1);
        }
        idle(8);
        return 0;
    }
    // WAIT / FAULT / no answer: the target does not drive data; skip a turnaround
    turnaround();
    dio_out();
    idle(8);
    if (ack == ACK_WAIT) return 2;
    if (ack == ACK_FAULT) return 4;
    return 1;
}

static int xfer(int ap, int rnw, uint32_t a, uint32_t *data) {
    for (int tries = 0; tries < 200; tries++) {
        int rc = xfer_once(ap, rnw, a, data);
        if (rc != 2) return rc;
    }
    return 2;
}

static void clear_errors() {
    uint32_t abort = 0x1Eu;              // STKCMPCLR | STKERRCLR | WDERRCLR | ORUNERRCLR
    xfer_once(0, 0, 0x0, &abort);
}

static uint32_t csw_cache = 0xFFFFFFFFu;

static int set_csw(uint32_t size) {      // size: 1 = halfword, 2 = word
    uint32_t csw = 0x23000000u | size;   // DbgSwEnable, HPROT data/priv, no auto-increment
    if (csw == csw_cache) return 0;
    int rc = xfer(1, 0, 0x0, &csw);
    if (rc == 0) csw_cache = csw;
    return rc;
}

static void reacquire() {                  // pins were released (SWCLK pulled low by the target)
    digitalWrite(PIN_DIO, LOW);            // DIO low first: the SWCLK rising edge is then an idle bit,
    dio_out();                             // never a spurious start bit
    digitalWrite(PIN_CLK, HIGH);
    drive_clk();
    // hand-held wires pick up stray SWCLK edges while released: resynchronise the DP every time
    line_reset();
    idle(2);
    uint32_t id;
    xfer_once(0, 1, 0x0, &id);             // DPIDR read is required after a line reset
    clear_errors();
    csw_cache = 0xFFFFFFFFu;
    idle(2);
}

static int mem_read(uint32_t addr, int size, uint32_t *out) {
    reacquire();
    int rc = set_csw(size == 16 ? 1 : 2);
    if (rc) return rc;
    uint32_t tar = addr;
    if ((rc = xfer(1, 0, 0x4, &tar))) return rc;
    uint32_t dummy;
    if ((rc = xfer(1, 1, 0xC, &dummy))) return rc;      // posted read
    uint32_t v;
    if ((rc = xfer(0, 1, 0xC, &v))) return rc;          // DP RDBUFF
    if (size == 16) v = (v >> ((addr & 2u) * 8)) & 0xFFFFu;
    *out = v;
    return 0;
}

static int mem_write(uint32_t addr, int size, uint32_t val) {
    reacquire();
    int rc = set_csw(size == 16 ? 1 : 2);
    if (rc) return rc;
    uint32_t tar = addr;
    if ((rc = xfer(1, 0, 0x4, &tar))) return rc;
    uint32_t d = (size == 16) ? ((val & 0xFFFFu) << ((addr & 2u) * 8)) : val;
    if ((rc = xfer(1, 0, 0xC, &d))) return rc;
    uint32_t v;
    return xfer(0, 1, 0xC, &v);                          // RDBUFF: wait until the write completed
}

static void release_pins() {               // hi-Z between commands
    pinMode(PIN_CLK, INPUT);
    pinMode(PIN_DIO, INPUT);
}

static void drive_clk() {
    pinMode(PIN_CLK, OUTPUT);
    gpio_set_drive_capability((gpio_num_t)PIN_CLK, GPIO_DRIVE_CAP_0);
}

static int swd_init(uint32_t *dpidr) {
    drive_clk();
    clk_hi();
    csw_cache = 0xFFFFFFFFu;
    line_reset();
    write_bits(0xE79Eu, 16);             // JTAG-to-SWD
    line_reset();
    idle(4);
    int rc = xfer(0, 1, 0x0, dpidr);     // DPIDR
    if (rc) return rc;
    clear_errors();
    uint32_t sel = 0;
    if ((rc = xfer(0, 0, 0x8, &sel))) return rc;        // SELECT: AP 0, bank 0
    uint32_t ctrl = 0x50000000u;                         // CSYSPWRUPREQ | CDBGPWRUPREQ
    if ((rc = xfer(0, 0, 0x4, &ctrl))) return rc;
    for (int i = 0; i < 100; i++) {
        uint32_t st;
        if ((rc = xfer(0, 1, 0x4, &st))) return rc;
        if ((st & 0xA0000000u) == 0xA0000000u) return 0;
        delay(1);
    }
    return 1;
}

static uint32_t hex(const String &s) { return (uint32_t)strtoul(s.c_str(), nullptr, 16); }

static String run_one(String c) {
    c.trim();
    if (c.length() == 0) return "";
    int sp1 = c.indexOf(' ');
    String op = sp1 < 0 ? c : c.substring(0, sp1);
    String rest = sp1 < 0 ? "" : c.substring(sp1 + 1);
    rest.trim();
    int sp2 = rest.indexOf(' ');
    String a1 = sp2 < 0 ? rest : rest.substring(0, sp2);
    String a2 = sp2 < 0 ? "" : rest.substring(sp2 + 1);
    op.toUpperCase();
    char buf[24];
    int rc;
    uint32_t v;
    if (op == "I") {
        rc = swd_init(&v);
        if (rc) { clear_errors(); return "E" + String(rc); }
        snprintf(buf, sizeof buf, "%08lx", (unsigned long)v);
        return buf;
    }
    if (op == "R32" || op == "R16") {
        rc = mem_read(hex(a1), op == "R16" ? 16 : 32, &v);
        if (rc) { clear_errors(); return "E" + String(rc); }
        snprintf(buf, sizeof buf, op == "R16" ? "%04lx" : "%08lx", (unsigned long)v);
        return buf;
    }
    if (op == "W32" || op == "W16") {
        rc = mem_write(hex(a1), op == "W16" ? 16 : 32, hex(a2));
        if (rc) { clear_errors(); return "E" + String(rc); }
        return "OK";
    }
    if (op == "P") {
        PIN_CLK = (int)strtol(a1.c_str(), nullptr, 10);
        PIN_DIO = (int)strtol(a2.c_str(), nullptr, 10);
        return "OK";
    }
    if (op == "M") {                       // measure a pad: mV with no pull, pull-up, pull-down
        int pin = (int)strtol(a1.c_str(), nullptr, 10);
        int mv[3];
        const int modes[3] = {INPUT, INPUT_PULLUP, INPUT_PULLDOWN};
        for (int i = 0; i < 3; i++) {
            pinMode(pin, modes[i]);
            delay(20);
            long acc = 0;
            for (int k = 0; k < 16; k++) acc += analogReadMilliVolts(pin);
            mv[i] = (int)(acc / 16);
        }
        pinMode(pin, INPUT);
        snprintf(buf, sizeof buf, "%d,%d,%d", mv[0], mv[1], mv[2]);
        return buf;
    }
    if (op == "U") {                       // listen as a UART receiver: U pin seconds [baud]
        int pin = (int)strtol(a1.c_str(), nullptr, 10);
        int sp = a2.indexOf(' ');
        uint32_t secs = (uint32_t)strtoul((sp < 0 ? a2 : a2.substring(0, sp)).c_str(), nullptr, 10);
        uint32_t baud = sp < 0 ? 115200u : (uint32_t)strtoul(a2.substring(sp + 1).c_str(), nullptr, 10);
        Serial2.begin(baud, SERIAL_8N1, pin, -1);
        String got;
        uint32_t t0 = millis();
        while (millis() - t0 < secs * 1000u && got.length() < 6000) {
            while (Serial2.available()) {
                int c = Serial2.read();
                if (c == '\n') got += "|";
                else if (c == '\r') continue;
                else if (c >= 32 && c < 127 && c != ';') got += (char)c;
                else { char h[6]; snprintf(h, sizeof h, "\\x%02x", c); got += h; }
            }
            delay(1);
        }
        Serial2.end();
        pinMode(pin, INPUT);
        return "U:" + got;
    }
    if (op == "A") {                       // catch a wake window: A seconds -> attach, halt, freeze WDOG
        uint32_t ms = (uint32_t)strtoul(a1.c_str(), nullptr, 10) * 1000u;
        uint32_t t0 = millis(), tries = 0;
        while (millis() - t0 < ms) {
            tries++;
            if (swd_init(&v) != 0) { clear_errors(); continue; }
            if (mem_write(0xE000EDF0u, 32, 0xA05F0003u) != 0) continue;   // DHCSR: debug + halt
            mem_write(0x50003300u, 16, 0x0008u);                         // SET_FREEZE_REG: WDOG
            uint32_t st = 0;
            if (mem_read(0xE000EDF0u, 32, &st) != 0 || !(st & (1u << 17))) continue;
            snprintf(buf, sizeof buf, "%08lx", (unsigned long)v);
            return String(buf) + " t" + String(tries);
        }
        return "E9 t" + String(tries);
    }
    if (op == "D") { HALF_US = (uint32_t)strtoul(a1.c_str(), nullptr, 10); return "OK"; }
    return "E?";
}

void setup() {
    Serial.begin(115200);
    release_pins();
    Serial.println("swd-bridge ready");
}

void loop() {
    static String line;
    while (Serial.available()) {
        char ch = (char)Serial.read();
        if (ch == '\r') continue;
        if (ch != '\n') { if (line.length() < 4096) line += ch; continue; }
        String out;
        int start = 0;
        while (start <= (int)line.length()) {
            int semi = line.indexOf(';', start);
            if (semi < 0) semi = line.length();
            String r = run_one(line.substring(start, semi));
            if (out.length()) out += ';';
            out += r;
            start = semi + 1;
        }
        release_pins();
        Serial.println(out);
        line = "";
    }
}
