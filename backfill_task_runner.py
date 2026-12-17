#!/usr/bin/env python3
"""逐日回补调度任务（scheduler / profile 等定时任务，2026-12-17 定稿）。

为什么不用静态任务清单：
    `market_scheduler.GLOBAL_TASKS` 与 `system/` 下的 timer / plist 随业务变化，
    本脚本**不硬编码任务名/脚本名/日期参数**，每次运行时动态发现：
      ① `market_scheduler.GLOBAL_TASKS`（任务名 / 脚本 / cron / 超时）
         + `GLOBAL_TASK_KWARGS`（任务附加 run() kwargs）
      ② `system/*.timer` + 对应 `.service` 的 `ExecStart=`（systemd 独立定时单元）
      ③ `system/*.plist` 的 `StartCalendarInterval` + `ProgramArguments`（launchd，macOS）
      ④ 脚本能力用 AST 探测 `run()` 签名（不 import 脚本，无副作用）：
         - 有 `as_of`                → 注入 as_of=D
         - 有 `start` + `end`        → 注入 start=D, end=D
         - 有 `days`（日期列表注解） → 注入 days=[D]
         - 有 `snapshot_date`        → 注入 snapshot_date=D
         - 有 `trade_date`           → 注入 trade_date=D
         - `**kwargs` 且读 trade_date → 注入 trade_date='YYYY-MM-DD'
         - 脚本模块级 `REPLAYABLE = False` 是否决标记（快照源/决定不回补），
           优先于签名判断；`REPLAY_NOTE` 为原因说明。
         - 其余（无 `run()` 或无可注入日期参数）→ 自动跳过并在汇总报告原因。

两阶段（对使用者：只跑本脚本，无需手动关心上游依赖）：
    · 阶段 0 数据采集回补：按区间一次性调用既有 backfill_* 脚本
      （a 日线/成交额、a 估值、hk 日线/成交额、基准、融资融券；见 DATA_STAGE_STEPS）。
      先补齐上游数据，再进入计算——避免在缺失数据上计算。
    · 阶段 1 逐日计算回补：动态发现 scheduler/profile 等定时任务并按时间序逐日回放。
筛选与顺序（时间序 ≈ 依赖序，见 market_scheduler 三条铁律）：
    · 交易日枚举：`public.trading_calendar`（is_open=true 的市场并集），升序；
      只跑 `D < today`（当日交给正常调度，避免双跑）。
    · 每个任务按 cron / calendar 判断在 D 是否触发：
      - 当日 0 次 → 不排入；
      - 当日 >1 次（盘中/分钟级/每小时）→ 跳过并记“每日多次”；
      - 当日恰好 1 次 → 排入，按触发时刻排序（同刻按调度声明顺序）。
    · 每个 (日期, 任务) 一个独立子进程，单日单任务失败不中断后续；
      `--dry-run` 只打印两阶段计划不执行。
    · 子进程内屏蔽 monitor_collector 的 collection_task_log 埋点，避免回补记录
      污染 `task_stall` 的“最近成功时间”判定。
    · 进度落 `log/backfill_task_runner_state.json`，默认跳过已 ok 的 (日期,任务,脚本)
      与已完成的区间数据步，`--force` 强制重跑；flock 防止两个回补实例并发。
    · 阶段 0 任一步失败会中止阶段 1（防止残缺数据被算进历史），修复后重跑续跑。

用法（务必用项目 venv 的 python3 运行，使子进程导入与依赖一致）：
    .venv/bin/python3 backfill_task_runner.py --start 2026-12-03 --end 2026-12-15 --dry-run
    .venv/bin/python3 backfill_task_runner.py --start 2026-12-03 --end 2026-12-15
    .venv/bin/python3 backfill_task_runner.py --start 2026-12-03 --end 2026-12-15 --skip-data  # 只跑计算
    .venv/bin/python3 backfill_task_runner.py --start 2026-12-03 --end 2026-12-15 --tasks 市场状态计算,compute_profile.py
"""
from __future__ import annotations

import argparse
import ast
import datetime as dt
import fcntl
import importlib
import json
import os
import plistlib
import re
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from log_utils import setup_logger  # noqa: E402

log = setup_logger("backfill_task_runner")

TZ = ZoneInfo("Asia/Hong_Kong")
STATE_FILE = ROOT / "log" / "backfill_task_runner_state.json"
LOCK_FILE = ROOT / "log" / "backfill_task_runner.lock"
DEFAULT_TIMEOUT = 3600

# ── 阶段 0：数据采集层回补（复用既有 backfill_* 脚本，按区间一次性执行）──────
# 对使用者：只需执行本 runner，内部先补数据采集、再补逐日计算。
# 命令参数里 {start} / {end} 由 --start / --end 替换。
# 顺序有依赖：先落 a_daily_quote 基础行（backfill_a_market_turnover），再补其估值列
# （backfill_a_valuation 依赖当日 a_daily_quote 行选取交易日）。
# 说明：
#   - backfill_hk_market_turnover.py 只有 --start（无 --end），会从 start 拉到今日
#     （幂等 upsert；多拉几天不影响结果）。
#   - 这里只放「按日期区间可回补」的数据层脚本；无历史源的实时快照
#     （daily_short_selling / daily_cbbc / tick 衍生表等）无法回补，不在此列。
#   - backfill_hk_market_val.py（HK 估值列历史，无日期参数、全市场逐股百度源，耗时大）
#     与 backfill_daily_quote.py（daily_quote 单票+天数，非计算层依赖）未纳入默认阶段 0。
DATA_STAGE_STEPS: list[tuple[str, str, list[str], int]] = [
    ("A股日线+成交额（a_daily_quote / a_daily_market_turnover）",
     "backfill_a_market_turnover.py", ["--start", "{start}", "--end", "{end}"], 21600),
    ("A股估值列（a_daily_quote PE/PB/市值）",
     "backfill_a_valuation.py", ["--start", "{start}", "--end", "{end}"], 3600),
    ("港股日线+成交额（hk_daily_quote / daily_market_turnover）",
     "backfill_hk_market_turnover.py", ["--start", "{start}"], 21600),
    ("基准指数（daily_benchmark）",
     "backfill_benchmark.py", ["--start", "{start}", "--end", "{end}"], 3600),
    ("融资融券（daily_margin_balance）",
     "backfill_margin_balance.py", ["--start", "{start}", "--end", "{end}"], 3600),
]


def _data_stage_cmd(script: str, args_tpl: list[str], start: dt.date, end: dt.date) -> list[str]:
    return [sys.executable, str(ROOT / script)] + [
        a.replace("{start}", start.isoformat()).replace("{end}", end.isoformat())
        for a in args_tpl
    ]


def print_data_stage_plan(start: dt.date, end: dt.date) -> None:
    print("\n【阶段 0：数据采集回补（区间一次性）】")
    for name, script, args_tpl, timeout in DATA_STAGE_STEPS:
        cmd = _data_stage_cmd(script, args_tpl, start, end)
        shown = " ".join(cmd[1:])
        print(f"  {name}\n    -> {shown}  (timeout={timeout}s)")


def run_data_stage(start: dt.date, end: dt.date, state: dict, force: bool) -> int:
    """执行阶段 0 数据采集回补；返回失败步数。"""
    log.info("== 阶段 0：数据采集回补（%s ~ %s）==", start, end)
    failed = 0
    for name, script, args_tpl, timeout in DATA_STAGE_STEPS:
        key = f"DATA|{start.isoformat()}|{end.isoformat()}|{script}"
        if not force and state.get(key, {}).get("status") == "ok":
            log.info("  [数据] %s 已完成，跳过（--force 可重跑）", name)
            continue
        cmd = _data_stage_cmd(script, args_tpl, start, end)
        log.info("  [数据] %s 开始: %s", name, " ".join(cmd[1:]))
        t0 = time.monotonic()
        err = ""
        try:
            rc = subprocess.run(cmd, cwd=str(ROOT), timeout=timeout).returncode
            if rc != 0:
                err = f"exit code {rc}"
        except subprocess.TimeoutExpired:
            err = f"timeout>{timeout}s"
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
        dur = time.monotonic() - t0
        status = "ok" if not err else "fail"
        state[key] = {
            "status": status,
            "duration_s": round(dur, 2),
            "at": dt.datetime.now().isoformat(timespec="seconds"),
            **({"error": err} if err else {}),
        }
        _save_state(state)
        if status == "ok":
            log.info("  [数据] %s 完成（%.1fs）", name, dur)
        else:
            failed += 1
            log.error("  [数据] %s 失败（%s, %.1fs）", name, err, dur)
    return failed

_PROBE_CACHE: dict[str, dict] = {}


# ── 脚本回补能力探测（AST，不 import）────────────────────────────────────
def probe_script(script: str) -> dict:
    """返回 {'replayable': bool, 'mode': str|None, 'note': str}。"""
    if script in _PROBE_CACHE:
        return _PROBE_CACHE[script]
    out = _probe_script_uncached(script)
    _PROBE_CACHE[script] = out
    return out


def _probe_script_uncached(script: str) -> dict:
    path = ROOT / script
    if not path.exists():
        return {"replayable": False, "mode": None, "note": "脚本不存在"}
    try:
        src = path.read_text(encoding="utf-8", errors="ignore")
        tree = ast.parse(src)
    except Exception as e:  # noqa: BLE001
        return {"replayable": False, "mode": None, "note": f"AST 解析失败: {type(e).__name__}: {e}"}

    replayable_mark = None
    note = ""
    for node in tree.body:
        targets = []
        if isinstance(node, ast.Assign):
            targets = [t for t in node.targets if isinstance(t, ast.Name)]
            value_node = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target]
            value_node = node.value
        else:
            continue
        for t in targets:
            if t.id == "REPLAYABLE" and value_node is not None:
                try:
                    replayable_mark = bool(ast.literal_eval(value_node))
                except Exception:  # noqa: BLE001
                    pass
            elif t.id == "REPLAY_NOTE" and value_node is not None:
                try:
                    note = str(ast.literal_eval(value_node))
                except Exception:  # noqa: BLE001
                    pass

    if replayable_mark is False:
        return {"replayable": False, "mode": None,
                "note": note or "模块声明 REPLAYABLE=False"}

    run_def = None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "run":
            run_def = node
            break
    if run_def is None:
        return {"replayable": False, "mode": None,
                "note": note or "脚本无 run() 入口"}

    args = run_def.args
    pos = list(args.posonlyargs) + list(args.args)
    defaults = [None] * (len(pos) - len(args.defaults)) + list(args.defaults)
    params: dict[str, str] = {}
    for a, d in zip(pos, defaults):
        params[a.arg] = ast.unparse(a.annotation) if a.annotation else ""
    for a in args.kwonlyargs:
        params[a.arg] = ast.unparse(a.annotation) if a.annotation else ""

    mode = None
    if "as_of" in params:
        mode = "as_of"
    elif "start" in params and "end" in params:
        mode = "start_end"
    elif "days" in params:
        ann = params["days"].lower()
        if "list" in ann or "date" in ann:
            mode = "days"
    if mode is None:
        if "snapshot_date" in params:
            mode = "snapshot_date"
        elif "trade_date" in params:
            mode = "trade_date"
        elif args.kwarg is not None:
            kw = re.escape(args.kwarg.arg)
            if re.search(rf"\b{kw}\.get\(\s*[\"']trade_date[\"']", src):
                mode = "trade_date_str"

    if mode is None:
        return {"replayable": False, "mode": None,
                "note": note or "run() 无可注入日期参数（快照/实时类不可历史回补）"}
    return {"replayable": True, "mode": mode, "note": note}


# ── 调度声明动态发现 ─────────────────────────────────────────────────────
@dataclass
class TaskDef:
    name: str
    script: str
    source: str                 # scheduler | timer | plist
    order: int
    timeout: int
    kwargs: dict = field(default_factory=dict)
    codes: list | None = None
    replayable: bool = False
    mode: str | None = None
    note: str = ""
    trigger: object | None = None     # APScheduler CronTrigger（cron 类）
    calendar: list | None = None      # [(frozenset(weekdays 0=Mon..6=Sun), hour, minute)]


def _make_task(name: str, script: str, source: str, order: int, timeout: int,
               kwargs: dict | None = None, codes=None, trigger=None, calendar=None) -> TaskDef:
    p = probe_script(script)
    return TaskDef(
        name=name, script=script, source=source, order=order,
        timeout=int(timeout or DEFAULT_TIMEOUT), kwargs=dict(kwargs or {}),
        codes=codes, replayable=p["replayable"], mode=p["mode"], note=p["note"],
        trigger=trigger, calendar=calendar,
    )


def _discover_from_scheduler(tasks: list[TaskDef], start_order: int) -> int:
    """从 market_scheduler.GLOBAL_TASKS 读取任务（import 时仅读 realtime_collect_target）。"""
    import market_scheduler as ms
    from apscheduler.triggers.cron import CronTrigger

    order = start_order
    task_kwargs = getattr(ms, "GLOBAL_TASK_KWARGS", {}) or {}

    # ① 按股票注册的收盘采集 / extras（MARKET_PRESETS，build_scheduler 逐只注册）
    for stock in getattr(ms, "STOCKS", []):
        code = stock["code"]
        market = stock["market"]
        norm = "A" if market in ("SH", "SZ") else market
        preset = getattr(ms, "MARKET_PRESETS", {}).get(norm) or {}
        daily = preset.get("daily")
        if daily:
            try:
                trigger = CronTrigger(timezone=TZ, **dict(daily["time"]))
            except Exception as e:  # noqa: BLE001
                log.warning("收盘采集-%s 的 cron 无法解析（%s）→ 跳过", code, e)
                trigger = None
            if trigger is not None:
                for sc in daily.get("modules", []):
                    tasks.append(_make_task(
                        name=f"收盘采集-{code}", script=sc, source="scheduler",
                        order=order, timeout=180, codes=[code], trigger=trigger,
                    ))
                    order += 1
        for extra_name, sc, cron_args in preset.get("extras", []):
            try:
                trigger = CronTrigger(timezone=TZ, **dict(cron_args))
            except Exception as e:  # noqa: BLE001
                log.warning("%s-%s 的 cron 无法解析（%s）→ 跳过", extra_name, code, e)
                continue
            tasks.append(_make_task(
                name=f"{extra_name}-{code}", script=sc, source="scheduler",
                order=order, timeout=180, codes=[code], trigger=trigger,
            ))
            order += 1

    # ② 全局任务
    for entry in getattr(ms, "GLOBAL_TASKS", []):
        name, script, cron, codes, force, market, timeout = entry
        scripts = script if isinstance(script, list) else [script]
        kw = dict(task_kwargs.get(name) or {})
        try:
            trigger = CronTrigger(timezone=TZ, **dict(cron))
        except Exception as e:  # noqa: BLE001
            log.warning("调度任务 %s 的 cron 无法解析（%s）→ 跳过: %r", name, e, cron)
            continue
        for sc in scripts:
            tasks.append(_make_task(
                name=name, script=sc, source="scheduler", order=order,
                timeout=timeout, kwargs=kw, codes=list(codes) if isinstance(codes, (list, tuple)) else codes,
                trigger=trigger,
            ))
            order += 1
    return order


_WEEKDAY_NAMES = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def _parse_weekday_spec(spec: str) -> frozenset:
    spec = spec.strip().lower()
    if spec in ("*", "*-*-*", "daily"):
        return frozenset(range(7))
    out = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part or ".." in part:
            sep = ".." if ".." in part else "-"
            a, b = part.split(sep, 1)
            ia, ib = _WEEKDAY_NAMES[a[:3]], _WEEKDAY_NAMES[b[:3]]
            i = ia
            while True:
                out.add(i)
                if i == ib:
                    break
                i = (i + 1) % 7
        else:
            out.add(_WEEKDAY_NAMES[part[:3]])
    return frozenset(out)


def _parse_oncalendar(expr: str) -> list:
    """解析常见 systemd OnCalendar（如 `Mon-Fri 17:30:00` / `*-*-* 17:30:00`）。"""
    toks = expr.strip().split()
    if len(toks) == 1:
        if toks[0].lower() == "daily":
            return [(frozenset(range(7)), 0, 0)]
        day_spec, time_spec = "*", toks[0]
    else:
        day_spec, time_spec = toks[0], toks[1]
    m = re.match(r"^(\d{1,2}):(\d{2})(?::\d{2})?$", time_spec)
    if not m:
        raise ValueError(f"不支持的时间格式: {time_spec!r}")
    return [(_parse_weekday_spec(day_spec), int(m.group(1)), int(m.group(2)))]


def _discover_external_units(tasks: list[TaskDef], start_order: int) -> int:
    """从 system/*.timer（systemd）+ system/*.plist（launchd）发现独立定时脚本。"""
    sysdir = ROOT / "system"
    if not sysdir.is_dir():
        return start_order
    order = start_order
    seen: set[tuple] = set()

    def _canon_cal(cal: list) -> tuple:
        """规范化日历为 {(hour,minute): 排序后的 weekday 集合}，使 timer 范围写法
        （Mon-Fri）与 plist 逐日写法（Weekday 1..5 各自一行）能判定为同一定时。"""
        per_hm: dict[tuple[int, int], set[int]] = {}
        for w, h, m in cal:
            per_hm.setdefault((h, m), set()).update(w)
        return tuple(sorted((hm, tuple(sorted(ws))) for hm, ws in per_hm.items()))

    # ① systemd timer + service
    for timer in sorted(sysdir.glob("*.timer")):
        try:
            text = timer.read_text(encoding="utf-8", errors="ignore")
            unit_m = re.search(r"^\s*Unit\s*=\s*(\S+)", text, re.M)
            oncal_lines = re.findall(r"^\s*OnCalendar\s*=\s*(.+?)\s*$", text, re.M)
            if not oncal_lines:
                continue
            cal: list = []
            for line in oncal_lines:
                cal.extend(_parse_oncalendar(line))
            scripts: list[str] = []
            if unit_m:
                svc = sysdir / unit_m.group(1).strip()
                if svc.exists():
                    stext = svc.read_text(encoding="utf-8", errors="ignore")
                    for line in stext.splitlines():
                        s = line.strip()
                        if s.startswith("ExecStart="):
                            for sc in re.findall(r"([A-Za-z0-9_][A-Za-z0-9_-]*\.py)\b", s):
                                if sc not in scripts:
                                    scripts.append(sc)
            for sc in scripts:
                key = (sc, _canon_cal(cal))
                if key in seen:
                    continue
                seen.add(key)
                tasks.append(_make_task(
                    name=f"{timer.name}: {sc}", script=sc, source="timer",
                    order=order, timeout=DEFAULT_TIMEOUT, calendar=cal,
                ))
                order += 1
        except Exception as e:  # noqa: BLE001
            log.warning("解析 timer %s 失败（跳过）: %s", timer.name, e)

    # ② launchd plist
    for pf in sorted(sysdir.glob("*.plist")):
        try:
            with open(pf, "rb") as fh:
                d = plistlib.load(fh)
            sci = d.get("StartCalendarInterval")
            if not sci:
                continue  # 常驻守护（KeepAlive/RunAtLoad）不是定时任务
            argc = d.get("ProgramArguments") or []
            text = " ".join(str(a) for a in argc)
            scripts = []
            for sc in re.findall(r"([A-Za-z0-9_][A-Za-z0-9_-]*\.py)\b", text):
                if sc not in scripts:
                    scripts.append(sc)
            if not scripts:
                continue
            entries = sci if isinstance(sci, list) else [sci]
            cal = []
            for e in entries:
                if not isinstance(e, dict):
                    continue
                wd = e.get("Weekday")
                if wd is None:
                    wds = frozenset(range(7))
                else:
                    # launchd: 0/7=Sun, 1=Mon ... 6=Sat → python Monday=0
                    wds = frozenset([(int(wd) - 1) % 7])
                hour = e.get("Hour")
                minute = int(e.get("Minute", 0) or 0)
                hours = list(range(24)) if hour is None else [int(hour)]
                for h in hours:
                    cal.append((wds, h, minute))
            if not cal:
                continue
            label = d.get("Label") or pf.stem
            for sc in scripts:
                key = (sc, _canon_cal(cal))
                if key in seen:
                    continue
                seen.add(key)
                tasks.append(_make_task(
                    name=f"{label}: {sc}", script=sc, source="plist",
                    order=order, timeout=DEFAULT_TIMEOUT, calendar=cal,
                ))
                order += 1
        except Exception as e:  # noqa: BLE001
            log.warning("解析 plist %s 失败（跳过）: %s", pf.name, e)
    return order


def discover_tasks() -> list[TaskDef]:
    tasks: list[TaskDef] = []
    order = _discover_from_scheduler(tasks, 0)
    order = _discover_external_units(tasks, order)
    return tasks


# ── 触发时刻计算 ─────────────────────────────────────────────────────────
def _fire_time(t: TaskDef, day: dt.date):
    """返回 None（当日不触发）/ 'multi'（当日>1次）/ datetime.time（恰好1次）。"""
    if t.trigger is not None:
        start = dt.datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=TZ)
        end = start + dt.timedelta(days=1)
        first = t.trigger.get_next_fire_time(None, start)
        if first is None or first >= end:
            return None
        second = t.trigger.get_next_fire_time(first, first)
        if second is not None and second < end:
            return "multi"
        return dt.time(first.hour, first.minute, first.second)
    if t.calendar:
        times = []
        for wds, h, m in t.calendar:
            if day.weekday() in wds:
                times.append(dt.time(h, m))
        times = sorted(set(times))
        if not times:
            return None
        if len(times) > 1:
            return "multi"
        return times[0]
    return None


def _trading_days(start: dt.date, end: dt.date) -> list[dt.date]:
    from db import get_conn

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT cal_date FROM public.trading_calendar "
                "WHERE is_open AND cal_date BETWEEN %s AND %s ORDER BY cal_date",
                (start, end),
            )
            return [r[0] for r in cur.fetchall()]


# ── 单任务执行（子进程入口）──────────────────────────────────────────────
def exec_one(argv: list[str]) -> int:
    """__exec__ 子进程入口：导入脚本并按其日期模式调用 run()。"""
    if len(argv) < 3:
        print("__exec__ 参数不足", file=sys.stderr)
        return 2
    script, d_s, mode = argv[0], argv[1], argv[2]
    codes = None
    extra: dict = {}
    i = 3
    while i < len(argv):
        if argv[i] == "--codes" and i + 1 < len(argv):
            try:
                codes = json.loads(argv[i + 1])
            except Exception:  # noqa: BLE001
                codes = None
            i += 2
        elif argv[i] == "--kwargs" and i + 1 < len(argv):
            try:
                extra = json.loads(argv[i + 1]) or {}
            except Exception:  # noqa: BLE001
                extra = {}
            i += 2
        else:
            i += 1

    # 屏蔽任务级监控埋点：避免回补记录写到 collection_task_log 被 task_stall 误读为最新成功
    try:
        import monitor_collector as _mc
        _mc.record_task_start = lambda *a, **k: None  # type: ignore[assignment]
        _mc.record_task_end = lambda *a, **k: None  # type: ignore[assignment]
        _mc.record_api_call = lambda *a, **k: None  # type: ignore[assignment]
    except Exception:  # noqa: BLE001
        pass

    try:
        day = dt.date.fromisoformat(d_s)
        modname = script[:-3] if script.endswith(".py") else script
        mod = importlib.import_module(modname)
        fn = getattr(mod, "run", None)
        if fn is None:
            print(f"[回补] {script} 无 run()", file=sys.stderr)
            return 2
        kw = dict(extra)
        if mode == "as_of":
            kw["as_of"] = day
        elif mode == "start_end":
            kw["start"] = day
            kw["end"] = day
        elif mode == "days":
            kw["days"] = [day]
        elif mode == "snapshot_date":
            kw["snapshot_date"] = day
        elif mode == "trade_date":
            kw["trade_date"] = day
        elif mode == "trade_date_str":
            kw["trade_date"] = d_s
        else:
            print(f"[回补] 未知日期注入模式: {mode}", file=sys.stderr)
            return 2
        if codes is not None:
            import inspect
            try:
                params = inspect.signature(fn).parameters
                if "codes" in params:
                    kw["codes"] = codes
            except (TypeError, ValueError):
                pass
        fn(**kw)
        return 0
    except SystemExit as e:  # 任务内部 sys.exit
        code = e.code
        return 0 if code in (None, 0) else (code if isinstance(code, int) else 1)
    except BaseException:  # noqa: BLE001
        traceback.print_exc()
        return 1


# ── 进度与并发锁 ─────────────────────────────────────────────────────────
def _load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            log.warning("状态文件损坏，按空状态处理: %s", STATE_FILE)
    return {}


def _save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def _acquire_lock():
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK_FILE, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("已有另一个回补实例在运行（锁 %s 被占用），退出。" % LOCK_FILE, file=sys.stderr)
        raise SystemExit(2)
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


# ── 主流程 ───────────────────────────────────────────────────────────────
def _build_plans(days: list[dt.date], tasks: list[TaskDef], filters: list[str]):
    plans = []
    skip_notes: dict[str, str] = {}
    skip_multi: set[str] = set()
    for day in days:
        plan = []
        for t in tasks:
            if filters and not any(f in t.name or f in t.script for f in filters):
                continue
            fire = _fire_time(t, day)
            if fire is None:
                continue
            if fire == "multi":
                skip_multi.add(t.script)
                continue
            if not t.replayable:
                skip_notes[t.script] = t.note or "不可回补"
                continue
            plan.append((fire, t.order, t))
        plan.sort(key=lambda x: (x[0], x[1]))
        plans.append((day, plan))
    return plans, skip_notes, skip_multi


def _run_one(t: TaskDef, day: dt.date) -> tuple[str, float, str]:
    cmd = [sys.executable, str(Path(__file__).resolve()), "__exec__",
           t.script, day.isoformat(), t.mode or ""]
    if t.codes is not None:
        cmd += ["--codes", json.dumps(t.codes)]
    if t.kwargs:
        cmd += ["--kwargs", json.dumps(t.kwargs, default=str, ensure_ascii=False)]
    t0 = time.monotonic()
    err = ""
    try:
        rc = subprocess.run(cmd, cwd=str(ROOT), timeout=t.timeout).returncode
        if rc != 0:
            err = f"exit code {rc}"
    except subprocess.TimeoutExpired:
        err = f"timeout>{t.timeout}s"
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"
    dur = time.monotonic() - t0
    return ("ok" if not err else "fail"), dur, err


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "__exec__":
        return exec_one(argv[1:])

    ap = argparse.ArgumentParser(description="按日期范围逐日回补调度任务（动态适配 scheduler/profile 等）")
    ap.add_argument("--start", required=True, help="起始日 YYYY-MM-DD（含）")
    ap.add_argument("--end", required=True, help="结束日 YYYY-MM-DD（含；today 及之后自动剔除）")
    ap.add_argument("--dry-run", action="store_true", help="只打印回补计划，不执行")
    ap.add_argument("--force", action="store_true", help="忽略已完成记录，强制重跑")
    ap.add_argument("--tasks", default=None, help="逗号分隔过滤：任务名或脚本名子串")
    ap.add_argument("--skip-data", action="store_true",
                    help="跳过阶段 0 数据采集回补，仅执行计算层回补")
    args = ap.parse_args(argv)

    try:
        start = dt.date.fromisoformat(args.start)
        end = dt.date.fromisoformat(args.end)
    except ValueError as e:
        print(f"日期格式错误（需 YYYY-MM-DD）: {e}", file=sys.stderr)
        return 2
    if start > end:
        print("--start 不能晚于 --end", file=sys.stderr)
        return 2
    filters = [s.strip() for s in (args.tasks or "").split(",") if s.strip()]

    tasks = discover_tasks()
    log.info("动态发现任务 %d 条（scheduler + timer/plist），共探测脚本 %d 个",
             len(tasks), len({t.script for t in tasks}))

    days_all = _trading_days(start, end)
    today = dt.date.today()
    days = [d for d in days_all if d < today]
    dropped = [d for d in days_all if d >= today]
    if dropped:
        log.info("剔除当日/未来交易日：%s（交给正常调度，避免双跑）",
                 ", ".join(d.isoformat() for d in dropped))
    if not days:
        log.warning("区间内没有可回补的历史交易日（%s ~ %s）", start, end)
        return 0

    plans, skip_notes, skip_multi = _build_plans(days, tasks, filters)

    if skip_notes:
        print("\n【不可回补脚本（自动跳过）】")
        for sc, note in sorted(skip_notes.items()):
            print(f"  - {sc}: {note}")
    if skip_multi:
        print("\n【每日触发多次，跳过（只回补每日一次类任务）】")
        print("  - " + ", ".join(sorted(skip_multi)))

    replayable_scripts = sorted({t.script for t in tasks if t.replayable})
    print("\n【可回补脚本】 " + (", ".join(replayable_scripts) or "（无）"))
    planned_scripts = sorted({t.script for _d, plan in plans for _f, _o, t in plan})
    print("【本次计划脚本】 " + (", ".join(planned_scripts) or "（无）"))

    if args.dry_run:
        if not args.skip_data:
            print_data_stage_plan(start, end)
        else:
            print("\n【阶段 0：已按 --skip-data 跳过】")
        print("\n【阶段 1：逐日计算回补】")
        for day, plan in plans:
            print(f"\n{day.isoformat()}  共 {len(plan)} 个任务")
            if not plan:
                print("  （无可回补任务）")
            for fire, _ord, t in plan:
                print(f"  {fire.strftime('%H:%M')}  {t.name}  [{t.script}]  mode={t.mode}")
        return 0

    _lock = _acquire_lock()
    state = _load_state()
    if not args.skip_data:
        data_failed = run_data_stage(start, end, state, args.force)
        if data_failed:
            log.error("阶段 0 数据采集回补有 %d 项失败，已中止阶段 1 计算回补"
                      "（避免在缺失数据上计算；修复后重跑）", data_failed)
            return 1
    total_ok = total_fail = total_skip = 0
    log.info("开始回补 %s ~ %s（%d 个交易日）", start, end, len(days))
    for day, plan in plans:
        if not plan:
            continue
        log.info("== %s：%d 个任务 ==", day.isoformat(), len(plan))
        for fire, _ord, t in plan:
            key = f"{day.isoformat()}|{t.name}|{t.script}"
            if not args.force and state.get(key, {}).get("status") == "ok":
                log.info("  %s [%s] 已完成，跳过（--force 可重跑）", fire.strftime("%H:%M"), t.name)
                total_skip += 1
                continue
            log.info("  %s [%s] 执行 %s (%s)...", fire.strftime("%H:%M"), t.name, t.script, t.mode)
            status, dur, err = _run_one(t, day)
            state[key] = {
                "status": status,
                "source": t.source,
                "duration_s": round(dur, 2),
                "at": dt.datetime.now().isoformat(timespec="seconds"),
                **({"error": err} if err else {}),
            }
            _save_state(state)
            if status == "ok":
                total_ok += 1
                log.info("  -> ok (%.1fs)", dur)
            else:
                total_fail += 1
                log.error("  -> FAIL (%s, %.1fs)", err, dur)
    log.info("回补结束：ok=%d fail=%d skip=%d", total_ok, total_fail, total_skip)
    return 1 if total_fail else 0


if __name__ == "__main__":
    sys.exit(main())
