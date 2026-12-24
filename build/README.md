# Build environment (Docker, arm-none-eabi-gcc)

Open-source build for the LYWSD02 DA14585 firmware. Keil ARMCC is Windows-only and license-gated
(>32 KB), so we use **GNU arm-none-eabi-gcc** in Docker. This is viable because the Dialog SDK
ships `da14585_symbols.lds` (a GNU linker script with the ROM BLE-stack symbols) and the vendor
`da14585_586.lib` is a plain `ar` archive that GNU ld can consume. The SDK is not in the image: see
`tools/setup_sdk.sh`.

```
# build the toolchain image (once)
docker build -t lywsd02-build build/

# use it (repo mounted at /work)
docker run --rm -v "$PWD":/work lywsd02-build arm-none-eabi-gcc --version
docker run --rm -v "$PWD":/work lywsd02-build make -j -C /work/fw
```
