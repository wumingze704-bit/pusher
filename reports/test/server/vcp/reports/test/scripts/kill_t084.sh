#!/bin/bash
# 串行化：停掉 test2 的对账进程（同一 IP 多个 BaoStock 会话会互相顶掉登录，统一串行）
pkill -f 'c_scenarios[.]py t08_4' || true
pkill -f '/opt/vcp_test2/run[.]sh' || true
sleep 1
pgrep -af 'c_scenarios' | head -5
echo killed_t084
