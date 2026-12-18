#!/bin/sh
# Run from the repository root. Do not combine interpolation operations into
# fused multiply-adds, which can move the final quantization boundary.
set -eu
cc -std=c11 -O3 -Wall -Wextra -Werror -ffp-contract=off -fPIC -shared \
    forecast_fetch/wind_kernels.c -o forecast_fetch/_wind_kernels.so
