#!/bin/bash
# 在回测副本 /opt/vcp_test_bt 中运行全区间回测（T12-1/2/3）、稳健性检验（T14-1）与可复现性（T14-2）
cd /opt/vcp_test_bt || exit 1
PY=/opt/vcp/.venv/bin/python
mkdir -p reports/test/logs
/usr/bin/time -v $PY main.py backtest --start 20211102 --end 20261225 \
  > reports/test/logs/t12_1.out 2> reports/test/logs/t12_1_time.txt
echo "t12_1 exit=$?" >> reports/test/logs/t12_1_time.txt
BT=$(ls -d reports/bt_* | tail -1)
echo "bt_dir=$BT" > reports/test/logs/bt_dir.txt
$PY reports/test/scripts/s_backtest.py checks "$BT" > reports/test/logs/t12_2.out 2>&1
$PY reports/test/scripts/s_backtest.py parity > reports/test/logs/t12_3.out 2>&1
/usr/bin/time -v $PY main.py backtest --start 20211102 --end 20261225 --robust \
  > reports/test/logs/t14_1.out 2> reports/test/logs/t14_1_time.txt
echo "t14_1 exit=$?" >> reports/test/logs/t14_1_time.txt
ROB=$(ls -d reports/bt_* | tail -1)
echo "robust_dir=$ROB" >> reports/test/logs/bt_dir.txt
# T14-2 可复现：较短区间（1 年）运行两次 --robust，比较 robustness.json
$PY main.py backtest --start 20250101 --end 20261225 --robust > reports/test/logs/t14_2a.out 2>&1
A=$(ls -d reports/bt_* | tail -1)
$PY main.py backtest --start 20250101 --end 20261225 --robust > reports/test/logs/t14_2b.out 2>&1
B=$(ls -d reports/bt_* | tail -1)
cmp "$A/robustness.json" "$B/robustness.json" && echo "t14_2 identical" > reports/test/logs/t14_2.txt || echo "t14_2 differ" > reports/test/logs/t14_2.txt
cmp "$A/summary.json" "$B/summary.json" >> reports/test/logs/t14_2.txt 2>&1
echo "t14_2 a=$A b=$B" >> reports/test/logs/t14_2.txt
echo done > reports/test/logs/bt.flag
