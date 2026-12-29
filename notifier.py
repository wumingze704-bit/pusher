"""推送与报告格式化（DESIGN_SPEC §5；T15）。

推送通道（环境变量 ``PUSH_CHANNEL``，缺省自动判断）：

- ``wecom``：企业微信群机器人 Webhook（``WECOM_WEBHOOK`` 完整地址，或 ``WECOM_KEY``）；
- ``bark``：Bark（iOS，APNs；``BARK_KEY`` 填 App 里的 key 或完整推送地址，可选 ``BARK_SERVER``）；
- ``wxpusher``：WxPusher（微信；``WXPUSHER_APP_TOKEN`` + ``WXPUSHER_UIDS``，需用户先订阅应用）。

- ``send_markdown`` 超时 10 秒，失败重试 3 次（间隔 2s / 5s / 10s），仍失败则写入
  ``logs/unsent/<时间>.md`` 并记录 ERROR。
- 密钥只从环境变量读取；日志和告警内容里最多出现前 4 位，绝不写出完整密钥。


- ``send_markdown`` 通过 WxPusher 发送 markdown：超时 10 秒，失败重试 3 次
  （间隔 2s / 5s / 10s），仍失败则写入 ``logs/unsent/<时间>.md`` 并记录 ERROR。
- Token 只从环境变量读取；日志和告警内容里最多出现前 4 位，绝不写出完整 token。
- 格式化函数只读取传入对象的属性（鸭子类型），因此不依赖 T11/T13 的具体类定义：
  - ``UpdateReport``：date、source、n_stocks、ex_events（§8）
  - ``ScanResult``：date、next_date、regime、funnel、candidates、compact_list、rejects
  - ``Candidate``：code、name、score、rs_pct、pattern、plan、metrics
  - ``OrderPlan``：trigger、buy_limit、stop、stop_pct、ref_shares、ref_loss、
    est_roundtrip_fee、fee_pct、one_lot_cost、one_lot_risk、one_lot_risk_pct、
    limit_up_next、notes（比例字段都是小数：0.054 表示 5.4%）
  - ``VcpPattern``：depths（小数）、n_contractions、base_len
  - ``RegimeState``：mult（1 / 0.5 / 0）、reasons（字符串列表）、metrics（含 breadth）
  - ``funnel`` 的键：eligible / trend / prefilter / vcp / order
"""

from __future__ import annotations

import logging
import math
import os
import time
import traceback
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

import config

logger = logging.getLogger(__name__)

WXPUSHER_URL = "https://wxpusher.zjiecode.com/api/send/message"
WECOM_WEBHOOK_BASE = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key="
WECOM_MAX_BYTES = 4096  # 企业微信 markdown 内容上限（UTF-8 字节）
PUSH_CHANNEL_ENV = "PUSH_CHANNEL"  # wecom / bark / wxpusher（留空自动判断）
WECOM_WEBHOOK_ENV = "WECOM_WEBHOOK"  # 群机器人完整 Webhook 地址（推荐）
WECOM_KEY_ENV = "WECOM_KEY"  # 或只写 Webhook 的 key
BARK_SERVER_DEFAULT = "https://api.day.app"
BARK_GROUP = "VCP"  # Bark 通知分组
BARK_MAX_BODY_CHARS = 3500  # APNs 4KB 上限，留余量
PUSH_CHANNEL_ENV = "PUSH_CHANNEL"  # bark / wxpusher（留空 = 有 BARK_KEY 用 bark，否则 wxpusher）
BARK_KEY_ENV = "BARK_KEY"  # Bark App 里的 key，或完整推送地址 https://api.day.app/<key>/
BARK_SERVER_ENV = "BARK_SERVER"  # 自建 Bark 服务器（可选）
CONTENT_TYPE_MARKDOWN = 3
NOTIFY_TIMEOUT = 10.0  # §5：推送超时 10 秒（§9 的 HTTP_TIMEOUT 是行情接口用的）
RETRY_DELAYS: tuple[float, ...] = (2.0, 5.0, 10.0)  # §5：失败重试 3 次，间隔 2s / 5s / 10s
MAX_CONTENT_CHARS = 30000  # §5：content 超过 30,000 字符时截断简表
MAX_SUMMARY_CHARS = 20  # §5：summary ≤ 20 字
ALERT_TAIL_LINES = 15
TOKEN_MASK_SUFFIX = "***"

_CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩"
SECTION_MAX_CANDIDATES = 5  # §2.6：每个策略一节，每节最多 5 只
TOTAL_MAX_CANDIDATES = 15  # §2.6：全部合计最多 15 只
OBSERVE_NOTE = "观察，不建议用真钱"  # §6.2：🟡 观察状态的标注（不给参考股数）
PUSHABLE_STATUSES: tuple[str, ...] = ("通过", "观察")  # §6.2：只有这两档可以推送候选股


def pushable_sections(sections) -> tuple[list, list]:
    """§6.2：按验证状态把分节分成「可推送（通过 / 观察）」与「不推送（未通过 / 未验证）」。"""
    pushable: list = []
    blocked: list = []
    for sec in sections or []:
        status = str(getattr(sec, "status", "") or "")
        (pushable if status in PUSHABLE_STATUSES else blocked).append(sec)
    return pushable, blocked


def _blocked_line(sec) -> str:
    """被拦截的策略一行：名称、验证状态、已测试版本数。"""
    status = str(getattr(sec, "status", "") or "") or "未验证"
    icon = "❌ " if status == "未通过" else ""
    text = f"- {getattr(sec, 'label', '')}（{getattr(sec, 'name', '')}）· {icon}{status}"
    versions = int(getattr(sec, "versions_tested", 0) or 0)
    if versions > 0:
        text += f" · 已测试版本 {versions}"
    return text
_ENTRY_TEXT = {
    "break_above": "条件：股价 ≥ **{trigger:.2f}** 时，以 **{limit:.2f}** 限价买入",
    "dip_below": "条件：股价 ≤ **{trigger:.2f}** 时，以 **{limit:.2f}** 限价买入",
}
_SECTION_FUNNEL_KEYS: tuple[tuple[str, str], ...] = (
    ("eligible", "合格"),
    ("trend", "趋势"),
    ("pool", "股票池"),
    ("prefilter", "预筛"),
    ("signal", "形态"),
    ("vcp", "VCP"),
    ("order", "条件单"),
)
_FUNNEL_KEYS: tuple[tuple[str, str], ...] = (
    ("eligible", "合格"),
    ("trend", "趋势"),
    ("prefilter", "预筛"),
    ("vcp", "VCP"),
    ("order", "条件单"),
)
_SOURCE_TEXT = {"em": "东财快照", "bs": "BaoStock 补跑"}
_DISCIPLINE = (
    "> 条件单当日有效；开盘跳空高于限价不追；成交后立即设置止损条件单；"
    "成交当天收盘低于止损价时，次日开盘直接卖出。"
)

# ---------------------------------------------------------------------------
# 时间与格式化小工具
# ---------------------------------------------------------------------------


def _now() -> datetime:
    """当前北京时间（测试可替换）。"""
    return datetime.now(ZoneInfo(config.TZ))


def _sleep(seconds: float) -> None:
    """重试等待（单独封装，测试可替换为 no-op）。"""
    if seconds > 0:
        time.sleep(seconds)


def _short_error(exc: BaseException, limit: int = 160) -> str:
    """异常压成一行文本。"""
    text = f"{type(exc).__name__}: {exc}"
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _token_hint(token: str) -> str:
    """日志里只显示 token 前 4 位（§5）。"""
    return f"{token[:4]}{TOKEN_MASK_SUFFIX}" if token else "(空)"


def _env_value(name: str) -> str:
    """读取环境变量（导入 ``config`` 时已把根目录 ``.env`` 加载进 ``os.environ``）。"""
    return str(os.environ.get(name, "") or "").strip()


def _wecom_url() -> str:
    """企业微信群机器人 Webhook 地址：``WECOM_WEBHOOK``（完整地址）或 ``WECOM_KEY``（只写 key）。"""
    url = _env_value(WECOM_WEBHOOK_ENV)
    if url:
        return url if url.startswith(("http://", "https://")) else WECOM_WEBHOOK_BASE + url
    key = _env_value(WECOM_KEY_ENV)
    return f"{WECOM_WEBHOOK_BASE}{key}" if key else ""


def _wecom_secret() -> str:
    """企业微信 Webhook 里的 key 部分（只用于掩码与脱敏，日志不输出完整内容）。"""
    secret = _env_value(WECOM_KEY_ENV)
    if secret:
        return secret
    url = _env_value(WECOM_WEBHOOK_ENV)
    if not url:
        return ""
    if "key=" in url:
        return url.split("key=", 1)[-1].strip()
    return url.rstrip("/").rsplit("/", 1)[-1]


def _truncate_bytes(text: str, limit: int) -> str:
    """按 UTF-8 字节数截断（企业微信 markdown 上限 4096 字节）。"""
    raw = str(text).encode("utf-8")
    if len(raw) <= limit:
        return str(text)
    suffix = "…"
    cut = raw[: limit - len(suffix.encode("utf-8"))].decode("utf-8", errors="ignore")
    return cut + suffix


def _safe_token() -> str | None:
    """尽量取到用于脱敏的密钥（企业微信 key / WxPusher token / Bark key）；取不到返回 None。"""
    for value in (_wecom_secret(), _env_value("WXPUSHER_APP_TOKEN"), _env_value(BARK_KEY_ENV)):
        if value:
            return value
    try:
        return config.get_secret("WXPUSHER_APP_TOKEN")
    except config.ConfigError:
        return None


def _parse_bark_key(raw: str, server: str) -> tuple[str, str]:
    """``BARK_KEY`` 可以只写 key，也可以写 Bark App 里的完整推送地址；返回 ``(key, server)``。"""
    text = str(raw or "").strip().rstrip("/")
    if text.startswith("http://") or text.startswith("https://"):
        parts = text.split("/")
        parsed_server = "/".join(parts[:3])
        key = parts[3] if len(parts) > 3 else ""
        return key, parsed_server or server
    return text, server


def _plain_text(md: str) -> str:
    """把 markdown 轻度转成纯文本（Bark 不渲染 markdown）：去标题井号、加粗与反引号。"""
    lines: list[str] = []
    for line in str(md or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            line = stripped.lstrip("#").strip()
        elif stripped.startswith(">"):
            line = stripped.lstrip(">").strip()
        lines.append(line.replace("**", "").replace("`", "").rstrip())
    out = "\n".join(lines)
    while "\n\n\n" in out:
        out = out.replace("\n\n\n", "\n\n")
    if len(out) > BARK_MAX_BODY_CHARS:
        out = out[: BARK_MAX_BODY_CHARS - 1] + "…"
    return out


def _redact(text: str, token: str | None) -> str:
    """把文本里出现的完整 token 替换成掩码形式。"""
    if token and token in text:
        return text.replace(token, _token_hint(token))
    return text


def _as_float(value) -> float | None:
    """转 float；None / 非数值 / NaN / inf 返回 None。"""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _money(value: float) -> str:
    """金额取整（四舍五入）并加千位分隔：13.4 → '13'，1247 → '1,247'。"""
    return f"{int(math.floor(float(value) + 0.5)):,}"


def _fmt_day(day: int) -> str:
    """20250708 → '2025-07-08'。"""
    text = f"{int(day):08d}"
    return f"{text[:4]}-{text[4:6]}-{text[6:]}"


def _fmt_mmdd(day: int) -> str:
    """20250708 → '07-08'。"""
    text = f"{int(day):08d}"
    return f"{text[4:6]}-{text[6:]}"


def _fmt_hhmmss(day: int) -> str:
    """20250708 → '0708'。"""
    text = f"{int(day):08d}"
    return text[4:]


def _short_summary(summary: str) -> str:
    """summary ≤ 20 字（§5）。"""
    text = " ".join(str(summary or "").split())
    if not text:
        return "VCP 通知"
    return text[:MAX_SUMMARY_CHARS]


def _truncate_content(md: str) -> str:
    """content 超过 30,000 字符时硬截断（简表截断在 format_daily 里先做）。"""
    text = str(md)
    if len(text) <= MAX_CONTENT_CHARS:
        return text
    suffix = "\n\n…（内容过长已截断）"
    return text[: MAX_CONTENT_CHARS - len(suffix)] + suffix


# ---------------------------------------------------------------------------
# 发送（WxPusher）
# ---------------------------------------------------------------------------


def _post_once(payload: dict) -> bool:
    """发一次 POST；HTTP 200 且 body.code == 1000 视为成功，其余情况返回 False。"""
    try:
        response = requests.post(WXPUSHER_URL, json=payload, timeout=NOTIFY_TIMEOUT)
    except requests.RequestException as exc:
        logger.warning("推送请求异常：%s", _short_error(exc))
        return False
    status = getattr(response, "status_code", 0)
    if status != 200:
        logger.warning("推送 HTTP 状态异常：%s", status)
        return False
    try:
        body = response.json()
    except ValueError as exc:
        logger.warning("推送响应不是合法 JSON：%s", _short_error(exc))
        return False
    if not isinstance(body, dict):
        logger.warning("推送响应格式异常：%s", type(body).__name__)
        return False
    code = body.get("code")
    if code != 1000:
        logger.warning("推送返回失败：code=%s msg=%s", code, body.get("msg", ""))
        return False
    data = body.get("data")
    if isinstance(data, list) and data:
        bad = [item for item in data if not isinstance(item, dict) or item.get("code") != 1000]
        if bad:
            first = bad[0] if isinstance(bad[0], dict) else {}
            logger.warning(
                "推送返回失败：uid=%s code=%s status=%s",
                _token_hint(str(first.get("uid", ""))),
                first.get("code"),
                first.get("status", ""),
            )
            return False
    return True


def _save_unsent(summary: str, content: str) -> None:
    """推送失败时把内容写入 ``logs/unsent/<时间>.md``（§5）；写入失败只记日志。"""
    unsent_dir = Path(config.PATHS.log_dir) / "unsent"
    try:
        unsent_dir.mkdir(parents=True, exist_ok=True)
        stamp = _now().strftime("%Y%m%d_%H%M%S")
        path = unsent_dir / f"{stamp}.md"
        if path.exists():
            path = unsent_dir / f"{stamp}_{uuid.uuid4().hex[:6]}.md"
        path.write_text(f"<!-- 摘要：{summary} -->\n\n{content}\n", encoding="utf-8")
        logger.info("未发送内容已保存：%s", path.name)
    except OSError as exc:
        logger.error("保存未发送内容失败：%s", _short_error(exc))


def _load_push_config() -> tuple[str, list[str]] | None:
    """读取 token 和 uids；缺失时记录错误并返回 None（日志不含密钥内容）。"""
    try:
        token = config.get_secret("WXPUSHER_APP_TOKEN")
        raw_uids = config.get_secret("WXPUSHER_UIDS")
    except config.ConfigError as exc:
        logger.error("推送配置缺失：%s", _short_error(exc))
        return None
    uids = [item.strip() for item in raw_uids.split(",") if item.strip()]
    if not uids:
        logger.error("推送配置缺失：WXPUSHER_UIDS 为空")
        return None
    return token, uids


def _load_channel() -> tuple[str, dict] | None:
    """当前推送通道与配置。

    - ``PUSH_CHANNEL=wecom``（或未设置且有 ``WECOM_WEBHOOK`` / ``WECOM_KEY``）→ 企业微信：``{"url", "secret"}``；
    - ``PUSH_CHANNEL=bark``（或未设置且有 ``BARK_KEY``）→ Bark：``{"key", "server"}``；
    - ``PUSH_CHANNEL=wxpusher``（或都没有）→ WxPusher：``{"token", "uids"}``。
    配置缺失时记录错误并返回 None（日志不含密钥内容）。
    """
    channel = _env_value(PUSH_CHANNEL_ENV).lower()
    if not channel:
        if _wecom_url():
            channel = "wecom"
        elif _env_value(BARK_KEY_ENV):
            channel = "bark"
        else:
            channel = "wxpusher"
    if channel == "wecom":
        url = _wecom_url()
        if not url:
            logger.error("推送配置缺失：通道 wecom 但没有 WECOM_WEBHOOK / WECOM_KEY")
            return None
        return "wecom", {"url": url, "secret": _wecom_secret()}
    if channel == "bark":
        server = _env_value(BARK_SERVER_ENV) or BARK_SERVER_DEFAULT
        key, server = _parse_bark_key(_env_value(BARK_KEY_ENV), server)
        if not key:
            logger.error("推送配置缺失：通道 bark 但没有 BARK_KEY")
            return None
        return "bark", {"key": key, "server": server}
    if channel == "wxpusher":
        loaded = _load_push_config()
        if loaded is None:
            return None
        token, uids = loaded
        return "wxpusher", {"token": token, "uids": uids}
    logger.error("未知的 PUSH_CHANNEL：%r（支持 bark / wxpusher）", channel)
    return None


def _post_bark_once(channel_cfg: dict, title: str, text: str) -> bool:
    """发一次 Bark 推送（POST ``{server}/push``）；HTTP 200 且 body.code == 200 视为成功。"""
    payload = {
        "device_key": channel_cfg["key"],
        "title": title,
        "body": text,
        "group": BARK_GROUP,
    }
    try:
        response = requests.post(f"{channel_cfg['server']}/push", json=payload, timeout=NOTIFY_TIMEOUT)
    except requests.RequestException as exc:
        logger.warning("推送请求异常：%s", _short_error(exc))
        return False
    status = getattr(response, "status_code", 0)
    if status != 200:
        logger.warning("推送 HTTP 状态异常：%s", status)
        return False
    try:
        body = response.json()
    except ValueError as exc:
        logger.warning("推送响应不是合法 JSON：%s", _short_error(exc))
        return False
    if not isinstance(body, dict):
        logger.warning("推送响应格式异常：%s", type(body).__name__)
        return False
    code = body.get("code")
    if code != 200:
        logger.warning("Bark 返回失败：code=%s message=%s", code, body.get("message", ""))
        return False
    return True


def _post_wecom_once(channel_cfg: dict, content: str) -> bool:
    """发一次企业微信群机器人 markdown（截断到 4096 字节内）；HTTP 200 且 ``errcode == 0`` 视为成功。"""
    payload = {
        "msgtype": "markdown",
        "markdown": {"content": _truncate_bytes(content, WECOM_MAX_BYTES)},
    }
    try:
        response = requests.post(channel_cfg["url"], json=payload, timeout=NOTIFY_TIMEOUT)
    except requests.RequestException as exc:
        logger.warning("推送请求异常：%s", _short_error(exc))
        return False
    status = getattr(response, "status_code", 0)
    if status != 200:
        logger.warning("推送 HTTP 状态异常：%s", status)
        return False
    try:
        body = response.json()
    except ValueError as exc:
        logger.warning("推送响应不是合法 JSON：%s", _short_error(exc))
        return False
    if not isinstance(body, dict):
        logger.warning("推送响应格式异常：%s", type(body).__name__)
        return False
    errcode = body.get("errcode")
    if errcode != 0:
        logger.warning("企业微信返回失败：errcode=%s errmsg=%s", errcode, body.get("errmsg", ""))
        return False
    return True


def _send_wecom(short: str, content: str, channel_cfg: dict) -> bool:
    """企业微信通道：发送 markdown + 重试；失败写 ``logs/unsent/`` 并返回 False。"""
    attempts = 1 + len(RETRY_DELAYS)
    for attempt in range(attempts):
        if attempt > 0:
            _sleep(RETRY_DELAYS[attempt - 1])
        if _post_wecom_once(channel_cfg, content):
            logger.info(
                "推送成功（%s，通道 wecom，尝试 %d 次，key=%s）",
                short, attempt + 1, _token_hint(channel_cfg.get("secret", "")),
            )
            return True
    logger.error(
        "推送失败：重试 %d 次后仍失败（通道 wecom，key=%s），已写入 logs/unsent/",
        len(RETRY_DELAYS), _token_hint(channel_cfg.get("secret", "")),
    )
    _save_unsent(short, content)
    return False


def _send_bark(short: str, content: str, channel_cfg: dict) -> bool:
    """Bark 通道：markdown 转纯文本 + 重试；失败写 ``logs/unsent/`` 并返回 False。"""
    text = _plain_text(content)
    attempts = 1 + len(RETRY_DELAYS)
    for attempt in range(attempts):
        if attempt > 0:
            _sleep(RETRY_DELAYS[attempt - 1])
        if _post_bark_once(channel_cfg, short, text):
            logger.info("推送成功（%s，通道 bark，尝试 %d 次，key=%s）", short, attempt + 1, _token_hint(channel_cfg["key"]))
            return True
    logger.error(
        "推送失败：重试 %d 次后仍失败（通道 bark，key=%s），已写入 logs/unsent/",
        len(RETRY_DELAYS), _token_hint(channel_cfg["key"]),
    )
    _save_unsent(short, content)
    return False


def send_markdown(summary: str, md: str) -> bool:
    """发送一条报告（§5），返回是否成功。

    通道由 ``_load_channel()`` 决定（``bark`` / ``wxpusher``）；失败重试 3 次
    （间隔 2s / 5s / 10s），仍失败则写入 ``logs/unsent/`` 并返回 False。
    """
    content = _truncate_content(md)
    short = _short_summary(summary)
    loaded = _load_channel()
    if loaded is None:
        _save_unsent(short, content)
        return False
    channel, channel_cfg = loaded
    if channel == "wecom":
        return _send_wecom(short, content, channel_cfg)
    if channel == "bark":
        return _send_bark(short, content, channel_cfg)
    token, uids = channel_cfg["token"], channel_cfg["uids"]
    payload = {
        "appToken": token,
        "content": content,
        "summary": short,
        "contentType": CONTENT_TYPE_MARKDOWN,
        "uids": uids,
        "verifyPayType": 0,
    }
    attempts = 1 + len(RETRY_DELAYS)
    for attempt in range(attempts):
        if attempt > 0:
            _sleep(RETRY_DELAYS[attempt - 1])
        if _post_once(payload):
            logger.info("推送成功（%s，尝试 %d 次，token=%s）", short, attempt + 1, _token_hint(token))
            return True
    logger.error("推送失败：重试 %d 次后仍失败（token=%s），已写入 logs/unsent/", len(RETRY_DELAYS), _token_hint(token))
    _save_unsent(short, content)
    return False


# ---------------------------------------------------------------------------
# 告警
# ---------------------------------------------------------------------------


def format_alert(stage: str, exc: BaseException) -> tuple[str, str]:
    """异常告警（§5）：返回 (summary, markdown)，包含阶段、异常类型/消息、traceback 最后 15 行。"""
    token = _safe_token()
    trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    tail = trace.rstrip("\n").splitlines()[-ALERT_TAIL_LINES:]
    stamp = _now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        "## ⚠ VCP 系统异常",
        "",
        f"- 阶段：{stage}",
        f"- 异常：{type(exc).__name__}: {exc}",
        f"- 时间：{stamp}",
        "",
        "```",
        *tail,
        "```",
        "",
        "今日未生成信号，请勿依据旧数据下单。",
    ]
    md = _truncate_content(_redact("\n".join(lines), token))
    return _short_summary(f"VCP 异常 {stage}"), md


def send_alert(stage: str, exc: BaseException) -> None:
    """发送异常告警；网络异常和格式化异常都不向外抛出（§8、T15 验收）。"""
    summary = _short_summary(f"VCP 异常 {stage}")
    md = f"## ⚠ VCP 系统异常\n\n- 阶段：{stage}\n- 异常：{type(exc).__name__}\n\n今日未生成信号，请勿依据旧数据下单。"
    try:
        summary, md = format_alert(stage, exc)
    except Exception:  # noqa: BLE001 - 格式化失败也要尽量发出去
        logger.exception("格式化告警失败（阶段 %s），改用兜底内容", stage)
    try:
        if not send_markdown(summary, md):
            logger.error("异常告警推送失败（阶段 %s）", stage)
    except Exception:  # noqa: BLE001 - send_alert 永远不抛异常
        logger.exception("发送异常告警失败（阶段 %s）", stage)


# ---------------------------------------------------------------------------
# 每日报告格式化（§5 模板）
# ---------------------------------------------------------------------------


def _regime_mult(regime) -> float:
    """闸门系数；缺失或非法时按 1（正常）处理。"""
    value = _as_float(getattr(regime, "mult", None))
    return 1.0 if value is None else value


def _level_of(regime) -> str:
    """按闸门系数给出等级文字：正常 / 减半 / 暂停。"""
    mult = _regime_mult(regime)
    if mult <= 0.0:
        return "暂停"
    if mult < 1.0 - 1e-9:
        return "减半"
    return "正常"


def _source_text(source) -> str:
    """数据源展示文字。"""
    key = str(source or "").strip()
    return _SOURCE_TEXT.get(key, key or "未知")


def _fmt_header(rep, res, level: str) -> list[str]:
    """报告头两行（闸门/数据更新统计 + 漏斗）与生效规则（如有时）。"""
    regime = getattr(res, "regime", None)
    metrics = getattr(regime, "metrics", None) or {}
    gate = f"闸门：{level}"
    breadth = _as_float(metrics.get("breadth")) if isinstance(metrics, dict) else None
    if breadth is not None:
        gate += f"（宽度 {breadth * 100:.0f}%）"
    n_stocks = int(getattr(rep, "n_stocks", 0) or 0)
    ex_events = list(getattr(rep, "ex_events", None) or [])
    stats = f"{gate} · 数据源 {_source_text(getattr(rep, 'source', ''))} · 更新 {n_stocks:,} 只 · 今日除权 {len(ex_events)} 只"
    funnel = getattr(res, "funnel", None) or {}
    counts = " → ".join(f"{label} {int(funnel.get(key, 0) or 0):,}" for key, label in _FUNNEL_KEYS)
    lines = [stats, f"漏斗：{counts}"]
    reasons = [str(item) for item in (getattr(regime, "reasons", None) or [])]
    if reasons:
        lines.append("生效规则：" + "；".join(reasons))
    return lines


def _one_lot_pct_text(pct: float | None) -> str:
    """1 手风险的占比文字（不含括号）。"""
    return f"占本金 {pct * 100:.2f}%，含费" if pct is not None else "含费"


def _fee_text(plan) -> str:
    """往返费用片段：' · 往返费用约 13 元（0.25%）'。"""
    fee = _as_float(getattr(plan, "est_roundtrip_fee", None))
    if fee is None:
        return ""
    fee_pct = _as_float(getattr(plan, "fee_pct", None))
    pct_text = f"（{fee_pct * 100:.2f}%）" if fee_pct is not None else ""
    return f" · 往返费用约 {_money(fee)} 元{pct_text}"


def _size_lines(plan, level: str) -> list[str]:
    """参考股数一行：正常显示止损亏损与往返费用；0 股时显示 1 手止损亏损（含费）。"""
    shares = int(getattr(plan, "ref_shares", 0) or 0)
    ref_loss = _as_float(getattr(plan, "ref_loss", None))
    one_lot_risk = _as_float(getattr(plan, "one_lot_risk", None))
    one_lot_pct = _as_float(getattr(plan, "one_lot_risk_pct", None))
    tail = _fee_text(plan)
    if level == "暂停" and shares <= 0:
        text = "- 暂停开仓，仅观察"
        if one_lot_risk is not None:
            text += f" · 1 手止损亏损约 {_money(one_lot_risk)} 元（{_one_lot_pct_text(one_lot_pct)}）"
        return [text + tail]
    if shares > 0 and ref_loss is not None:
        risk_pct = float(config.RISK.RISK_PCT) * 100.0
        return [f"- 参考 {shares:,} 股（按 {risk_pct:g}% 风险，含费） · 止损亏损约 {_money(ref_loss)} 元" + tail]
    if one_lot_risk is not None:
        return [f"- 参考 0 股（1 手止损亏损约 {_money(one_lot_risk)} 元，{_one_lot_pct_text(one_lot_pct)}）" + tail]
    return [f"- 参考 {shares:,} 股" + tail]


def _exit_lines(plan) -> list[str]:
    """止盈与时间止损的条件单写法（§2.6；没有时返回空列表）。"""
    lines: list[str] = []
    exit_spec = getattr(plan, "exit", None)
    take_profit = _as_float(getattr(plan, "take_profit", None))
    tp_pct = _as_float(getattr(exit_spec, "take_profit_pct", None)) if exit_spec is not None else None
    if take_profit is not None and take_profit > 0.0:
        lines.append(f"- 止盈：股价 ≥ **{take_profit:.2f}** 时限价卖出")
    elif tp_pct is not None and tp_pct > 0.0:
        lines.append(f"- 止盈：入场价 × (1 + {tp_pct * 100:.0f}%)（成交后设置止盈条件单）")
    time_stop = getattr(exit_spec, "time_stop_days", None) if exit_spec is not None else None
    if time_stop:
        extra = "（到期当天收盘涨停则顺延 1 天）" if bool(getattr(exit_spec, "hold_while_limit_up", False)) else ""
        lines.append(f"- 最多持有 {int(time_stop)} 个交易日，第 {int(time_stop) + 1} 天开盘卖出{extra}")
    return lines


def _plan_lines(plan, level: str, observe: bool = False) -> list[str]:
    """条件单卡片段落：条件、止损、止盈 / 时间止损、参考股数与费用、1 手信息。

    ``observe=True``（🟡 观察状态）时不给参考股数（§6.2）。
    """
    if plan is None:
        return []
    trigger = _as_float(getattr(plan, "trigger", None))
    buy_limit = _as_float(getattr(plan, "buy_limit", None))
    stop = _as_float(getattr(plan, "stop", None))
    lines: list[str] = []
    entry_type = str(getattr(plan, "entry_type", "break_above") or "break_above")
    if trigger is not None and buy_limit is not None:
        template = _ENTRY_TEXT.get(entry_type, _ENTRY_TEXT["break_above"])
        lines.append("- " + template.format(trigger=trigger, limit=buy_limit))
    if stop is not None:
        stop_pct = _as_float(getattr(plan, "stop_pct", None))
        pct_text = f"（-{stop_pct * 100:.1f}%）" if stop_pct is not None else ""
        limit_up = _as_float(getattr(plan, "limit_up_next", None))
        up_text = f" · 次日涨停 {limit_up:.2f}" if limit_up is not None else ""
        lines.append(f"- 止损 **{stop:.2f}**{pct_text}{up_text}")
    lines += _exit_lines(plan)
    if observe:
        return lines
    lines += _size_lines(plan, level)
    one_lot_cost = _as_float(getattr(plan, "one_lot_cost", None))
    one_lot_risk = _as_float(getattr(plan, "one_lot_risk", None))
    if one_lot_cost is not None and one_lot_risk is not None:
        one_lot_pct = _as_float(getattr(plan, "one_lot_risk_pct", None))
        pct_text = f"{one_lot_pct * 100:.2f}%，" if one_lot_pct is not None else ""
        lines.append(
            f"- 1 手 {_money(one_lot_cost)} 元 · 1 手止损亏损约 {_money(one_lot_risk)} 元（{pct_text}含费）"
        )
    return lines


def _pattern_lines(pattern) -> list[str]:
    """收缩次数与基底天数一行：'收缩 3 次：24.1% → 11.3% → 5.2% · 基底 68 天'。"""
    if pattern is None:
        return []
    raw_depths = [_as_float(item) for item in (getattr(pattern, "depths", None) or [])]
    depths = [value for value in raw_depths if value is not None]
    parts: list[str] = []
    if depths:
        sequence = " → ".join(f"{value * 100:.1f}%" for value in depths)
        n_contract = int(getattr(pattern, "n_contractions", 0) or 0) or len(depths)
        parts.append(f"收缩 {n_contract} 次：{sequence}")
    base_len = getattr(pattern, "base_len", None)
    if _as_float(base_len) is not None:
        parts.append(f"基底 {int(base_len)} 天")
    return [f"- {' · '.join(parts)}"] if parts else []


def _metric_lines(metrics) -> list[str]:
    """指标一行（ATR 比、量比、均线斜率）与距枢轴一行。"""
    if not isinstance(metrics, dict):
        return []
    parts: list[str] = []
    atr = _as_float(metrics.get("atr_ratio"))
    if atr is not None:
        parts.append(f"ATR10/50 = {atr:.2f}")
    vol = _as_float(metrics.get("vol_ratio"))
    if vol is not None:
        parts.append(f"量比 5/50 = {vol:.2f}")
    ma200 = _as_float(metrics.get("ma200_slope"))
    if ma200 is not None:
        parts.append(f"MA200 20日 {ma200 * 100:+.1f}%")
    ma50 = _as_float(metrics.get("ma50_slope"))
    if ma50 is not None:
        parts.append(f"MA50 10日 {ma50 * 100:+.1f}%")
    lines = [f"- {' · '.join(parts)}"] if parts else []
    pivot_dist = _as_float(metrics.get("pivot_dist"))
    if pivot_dist is not None:
        lines.append(f"- 距枢轴 {pivot_dist * 100:+.1f}%")
    return lines


def _generic_metric_lines(metrics) -> list[str]:
    """非 VCP 策略的展示指标（策略给出的「名称 → 文本」字典，§2.2 的 Setup.metrics）。"""
    if not isinstance(metrics, dict) or not metrics:
        return []
    parts = [f"{str(key)} {value}" for key, value in metrics.items()]
    return [f"- {' · '.join(parts)}"] if parts else []


def _candidate_lines(idx: int, cand, level: str, observe: bool = False) -> list[str]:
    """完整候选卡片（§5 模板；非 VCP 策略用 ``Setup.metrics`` 的文本指标，§2.6）。"""
    code = int(getattr(cand, "code", 0) or 0)
    name = str(getattr(cand, "name", "") or "").strip()
    marker = _CIRCLED[idx] if idx < len(_CIRCLED) else f"({idx + 1})"
    parts = [f"{code:06d} {name}".strip()]
    rs = _as_float(getattr(cand, "rs_pct", None))
    if rs is not None:
        parts.append(f"RS {rs:.0f}")
    score = _as_float(getattr(cand, "score", None))
    if score is not None:
        parts.append(f"评分 {score:.2f}")
    if idx < int(config.RISK.PRIORITY_N):
        parts.append("优先")
    plan = getattr(cand, "plan", None)
    lines = [f"### {marker} " + " · ".join(parts), ""]
    lines += _plan_lines(plan, level, observe)
    pattern = getattr(cand, "pattern", None)
    lines += _pattern_lines(pattern)
    metrics = getattr(cand, "metrics", None)
    lines += _metric_lines(metrics)
    if pattern is None or not hasattr(pattern, "depths"):
        lines += _generic_metric_lines(metrics)
    for note in getattr(plan, "notes", None) or []:
        lines.append(f"- {str(note)}")
    return lines


def _compact_line(item) -> str:
    """简表一行：'- 603xxx 某某 · 触发 85.20 · 止损 79.10'（支持对象 / 字典 / 元组）。"""
    if isinstance(item, dict):
        code, name = item.get("code"), item.get("name")
        trigger, stop = item.get("trigger"), item.get("stop")
    elif isinstance(item, (tuple, list)):
        values = list(item) + [None, None, None, None]
        code, name, trigger, stop = values[0], values[1], values[2], values[3]
    else:
        code, name = getattr(item, "code", None), getattr(item, "name", None) or ""
        plan = getattr(item, "plan", None)
        trigger = getattr(plan, "trigger", None) if plan is not None else getattr(item, "trigger", None)
        stop = getattr(plan, "stop", None) if plan is not None else getattr(item, "stop", None)
    head = f"{int(code):06d} {str(name or '').strip()}".strip() if code is not None else str(item)
    pieces = [head]
    trigger_value, stop_value = _as_float(trigger), _as_float(stop)
    if trigger_value is not None:
        pieces.append(f"触发 {trigger_value:.2f}")
    if stop_value is not None:
        pieces.append(f"止损 {stop_value:.2f}")
    return "- " + " · ".join(pieces)


def _reject_line(item) -> str:
    """未通过 VCP 判定的一行：'600xxx 某某：原因'（支持对象 / 字典 / 元组）。"""
    if isinstance(item, dict):
        code, name, reason = item.get("code"), item.get("name"), item.get("reason")
    elif isinstance(item, (tuple, list)):
        values = list(item) + ["", "", ""]
        code, name, reason = values[0], values[1], values[2]
    else:
        code, name = getattr(item, "code", None), getattr(item, "name", None) or ""
        reason = getattr(item, "reason", None) or str(item)
    head = f"{int(code):06d} {str(name or '').strip()}".strip() if code is not None else ""
    return f"{head}：{reason}" if head else str(reason)


def _assemble(prefix: list[str], compact_block: list[str], tail: list[str]) -> str:
    """拼接报告（段落之间恰好一个空行）；超过 30,000 字符时先逐行截断简表，仍超长再硬截断。"""

    def _join(block: list[str]) -> str:
        parts = list(prefix)
        if parts and parts[-1] != "":
            parts.append("")
        if block:
            parts.extend(block)
            if parts[-1] != "":
                parts.append("")
        parts.extend(tail)
        return "\n".join(parts)

    text = _join(compact_block)
    if len(text) <= MAX_CONTENT_CHARS:
        return text
    header = compact_block[:2] if len(compact_block) >= 2 else ["### 其他候选（简表）", ""]
    bullets = list(compact_block[2:])
    while bullets:
        bullets.pop()
        block = [*header, *bullets, "- （简表已截断）"]
        text = _join(block)
        if len(text) <= MAX_CONTENT_CHARS:
            return text
    return _truncate_content(_join([]))


def _section_funnel_text(funnel) -> str:
    """分节漏斗（§2.6）：按已有的漏斗键依次显示，逐级不增。"""
    if not isinstance(funnel, dict):
        return "漏斗：-"
    parts = [f"{label} {int(funnel.get(key, 0) or 0):,}" for key, label in _SECTION_FUNNEL_KEYS if key in funnel]
    return "漏斗：" + (" → ".join(parts) if parts else "-")


def _blocked_note_lines(blocked) -> list[str]:
    """被拦截的策略说明（§6.2：未通过 / 未验证的策略不推送候选股，只计算影子交易）。"""
    if not blocked:
        return []
    lines = ["### 已跳过（未通过验证，不推送）", ""]
    lines += [_blocked_line(sec) for sec in blocked]
    lines += ["", "- 按 STRATEGIES §6.2，未通过 / 未验证的策略不推送候选股，只计算影子交易；`python main.py strategy-list` 查看状态。"]
    return lines


def _format_daily_sections(rep, res, sections, blocked=()) -> tuple[str, str]:
    """多策略 / 观察状态的分节推送（§2.6）：每节最多 5 只，全部合计最多 15 只。"""
    date = int(getattr(res, "date", 0) or getattr(rep, "date", 0) or 0)
    next_date = int(getattr(res, "next_date", 0) or 0)
    regime = getattr(res, "regime", None)
    level = _level_of(regime)
    header = _fmt_header(rep, res, level)
    prefix_tag = {"正常": "", "减半": "⚠ 减半 ", "暂停": "⛔ 暂停开仓 "}[level]
    next_text = f"（适用于 {_fmt_mmdd(next_date)}）" if next_date else ""
    lines: list[str] = [f"## {prefix_tag}策略收盘扫描 {_fmt_day(date)}{next_text}", "", *header, ""]
    total = 0
    for sec in sections:
        sec_regime = getattr(sec, "regime", None)
        sec_level = _level_of(sec_regime)
        status = str(getattr(sec, "status", "") or "")
        observe = status == "观察"
        versions = int(getattr(sec, "versions_tested", 0) or 0)
        tags = [tag for tag in (status, f"闸门 {sec_level}") if tag]
        if versions > 0:
            tags.append(f"已测试版本 {versions}")
        lines.append(f"### {getattr(sec, 'label', '')}（{getattr(sec, 'name', '')}）· " + " · ".join(tags))
        reasons = [str(item) for item in (getattr(sec_regime, "reasons", None) or [])]
        if reasons:
            lines.append("- 生效规则：" + "；".join(reasons))
        lines.append("- " + _section_funnel_text(getattr(sec, "funnel", None)))
        if observe:
            lines.append(f"- {OBSERVE_NOTE}（不给参考股数）")
        candidates = list(getattr(sec, "candidates", None) or [])
        if not candidates:
            lines.append("- 本节没有候选股")
        else:
            room = max(TOTAL_MAX_CANDIDATES - total, 0)
            shown = candidates[: min(SECTION_MAX_CANDIDATES, room)]
            for idx, cand in enumerate(shown):
                lines += _candidate_lines(idx, cand, sec_level, observe)
                lines.append("")
            total += len(shown)
        lines.append("")
    if blocked:
        lines += _blocked_note_lines(blocked)
        lines.append("")
    summary = _short_summary(f"策略 {_fmt_hhmmss(date)} 候选{total}只")
    return summary, _assemble(lines, [], [*_holdings_tail(res), _DISCIPLINE])


def _format_blocked(rep, res, blocked) -> tuple[str, str]:
    """没有可推送的策略（§6.2）：只推送数据更新、闸门、被拦截的策略与持仓。"""
    date = int(getattr(res, "date", 0) or getattr(rep, "date", 0) or 0)
    regime = getattr(res, "regime", None)
    level = _level_of(regime)
    header = _fmt_header(rep, res, level)
    lines = [f"## 空仓观望 · {_fmt_day(date)}", "", *header, ""]
    lines += ["### 没有可推送的策略", ""]
    lines += [_blocked_line(sec) for sec in blocked] or ["- （无）"]
    lines += [
        "",
        "- 按 STRATEGIES §6.2，未通过 / 未验证的策略不推送候选股，只计算影子交易；"
        "`python main.py strategy-list` 查看状态，`python main.py strategy-validate <名称>` 重新验证。",
    ]
    return _short_summary(f"VCP {_fmt_hhmmss(date)} 空仓观望"), _assemble(lines, [], [*_holdings_tail(res), _DISCIPLINE])


def _format_legacy_vcp(rep, res) -> tuple[str, str]:
    """单 VCP 的原有版式（§5 模板；与既有 golden 文件逐字一致）。"""
    date = int(getattr(res, "date", 0) or getattr(rep, "date", 0) or 0)
    next_date = int(getattr(res, "next_date", 0) or 0)
    regime = getattr(res, "regime", None)
    level = _level_of(regime)
    candidates = list(getattr(res, "candidates", None) or [])
    header = _fmt_header(rep, res, level)
    tail = [*_holdings_tail(res), _DISCIPLINE]
    if not candidates:
        rejects = list(getattr(res, "rejects", None) or [])
        prefix = [f"## 空仓观望 · {_fmt_day(date)}", "", *header, "", "### 未通过 VCP 判定的前 3 名", ""]
        prefix += [f"- {_reject_line(item)}" for item in rejects[:3]] or ["- （无）"]
        return _short_summary(f"VCP {_fmt_hhmmss(date)} 空仓观望"), _assemble(prefix, [], tail)
    prefix_tag = {"正常": "", "减半": "⚠ 减半 ", "暂停": "⛔ 暂停开仓 "}[level]
    next_text = f"（适用于 {_fmt_mmdd(next_date)}）" if next_date else ""
    prefix = [f"## {prefix_tag}VCP 收盘扫描 {_fmt_day(date)}{next_text}", "", *header, ""]
    top_n = int(config.RISK.TOP_N)
    for idx, cand in enumerate(candidates[:top_n]):
        prefix += _candidate_lines(idx, cand, level)
        prefix.append("")
    compact = list(getattr(res, "compact_list", None) or [])[: int(config.RISK.COMPACT_N)]
    compact_block = ["### 其他候选（简表）", "", *[_compact_line(item) for item in compact]] if compact else []
    summary_prefix = {"正常": "", "减半": "减半 ", "暂停": "暂停 "}[level]
    summary = _short_summary(f"{summary_prefix}VCP {_fmt_hhmmss(date)} 候选{len(candidates)}只")
    return summary, _assemble(prefix, compact_block, tail)


def format_daily(rep, res) -> tuple[str, str]:
    """生成每日报告（§5 模板）：返回 (summary, markdown)。

    只启用 VCP 且验证状态为「通过」时沿用原有版式（与既有 golden 文件逐字一致）；
    多策略或出现「观察」状态时按策略分节（STRATEGIES §2.6）。
    §6.2：只有「通过 / 观察」的策略会推送候选股；未通过（或未验证）的策略不推送、只算影子交易。
    """
    if getattr(res, "rotation", None) is not None:
        return _format_rotation_daily(rep, res)
    sections = list(getattr(res, "sections", None) or [])
    if sections:
        pushable, blocked = pushable_sections(sections)
        if not pushable:
            return _format_blocked(rep, res, blocked)
        legacy = (
            len(pushable) == 1
            and str(pushable[0].name) == "vcp"
            and str(getattr(pushable[0], "status", "")) == "通过"
            and not blocked
        )
        if not legacy:
            return _format_daily_sections(rep, res, pushable, blocked)
        return _format_legacy_vcp(rep, res)
    return _format_legacy_vcp(rep, res)


ROTATION_DISCIPLINE = (
    "> 全部委托在集合竞价（9:15–9:25）挂限价单：买入开盘价高于限价就不买；"
    "卖出开盘价低于限价当天不卖，次日继续挂。实际成交与推算不同时，用 `python main.py rotation-book` 修正账本。"
    "仅供参考，不构成投资建议。"
)


def _stock_label(code: int, names: dict) -> str:
    """'600000 浦发银行'（没有名称时只写代码）。"""
    name = str(names.get(int(code), "") or "").strip()
    return f"{int(code):06d} {name}" if name else f"{int(code):06d}"


def _rotation_position_text(order, equity) -> str:
    """买入委托的仓位（约）= 股数 × 限价 ÷ 当前总资产；算不出时给“-”。"""
    total = _as_float(equity)
    if not total or total <= 0:
        return "仓位约 -"
    pct = float(order.shares) * float(order.limit) / total
    return f"仓位约 {pct * 100:.1f}%"


def _year_realized_text(rot) -> str:
    """本年度已实现盈亏（百分比）：本年度已实现盈亏 ÷ 本年初权益（账本首次记录该年时的收盘权益）。"""
    book = getattr(rot, "book", None)
    realized = getattr(book, "realized", None) or {}
    base = getattr(book, "realized_base", None) or {}
    year = int(getattr(rot, "date", 0) or 0) // 10000
    try:
        pnl = float(realized.get(year, 0.0) or 0.0)
        base_value = float(base.get(year, 0.0) or 0.0)
    except (TypeError, ValueError):
        pnl, base_value = 0.0, 0.0
    if base_value <= 0:
        base_value = float(config.ROTATION.CAPITAL)
    pct = pnl / base_value
    if pct > 0:
        return f"+{pct * 100:.1f}%"
    if pct < 0:
        return f"-{abs(pct) * 100:.1f}%"
    return "0.0%"


def _rotation_order_lines(rot) -> list[str]:
    """明日卖出 / 明日买入清单。"""
    names, notes, inds = rot.names, rot.ex_notes, rot.industries
    equity = float(getattr(rot, "equity", 0.0) or 0.0)
    lines = ["### 明日卖出（集合竞价限价卖出全部）", ""]
    for o in rot.orders.sells:
        tag = "（上次未成交，重挂）" if o.retry else ""
        lines.append(f"- **{_stock_label(o.code, names)}** · {o.shares:,} 股 · 限价 **{o.limit:.2f}** · {o.reason}{tag}")
        if notes.get(int(o.code)):
            lines.append(f"  - ⚠ 次日除权：{notes[int(o.code)]}（限价请按除权后的昨收 × 0.97 重算）")
    if not rot.orders.sells:
        lines.append("- 无")
    lines += ["", "### 明日买入（集合竞价限价买入）", ""]
    for o in rot.orders.buys:
        ind = str(inds.get(int(o.code), "") or "").strip()
        tail = f" · {ind}" if ind else ""
        lines.append(
            f"- **{_stock_label(o.code, names)}** · {_rotation_position_text(o, equity)} · 限价 **{o.limit:.2f}** · "
            f"总分前 {max((1 - o.pct) * 100, 0.01):.1f}%{tail}"
        )
        if notes.get(int(o.code)):
            lines.append(f"  - ⚠ 次日除权：{notes[int(o.code)]}（限价请按除权后的昨收 × 1.02 重算）")
    if not rot.orders.buys:
        lines.append("- 无")
    return lines


def _rotation_fill_lines(rot) -> list[str]:
    """今天结算的委托（按回测成交规则推算）。"""
    if not rot.fills:
        return []
    lines = ["", f"### 今日结算（{_fmt_day(rot.settled_date)} 开盘，按回测规则推算）", ""]
    for f in rot.fills:
        side = "买入" if f.side == "buy" else "卖出"
        label = _stock_label(f.code, rot.names)
        if f.filled:
            extra = f" · 盈亏 {_money(f.pnl)} 元" if f.side == "sell" else ""
            lines.append(f"- {side} {label} {f.shares:,} 股 @{f.price:.3f}（成交）{extra}")
        else:
            why = f.reason if f.reason == "现金不足" else (f"开盘 {f.open:.2f}，限价 {f.limit:.2f}" if f.open > 0 else "停牌")
            lines.append(f"- {side} {label} 未成交（{why}）")
    return lines


def _rotation_holding_lines(rot, slots: int) -> list[str]:
    """持仓与本年度已实现盈亏。"""
    lines = ["", f"### 持仓（{len(rot.holdings)}/{slots}）", ""]
    for row in rot.holdings:
        label = _stock_label(row["code"], rot.names)
        close = _as_float(row.get("last_close"))
        pct = _as_float(row.get("pct"))
        bits = [f"{row['shares']:,} 股", f"成本 {row['entry_price']:.2f}", f"{_fmt_day(row['entry_date'])} 买入",
                f"持有 {row['held_days']} 天" if row["held_days"] < 10**5 else "持有很久"]
        if close is not None:
            bits.append(f"现价 {close:.2f}（{row['pnl_pct'] * 100:+.1f}%）")
        if pct is not None:
            bits.append(f"总分前 {max((1 - pct) * 100, 0.01):.1f}%")
        lines.append(f"- {label} · " + " · ".join(bits))
    if not rot.holdings:
        lines.append("- 空仓")
    lines += ["", f"- 本年度已实现盈亏：{_year_realized_text(rot)}"]
    lines += [f"- ⚠ {w}" for w in rot.warnings]
    return lines


def _format_rotation_daily(rep, res) -> tuple[str, str]:
    """短线轮动的每日报告：明日卖出 / 明日买入 / 今日结算 / 持仓 / 本年度已实现盈亏。"""
    rot = res.rotation
    date = int(getattr(res, "date", 0) or getattr(rep, "date", 0) or rot.date)
    n_stocks = int(getattr(rep, "n_stocks", 0) or 0)
    ex_events = list(getattr(rep, "ex_events", None) or [])
    stats = f"数据源 {_source_text(getattr(rep, 'source', ''))} · 更新 {n_stocks:,} 只 · 今日除权 {len(ex_events)} 只"
    lines = [f"## 短线轮动 · {_fmt_day(date)}", "", stats, ""]
    lines += _rotation_order_lines(rot)
    lines += _rotation_fill_lines(rot)
    lines += _rotation_holding_lines(rot, int(config.ROTATION.SLOTS))
    lines.append("")
    summary = _short_summary(f"轮动 {_fmt_mmdd(date)} 卖{len(rot.orders.sells)}买{len(rot.orders.buys)}")
    return summary, _assemble(lines, [], [*_holdings_tail(res), ROTATION_DISCIPLINE])


HOLDINGS_TITLE = "### 持仓（holdings.csv）"


def _holding_ma_detail(row: dict) -> str:
    """收盘价与均线的关系（T19：「是否收盘跌破 MA20 或 MA10」）。"""
    bits = []
    close = _as_float(row.get("last_close"))
    for flag_key, value_key, window_key, fallback in (
        ("below_ma20", "trail_ma_value", "trail_ma", 20),
        ("below_ma10", "tight_ma_value", "tight_ma", 10),
    ):
        if not bool(row.get(flag_key)):
            continue
        value = _as_float(row.get(value_key))
        window = int(row.get(window_key) or fallback)
        if close is not None and value is not None:
            bits.append(f"收盘 {close:.2f} 低于 MA{window} {value:.2f}")
        else:
            bits.append(f"收盘跌破 MA{window}")
    if not bits:
        return ""
    return "；".join(bits) + " → 次日开盘卖出"


def _holding_line(row: dict) -> list[str]:
    """一条持仓提醒（T19）：止损价、保本上移、均线、时间止损、次日开盘卖出、次日除权。"""
    code = int(row.get("code") or 0)
    name = str(row.get("name") or "").strip()
    head = f"- **{code:06d} {name}**" if name else f"- **{code:06d}**"
    head += f" · {int(row.get('shares') or 0)} 股 · 成本 {float(row.get('entry_price') or 0.0):.2f}"
    if int(row.get("entry_date") or 0):
        head += f" · 入场 {_fmt_day(int(row['entry_date']))}"
    lines = [head]
    notes = [str(note) for note in (row.get("notes") or []) if note]
    status = str(row.get("status") or "ok")
    if status != "ok":
        lines.append(f"  - 状态：{status}")
        return lines + [f"  - {note}" for note in notes]
    stop = float(row.get("stop") or 0.0)
    stop0 = float(row.get("stop0") or 0.0)
    stop_text = f"  - 止损 ≤ **{stop:.2f}**"
    if bool(row.get("breakeven_moved")):
        stop_text += f"（已上移保本，原 {stop0:.2f}）"
    take_profit = float(row.get("take_profit") or 0.0)
    if take_profit > 0.0:
        stop_text += f" · 止盈 ≥ {take_profit:.2f}"
    lines.append(stop_text)
    ma_bits = []
    if int(row.get("trail_ma") or 0):
        ma_bits.append(f"MA{int(row['trail_ma'])}")
    if bool(row.get("tightened")) and int(row.get("tight_ma") or 0):
        ma_bits.append(f"已改用 MA{int(row['tight_ma'])}")
    if ma_bits:
        lines.append("  - 均线离场：" + "，".join(ma_bits))
    ma_detail = _holding_ma_detail(row)
    if ma_detail:
        lines.append(f"  - {ma_detail}")
    pending = str(row.get("pending") or "")
    if pending:
        lines.append(f"  - ⛔ **次日开盘卖出**（{pending}）")
    elif int(row.get("exit_date") or 0):
        lines.append(
            f"  - ⚠ 按规则应已于 {_fmt_day(int(row['exit_date']))} 以 "
            f"{float(row.get('exit_price') or 0.0):.2f} 离场（{row.get('exit_reason') or '-'}），请核对是否已卖出"
        )
    due = int(row.get("time_stop_due") or 0)
    if due:
        left = int(row.get("time_stop_days_left") or 0)
        tail = "（今日到期）" if left <= 0 else f"（还剩 {left} 个交易日）"
        lines.append(f"  - 时间止损：{_fmt_day(due)} 开盘卖出{tail}")
    if bool(row.get("is_st")):
        lines.append("  - ⚠ 已被 ST：次日开盘卖出")
    ex_note = str(row.get("ex_note") or "").strip()
    if ex_note:
        lines.append(f"  - ⚠ 次日除权：{ex_note}")
    lines += [f"  - {note}" for note in notes]
    return lines


def format_holdings(rows) -> str:
    """T19 持仓提醒段落；没有持仓时返回空字符串（日报版式与既有 golden 文件逐字一致）。"""
    items = [row for row in (rows or []) if row]
    if not items:
        return ""
    lines = [HOLDINGS_TITLE, ""]
    for row in items:
        lines += _holding_line(row)
    return "\n".join(lines)


def _holdings_tail(res) -> list[str]:
    """把 T19 的持仓段落放到报告的尾部（离场纪律之前）；没有持仓时为空。"""
    text = format_holdings(getattr(res, "holdings", None) or [])
    return (text.split("\n") + [""]) if text else []


def format_correction(rep, res, reason: str) -> tuple[str, str]:
    """更正推送（§5）：标题「更正 · YYYY-MM-DD」，说明原因并附更正后的完整报告。"""
    date = int(getattr(res, "date", 0) or getattr(rep, "date", 0) or 0)
    _, report = format_daily(rep, res)
    head = [f"## 更正 · {_fmt_day(date)}", "", f"原因：{reason}", "", "以下为更正后的完整报告：", ""]
    return _short_summary(f"更正 VCP {_fmt_hhmmss(date)}"), _truncate_content("\n".join(head) + report)


def send_daily(rep, res) -> bool:
    """格式化并发送每日报告；返回是否发送成功。"""
    summary, md = format_daily(rep, res)
    return send_markdown(summary, md)


def send_correction(rep, res, reason: str) -> bool:
    """发送更正推送（每日抽检发现数据不一致时）。"""
    summary, md = format_correction(rep, res, reason)
    return send_markdown(summary, md)


def format_strategy_health(rows, date: int = 0) -> str:
    """每周「策略体检」（§6.4）：每个策略在验证日期之后与最近 60 个交易日的影子交易统计。"""
    lines = [f"## 策略体检 {_fmt_day(date)}" if date else "## 策略体检", ""]
    if not rows:
        lines.append("- 没有已注册策略")
        return "\n".join(lines)
    lines += [
        "| 策略 | 状态 | 前向笔数 | 前向期望 R | 前向最大连亏 | 近 60 日笔数 | 近 60 日期望 R | 提示 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        status = str(row.get("status") or "-")
        icon = {"通过": "✅", "观察": "🟡", "未通过": "❌"}.get(status, "")
        lines.append(
            f"| {row.get('label', '')}（{row.get('name', '')}） | {icon} {status} | {int(row.get('forward_n', 0) or 0)} | "
            f"{_as_float_text(row.get('forward_expectancy_r'))} | {int(row.get('forward_max_consec_losses', 0) or 0)} | "
            f"{int(row.get('recent60_n', 0) or 0)} | {_as_float_text(row.get('recent60_expectancy_r'))} | "
            f"{row.get('warning', '') or '-'} |"
        )
    lines += ["", "> 前向 = 验证日期之后的影子交易（没有被调参污染）；即使验证通过，也建议先只看推送、不用真钱 1–2 个月。"]
    return "\n".join(lines)


def _as_float_text(value) -> str:
    """数值显示（NaN / None 显示 '-'）。"""
    number = _as_float(value)
    return "-" if number is None else f"{number:+.2f}"


def send_report(title: str, md: str) -> bool:
    """发送通用报告（对账周报、回测摘要）；``md`` 没有标题时自动补 ``## title``。"""
    text = str(md or "").strip()
    if not text.startswith("#"):
        text = f"## {title}\n\n{text}"
    return send_markdown(title, text)


