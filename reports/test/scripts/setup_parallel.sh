#!/bin/bash
# 并行副本：/opt/vcp_test2（T08-3 补跑、T08-4 对账）、/opt/vcp_test3（T07A-4 网页源全失败回退）
set -e
PY=/opt/vcp/.venv/bin/python
for name in vcp_test2 vcp_test3; do
  sudo rm -rf "/opt/$name"
  sudo cp -a /opt/vcp/. "/opt/$name/"
  sudo chown -R ubuntu:ubuntu "/opt/$name"
  sudo rm -rf "/opt/$name/.venv" "/opt/$name/.pytest_cache" "/opt/$name/__pycache__" "/opt/$name/tests/__pycache__"
  sudo rm -rf "/opt/$name/reports/bt_"*
  mkdir -p "/opt/$name/reports/test/logs"
  cp /opt/vcp/reports/test/scripts/c_scenarios.py "/opt/$name/reports/test/scripts/"
done
cat > /opt/vcp_test2/run.sh <<'EOF'
#!/bin/bash
cd /opt/vcp_test2 || exit 1
PY=/opt/vcp/.venv/bin/python
for t in t08_3 t08_4; do
  echo "== $t $(date +%H:%M:%S)" >> reports/test/logs/parallel2.progress
  $PY reports/test/scripts/c_scenarios.py "$t" > "reports/test/logs/c_${t}.out" 2>&1
done
echo done > reports/test/logs/parallel2.flag
EOF
cat > /opt/vcp_test3/run.sh <<'EOF'
#!/bin/bash
cd /opt/vcp_test3 || exit 1
PY=/opt/vcp/.venv/bin/python
$PY reports/test/scripts/c_scenarios.py t07a_4 > reports/test/logs/c_t07a_4.out 2>&1
echo done > reports/test/logs/parallel3.flag
EOF
chmod +x /opt/vcp_test2/run.sh /opt/vcp_test3/run.sh
cd /opt/vcp_test2 && $PY -c "import config; print('t2', config.PATHS.root)"
cd /opt/vcp_test3 && $PY -c "import config; print('t3', config.PATHS.root)"
nohup bash /opt/vcp_test2/run.sh > /dev/null 2>&1 &
nohup bash /opt/vcp_test3/run.sh > /dev/null 2>&1 &
echo launched
