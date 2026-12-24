/* LYWSD02-open: which SDK application modules handle their own kernel messages
 * (0 = the SDK module does, 1 = left out). The names are the SDK's interface. */
#ifndef LYWSD02_MODULES_CONFIG_H
#define LYWSD02_MODULES_CONFIG_H

/* used */
#define EXCLUDE_DLG_GAP     (0)
#define EXCLUDE_DLG_TIMER   (0)
#define EXCLUDE_DLG_DISS    (0)
#define EXCLUDE_DLG_SUOTAR  (0)
#define EXCLUDE_DLG_CUSTS1  (0)

/* The e-ink BUSY wake (app_main.c) posts app_easy_wakeup(); its message reaches the
 * callback only through this module. The recovery image has no display. */
#if APP_MINIMAL
#define EXCLUDE_DLG_MSG     (1)
#else
#define EXCLUDE_DLG_MSG     (0)
#endif

/* not used */
#define EXCLUDE_DLG_SEC     (1)
#define EXCLUDE_DLG_PROXR   (1)
#define EXCLUDE_DLG_BASS    (1)
#define EXCLUDE_DLG_FINDL   (1)
#define EXCLUDE_DLG_FINDT   (1)
#define EXCLUDE_DLG_CUSTS2  (1)

#endif
