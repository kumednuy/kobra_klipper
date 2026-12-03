#!/usr/bin/env bash
# Накладає патч дисплея на ~/klipper (запускати на хості принтера).
# Ідемпотентний: повторний запуск нічого не дублює.
set -euo pipefail
K=${KLIPPER_DIR:-$HOME/klipper}
HERE=$(cd "$(dirname "$0")" && pwd)
G=$'\e[32m'; Y=$'\e[33m'; N=$'\e[0m'

cp "$HERE/firmware/tftlcd.c" "$K/src/tftlcd.c"
cp "$HERE/firmware/hc32f460_spi.c" "$K/src/hc32f460/spi.c"

# HC32F460: дозволити SPI (апаратний SPI2 — firmware/hc32f460_spi.c)
grep -q "select HAVE_GPIO_SPI" "$K/src/hc32f460/Kconfig" || \
  sed -i '0,/select HAVE_GPIO$/s//select HAVE_GPIO\n    select HAVE_GPIO_SPI/' "$K/src/hc32f460/Kconfig"

# апаратний SPI2 (+ драйвер DDL); стару версію рядка замінюємо
sed -i '/hc32f460\/spi.c/d' "$K/src/hc32f460/Makefile"
echo 'src-$(CONFIG_WANT_SPI) += hc32f460/spi.c ../lib/hc32f460/driver/src/hc32f460_spi.c' >> "$K/src/hc32f460/Makefile"

grep -q "tftlcd.c" "$K/src/Makefile" || \
  sed -i 's|^src-$(CONFIG_WANT_SPI) += spicmds.c$|&\nsrc-$(CONFIG_WANT_SPI) += tftlcd.c|' "$K/src/Makefile"

echo "${G}Патч прошивки накладено.${N}"
cd "$K" && git status --short
