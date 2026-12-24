/* SUOTA session guard, pure decisions (no SDK, host-tested in fw/app/test/).
 *
 * suota_guard.c wraps the two SDK SUOTA receiver entry points that the SUOTAR task
 * calls from another translation unit (GNU ld --wrap): app_suotar_read_mem() (every
 * MEM_DEV write) and app_suotar_img_hdlr() (every complete PATCH_DATA block). These
 * functions decide what the wrappers do; the flash firewall (flash_fw_logic.h) still
 * checks every flash operation underneath. */
#ifndef SUOTA_GUARD_LOGIC_H
#define SUOTA_GUARD_LOGIC_H

#include <stdint.h>
#include <stdbool.h>

/* SDK values (app_suotar.h / suotar.h), repeated here for the host tests */
#define SG_MEM_IMG_SPI_FLASH   0x13u
#define SG_MEM_INVAL_DEV       0x14u
#define SG_CMD_REBOOT          0xFDu
#define SG_CMD_IMG_END         0xFEu
#define SG_CMD_SERVICE_EXIT    0xFFu

#define SG_ST_CMP_OK           0x02u
#define SG_ST_EXT_MEM_WRITE_ERR 0x06u
#define SG_ST_INVAL_MEM_TYPE   0x08u
#define SG_ST_APP_ERROR        0x09u
#define SG_ST_INVAL_IMG_BANK   0x11u
#define SG_ST_INVAL_IMG_SIZE   0x13u
#define SG_ST_LOCKED           0x19u    /* SDK 6.0.24 SUOTAR_LOCKED_ERR */
/* ours, outside the SDK range: the CRC check of the banks has not finished in this boot
 * (SG_PRE_NOT_READY); nothing was touched, retry in a few seconds */
#define SG_ST_NOT_READY        0x20u

/* The only SPI pin map the receiver may apply (CLK P0_0, CS P0_3, MOSI P0_6, MISO P0_5):
 * app_suotar_spi_config() reconfigures whatever pins the peer names. */
#define SG_GPIO_MAP_BOARD      0x05060300u

typedef enum {
    SG_PASS = 0,               /* call the SDK function */
    SG_REFUSE,                 /* do not call it: send `status`, invalidate the session */
} sg_action_t;

typedef struct {
    uint8_t action;            /* sg_action_t */
    uint8_t status;            /* SUOTA status to notify on SG_REFUSE */
} sg_verdict_t;

/* Self-OTA preconditions (boot_guard_self_ota_check() return codes) */
enum {
    SG_PRE_OK = 0,
    SG_PRE_OWN_UNKNOWN = 1,    /* our bank is not identified */
    SG_PRE_ROLLED_BACK = 2,    /* the guard rolled back in this boot */
    SG_PRE_OTHER_BAD = 3,      /* the other bank is neither a verified fallback nor free
                                * (bg_other_class() UNKNOWN: AES image, size beyond our
                                * bound, CRC unreadable) */
    SG_PRE_OTHER_CRC = 4,      /* a bank header could not be read */
    SG_PRE_OWN_CRC = 5,        /* the other bank is free but our own bank fails its CRC
                                * check: an upload there could leave nothing bootable */
    SG_PRE_NO_WINDOW = 6,      /* the target bank has no SUOTA window (not sector aligned,
                                * or less than a sector before the next area) */
    SG_PRE_NOT_READY = 7,      /* no CRC result of this boot for a bank whose CRC decides
                                * (background check still running, or the header changed
                                * since): retry once the check has finished */
};

/* MEM_DEV write. mem_dev = the 32-bit value; session_active = our SUOTA session is open
 * (window granted at SUOTAR_START); img_idx/image_len = receiver progress
 * (suota_img_idx, suota_image_len); precond = SG_PRE_* evaluated for a new session.
 *   0x13 (image, SPI flash): refused unless bank (low 16 bits) <= 2 and precond == OK
 *        (status INVAL_IMG_BANK, NOT_READY for SG_PRE_NOT_READY, else APP_ERROR);
 *   0xFE (IMG_END): refused unless a session is active and the whole image arrived
 *        (image_len > 64 and img_idx == image_len);
 *   0xFD (REBOOT), 0xFF (SERVICE_EXIT): passed;
 *   anything else (patch modes, SYSRAM/RETRAM, I2C EEPROM): refused. */
sg_verdict_t sg_mem_dev(uint32_t mem_dev, bool session_active, uint32_t img_idx,
                        uint32_t image_len, uint8_t precond);

/* IMG_END, second condition (checked by the glue after sg_mem_dev() passed): the
 * receiver's mem_base_add must be the start of our SUOTA window, i.e. the first block
 * (image header) was processed into our bank. Returns SG_PASS or SG_REFUSE with SG_ST_APP_ERROR. */
sg_verdict_t sg_img_end_base(uint32_t mem_base_add, uint32_t win_lo, uint32_t win_hi);

/* Secure lock (SDK 6.0.24 SUOTAR_SECURE_LOCK_FEATURE, missing in 6.0.12): after an
 * IMG_END that completed an image, every further MEM_DEV command except REBOOT is
 * refused with SG_ST_LOCKED until the device reboots, so a second session in the same
 * boot cannot erase the bank that was just validated. Checked before sg_mem_dev(). */
sg_verdict_t sg_lock_check(bool locked, uint32_t mem_dev);

/* Whether an IMG_END that sg_mem_dev()/sg_img_end_base() passed locks SUOTA: the SDK then
 * marks the image valid unless the running XOR checksum is non-zero (CRC error). */
bool sg_img_end_locks(uint32_t crc_calc);

/* Largest code_size the bootloader can load (BG_MAX_CODE_SIZE, boot_guard_logic.h:
 * the Xiaomi bootloader runs from SysRAM 0x07FD6000 and loads the code to 0x07FC0000). */
#define SG_MAX_CODE_SIZE       0x16000u

/* First PATCH_DATA block of an image (img_idx == 0, the 64-byte image header first):
 * refused with SG_ST_INVAL_IMG_SIZE if its code_size (bytes 4..7) is 0, above
 * SG_MAX_CODE_SIZE (the bootloader would overwrite itself while loading the image and
 * hang with the watchdog frozen: no fallback) or does not fit the SUOTA window
 * (win_lo + 64 + code_size > win_hi). A block shorter than 64 bytes passes: the SDK
 * refuses it itself (INVAL_IMG_HDR). */
sg_verdict_t sg_first_block(const uint8_t *blk, uint32_t block_len, uint32_t win_lo,
                            uint32_t win_hi);

/* PATCH_DATA block complete. Returns SG_PASS to run the SDK handler; SG_REFUSE when the
 * session is not ours (mem_dev is the image type but no session is open), the GPIO map
 * is not the board's, or the image is already complete and the block is longer than the
 * XOR byte. *xor_only is set when the block holds nothing but the trailing XOR byte
 * (img_idx > 0 and the image is already complete): the wrapper handles that block itself
 * (CRC update + CMP_OK, no flash access). */
sg_verdict_t sg_block(uint8_t mem_dev, bool session_active, uint32_t gpio_map,
                      uint32_t img_idx, uint32_t block_len, uint32_t image_len,
                      bool *xor_only);

#endif
