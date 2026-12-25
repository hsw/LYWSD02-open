/* LYWSD02-open: BLE profiles built into the image and the Device Information strings.
 * The CFG_PRF_* and APP_DIS_* names are the SDK's interface. */
#ifndef LYWSD02_PROFILES_CONFIG_H
#define LYWSD02_PROFILES_CONFIG_H

#define CFG_PRF_DISS        /* Device Information, 0x180A */
#define CFG_PRF_SUOTAR      /* Dialog SUOTA receiver, 0xFEF5, as in the stock firmware */
#define CFG_PRF_CUST1       /* our GATT services, app/user_custs1_def.c */

#define APP_DIS_FEATURES    (DIS_MANUFACTURER_NAME_CHAR_SUP | DIS_MODEL_NB_STR_CHAR_SUP | \
                             DIS_SYSTEM_ID_CHAR_SUP | DIS_SW_REV_STR_CHAR_SUP | \
                             DIS_FIRM_REV_STR_CHAR_SUP | DIS_PNP_ID_CHAR_SUP)

#define DIS_STRLEN(s)                   (sizeof(s) - 1)

#define APP_DIS_MANUFACTURER_NAME       "LYWSD02-open"
#define APP_DIS_MANUFACTURER_NAME_LEN   DIS_STRLEN(APP_DIS_MANUFACTURER_NAME)
#define APP_DIS_MODEL_NB_STR            "DA14585"
#define APP_DIS_MODEL_NB_STR_LEN        DIS_STRLEN(APP_DIS_MODEL_NB_STR)

/* SDK version; ours is only in the image header (no characteristic reports it) */
#define APP_DIS_SW_REV_STR              SDK_VERSION
#define APP_DIS_SW_REV_STR_LEN          DIS_STRLEN(APP_DIS_SW_REV_STR)
#define APP_DIS_FIRM_REV_STR            SDK_VERSION
#define APP_DIS_FIRM_REV_STR_LEN        DIS_STRLEN(APP_DIS_FIRM_REV_STR)

/* Placeholder ids (LSB first), not unique to a device: tell clocks apart by address.
 * PnP: Bluetooth SIG source, company 0x00D2 (Dialog, the chip vendor), product 0x0580,
 * version 0x0100. */
#define APP_DIS_SYSTEM_ID               "\x12\x34\x56\xFF\xFE\x9A\xBC\xDE"
#define APP_DIS_SYSTEM_ID_LEN           (8)
#define APP_DIS_PNP_ID                  "\x01\xD2\x00\x80\x05\x00\x01"
#define APP_DIS_PNP_ID_LEN              (7)

/* Off in APP_DIS_FEATURES, so never readable, but the SDK handler compiles them in. */
#define APP_DIS_SERIAL_NB_STR           "1.0.0.0-LE"
#define APP_DIS_SERIAL_NB_STR_LEN       DIS_STRLEN(APP_DIS_SERIAL_NB_STR)
#define APP_DIS_HARD_REV_STR            "DA14585"
#define APP_DIS_HARD_REV_STR_LEN        DIS_STRLEN(APP_DIS_HARD_REV_STR)
#define APP_DIS_IEEE                    "\xFF\xEE\xDD\xCC\xBB\xAA"
#define APP_DIS_IEEE_LEN                (6)

#endif
