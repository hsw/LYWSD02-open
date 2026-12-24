# LYWSD02 open firmware — reproducible GCC build environment (DA14585, Cortex-M0)
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
      gcc-arm-none-eabi binutils-arm-none-eabi libnewlib-arm-none-eabi \
      make cmake python3 build-essential git ca-certificates \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /work
