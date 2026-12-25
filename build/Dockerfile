# LYWSD02 open firmware — GCC build environment (DA14585, Cortex-M0). The packages are not pinned: a
# later build of this image can have another compiler and make other firmware files.
FROM debian:trixie-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
      gcc-arm-none-eabi binutils-arm-none-eabi libnewlib-arm-none-eabi \
      make cmake python3 build-essential git ca-certificates \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /work
