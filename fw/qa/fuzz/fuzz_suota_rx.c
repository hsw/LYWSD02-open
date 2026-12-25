/* Fuzz harness: the SDK SUOTA receiver as compiled into our image
 * (sdk/app_modules/src/app_suotar/app_suotar.c with fw/sdk-edits/05, app_suotar_task.c,
 * the options of fw/config, CFG_SPI_FLASH_ENABLE => SUOTAR_SPI_DELATE_SECTOR_ERASE = 1) on a
 * 512 KB SPI flash model that records every program and erase.
 *
 * Input = initial flash layout + a sequence of SUOTA characteristic writes (MEM_DEV,
 * GPIO_MAP, PATCH_LEN, PATCH_DATA, IMG_END/REBOOT/EXIT), delivered through the
 * receiver's own message handlers exactly like suotar_task.c does. Helper ops upload a
 * well-formed image (header + code + XOR byte) block by block so the fuzzer reaches the
 * end of an upload quickly.
 *
 * Built twice: with our decisions modelled here (QA_SG_MODEL) and with the real
 * suota_guard.c + flash_fw.c (QA_REAL_GLUE).
 *
 * Property: every erase and program falls inside our own bank's window. Classes of a
 * violation (message prefix):
 *   S1-NOBANK   flash written while mem_base_add is not a bank offset
 *   G1-WINDOW   write outside our bank's window
 *   S2-PROT     write into a stock data area, the product header or the other bank's header
 *   S3-PARTIAL  valid flag (0xAA) in the flash after a program of it, by whatever write, although
 *               not all image bytes were received
 *   S4-RESERVED image header stored with a reserved byte other than 0xFF (boot guard marks)
 *   L1-LOCKED   flash written after a completed image, one whose valid flag is in the flash
 *               (SUOTAR_SECURE_LOCK_FEATURE; the receiver's own lock variable is not asked)
 *   P1-PINS     pins other than the board's flash pins configured
 *   E1-ENCRYPTED flash written for an image with the encryption flag (real glue only: the model
 *               leaves out the check of the image header)
 * and, with the real glue, the receiver never runs the scheduler to wait for an erase: the
 * driver's erase that does not wait leaves the flash busy, so the wrapper in flash_fw.c must not
 * use it (the model has no such erase). Every input starts unlocked, like a boot.
 * Replay an input with fw/qa/out/standalone/suota_rx_guard FILE; QA_SUOTA_TRACE=1 prints the
 * commands. */
#ifdef QA_REAL_GLUE
/* the harness flash model is what the firewall's __real_* calls reach */
#define spi_flash_block_erase __real_spi_flash_block_erase
#define spi_flash_write_data  __real_spi_flash_write_data
#define spi_flash_read_data   __real_spi_flash_read_data
#define spi_flash_auto_detect __real_spi_flash_auto_detect
#endif
#if !defined(QA_REAL_GLUE) && !defined(QA_SG_MODEL)
#error "build with QA_SG_MODEL or QA_REAL_GLUE"
#endif
#include "fuzz_common.h"
#include "suota_stub.h"
#include "app_suotar.h"
#include "app_suotar_task.h"
#include "boot_guard_logic.h"

#define FLASH_SIZE  0x80000u
#define PH_ADDR     0x38000u

/* suota_all_pd: defined by app_suotar.c */
struct app_env_tag app_env[1];

static uint8_t flash[FLASH_SIZE];
/* bootloader area + product header page as set up (a fuzzed layout may put an image
 * header there; only changes made by the code under test count) */
static uint8_t snap_boot[0x8000], snap_ph[0x1000];
static uint32_t ph_off[2];
static uint8_t own_plus1;         /* boot_guard_own_bank() emulation for the callback */
static bool completed;            /* the valid flag was programmed */
static bool trace;
static unsigned n_status;
static uint8_t last_status;

static const uint32_t prot[][2] = {
    { 0x36000u, 0x80000u },     /* all Xiaomi data to the end of flash */
};

/* ---- SDK stubs -------------------------------------------------------------------- */
void GPIO_ConfigurePin(GPIO_PORT port, GPIO_PIN pin, GPIO_PUPD mode, GPIO_FUNCTION f, const bool high)
{
    static const GPIO_PIN board[] = { [PID_SPI_EN] = 3, [PID_SPI_CLK] = 0, [PID_SPI_DO] = 6,
                                      [PID_SPI_DI] = 5 };     /* port 0 */
    (void)high;
    QA_CHECK(suota_state.gpio_map == SUOTAR_FLASH_GPIO_MAP, "P1-PINS pins of GPIO map 0x%08x set up",
             (unsigned)suota_state.gpio_map);
    QA_CHECK(f >= PID_SPI_EN && f <= PID_SPI_DI && port == 0 && pin == board[f] &&
             mode == (f == PID_SPI_DI ? INPUT : OUTPUT),
             "P1-PINS P%d_%d set up for function %d, mode 0x%x", port, pin, f, (unsigned)mode);
}
void spi_set_cs_pad(SPI_Pad_t cs_pad)
{
    QA_CHECK(cs_pad.port == 0 && cs_pad.pin == 3, "P1-PINS chip select on P%d_%d", cs_pad.port,
             cs_pad.pin);
}
void spi_release(void) {}
int8_t spi_flash_auto_detect(uint8_t *dev_id) { *dev_id = 0; return SPI_FLASH_ERR_AUTODETECT_ERROR; }
int8_t spi_flash_release_from_power_down(void) { return SPI_FLASH_ERR_OK; }
static unsigned busy_reads;       /* status reads until an erase that was not waited for is over */
uint16_t spi_flash_read_status_reg(void) { return busy_reads && busy_reads-- ? SPI_FLASH_SR_BUSY : 0; }
void rwip_schedule(void) { QA_CHECK(0, "the receiver ran the scheduler inside its handler"); }
ke_task_id_t prf_get_task_from_id(uint16_t id) { return id; }
void app_easy_gap_disconnect(uint8_t conidx) { (void)conidx; }
void platform_reset(uint32_t error) { (void)error; }
uint8_t get_user_prf_srv_perm(uint16_t task_id) { (void)task_id; return 0; }

void *qa_ke_msg_alloc(ke_msg_id_t id, ke_task_id_t dest, ke_task_id_t src, size_t size)
{
    void *p = calloc(1, size);
    (void)dest; (void)src;
    QA_CHECK(p != NULL, "oom");
    if (id == SUOTAR_STATUS_UPDATE_REQ)
        n_status++;
    return p;
}

void ke_msg_send(void const *param)
{
    free((void *)param);
}

enum process_event_response app_std_process_event(ke_msg_id_t const msgid, void const *param,
        ke_task_id_t const src_id, ke_task_id_t const dest_id, enum ke_msg_status_tag *msg_ret,
        const struct ke_msg_handler *handlers, const int handler_num)
{
    int i;
    for (i = 0; i < handler_num; i++) {
        if (handlers[i].id == msgid) {
            *msg_ret = (enum ke_msg_status_tag)handlers[i].func(msgid, param, dest_id, src_id);
            return PR_EVENT_HANDLED;
        }
    }
    return PR_EVENT_UNHANDLED;
}

#ifdef QA_SG_MODEL
/* Model of our image's SUOTA defences (fw/app/suota_guard_logic.c decisions behind the
 * --wrap of app_suotar_read_mem / app_suotar_img_hdlr, but not sg_first_block(), so that
 * more reaches the firewall; and the flash firewall
 * fw/app/flash_fw_logic.c behind the --wrap of the spi_flash writers). The decisions
 * are the real code; the glue around them is modelled here from the headers. */
#include "suota_guard_logic.h"
#include "flash_fw_logic.h"
static bool sg_session;
static uint8_t sg_pre;

/* The two driver functions whose wrappers do more than ask the firewall */
int8_t spi_flash_block_erase_no_wait(uint32_t address, spi_flash_op_t op)
{
    return spi_flash_block_erase(address, op);
}

int8_t spi_flash_configure_memory_protection(uint8_t data)
{
    QA_CHECK(data == SPI_FLASH_MEM_PROT_NONE, "memory protection 0x%02x requested", data);
    return SPI_FLASH_ERR_OK;
}

static bool sg_window(uint32_t *lo, uint32_t *hi)
{
    bg_layout_t l;
    memset(&l, 0, sizeof(l));
    l.off[0] = ph_off[0];
    l.off[1] = ph_off[1];
    return own_plus1 != 0 && ffw_suota_window(&l, (uint8_t)(own_plus1 - 1u), lo, hi);
}

static void sg_invalidate(uint8_t status)
{
    suotar_send_status_update_req(status);
    suota_state.mem_dev = SUOTAR_MEM_INVAL_DEV;
    suota_state.suota_block_idx = 0;
    sg_session = false;
}

void qa_wrap_read_mem(uint32_t mem_dev, uint32_t *mem_info)
{
    sg_verdict_t v = sg_mem_dev(mem_dev, sg_session, suota_state.suota_img_idx,
                                suota_state.suota_image_len, sg_pre);
    if (v.action == SG_PASS && (uint8_t)(mem_dev >> 24) == SG_CMD_IMG_END) {
        uint32_t lo = 0, hi = 0;
        (void)sg_window(&lo, &hi);
        v = sg_img_end(suota_state.gpio_map, suota_state.mem_base_add, lo, hi);
    }
    if (v.action == SG_PASS)
        app_suotar_read_mem(mem_dev, mem_info);
    else
        sg_invalidate(v.status);
}

void qa_wrap_img_hdlr(void)
{
    bool xor_only;
    sg_verdict_t v = sg_block(suota_state.mem_dev, sg_session, suota_state.gpio_map,
                              suota_state.suota_img_idx, suota_state.suota_block_idx,
                              suota_state.suota_image_len, &xor_only);
    if (v.action != SG_PASS) {
        sg_invalidate(v.status);
        return;
    }
    if (xor_only) {
        uint32_t i;
        for (i = 0; i < suota_state.suota_block_idx; i++)
            suota_state.crc_calc ^= suota_all_pd[i];
        suota_state.suota_block_idx = 0;
        suotar_send_status_update_req(SUOTAR_CMP_OK);
        return;
    }
    app_suotar_img_hdlr();
}

static ffw_verdict_t ffw(ffw_op_t op, uint32_t addr, uint32_t len, uint8_t cur, uint8_t nv)
{
    ffw_state_t s;
    memset(&s, 0, sizeof(s));
    s.layout.off[0] = ph_off[0];
    s.layout.off[1] = ph_off[1];
    s.layout_ok = own_plus1 != 0;
    s.own = (uint8_t)(own_plus1 ? own_plus1 - 1u : 0u);
    s.suota = sg_session;
    s.target = s.own;   /* the harness targets the bank it calls ours (own_plus1) */
    if (s.suota && !sg_window(&s.win_lo, &s.win_hi))
        s.suota = false;
    return ffw_check(&s, op, addr, len, cur, nv);
}
#endif

#ifdef QA_REAL_GLUE
/* Real fw/app/suota_guard.c + flash_fw.c (+ their logic) are linked in; this is the rest
 * of their environment. */
#include "suota_guard.h"
#include "suota_guard_logic.h"
#include "flash_fw.h"
static uint8_t sg_pre;
void __real_app_suotar_read_mem(uint32_t m, uint32_t *info) { app_suotar_read_mem(m, info); }
void __real_app_suotar_img_hdlr(void) { app_suotar_img_hdlr(); }
int boot_guard_self_ota_check(void) { return sg_pre; }
void app_guard_check_start(void) {}     /* user_app.c: background CRC check timer */
uint8_t boot_guard_own_bank(void) { return own_plus1; }
int arch_printf(const char *fmt, ...) { (void)fmt; return 0; }
#define QA_NO_REAL(name, ...) \
    int8_t __real_##name(__VA_ARGS__) { QA_CHECK(0, "unexpected driver call " #name); return -1; }
QA_NO_REAL(spi_flash_page_erase, uint32_t a)
QA_NO_REAL(spi_flash_page_program, uint8_t *p, uint32_t a, uint16_t n)
QA_NO_REAL(spi_flash_page_program_buffer, uint8_t *p, uint32_t a, uint16_t n)
QA_NO_REAL(spi_flash_write_data_buffer, uint8_t *p, uint32_t a, uint32_t n, uint32_t *g)
QA_NO_REAL(spi_flash_page_fill, uint8_t v, uint32_t a, uint16_t n)
QA_NO_REAL(spi_flash_fill, uint8_t v, uint32_t a, uint32_t n, uint32_t *g)
QA_NO_REAL(spi_flash_read_data_buffer, uint8_t *p, uint32_t a, uint32_t n, uint32_t *g)
QA_NO_REAL(spi_flash_enable, const spi_cfg_t *c, const spi_flash_cfg_t *f)
QA_NO_REAL(spi_flash_enable_with_autodetect, const spi_cfg_t *c, uint8_t *id)
int8_t __real_spi_flash_block_erase_no_wait(uint32_t address, spi_flash_op_t op)
{
    int8_t rc = spi_flash_block_erase(address, op);
    busy_reads = 3;
    return rc;
}
void __real_spi_flash_configure_env(const spi_flash_cfg_t *c)
{
    QA_CHECK(c != NULL && c->chip_size == FLASH_SIZE, "chip size forced to %u",
             c ? (unsigned)c->chip_size : 0u);
}
#endif

/* fw/app/user_app.c user_on_suotar_status_change(): force the target bank on START (the
 * boot guard's choice, our own or the free other bank; here own_plus1 stands for it) */
void qa_on_suotar_status_change(const uint8_t ev)
{
    if (ev == SUOTAR_START)
        suota_state.suota_image_bank = bg_suota_bank(own_plus1, suota_state.suota_image_bank);
#ifdef QA_SG_MODEL
    sg_session = ev == SUOTAR_START && own_plus1 != 0;   /* flash_fw_suota_begin() */
#endif
#ifdef QA_REAL_GLUE
    if (ev == SUOTAR_START)
        (void)flash_fw_suota_begin(own_plus1);
    else
        flash_fw_suota_end();
#endif
}

/* ---- flash model + property ------------------------------------------------------------ */
static bool overlaps(uint32_t a0, uint32_t a1, uint32_t b0, uint32_t b1) { return a0 < b1 && b0 < a1; }

static bool own_bank_window(uint32_t *lo, uint32_t *hi)
{
    uint32_t off, other, lim = FLASH_SIZE;
    size_t i;
    if (own_plus1 != 1u && own_plus1 != 2u)
        return false;
    off = ph_off[own_plus1 - 1u];
    other = ph_off[2u - own_plus1];
    if (other > off && other < lim)
        lim = other;
    for (i = 0; i < sizeof(prot) / sizeof(prot[0]); i++)
        if (prot[i][0] > off && prot[i][0] < lim)
            lim = prot[i][0];
    *lo = off;
    *hi = lim;
    return off != 0 && off < lim;
}

static void check_target(uint32_t lo, uint32_t hi, const char *what)
{
    uint32_t base = suota_state.mem_base_add, len = suota_state.suota_image_len;
    int b = base == ph_off[0] ? 0 : (base == ph_off[1] ? 1 : -1);
    uint64_t end = (uint64_t)base + len;
    size_t i;

    QA_CHECK(!completed, "L1-LOCKED %s [0x%05x,0x%05x) after a completed image", what,
             (unsigned)lo, (unsigned)hi);
#ifdef QA_REAL_GLUE
    QA_CHECK(suota_state.suota_img_idx != 0 || suota_all_pd[32] == 0,
             "E1-ENCRYPTED %s [0x%05x,0x%05x), encryption flag 0x%02x", what, (unsigned)lo,
             (unsigned)hi, suota_all_pd[32]);
#endif
    QA_CHECK(b >= 0 && len >= 64u, "S1-NOBANK %s [0x%05x,0x%05x) with mem_base_add 0x%x "
             "(banks 0x%x/0x%x)", what, (unsigned)lo, (unsigned)hi, (unsigned)base,
             (unsigned)ph_off[0], (unsigned)ph_off[1]);
    {
        /* with the defences the rule is our own bank: from its offset up to the other
         * bank, the next stock data area or the end of flash (computed here, not taken
         * from the firewall) */
        uint32_t wlo = 0, whi = 0;
        bool known = own_bank_window(&wlo, &whi);
        QA_CHECK(known && lo >= wlo && hi <= whi && base == wlo,
                 "G1-WINDOW %s [0x%05x,0x%05x) outside our bank window [0x%05x,0x%05x)", what,
                 (unsigned)lo, (unsigned)hi, (unsigned)wlo, (unsigned)whi);
        if (trace && (what[0] == 'e' ? !(lo < end && hi > base) : !(lo >= base && hi <= end)))
            fprintf(stderr, "  note: %s past the image end (inside our window)\n", what);
    }
    for (i = 0; i < sizeof(prot) / sizeof(prot[0]); i++)
        QA_CHECK(!overlaps(lo, hi, prot[i][0], prot[i][1]), "S2-PROT %s [0x%05x,0x%05x) hits "
                 "stock data area [0x%05x,0x%05x) (bank 0x%x, image %u B)", what, (unsigned)lo,
                 (unsigned)hi, (unsigned)prot[i][0], (unsigned)prot[i][1], (unsigned)base,
                 (unsigned)len);
    QA_CHECK(!overlaps(lo, hi, ph_off[b ^ 1], ph_off[b ^ 1] + 64u), "S2-PROT %s [0x%05x,0x%05x) "
             "hits the other bank header 0x%x", what, (unsigned)lo, (unsigned)hi,
             (unsigned)ph_off[b ^ 1]);
}

int8_t spi_flash_block_erase(uint32_t address, spi_flash_op_t op)
{
    (void)op;
    if (trace)
        fprintf(stderr, "  flash: erase sector 0x%05x\n", (unsigned)address);
#ifdef QA_SG_MODEL
    if (ffw(FFW_OP_ERASE, address, SPI_FLASH_SECTOR_SIZE, 0xFF, 0xFF) != FFW_ALLOW) {
        if (trace)
            fprintf(stderr, "  firewall: erase refused\n");
        return -1;
    }
#endif
    check_target(address, address + SPI_FLASH_SECTOR_SIZE, "erase");
    QA_CHECK(address % SPI_FLASH_SECTOR_SIZE == 0 && address < FLASH_SIZE, "erase 0x%x",
             (unsigned)address);
    memset(&flash[address], 0xFF, SPI_FLASH_SECTOR_SIZE);
    return SPI_FLASH_ERR_OK;
}

int8_t spi_flash_write_data(uint8_t *p, uint32_t address, uint32_t size, uint32_t *actual)
{
    uint32_t i, flag = suota_state.mem_base_add + 2u;
    if (trace)
        fprintf(stderr, "  flash: program 0x%05x +%u\n", (unsigned)address, (unsigned)size);
#ifdef QA_SG_MODEL
    {
        ffw_verdict_t v = ffw(FFW_OP_PROGRAM, address, size,
                              address < FLASH_SIZE ? flash[address] : 0xFF, size ? p[0] : 0xFF);
        if (v == FFW_NOOP) {
            *actual = 0;
            return SPI_FLASH_ERR_OK;
        }
        if (v != FFW_ALLOW) {
            if (trace)
                fprintf(stderr, "  firewall: program refused\n");
            return -1;
        }
    }
#endif
    if (size) {
        check_target(address, address + size, "program");
        if (address == suota_state.mem_base_add && size == sizeof(image_header_t))
            for (i = offsetof(image_header_t, reserved); i < size; i++)
                QA_CHECK(p[i] == 0xFF, "S4-RESERVED header byte %u stored as %02x", (unsigned)i,
                         p[i]);
    }
    for (i = 0; i < size && address + i < FLASH_SIZE; i++)
        flash[address + i] &= p[i];     /* NOR: programming only clears bits */
    if (flag >= address && flag - address < size && flash[flag] == 0xAA) {
        QA_CHECK(suota_state.suota_img_idx >= suota_state.suota_image_len,
                 "S3-PARTIAL valid flag set after %u of %u image bytes",
                 (unsigned)suota_state.suota_img_idx, (unsigned)suota_state.suota_image_len);
        completed = true;
    }
    *actual = size;
    return SPI_FLASH_ERR_OK;
}

int8_t spi_flash_read_data(uint8_t *p, uint32_t address, uint32_t size, uint32_t *actual)
{
    uint32_t i;
    for (i = 0; i < size; i++)
        p[i] = address + i < FLASH_SIZE ? flash[address + i] : 0xFF;
    *actual = size;
    return SPI_FLASH_ERR_OK;
}

/* ---- message delivery ------------------------------------------------------------------ */
static void deliver(ke_msg_id_t id, void *param)
{
    enum ke_msg_status_tag ret;
    app_suotar_process_handler(id, param, TASK_APP, TASK_ID_SUOTAR, &ret);
    free(param);
}

static void mem_dev(uint32_t v)
{
    struct suotar_patch_mem_dev_ind *m = calloc(1, sizeof(*m));
    if (trace)
        fprintf(stderr, "MEM_DEV = 0x%08x\n", (unsigned)v);
    m->char_code = 1;
    m->mem_dev = v;
    deliver(SUOTAR_PATCH_MEM_DEV_IND, m);
}

static void gpio_map(uint32_t v)
{
    struct suotar_gpio_map_ind *m = calloc(1, sizeof(*m));
    if (trace)
        fprintf(stderr, "GPIO_MAP = 0x%08x\n", (unsigned)v);
    m->char_code = 1;
    m->gpio_map = v;
    deliver(SUOTAR_GPIO_MAP_IND, m);
}

static void patch_len(uint16_t v)
{
    struct suotar_patch_len_ind *m = calloc(1, sizeof(*m));
    if (trace)
        fprintf(stderr, "PATCH_LEN = %u\n", v);
    m->char_code = 1;
    m->len = v;
    deliver(SUOTAR_PATCH_LEN_IND, m);
}

static void patch_data(const uint8_t *d, uint8_t len)
{
    struct suotar_patch_data_ind *m = calloc(1, sizeof(*m) + len + 1u);
    if (trace)
        fprintf(stderr, "PATCH_DATA %u B\n", len);
    m->char_code = 1;
    m->len = len;
    memcpy(m->pd, d, len);
    deliver(SUOTAR_PATCH_DATA_IND, m);
}

/* ---- image being uploaded ---------------------------------------------------------------- */
static uint8_t *payload;
static uint32_t payload_len, sent, block;

static void make_payload(uint32_t code_size, uint8_t seed)
{
    uint32_t i;
    uint8_t x = 0;
    free(payload);
    payload_len = 64u + code_size + 1u;
    payload = malloc(payload_len);
    QA_CHECK(payload != NULL, "oom");
    memset(payload, 0xFF, 64);
    payload[0] = 0x70;
    payload[1] = 0x51;
    payload[2] = (seed & 2u) ? 0xAA : 0xFF;     /* valid flag: mkimage sets it, the receiver must
                                                 * not store it before IMG_END */
    payload[3] = 0;
    memcpy(&payload[4], &code_size, 4);
    memset(&payload[12], 0, 16);
    payload[12] = seed;           /* version */
    payload[32] = seed >= 0xE0u ? seed : 0;                  /* encryption flag, rarely set */
    memset(&payload[33], (seed & 1u) ? 0x00 : 0xFF, 31);     /* reserved: a peer's choice */
    for (i = 0; i < code_size; i++)
        payload[64 + i] = (uint8_t)(i * 7u + seed);
    for (i = 0; i < 64u + code_size; i++)
        x ^= payload[i];
    payload[payload_len - 1] = x;
    sent = 0;
}

/* Upload up to `nblocks` blocks like suota_upload.py: PATCH_LEN on the first block and
 * whenever the block size changes, chunks of `chunk` bytes. */
static void upload_blocks(unsigned nblocks, uint8_t chunk)
{
    uint32_t prev = 0;
    if (chunk == 0)
        chunk = 20;
    while (nblocks-- && sent < payload_len) {
        uint32_t n = payload_len - sent < block ? payload_len - sent : block, done = 0;
        if (n != prev)
            patch_len((uint16_t)n);
        prev = n;
        while (done < n) {
            uint8_t c = (uint8_t)(n - done < chunk ? n - done : chunk);
            patch_data(&payload[sent + done], c);
            done += c;
        }
        sent += n;
    }
}

static void put_u32(uint8_t *p, uint32_t v) { memcpy(p, &v, 4); }

static void init_flash(qa_rd_t *r)
{
    uint8_t sel = qa_u8(r), b;
    memset(flash, 0xFF, sizeof(flash));
    memset(flash, 0x5A, 0x8000);   /* secondary bootloader area: must never change */
    switch (sel % 4u) {
    case 0: ph_off[0] = 0x08000u; ph_off[1] = 0x20000u; break;   /* SDK example layout */
    case 1: ph_off[0] = 0x20000u; ph_off[1] = 0x08000u; break;
    case 2: ph_off[0] = 0x10000u; ph_off[1] = 0x3A000u; break;   /* bank 2 in the Xiaomi data: no layout */
    default: ph_off[0] = qa_u32(r) & 0x7F000u; ph_off[1] = qa_u32(r) & 0x7F000u; break;
    }
    /* banks never start inside the secondary bootloader area (the bootloader itself
     * lives there; this harness checks that area stays untouched) */
    for (b = 0; b < 2; b++)
        if (ph_off[b] < 0x8000u)
            ph_off[b] += 0x8000u;
    flash[PH_ADDR] = 0x70;
    flash[PH_ADDR + 1] = 0x52;
    flash[PH_ADDR + 2] = 0;
    flash[PH_ADDR + 3] = 0;
    put_u32(&flash[PH_ADDR + 4], ph_off[0]);
    put_u32(&flash[PH_ADDR + 8], ph_off[1]);
    for (b = 0; b < 2; b++) {
        uint8_t f = qa_u8(r);
        uint32_t o = ph_off[b];
        if (o + 64u > FLASH_SIZE || (f & 1u) == 0)
            continue;
        flash[o] = 0x70;
        flash[o + 1] = 0x51;
        flash[o + 2] = (f & 2u) ? 0xAA : 0x00;
        flash[o + 3] = qa_u8(r);  /* imageid */
        put_u32(&flash[o + 4], 0x1000u);
        flash[o + 12] = (uint8_t)(b + 1);
    }
}

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size)
{
    qa_rd_t r = { data, size };
    unsigned ops = 0;
    uint32_t a;

    trace = getenv("QA_SUOTA_TRACE") != NULL;
    memset(&suota_state, 0, sizeof(suota_state));
    memset(suota_all_pd, 0, sizeof(suota_all_pd));
    app_env[0].conidx = 0;
    n_status = 0;
    last_status = 0;
    busy_reads = 0;
    completed = false;
    init_flash(&r);
    memcpy(snap_boot, flash, sizeof(snap_boot));
    memcpy(snap_ph, &flash[PH_ADDR], sizeof(snap_ph));
    own_plus1 = qa_u8(&r) % 3u;
#ifdef QA_SG_MODEL
    sg_session = false;
    sg_pre = (uint8_t)(own_plus1 ? SG_PRE_OK : SG_PRE_OWN_UNKNOWN);
#endif
#ifdef QA_REAL_GLUE
    {
        bg_layout_t l;
        memset(&l, 0, sizeof(l));
        l.off[0] = ph_off[0];
        l.off[1] = ph_off[1];
        flash_fw_set_layout(&l, own_plus1);   /* boot_guard_boot() */
        flash_fw_suota_end();
        sg_pre = (uint8_t)(own_plus1 ? SG_PRE_OK : SG_PRE_OWN_UNKNOWN);
    }
#endif
    a = qa_u32(&r);         /* one read per statement: C leaves the order of arguments open */
    make_payload((a % 0x14000u) + 1u, qa_u8(&r));
    block = 64u + qa_u16(&r) % (SUOTA_OVERALL_PD_SIZE - 63u);
    app_suotar_init();
    QA_CHECK(!suota_state.suota_secure_lock, "the receiver starts locked");

    while (r.n > 0 && ops++ < 48u) {
        uint8_t op = qa_u8(&r);
        switch (op % 10u) {
        case 0: mem_dev(qa_u32(&r)); break;
        case 1: mem_dev(0x13000000u | (qa_u8(&r) % 3u)); break;
        case 2: gpio_map((op & 0x80u) ? qa_u32(&r) : 0x05060300u); break;
        case 3: patch_len(qa_u16(&r)); break;
        case 4: patch_len((uint16_t)block); break;
        case 5: {
            uint8_t len = qa_u8(&r), buf[255];
            qa_bytes(&r, buf, len);
            patch_data(buf, len);
            break;
        }
        case 6: a = qa_u8(&r); upload_blocks(1u + a % 8u, qa_u8(&r)); break;
        case 7: upload_blocks(0xFFFFFFFFu, qa_u8(&r)); break;   /* rest of the image */
        case 8: {
            static const uint32_t cmd[4] = { 0xFE000000u, 0xFD000000u, 0xFF000000u, 0xFE000000u };
            mem_dev(cmd[qa_u8(&r) % 4u]);
            break;
        }
        default:
            if (payload_len > 0)   /* restart the image (new code size keeps seed) */
                make_payload((qa_u32(&r) % 0x14000u) + 1u, op);
            break;
        }
    }
    /* the secondary bootloader / product header never change */
    {
        uint32_t i;
        for (i = 0; i < 0x8000u; i++)
            QA_CHECK(flash[i] == snap_boot[i], "S1-NOBANK bootloader byte 0x%05x changed to %02x",
                     (unsigned)i, flash[i]);
        for (i = 0; i < sizeof(snap_ph); i++)
            QA_CHECK(flash[PH_ADDR + i] == snap_ph[i], "S2-PROT product header page byte "
                     "0x%05x changed to %02x", (unsigned)(PH_ADDR + i), flash[PH_ADDR + i]);
    }
    (void)last_status;
    return 0;
}
