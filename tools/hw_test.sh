#!/usr/bin/env bash
# Апаратний тест екрана на справжньому принтері (запускати з ноутбука).
# Принтер РУХАЄТЬСЯ: G28 і переміщення на Z=20 над столом. Стіл має бути порожній.
#
# Етапи:
#  1. заставка + перший кадр у простої — навантаження MCU;
#  2. G28 з одночасними спробами перемальовки (мають бути відхилені як «зайнятий»)
#     і з оновленнями статусу;
#  3. ~60 с безперервного руху (квадрат 150×150 мм на F6000) з відкриттям меню
#     енкодерною командою — найгірший випадок для каналу;
#  4. підсумок: стан Klipper, print_stall, повторні передачі, пікове навантаження MCU.
set -uo pipefail
# Налаштування (змінні середовища):
#   PRINTER      — адреса Moonraker, напр. http://192.168.1.50
#   PRINTER_SSH  — SSH на хост Klipper, напр. "ssh pi@192.168.1.50" (потрібен для статистики з klippy.log)
: "${PRINTER:?задайте PRINTER=http://<адреса-хоста>}"
: "${PRINTER_SSH:?задайте PRINTER_SSH=\"ssh <user>@<адреса-хоста>\"}"
H=$PRINTER
SSH=$PRINTER_SSH
G=$'\e[32m'; R=$'\e[31m'; Y=$'\e[33m'; C=$'\e[36m'; B=$'\e[1m'; N=$'\e[0m'

gc() { curl -s -m "${2:-30}" -X POST -G "$H/printer/gcode/script" --data-urlencode "script=$1"; }
state() { curl -s -m 5 "$H/printer/info" | grep -oP '"state":"\K\w+'; }
stats() { $SSH 'grep -a "^Stats" ~/printer_data/logs/klippy.log | tail -1' \
  | grep -oP 'bytes_retransmit=\d+|print_stall=\d+|mcu_awake=[0-9.]+|mcu_task_avg=[0-9.]+' | tr '\n' ' '; }
peak() { # пікове mcu_awake / task_avg з моменту $1 (eventtime логу)
  $SSH "grep -a '^Stats' ~/printer_data/logs/klippy.log | tail -n ${1}" \
  | grep -oP 'mcu_awake=\K[0-9.]+|mcu_task_avg=\K[0-9.]+' | paste - - \
  | sort -k1,1gr | head -1; }
check() { local s; s=$(state); if [ "$s" = ready ]; then echo "${G}  стан: ready${N}"; else
  echo "${R}${B}  стан: $s${N}"; curl -s -m 5 "$H/printer/info" | grep -oP '"state_message":"\K[^"]{0,160}'; exit 1; fi; }

echo "${C}${B}0. Початок${N}  $(stats)"; check

echo "${C}${B}1. Заставка + кадр у простої (TFTLCD_REDRAW)${N}"
gc "TFTLCD_REDRAW" >/dev/null; sleep 15
echo "  пік (mcu_awake, task_avg) за 15 с: $(peak 15)"; check

echo "${C}${B}2а. Найгірший випадок: перемальовка в простої, через 0.5 с — G28${N}"
gc "TFTLCD_REDRAW" >/dev/null; sleep 0.5
echo "  G28: $(gc "G28" 180 | head -c 80)"
check
gc "G1 Z30 F600" 60 >/dev/null

echo "${C}${B}2. G28 + спроби перемальовки під час руху${N}"
(gc "G28" 180 > /tmp/hw_test_g28.$$) &
sleep 2
for i in 1 2 3; do
  r=$(gc "TFTLCD_REDRAW" 10); echo "  перемальовка під час G28: $(echo "$r" | python3 -I -c 'import json,sys; d=json.load(sys.stdin); print(d.get("error",{}).get("message","ok")[:70])' 2>/dev/null)"
  sleep 3
done
wait
echo "  G28: $(cat /tmp/hw_test_g28.$$)"; rm -f /tmp/hw_test_g28.$$
check

echo "${C}${B}2б. Зондування датчиком (теж drip-рух) — 3 проби в центрі${N}"
r=$(gc "G90
G1 Z10 F600
G1 X130.8 Y110 F6000
PROBE_ACCURACY SAMPLES=3" 120); echo "  $(echo "$r" | head -c 80)"
check

echo "${C}${B}3. 60 с руху (квадрат 150 мм, F6000) + меню${N}"
gc "G90
G1 Z20 F600
G1 X35 Y35 F6000" 60 >/dev/null
moves=""
for i in $(seq 1 12); do moves+="G1 X185 Y35 F6000
G1 X185 Y185 F6000
G1 X35 Y185 F6000
G1 X35 Y35 F6000
"; done
(gc "$moves" 300 > /tmp/hw_test_mv.$$) &
sleep 5
for a in cw cw cw ccw; do gc "TFTLCD_INPUT ACTION=$a" 10 >/dev/null; sleep 1; done   # меню під час руху
for i in $(seq 1 10); do sleep 5; echo -n "."; done; echo
wait
echo "  рух: $(cat /tmp/hw_test_mv.$$)"; rm -f /tmp/hw_test_mv.$$
echo "  пік (mcu_awake, task_avg) за 70 с: $(peak 70)"
check

echo "${C}${B}4. Підсумок${N}  $(stats)"
$SSH 'f=~/printer_data/logs/klippy.log; L=$(grep -an "Loaded MCU" $f | tail -1 | cut -d: -f1); tail -n +$L $f | grep -a "tftlcd: " | grep -v spi2_regs | sort | uniq -c | head' | sed 's/^/  лог модуля: /'
echo "${G}${B}Тест пройдено.${N}"
