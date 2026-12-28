"""CLI 调度入口（DESIGN_SPEC §6、§7；T17）。

子命令：``init`` / ``daily`` / ``catchup`` / ``reconcile`` / ``backtest`` / ``notify-test``。
- 文件锁（非阻塞）：拿不到锁的第二个进程立即退出；
- 日志：``logs/app.log``（RotatingFileHandler 5MB × 3）+ 控制台；
- 全局异常：记录日志并用 ``notifier.send_alert`` 告警；数据更新失败时禁止扫描和推送（§6.2 硬规则）；
- 日期一律按 ``Asia/Shanghai`` 计算（§7：禁止使用 ``date.today()``）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import logging.handlers
import os
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

import config
import data_manager as dm
import notifier as nt
import rotation
import rotation_bt
import strategies
import vcp_engine as ve
from strategies import validation as sv

logger = logging.getLogger("main")

EXIT_OK = 0
EXIT_ERROR = 1
LOG_FILE_NAME = "app.log"
LOG_MAX_BYTES = 5 * 1024 * 1024  # §2.2：日志 5MB × 3 轮转
LOG_BACKUPS = 3
_BT_BYTES_PER_CELL = 100.0  # §3.8：1,250 × 3,400 的面板回测约 430MB
_BT_FIXED_MB = 40.0  # pandas / 报告等固定开销


# ---------------------------------------------------------------------------
# 时间、日志与文件锁
# ---------------------------------------------------------------------------


def _now() -> datetime:
    """当前时间（带时区，测试可替换）。"""
    return datetime.now(timezone.utc).astimezone(ZoneInfo(config.TZ))


def _beijing(now: datetime) -> datetime:
    """把任意时区的时间换算成北京时间（naive 时间按北京时间处理）。"""
    tz = ZoneInfo(config.TZ)
    return now.replace(tzinfo=tz) if now.tzinfo is None else now.astimezone(tz)


def _today(now: datetime | None = None) -> int:
    """北京时间的日期（int yyyymmdd）。"""
    return int(_beijing(now or _now()).strftime("%Y%m%d"))


def setup_logging(level: int = logging.INFO) -> None:
    """配置根日志：控制台 + ``logs/app.log``（5MB × 3 轮转）；重复调用不会重复加 handler。"""
    log_dir = Path(config.PATHS.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(level)
    if any(getattr(handler, "_vcp_handler", False) for handler in root.handlers):
        return
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    file_handler = logging.handlers.RotatingFileHandler(
        log_dir / LOG_FILE_NAME, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    file_handler._vcp_handler = True  # type: ignore[attr-defined]
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    stream_handler._vcp_handler = True  # type: ignore[attr-defined]
    root.addHandler(file_handler)
    root.addHandler(stream_handler)


class FileLock:
    """非阻塞文件锁：POSIX 用 ``fcntl.flock``，Windows 用 ``msvcrt.locking``（§6.2、§7）。"""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._handle = None

    def acquire(self) -> bool:
        """尝试拿锁；已被其他进程占用时立即返回 False。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        try:
            if self.path.stat().st_size == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        """释放锁（幂等）。"""
        if self._handle is None:
            return
        try:
            self._handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except OSError:  # pragma: no cover - 释放失败无需处理
            pass
        finally:
            self._handle.close()
            self._handle = None


def _with_lock(func, args) -> int:
    """在文件锁保护下执行 ``func(args)``；拿不到锁时记录日志并退出。"""
    lock = FileLock(config.PATHS.lock_file)
    if not lock.acquire():
        logger.warning("另一个任务正在运行（锁文件 %s），本进程退出", config.PATHS.lock_file)
        return EXIT_OK
    try:
        return int(func(args))
    finally:
        lock.release()


# ---------------------------------------------------------------------------
# 扫描与推送辅助
# ---------------------------------------------------------------------------


def scan_digest(res) -> str:
    """候选股与价格（整数分）的摘要，用来判断是否需要发送更正推送（§3.6）。

    多策略 / 观察状态时把分节、策略名与验证状态也计入（单 VCP 的摘要与原来完全相同）。
    §6.2：未通过 / 未验证的策略不推送，它们的候选股也不进摘要（只记一行状态），
    这样"没有可推送的策略"时摘要不会因为被拦截策略的候选变化而抖动。
    """
    sections = list(getattr(res, "sections", None) or [])
    pushable, blocked = nt.pushable_sections(sections)
    multi = len(pushable) > 1 or any(str(getattr(sec, "status", "")) == "观察" for sec in pushable) or bool(blocked)
    parts = []
    if multi:
        for sec in pushable:
            parts.append(f"{sec.name}:{getattr(sec, 'status', '')}")
            for cand in getattr(sec, "candidates", None) or []:
                plan = cand.plan
                parts.append(
                    f"{sec.name}:{int(cand.code)}:{int(round(float(plan.trigger) * 100))}"
                    f":{int(round(float(plan.buy_limit) * 100))}:{int(round(float(plan.stop) * 100))}"
                    f":{int(plan.ref_shares)}"
                )
        for sec in blocked:
            parts.append(f"skip:{sec.name}:{getattr(sec, 'status', '')}")
    else:
        for cand in getattr(res, "candidates", None) or []:
            plan = cand.plan
            parts.append(
                f"{int(cand.code)}:{int(round(float(plan.trigger) * 100))}:{int(round(float(plan.buy_limit) * 100))}"
                f":{int(round(float(plan.stop) * 100))}:{int(plan.ref_shares)}"
            )
    rot = getattr(res, "rotation", None)
    if rot is not None:  # 短线轮动：明日委托计入摘要（没有轮动结果时摘要与原来完全相同）
        parts.append("rotation:" + rotation.orders_digest(rot.orders))
    regime = getattr(res, "regime", None)
    head = f"{int(getattr(res, 'date', 0) or 0)}:{(float(getattr(regime, 'mult', 1.0)) if regime else 1.0):.2f}"
    return hashlib.sha256((head + "|" + ";".join(parts)).encode("utf-8")).hexdigest()[:16]


def load_names() -> dict[int, str]:
    """从 meta 读取股票名称；读取失败返回空字典（不影响主流程）。"""
    try:
        meta = dm._load_meta()
    except Exception:  # noqa: BLE001 - 名称只用于展示
        logger.warning("读取股票名称失败，推送中的名称为空")
        return {}
    if meta is None or len(meta) == 0:
        return {}
    return {int(code): str(name) for code, name in zip(meta["code"], meta["name"])}


def _needs_extras(names) -> bool:
    """这些策略是否需要 T21 扩展数据（换手率 / 行业）——只有声明了 ``extras`` 的策略才加载。"""
    for name in names or []:
        try:
            strat = strategies.get_strategy(str(name))
        except Exception:  # noqa: BLE001 - 未知策略名不影响加载
            continue
        if getattr(strat, "extras", ()):
            return True
    return False


def _attach_holdings(res, panel, next_day: int):
    """T19：把持仓提醒挂到扫描结果上（``data/holdings.csv`` → ``ve.evaluate_holdings`` → 次日除权）。

    没有持仓记录时原样返回；任何一步失败只记日志，不影响每日推送。
    """
    try:
        rows = dm.load_holdings()
    except Exception as exc:  # noqa: BLE001 - 持仓表只影响提醒
        logger.warning("读取持仓表失败：%s", str(exc)[:160])
        return res
    if not rows:
        return res
    try:
        rows = ve.evaluate_holdings(panel, rows, config.BACKTEST, config.STRATEGY, names=load_names())
    except Exception as exc:  # noqa: BLE001 - 持仓提醒失败不阻塞推送
        logger.exception("持仓提醒计算失败：%s", exc)
        return res
    codes = [int(row["code"]) for row in rows if str(row.get("status") or "") == "ok"]
    if codes and int(next_day) > 0:
        try:
            notes = dm.next_day_ex_notes(codes, int(next_day))
        except Exception as exc:  # noqa: BLE001 - 除权查询失败只提示
            logger.warning("持仓的次日除权检查失败：%s", str(exc)[:160])
            notes = {}
        for row in rows:
            note = notes.get(int(row["code"]))
            if note:
                row["ex_note"] = note
    return replace(res, holdings=rows)


def run_scan(today: int):
    """实盘扫描：加载面板 → ``vcp_engine.scan``（已启用的策略逐个分节）→ 次日除权检查（§6.2）→ 持仓提醒（T19）。"""
    panel = dm.load_panel(
        n_bars=int(config.STRATEGY.LIVE_LOAD_BARS), end_date=int(today),
        with_extras=_needs_extras(config.ACTIVE_STRATEGIES),
    )
    if int(panel.dates[-1]) != int(today):
        raise dm.DataIntegrityError(f"面板最新交易日 {int(panel.dates[-1])} 不是今天 {int(today)}")
    records = sv.load_status()
    statuses = {str(name): str(record.get("status") or "") for name, record in records.items()}
    versions = {str(name): int(record.get("versions_tested", 0) or 0) for name, record in records.items()}
    res = ve.scan(
        panel, int(panel.dates.size) - 1, config.STRATEGY, config.RISK, float(config.CAPITAL), load_names(),
        statuses=statuses, versions=versions,
    )
    next_day = int(dm.get_calendar().next_open(int(today)))
    try:
        res = dm.annotate_next_day_ex(res, next_day)
    except Exception as exc:  # noqa: BLE001 - 除权检查失败不阻塞推送
        logger.exception("次日除权检查失败：%s", exc)
        res = replace(res, next_date=next_day)
    res = _attach_holdings(res, panel, next_day)
    if bool(config.ROTATION_ENABLED):
        res = replace(res, rotation=_run_rotation(panel, int(today), next_day))
    return res


def _run_rotation(panel, today: int, next_day: int):
    """短线轮动：结算到期委托 + 收盘决策（不写账本；推送成功后由 ``_commit_rotation`` 写）。

    出错时抛异常（由 daily / catchup 统一告警、不推送），避免推送一份缺了轮动清单的日报。
    """
    industry = dm.industry_ids(panel.codes)
    if industry is None:
        logger.warning("没有行业分类文件（data/industry.parquet），短线轮动本次不做行业上限")
    result = rotation.run_daily(
        panel, int(today), int(next_day), industry=industry, names=load_names(), industries=dm.industry_names()
    )
    codes = sorted({int(o.code) for o in result.orders.sells} | {int(o.code) for o in result.orders.buys})
    if codes and int(next_day) > 0:
        try:
            notes = dm.next_day_ex_notes(codes, int(next_day))
        except Exception as exc:  # noqa: BLE001 - 除权查询失败只提示
            logger.warning("轮动委托的次日除权检查失败：%s", str(exc)[:160])
            notes = {code: "未能确认明日是否除权，请在 App 中核对" for code in codes}
        result = replace(result, ex_notes=dict(notes or {}))
    return result


def _commit_rotation(res) -> None:
    """推送成功后写回轮动账本（同一天重复写入结果相同）。"""
    rot = getattr(res, "rotation", None)
    if rot is None:
        return
    path = rotation.commit(rot)
    logger.info("轮动账本已更新：%s（明日卖出 %d 只、买入 %d 只）", path.name, len(rot.orders.sells), len(rot.orders.buys))


def _record_push(today: int, digest: str) -> None:
    """记录已推送日期与摘要（幂等与更正判断依赖它，§3.2）。"""
    state = dm.load_state()
    state["last_push_date"] = int(today)
    state["last_push_digest"] = str(digest)
    dm.save_state(state)


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------


def cmd_init(args) -> int:
    """冷启动建库（§3.4）：``--resume`` 续传、``--limit`` 少量股票试跑。"""
    try:
        report = dm.cold_start(resume=bool(getattr(args, "resume", True)), limit=getattr(args, "limit", None))
    except Exception as exc:  # noqa: BLE001 - 全局异常告警
        logger.exception("init 失败")
        nt.send_alert("init", exc)
        return EXIT_ERROR
    summary = {
        "codes": report.get("codes"),
        "rows": report.get("rows"),
        "failed": report.get("failed"),
        "retry": report.get("retry"),
        "relogins": report.get("relogins"),
        "file_mb": report.get("file_mb"),
        "seconds": report.get("seconds"),
        "done": report.get("done"),
    }
    print(json.dumps(summary, ensure_ascii=False, default=str))
    return EXIT_OK


def _assumed_holiday(cal, today: int, stage: str, exc: BaseException) -> bool:
    """今天是不是"外推的暂定交易日"且没有当日行情（休市）——是则安静退出、不告警。"""
    return stage == "update" and dm.is_assumed_trading_day(cal, today) and dm.is_no_market_today(exc)


def cmd_daily(args) -> int:
    """主任务（§6.2）：交易日校验 → 更新时间 → 扫描 → 推送；失败只告警、不推送候选股。"""
    today = _today()
    stage = "time"
    cal = None
    try:
        bj = _beijing(_now())
        cal = dm.get_calendar()
        if not cal.is_open(today):
            logger.info("%d 非交易日，退出", today)
            return EXIT_OK
        if not bool(getattr(args, "force", False)) and bj.strftime("%H:%M") < str(config.RUN_NOT_BEFORE):
            logger.info("北京时间 %s 早于 %s，退出（未加 --force）", bj.strftime("%H:%M"), config.RUN_NOT_BEFORE)
            return EXIT_OK
        state = dm.load_state()
        if not state.get("cold_start", {}).get("done", False):
            logger.error("冷启动未完成（state.cold_start.done=false），daily 退出")
            nt.send_alert("update", dm.DataIntegrityError("冷启动未完成，拒绝执行 daily"))
            return EXIT_ERROR
        stage = "update"
        dm.refresh_meta_safe()
        rep = dm.daily_update(today, source="auto", force=bool(getattr(args, "force", False)))
        stage = "scan"
        res = run_scan(today)
        stage = "push"
        if bool(getattr(args, "dry_run", False)):
            _, md = nt.format_daily(rep, res)
            print(md)  # CLI 最终输出（约定允许 print）
            return EXIT_OK
        if not nt.send_daily(rep, res):
            return EXIT_ERROR
        _record_push(today, scan_digest(res))
        _commit_rotation(res)
        return EXIT_OK
    except Exception as exc:  # noqa: BLE001 - 全局异常告警
        if _assumed_holiday(cal, today, stage, exc):
            logger.warning("%d 是外推的暂定交易日且没有当日行情：视为休市，安静退出（%s）", today, str(exc)[:160])
            return EXIT_OK
        logger.exception("daily 失败（阶段 %s）", stage)
        nt.send_alert(stage, exc)
        return EXIT_ERROR


def cmd_catchup(args) -> int:
    """补跑与每日抽检（§3.6）：未更新 → BaoStock 补跑并推送；未推送 → 重扫推送；抽检有系统性问题时更正。"""
    today = _today()
    stage = "update"
    rep = None
    res = None
    cal = None
    try:
        cal = dm.get_calendar()
        if not cal.is_open(today):
            logger.info("%d 非交易日，退出", today)
            return EXIT_OK
        state = dm.load_state()
        if not state.get("cold_start", {}).get("done", False):
            logger.error("冷启动未完成，catchup 退出")
            return EXIT_ERROR
        if int(state.get("last_update_date") or 0) != today:
            dm.refresh_meta_safe()
            if not dm.bs_wait_ready(today):
                raise dm.DataSourceError(f"BaoStock 的 {today} 数据到 {config.BS_READY_DEADLINE} 仍未就绪")
            rep = dm.daily_update(today, source="bs")
            stage = "scan"
            res = run_scan(today)
            stage = "push"
            if not nt.send_daily(rep, res):
                return EXIT_ERROR
            _record_push(today, scan_digest(res))
            _commit_rotation(res)
        elif int(state.get("last_push_date") or 0) != today:
            stage = "scan"
            res = run_scan(today)
            rep = dm.UpdateReport(date=today, source=str(state.get("last_source") or "em"))
            stage = "push"
            if not nt.send_daily(rep, res):
                return EXIT_ERROR
            _record_push(today, scan_digest(res))
            _commit_rotation(res)
        stage = "check"
        if not dm.bs_wait_ready(today):
            logger.warning(
                "BaoStock 的 %s 数据到 %s 仍未就绪，每日抽检改查上一个交易日", today, config.BS_READY_DEADLINE
            )
        check = dm.daily_sample_check(today, rep)
        if check.get("systemic"):
            fresh = run_scan(today)
            state = dm.load_state()
            digest = scan_digest(fresh)
            if digest != str(state.get("last_push_digest") or ""):
                reason = "每日抽检发现数据不一致，已用 BaoStock 重拉当天数据并重新扫描"
                nt.send_correction(rep, fresh, reason)
                _record_push(today, digest)
                _commit_rotation(fresh)
            else:
                logger.info("抽检发现系统性问题，但重新扫描后结果未变化，不发送更正推送")
        return EXIT_OK
    except Exception as exc:  # noqa: BLE001 - 全局异常告警
        if _assumed_holiday(cal, today, stage, exc):
            logger.warning("%d 是外推的暂定交易日且没有当日行情：视为休市，安静退出（%s）", today, str(exc)[:160])
            return EXIT_OK
        logger.exception("catchup 失败（阶段 %s）", stage)
        nt.send_alert(stage, exc)
        return EXIT_ERROR


def format_reconcile(result: dict) -> str:
    """对账周报（§5）：修正数、补齐数、跨源核对结果（当月执行时）、文件大小。"""
    lines = [
        f"## 对账周报 {result['date']}",
        "",
        f"- 窗口：{result['window'][0]} – {result['window'][1]}（{result['codes']} 只 / {result['rows']} 行）",
        f"- 修正 {result['fixed']} 行、补齐 {result['filled']} 行、库中多出 {result['ours_only']} 行",
        f"- 数据文件 {result['file_mb']} MB",
    ]
    cross = result.get("cross_check")
    if cross:
        ratio = float(cross.get("mismatch_ratio", 0.0) or 0.0)
        lines.append(
            f"- 跨源核对：{cross.get('n_codes')} 只，不一致 {cross.get('mismatch_rows')} 行"
            f"（{ratio * 100:.2f}%），ok={cross.get('ok')}"
        )
    for item in result.get("warnings") or []:
        lines.append(f"- ⚠ {item}")
    return "\n".join(lines)


def strategy_health_md(date: int) -> str:
    """每周策略体检（STRATEGIES §6.4）：失败只记日志，不影响对账周报。"""
    try:
        panel = dm.load_panel(
            n_bars=int(config.STRATEGY.LIVE_LOAD_BARS), with_extras=_needs_extras(strategies.STRATEGY_NAMES)
        )
        rows = sv.strategy_health(panel)
        return nt.format_strategy_health(rows, date=date)
    except Exception as exc:  # noqa: BLE001 - 体检失败不影响周报
        logger.warning("策略体检失败：%s", exc)
        return ""


def cmd_reconcile(args) -> int:
    """周六全量对账（§3.6）并推送对账周报；附策略体检（§6.4）。"""
    try:
        result = dm.reconcile()
    except Exception as exc:  # noqa: BLE001 - 全局异常告警
        logger.exception("reconcile 失败")
        nt.send_alert("reconcile", exc)
        return EXIT_ERROR
    report = format_reconcile(result)
    health = strategy_health_md(int(result["date"]))
    if health:
        report = report + "\n\n" + health
    nt.send_report(f"对账周报 {result['date']}", report)
    return EXIT_OK


def estimate_backtest_mb(n_codes: int, n_bars: int) -> float:
    """回测内存估算（§3.8）：面板单元数 × 系数 + 固定开销（MB）。"""
    cells = float(max(int(n_codes), 0)) * float(max(int(n_bars), 0))
    return round(cells * _BT_BYTES_PER_CELL / (1024.0 * 1024.0) + _BT_FIXED_MB, 1)


def _trading_days_between(start: int, end: int) -> int:
    """交易日历中 ``[start, end)`` 的交易日数。"""
    cal = dm.get_calendar()
    return sum(1 for day in cal.dates if int(start) <= int(day) < int(end))


def _json_default(value):
    """``json.dumps`` 的兜底：numpy 标量转 Python 标量，其余转字符串。"""
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:  # noqa: BLE001
            pass
    return str(value)


def _write_backtest_report(res) -> Path:
    """写回测报告目录 ``reports/bt_<时间>/``（§4.10 的 8 个文件）。"""
    stamp = _beijing(_now()).strftime("%Y%m%d_%H%M%S")
    out = Path(config.PATHS.report_dir) / f"bt_{stamp}"
    out.mkdir(parents=True, exist_ok=True)
    dump = {"ensure_ascii": False, "indent": 2, "default": _json_default}
    # 报告里的 NaN / inf 一律写成 null，保证输出是合法 JSON（0 笔交易时 fee_to_pnl_ratio 可能是 NaN）
    (out / "summary.json").write_text(json.dumps(sv.sanitize_json(res.summary), **dump), encoding="utf-8")
    (out / "audit.json").write_text(json.dumps(sv.sanitize_json(res.audit or {}), **dump), encoding="utf-8")
    for name, frame in (
        ("trades.csv", res.trades),
        ("equity.csv", res.equity),
        ("signals.csv", res.signals),
        ("shadow.csv", res.shadow),
        ("regime.csv", res.regime),
    ):
        frame.to_csv(out / name, index=False, encoding="utf-8-sig")
    if res.robustness is not None:
        (out / "robustness.md").write_text(ve.robustness_md(res.robustness), encoding="utf-8")
        (out / "robustness.json").write_text(json.dumps(sv.sanitize_json(res.robustness), **dump), encoding="utf-8")
    return out


def backtest_md(res) -> str:
    """回测摘要（推送用，§5 的 send_report 内容）。"""
    s = res.summary
    lines = [
        f"## 回测摘要 {s.get('start')} – {s.get('end')}",
        "",
        f"- 交易 {s.get('n_trades')} 笔 · 胜率 {float(s.get('win_rate', 0.0)) * 100:.1f}% · 期望 R "
        f"{float(s.get('expectancy_r', 0.0)):.2f} · Profit Factor {float(s.get('profit_factor', 0.0)):.2f}",
        f"- 总收益 {float(s.get('total_return', 0.0)) * 100:.2f}% · 年化 {float(s.get('annual_return', 0.0)) * 100:.2f}% · "
        f"最大回撤 {float(s.get('max_drawdown', 0.0)) * 100:.2f}%",
        f"- 总费用 {float(s.get('total_fees', 0.0)):.0f} 元（占盈亏 {float(s.get('fee_to_pnl_ratio', 0.0)) * 100:.1f}%）",
        f"- 信号 {s.get('n_signals')} 个（已成交 {s.get('n_signals_filled')} 个）· 跳过 {s.get('skipped_total')} 个",
        f"- 审计：{'通过' if (res.audit or {}).get('ok') else '未执行'}",
    ]
    by_strategy = s.get("by_strategy")
    if isinstance(by_strategy, dict) and by_strategy:
        lines.append("")
        lines.append("### 分策略统计")
        for name, item in by_strategy.items():
            lines.append(
                f"- {name}：{int(item.get('n_trades', 0))} 笔 · 胜率 {float(item.get('win_rate', 0.0)) * 100:.1f}%"
                f" · 期望 R {float(item.get('expectancy_r', 0.0)):.2f}"
                f" · Profit Factor {float(item.get('profit_factor', 0.0)):.2f}"
                f" · 最大连续亏损 {int(item.get('max_consec_losses', 0))}"
            )
    if res.robustness is not None:
        lines.append("")
        lines.append("### 稳健性检验结论")
        lines += [f"- {text}" for text in res.robustness.get("conclusions", [])]
    return "\n".join(lines)


def parse_strategy_arg(value) -> list[str]:
    """解析 ``--strategy``：``all`` → 全部已注册策略；缺省 → ``config.ACTIVE_STRATEGIES``；否则逗号分隔的名字。"""
    text = str(value or "").strip()
    if text == "all":
        return list(strategies.STRATEGY_NAMES)
    if not text:
        return list(config.ACTIVE_STRATEGIES)
    names = [part.strip() for part in text.split(",") if part.strip()]
    for name in names:
        if not strategies.is_registered(name):
            raise ValueError(f"未注册的策略：{name}（已注册：{', '.join(strategies.STRATEGY_NAMES)}）")
    if not names:
        raise ValueError("--strategy 不能为空")
    return names


def cmd_backtest(args) -> int:
    """回测（§4.10 / §4.11 / §4.12 / §2.6）：内存估算 → backtest → 审计 → 写报告 → 可选稳健性检验与推送。"""
    stage = "backtest"
    try:
        start, end = int(args.start), int(args.end)
        if end <= start:
            logger.error("回测区间非法：%s–%s", start, end)
            return EXIT_ERROR
        names = parse_strategy_arg(getattr(args, "strategy", None))
        meta = dm._load_meta()
        n_codes = int(len(meta)) if meta is not None else 0
        n_bars = _trading_days_between(start, end)
        estimate = estimate_backtest_mb(n_codes, n_bars)
        limit = float(config.BACKTEST.MAX_BT_MEM_MB)
        if estimate > limit:
            message = f"回测内存估算 {estimate:.1f}MB 超过上限 {limit:.0f}MB，拒绝运行（请缩短区间）"
            logger.error("%s", message)
            print(message)
            return EXIT_ERROR
        logger.info("回测内存估算 %.1fMB（%d 只 × %d 个交易日）", estimate, n_codes, n_bars)
        panel = dm.load_panel(
            n_bars=int(config.STRATEGY.RETENTION_BARS), end_date=end, with_extras=_needs_extras(names)
        )
        dm.trim_memory()  # 先把读取阶段释放的堆页还给系统，再计算特征（T12-1 的 480MB 预算）
        res = ve.backtest(
            panel, start, end, config.STRATEGY, config.RISK, config.BACKTEST, float(config.CAPITAL),
            regime_on=not bool(getattr(args, "no_regime", False)), strategies=names,
        )
        dm.trim_memory()
        res.audit = ve.audit_trades(res, panel, config.STRATEGY, config.RISK, config.BACKTEST)
        if bool(getattr(args, "robust", False)):
            stage = "robust"
            if len(names) == 1 and names[0] == "vcp":
                res.robustness = ve.robustness(
                    panel, start, end, config.STRATEGY, config.RISK, config.BACKTEST, float(config.CAPITAL)
                )
            elif len(names) == 1:
                res.robustness = sv.robustness_for(names[0], panel, start, end, float(config.CAPITAL))
            else:
                logger.warning("多策略组合不做稳健性检验（请用单个策略：--strategy <名称> --robust）")
        stage = "report"
        out = _write_backtest_report(res)
        if bool(getattr(args, "push", False)):
            nt.send_report(f"回测摘要 {res.summary.get('start')}–{res.summary.get('end')}", backtest_md(res))
        print(
            f"回测完成：{res.summary.get('n_trades')} 笔交易，总收益 "
            f"{float(res.summary.get('total_return', 0.0)) * 100:.2f}%，最大回撤 "
            f"{float(res.summary.get('max_drawdown', 0.0)) * 100:.2f}%，报告目录 {out}"
        )
        return EXIT_OK
    except ve.AuditError as exc:
        logger.exception("回测审计未通过：%s", exc)
        nt.send_alert("audit", exc)
        return EXIT_ERROR
    except Exception as exc:  # noqa: BLE001 - 全局异常告警
        logger.exception("backtest 失败（阶段 %s）", stage)
        nt.send_alert(stage, exc)
        return EXIT_ERROR


def cmd_notify_test(args) -> int:
    """发送一条测试消息（§6.1）；返回是否成功。"""
    ok = nt.send_markdown(
        "VCP 测试消息",
        f"## VCP 通知测试\n\n发送时间：{_beijing(_now()).strftime('%Y-%m-%d %H:%M:%S')}（北京时间）\n\n"
        "这是一条测试消息，收到即表示推送链路正常。",
    )
    print("notify-test: " + ("ok" if ok else "failed"))
    return EXIT_OK if ok else EXIT_ERROR


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def cmd_holdings(args) -> int:
    """T19：打印当前持仓与离场提醒（读 ``data/holdings.csv``，不推送）。"""
    del args
    try:
        rows = dm.load_holdings()
        if not rows:
            print(f"没有持仓记录（{config.PATHS.holdings_file} 不存在或为空）")
            return EXIT_OK
        panel = dm.load_panel(n_bars=int(config.STRATEGY.LIVE_LOAD_BARS))
        rows = ve.evaluate_holdings(panel, rows, config.BACKTEST, config.STRATEGY, names=load_names())
        last_day = int(panel.dates[-1])
        try:
            next_day = int(dm.get_calendar().next_open(last_day))
        except Exception as exc:  # noqa: BLE001 - 日历不可用时不查除权
            logger.warning("读取交易日历失败，跳过持仓的次日除权检查：%s", str(exc)[:160])
            next_day = 0
        codes = [int(row["code"]) for row in rows if str(row.get("status") or "") == "ok"]
        if codes and next_day > 0:
            notes = dm.next_day_ex_notes(codes, next_day)
            for row in rows:
                note = notes.get(int(row["code"]))
                if note:
                    row["ex_note"] = note
        print(f"（面板最后交易日 {last_day}）")
        print(nt.format_holdings(rows))
        return EXIT_OK
    except Exception as exc:  # noqa: BLE001 - 全局异常告警
        logger.exception("holdings 失败")
        nt.send_alert("holdings", exc)
        return EXIT_ERROR


def cmd_strategy_list(args) -> int:
    """列出已注册的策略、验证状态、是否启用（STRATEGIES §7）。"""
    del args
    statuses = sv.load_status()
    enabled = [str(name) for name in config.ACTIVE_STRATEGIES]
    lines = ["策略列表（名称 · 中文名 · 验证状态 · 已测试版本数 · 是否启用）："]
    for name in strategies.STRATEGY_NAMES:
        strat = strategies.get_strategy(name)
        record = statuses.get(name) or {}
        status = str(record.get("status") or "未验证")
        versions = record.get("versions_tested", "-")
        flag = "已启用" if name in enabled else "未启用"
        lines.append(f"- {name} · {strat.label} · {status} · 版本 {versions} · {flag}")
    lines.append(f"当前启用：{', '.join(enabled)}")
    print("\n".join(lines))
    return EXIT_OK


def cmd_strategy_validate(args) -> int:
    """按 STRATEGIES §6 验证策略并更新 ``STATUS.json``（``<名称>|all``）。"""
    stage = "validate"
    try:
        target = str(getattr(args, "name", "all") or "all").strip()
        if target == "all":
            names = list(strategies.STRATEGY_NAMES)
        else:
            if not strategies.is_registered(target):
                raise ValueError(f"未注册的策略：{target}（已注册：{', '.join(strategies.STRATEGY_NAMES)}）")
            names = [target]
        end_arg = getattr(args, "end", None)
        panel = dm.load_panel(
            n_bars=int(config.STRATEGY.RETENTION_BARS), end_date=int(end_arg) if end_arg else None,
            with_extras=_needs_extras(names),
        )
        dm.trim_memory()
        start = int(panel.dates[0]) if getattr(args, "start", None) is None else int(args.start)
        end = int(panel.dates[-1]) + 1 if end_arg is None else int(end_arg)
        capital = float(config.CAPITAL)
        logger.info("策略验证：%s，区间 %d–%d，本金 %.0f", ",".join(names), start, end, capital)
        results: dict[str, dict] = {}
        for name in names:
            results[name] = sv.validate_strategy(name, panel, start, end, capital)
        sv.write_compare()
        lines = [f"策略验证完成：区间 {start}–{end}"]
        for name in names:
            item = results[name]
            m = item["metrics"]
            lines.append(
                f"- {name} · {item['label']} · {item['status']} · 样本外 {m['oos_n']} 笔 · 期望 R "
                f"{float(m['oos_expectancy']):+.2f} · 最大回撤 {float(m['max_drawdown']) * 100:.1f}% · "
                f"版本 {item['versions_tested']}"
            )
        print("\n".join(lines))
        return EXIT_OK
    except Exception as exc:  # noqa: BLE001 - 全局异常告警
        logger.exception("strategy-validate 失败（阶段 %s）", stage)
        nt.send_alert(stage, exc)
        return EXIT_ERROR


def _rotation_summary_md(stats: dict, audit: dict, random_stats: list[float]) -> str:
    """轮动回测摘要（CLI 输出与 summary.md）。"""
    pct = lambda v: "-" if v is None or not np.isfinite(v) else f"{v * 100:.1f}%"  # noqa: E731
    lines = [
        f"# 短线轮动回测 {stats['start']}–{stats['end']}",
        "",
        f"- 本金 {stats['capital']:,.0f} 元 → 期末 {stats['final']:,.0f} 元",
        f"- 年化：全段 {pct(stats['annual'])} · 样本内 {pct(stats['annual_is'])} · 样本外 {pct(stats['annual_oos'])}",
        f"- 最大回撤 {pct(stats['max_drawdown'])}；股票池等权：年化 {pct(stats.get('bench_annual'))}、最大回撤 {pct(stats.get('bench_max_drawdown'))}",
        f"- 成交：买入 {stats['buys']} 笔、卖出 {stats['sells']} 笔，每周 {stats['trades_per_week']:.2f} 笔；"
        f"买单未成交 {stats['buy_unfilled']} 次、卖单未成交（次日重挂）{stats['sell_unfilled']} 次",
        f"- 胜率 {pct(stats['win_rate'])} · 最赚 10 笔占已平仓盈亏 {pct(stats.get('top10_pnl_share'))} · 总费用 {stats['fees']:,.0f} 元 · 期末持仓 {stats['open_positions']} 只",
        "- 分年度：" + "  ".join(f"{y}: {v * 100:+.1f}%" for y, v in stats["yearly"].items()),
        f"- 逐笔审计：通过（复核 {audit['checked']} 条委托）",
    ]
    if random_stats:
        arr = np.asarray(random_stats)
        rank = float(np.mean(arr < stats["annual"]) * 100)
        lines.append(
            f"- 随机对照（{arr.size} 个种子，随机选股、持有满 {config.ROTATION.RANDOM_HOLD_DAYS} 天卖出）："
            f"年化中位 {np.median(arr) * 100:.1f}%，最好 {arr.max() * 100:.1f}%，最差 {arr.min() * 100:.1f}%；策略位于第 {rank:.0f} 百分位"
        )
    return "\n".join(lines)


def cmd_rotation_backtest(args) -> int:
    """短线轮动回测：``rotation_bt.backtest`` + 逐笔审计 + 股票池基准 +（可选）随机对照，报告写入 reports/。"""
    try:
        panel = dm.load_panel(n_bars=int(config.STRATEGY.RETENTION_BARS))
        industry = dm.industry_ids(panel.codes)
        feat = rotation.compute_features(panel)
        start = int(args.start or config.ROTATION.BT_START)
        res = rotation_bt.backtest(panel, start=start, end=args.end, industry=industry, feat=feat)
        audit = rotation_bt.audit(res, panel)
        bench = rotation_bt.benchmark(panel, feat, res.start, res.end)
        stats = rotation_bt.summary(res, bench=bench)
        randoms = [
            rotation_bt.annualized(
                rotation_bt.backtest(panel, start=start, end=args.end, industry=industry, feat=feat, seed=seed).equity
            )
            for seed in range(int(args.seeds or 0))
        ]
        md = _rotation_summary_md(stats, audit, randoms)
        out_dir = Path(config.PATHS.report_dir) / f"rotation_bt_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        out_dir.mkdir(parents=True, exist_ok=True)
        rotation_bt.trades_frame(res, load_names()).to_csv(out_dir / "trades.csv", index=False, encoding="utf-8-sig")
        res.equity.rename("equity").to_frame().join(bench.rename("bench")).to_csv(out_dir / "equity.csv", encoding="utf-8")
        (out_dir / "summary.json").write_text(
            json.dumps({**stats, "random_annual": randoms, "audit": audit}, ensure_ascii=False, indent=2, default=_json_default),
            encoding="utf-8",
        )
        (out_dir / "summary.md").write_text(md + "\n", encoding="utf-8")
        print(md)  # CLI 最终输出
        print(f"\n报告目录：{out_dir}")
        return EXIT_OK
    except Exception as exc:  # noqa: BLE001 - CLI 统一出口
        logger.exception("rotation-backtest 失败")
        print(f"rotation-backtest 失败：{exc}")
        return EXIT_ERROR


def _book_text(book) -> str:
    """账本的文字版（rotation-book show）。"""
    names = load_names()
    lines = [f"现金 {book.cash:,.2f} 元 · 持仓 {len(book.positions)} 只 · 已结算到 {book.settled_through or '-'} · 更新于 {book.updated or '-'}"]
    for p in book.positions:
        tail = f" · 待卖（{p.sell_reason}）" if p.sell_reason else ""
        lines.append(f"  {p.code:06d} {names.get(p.code, '')} {p.shares} 股 @{p.entry_price:.3f} 买入日 {p.entry_date} G={p.entry_g:.6f}{tail}")
    if book.pending is not None:
        lines.append(f"待执行委托（{book.pending.signal_date} 收盘生成，{book.pending.for_date} 开盘执行）：")
        lines += [f"  卖 {o.code:06d} {o.shares} 股 限价 {o.limit:.2f}（{o.reason}）" for o in book.pending.sells]
        lines += [f"  买 {o.code:06d} {o.shares} 股 限价 {o.limit:.2f}" for o in book.pending.buys]
    return "\n".join(lines)


def cmd_rotation_book(args) -> int:
    """查看 / 手工修正轮动账本（实际成交与推送推算不一致时用）。"""
    try:
        book = rotation.load_book()
        action = str(args.action)
        if action == "show":
            print(_book_text(book))
            return EXIT_OK
        needed = {"set-cash": ("cash",), "add": ("code", "shares", "price", "date"), "remove": ("code",)}
        missing = [f"--{name}" for name in needed.get(action, ()) if getattr(args, name, None) is None]
        if missing:
            print(f"rotation-book {action} 缺少参数：{' '.join(missing)}")
            return EXIT_ERROR
        if action == "set-cash":
            book = rotation.set_cash(book, float(args.cash))
        elif action == "add":
            panel = dm.load_panel(n_bars=int(config.STRATEGY.LIVE_LOAD_BARS))
            book = rotation.add_position(book, int(args.code), int(args.shares), float(args.price), int(args.date), panel)
        elif action == "remove":
            book = rotation.remove_position(book, int(args.code))
        elif action == "clear-pending":
            book = rotation.clear_pending(book)
        else:
            print(f"未知操作：{action}")
            return EXIT_ERROR
        rotation.save_book(book)
        print(_book_text(book))
        return EXIT_OK
    except Exception as exc:  # noqa: BLE001 - CLI 统一出口
        logger.exception("rotation-book 失败")
        print(f"rotation-book 失败：{exc}")
        return EXIT_ERROR


def build_parser() -> argparse.ArgumentParser:
    """构建 CLI 解析器（§6.1）。"""
    parser = argparse.ArgumentParser(prog="main.py", description="A 股主板 VCP 收盘选股 + 条件单推送系统")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="冷启动建库")
    p_init.add_argument("--resume", action="store_true", default=True, help="断点续传（默认）")
    p_init.add_argument("--no-resume", dest="resume", action="store_false", help="从头重新建库")
    p_init.add_argument("--limit", type=int, default=None, help="只处理前 N 只股票（试跑）")
    p_init.set_defaults(func=cmd_init)

    p_daily = sub.add_parser("daily", help="每个交易日收盘后的主任务")
    p_daily.add_argument("--force", action="store_true", help="忽略 15:30 之前的时间限制并强制更新")
    p_daily.add_argument("--dry-run", action="store_true", help="只打印报告，不推送")
    p_daily.set_defaults(func=cmd_daily)

    p_catchup = sub.add_parser("catchup", help="补跑 + 每日抽检")
    p_catchup.set_defaults(func=cmd_catchup)

    p_reconcile = sub.add_parser("reconcile", help="周六全量对账")
    p_reconcile.set_defaults(func=cmd_reconcile)

    p_bt = sub.add_parser("backtest", help="回测")
    p_bt.add_argument("--start", type=int, required=True, help="起始日期 yyyymmdd（含）")
    p_bt.add_argument("--end", type=int, required=True, help="结束日期 yyyymmdd（不含）")
    p_bt.add_argument("--robust", action="store_true", help="运行稳健性检验（§4.12）")
    p_bt.add_argument("--no-regime", action="store_true", help="关闭市场风险闸门")
    p_bt.add_argument("--push", action="store_true", help="推送回测摘要")
    p_bt.add_argument(
        "--strategy", default=None,
        help="策略名（可逗号分隔多个）或 all；缺省用 config.ACTIVE_STRATEGIES（STRATEGIES §2.6）",
    )
    p_bt.set_defaults(func=cmd_backtest)

    p_list = sub.add_parser("strategy-list", help="列出已注册的策略、验证状态、是否启用")
    p_list.set_defaults(func=cmd_strategy_list)

    p_hold = sub.add_parser("holdings", help="打印当前持仓与离场提醒（data/holdings.csv，T19）")
    p_hold.set_defaults(func=cmd_holdings)

    p_val = sub.add_parser("strategy-validate", help="按 STRATEGIES §6 验证策略并更新状态")
    p_val.add_argument("name", help="策略名或 all")
    p_val.add_argument("--start", type=int, default=None, help="起始日期 yyyymmdd（缺省 = 面板首日）")
    p_val.add_argument("--end", type=int, default=None, help="结束日期 yyyymmdd（不含，缺省 = 最新交易日之后）")
    p_val.set_defaults(func=cmd_strategy_validate)

    p_notify = sub.add_parser("notify-test", help="发送测试消息")
    p_notify.set_defaults(func=cmd_notify_test)

    p_rbt = sub.add_parser("rotation-backtest", help="短线轮动回测（含逐笔审计、股票池基准、随机对照）")
    p_rbt.add_argument("--start", type=int, default=None, help="起始日期 yyyymmdd（缺省 = ROTATION.BT_START）")
    p_rbt.add_argument("--end", type=int, default=None, help="结束日期 yyyymmdd（含，缺省 = 最新交易日）")
    p_rbt.add_argument("--seeds", type=int, default=0, help="随机对照的种子数（0 = 不跑）")
    p_rbt.set_defaults(func=cmd_rotation_backtest)

    p_book = sub.add_parser("rotation-book", help="查看 / 手工修正短线轮动账本（data/rotation_book.json）")
    p_book.add_argument("action", choices=["show", "set-cash", "add", "remove", "clear-pending"])
    p_book.add_argument("--cash", type=float, default=None, help="set-cash：现金（元）")
    p_book.add_argument("--code", type=int, default=None, help="add / remove：6 位代码")
    p_book.add_argument("--shares", type=int, default=None, help="add：股数（100 的倍数）")
    p_book.add_argument("--price", type=float, default=None, help="add：实际成交价（元）")
    p_book.add_argument("--date", type=int, default=None, help="add：买入日 yyyymmdd")
    p_book.set_defaults(func=cmd_rotation_book)
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：解析参数 → 配置日志 → 参数校验 → 拿锁执行子命令。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    setup_logging()
    try:
        config.validate()
    except config.ConfigError as exc:
        logger.error("配置校验失败：%s", exc)
        return EXIT_ERROR
    if args.command == "notify-test":
        return int(args.func(args))
    return _with_lock(args.func, args)


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    sys.exit(main())