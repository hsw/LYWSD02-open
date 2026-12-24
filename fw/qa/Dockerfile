# LYWSD02-open QA image: static analysis, sanitizers, fuzzing, model checking.
#
#   docker build -t lywsd02-qa fw/qa
#   docker run --rm -v "$PWD":/work lywsd02-qa make -C /work/fw/qa all
#
# Tools: clang 19 (libFuzzer + ASan/UBSan runtimes, clang-tidy, scan-build),
# cppcheck, gcc 14 (host, coverage), lcov, valgrind, CBMC, AFL++, flawfinder.
# gcc -fanalyzer for the arm-none-eabi target runs in the firmware build image
# (lywsd02-build, arm-none-eabi-gcc 12), see README.md.
# Package versions are pinned; bump them together with the base image digest.
FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0

ARG LLVM_VER=1:19.1.7-3+b1
RUN apt-get update && apt-get install -y --no-install-recommends \
      clang-19=${LLVM_VER} \
      clang-tidy-19=${LLVM_VER} \
      clang-tools-19=${LLVM_VER} \
      libclang-rt-19-dev=${LLVM_VER} \
      llvm-19=${LLVM_VER} \
      cppcheck=2.17.1-2 \
      gcc=4:14.2.0-1 \
      libc6-dev \
      make=4.4.1-2 \
      python3=3.13.5-1 \
      libnewlib-dev=4.5.0.20241231-1 \
      flawfinder=2.0.19-1.1 \
      valgrind=1:3.24.0-3 \
      lcov=2.3.1-1 \
      cbmc=6.6.0-4 \
      afl++=4.21c-5 \
 && rm -rf /var/lib/apt/lists/* \
 && for t in clang clang++ clang-tidy scan-build llvm-cov llvm-profdata llvm-symbolizer; do \
      ln -sf /usr/bin/$t-19 /usr/local/bin/$t; done
ENV QA_IN_DOCKER=1
WORKDIR /work
