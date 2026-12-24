/* Shared helpers for the libFuzzer / AFL++ / standalone harnesses. */
#ifndef QA_FUZZ_COMMON_H
#define QA_FUZZ_COMMON_H

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* An invariant violation is a crash: libFuzzer/AFL++ save the input as a reproducer. */
#define QA_CHECK(cond, ...)                                                     \
    do {                                                                        \
        if (!(cond)) {                                                          \
            fprintf(stderr, "INVARIANT %s:%d: %s: ", __FILE__, __LINE__, #cond); \
            fprintf(stderr, __VA_ARGS__);                                       \
            fprintf(stderr, "\n");                                              \
            abort();                                                            \
        }                                                                       \
    } while (0)

/* Byte reader: missing input reads as 0, so every prefix is a valid input. */
typedef struct {
    const uint8_t *p;
    size_t n;
} qa_rd_t;

static inline uint8_t qa_u8(qa_rd_t *r)
{
    if (r->n == 0)
        return 0;
    r->n--;
    return *r->p++;
}

static inline uint16_t qa_u16(qa_rd_t *r)
{
    uint16_t v = qa_u8(r);
    return (uint16_t)(v | ((uint16_t)qa_u8(r) << 8));
}

static inline uint32_t qa_u32(qa_rd_t *r)
{
    uint32_t v = qa_u16(r);
    return v | ((uint32_t)qa_u16(r) << 16);
}

static inline bool qa_bool(qa_rd_t *r) { return (qa_u8(r) & 1u) != 0; }

static inline void qa_bytes(qa_rd_t *r, uint8_t *out, size_t n)
{
    size_t i;
    for (i = 0; i < n; i++)
        out[i] = qa_u8(r);
}

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size);

#endif
