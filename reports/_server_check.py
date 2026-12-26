"""服务器环境自检（只读）：配置、密钥、依赖版本、数据文件、时区与最新交易日。"""

from __future__ import annotations

import datetime
import importlib.metadata as md
import sys
from pathlib import Path

ROOT = Path("/opt/vcp") if Path("/opt/vcp/config.py").exists() else Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import data_manager as dm  # noqa: E402


def main() -> None:
    config.validate()
    print("config.validate: ok")
    for name in ("WXPUSHER_APP_TOKEN", "WXPUSHER_UIDS"):
        try:
            value = config.get_secret(name)
            print(f"secret {name}: present len={len(value)} prefix={value[:4]}***")
        except config.ConfigError as exc:
            print(f"secret {name}: MISSING ({exc})")
    for pkg in ("pandas", "numpy", "pyarrow", "baostock", "akshare", "requests", "pytest"):
        print(f"pkg {pkg}: {md.version(pkg)}")
    print("now:", datetime.datetime.now().astimezone().isoformat(), "tz =", config.TZ)
    for name, path in (
        ("daily", config.PATHS.daily_file),
        ("meta", config.PATHS.meta_file),
        ("calendar", config.PATHS.calendar_file),
        ("g_base", config.PATHS.gbase_file),
        ("state", config.PATHS.state_file),
    ):
        print(f"file {name}: exists={path.exists()} size={path.stat().st_size if path.exists() else 0}")
    state = dm.load_state()
    print("state cold_start.done:", state["cold_start"]["done"], "codes:", len(state["cold_start"]["codes_done"]),
          "last_update_date:", state["last_update_date"], "last_push_date:", state["last_push_date"])
    try:
        panel = dm.load_panel(n_bars=400, end_date=20261224)
        print("load_panel(400): shape", panel.close.shape, "latest", int(panel.dates[-1]), "first", int(panel.dates[0]))
    except Exception as exc:  # noqa: BLE001
        print("load_panel FAILED:", type(exc).__name__, exc)


if __name__ == "__main__":
    main()
