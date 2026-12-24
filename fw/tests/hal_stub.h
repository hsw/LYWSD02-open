#ifndef HAL_STUB_H
#define HAL_STUB_H
#include <stdint.h>
#include <stdbool.h>

/* SHTC3 emulation */
struct sim_shtc3 {
    bool awake;
    uint16_t raw_t, raw_rh, id;
    bool bad_crc;          /* corrupt T CRC */
    int busy_reads;        /* NACK this many reads after a measurement command */
    bool nack_all;         /* every transaction NACKs */
    bool nack_meas;        /* the normal-mode measure command 0x7866 NACKs */
    uint16_t last_cmd, pending;
    uint16_t cmds[32]; int ncmds;
    int reads;
};
/* BM8563 emulation */
struct sim_rtc {
    uint8_t reg[16];
    uint8_t ptr;
    int burst_time_writes;  /* writes of exactly 7 time regs starting at 2 */
    int writes;
};
extern struct sim_shtc3 shtc3_sim;
extern struct sim_rtc rtc_sim;
extern uint32_t stub_delay_us_total;
void stub_reset(void);
uint8_t stub_crc8(const uint8_t *d, int n);  /* independent reference CRC */
#endif
