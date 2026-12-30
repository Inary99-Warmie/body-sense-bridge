#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""body-sense-bridge Termux 身体感知前哨。

将小米手环/手表健康数据（心率、静息、血氧、压力、睡眠分期、午睡、步数、运动、
异常心搏、体测、可选经期探测）与可选本地天气整合为结构化状态快照，在本地零成本
完成变化与异常判断，仅在真正需要时唤醒 AI 前端（Operit / Webhook / 通用 Intent）。

用法:
  python poll.py login          # 本人通过浏览器确认登录小米健康
  python poll.py doctor         # 一键自检（存储、钥匙、小米云、天气、唤醒通路）
  python poll.py once           # 执行一轮同步与检测
  python poll.py run            # 常驻周期轮询
  python poll.py status         # 打印当前本地缓存快照
  python poll.py test-wake      # 发送一条测试消息验证前端唤醒通道
  python poll.py ping "内容"    # 直接通过 Termux:API 发一条手环震动消息
  python poll.py presence "话"  # 向守夜留痕本 presence.md 追加一条静默留痕
  python poll.py chat-mark      # 记录一次刚刚说过话的时间戳（last_chat.json）
"""

import asyncio
import hmac
import inspect
import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import keyring
from keyring.backend import KeyringBackend

HOME = Path(os.environ.get("HOME", str(Path.home())))
BASE_DIR = Path(os.environ.get("BODY_SENSE_HOME", str(HOME / "body-sense-bridge")))
DEFAULT_STATE_DIR = HOME / "storage" / "shared" / "body-sense-bridge"
KEYRING_FILE = BASE_DIR / "keyring.json"
CONFIG_FILE = BASE_DIR / "config.json"
LOG_FILE = BASE_DIR / "history.jsonl"
CURSOR_FILE = BASE_DIR / "event_cursor.json"

try:
    TZ = ZoneInfo("Asia/Shanghai")
except Exception:
    TZ = timezone(timedelta(hours=8))

KEYRING_SERVICE = "mi-fitness-mcp"
LOGIN_URL_ENDPOINT = "https://account.xiaomi.com/longPolling/loginUrl"
LOGIN_PREFIX = "&&&START&&&"
BROWSER_UA = (
    "Mozilla/5.0 (Linux; Android 14; Mobile) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)

# ---- 检测默认参数（可通过 config.json 覆盖）----
MIN_POLL_INTERVAL_MINUTES = 5  # 安全下限，防止高频拉取触发账号风控
DEFAULT_POLL_MINUTES = 15
BASELINE_DAYS = 7
HR_HIGH_DELTA = 25
HR_LOW_DELTA = 20
HR_FALLBACK_HIGH = 105
HR_FALLBACK_LOW = 42
HR_SUSTAIN_SAMPLES = 4
SPO2_LOW = 92
STRESS_HIGH = 65
STEPS_ACTIVE_DELTA = 800
SLEEP_ONSET_FLAT_ROUNDS = 3
ALERT_COOLDOWN_HOURS = 4
DEFAULT_DATA_GAP_MINUTES = 180
DEFAULT_WEATHER_DROP_C = 6.0

OPERIT_EXTERNAL_CHAT_ACTION = "com.ai.assistance.operit.EXTERNAL_CHAT"
OPERIT_WORKFLOW_ACTION = "com.ai.assistance.operit.TRIGGER_WORKFLOW"

FALLBACK_DATA_TYPES = [
    "heart_rate", "sleep", "stress", "spo2",
    "daily_activity", "body_measurement", "abnormal_heart_rate", "workout",
]

WMO_WEATHER_MAP = {
    0: ("晴", False),
    1: ("大部晴朗", False),
    2: ("多云", False),
    3: ("阴", False),
    45: ("雾", False),
    48: ("冻雾", False),
    51: ("小毛毛雨", True),
    53: ("毛毛雨", True),
    55: ("浓毛毛雨", True),
    56: ("冻毛毛雨", True),
    57: ("强冻毛毛雨", True),
    61: ("小雨", True),
    63: ("中雨", True),
    65: ("大雨", True),
    66: ("冻雨", True),
    67: ("强冻雨", True),
    71: ("小雪", True),
    73: ("中雪", True),
    75: ("大雪", True),
    77: ("雪粒", True),
    80: ("小阵雨", True),
    81: ("阵雨", True),
    82: ("强阵雨", True),
    85: ("小阵雪", True),
    86: ("强阵雪", True),
    95: ("雷阵雨", True),
    96: ("雷阵雨伴冰雹", True),
    99: ("强雷阵雨伴冰雹", True),
}


# ---------- Termux 专用 keyring 后端 ----------

class FileKeyring(KeyringBackend):
    """最小文件 keyring 后端：仅保存在私有目录且权限 600。"""

    priority = 1

    def __init__(self, path: Path):
        self._path = path

    def _load(self) -> dict:
        try:
            return json.loads(self._path.read_text("utf-8"))
        except (OSError, ValueError):
            return {}

    def _save(self, data: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
        try:
            os.chmod(self._path, 0o600)
        except OSError:
            pass

    def get_password(self, service: str, username: str):
        return self._load().get(service, {}).get(username)

    def set_password(self, service: str, username: str, password: str) -> None:
        data = self._load()
        data.setdefault(service, {})[username] = password
        self._save(data)

    def delete_password(self, service: str, username: str) -> None:
        data = self._load()
        data.get(service, {}).pop(username, None)
        self._save(data)


def install_file_keyring() -> None:
    backend = FileKeyring(KEYRING_FILE)
    try:
        keyring.set_keyring(backend)
    except Exception:
        from keyring.core import set_keyring
        set_keyring(backend)


# ---------- 配置与基础工具 ----------

def local_now() -> datetime:
    return datetime.now(TZ)


def _load_json(path: Path, default):
    try:
        return json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return default


def _save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")


def _to_num(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return v
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _parse_dt(ts_str: str | None, default_tz=TZ) -> datetime | None:
    if not ts_str:
        return None
    try:
        dt = datetime.fromisoformat(str(ts_str))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz)
        return dt.astimezone(default_tz)
    except (TypeError, ValueError):
        return None


def _median(vals):
    vs = sorted(vals)
    n = len(vs)
    if not vs:
        return None
    if n % 2:
        return vs[n // 2]
    a, b = vs[n // 2 - 1], vs[n // 2]
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return round((a + b) / 2, 1)
    return b


def load_user_config() -> dict:
    cfg = _load_json(CONFIG_FILE, {})
    return cfg if isinstance(cfg, dict) else {}


def get_state_paths(cfg: dict | None = None) -> tuple[Path, Path, Path, Path]:
    cfg = cfg if cfg is not None else load_user_config()
    raw_dir = cfg.get("state_dir")
    if raw_dir:
        sdir = Path(os.path.expanduser(str(raw_dir)))
    else:
        sdir = DEFAULT_STATE_DIR
    return sdir, sdir / "state.json", sdir / "baseline.json", sdir / "alert.json"


def get_extra_state_paths(cfg: dict | None = None) -> tuple[Path, Path]:
    sdir, _, _, _ = get_state_paths(cfg)
    return sdir / "presence.md", sdir / "last_chat.json"


def get_poll_interval_seconds(cfg: dict | None = None) -> int:
    cfg = cfg if cfg is not None else load_user_config()
    mins = _to_num(cfg.get("poll_interval_minutes"))
    if mins is None:
        mins = DEFAULT_POLL_MINUTES
    mins = max(MIN_POLL_INTERVAL_MINUTES, int(mins))
    return mins * 60


def is_quiet_hours(now: datetime, cfg: dict | None = None) -> bool:
    cfg = cfg if cfg is not None else load_user_config()
    qh = cfg.get("quiet_hours") or {}
    start = str(qh.get("start") or "23:00")
    end = str(qh.get("end") or "07:30")
    hhmm = now.strftime("%H:%M")
    if start <= end:
        return start <= hhmm < end
    return hhmm >= start or hhmm < end


def event_enabled(cfg: dict, key: str) -> bool:
    flags = cfg.get("events_enabled")
    if not isinstance(flags, dict):
        return True
    return bool(flags.get(key, True))


def notify(title: str, content: str, high: bool = False) -> None:
    if shutil.which("termux-notification"):
        cmd = ["termux-notification", "--title", title, "--content", content]
        if high:
            cmd.extend(["--priority", "high"])
        try:
            subprocess.run(cmd, check=False, timeout=20)
        except Exception:
            pass


def build_mi_config():
    from mi_fitness_mcp.config import Config
    try:
        return Config(mode="mi_fitness_cloud", region="cn", timezone="Asia/Shanghai")
    except TypeError:
        cfg = Config(mode="mi_fitness_cloud", region="cn")
        try:
            cfg.timezone = "Asia/Shanghai"
        except Exception:
            pass
        return cfg


# ---------- 登录（仅由本人手动触发） ----------

def _strip_login_prefix(text: str) -> dict:
    raw = str(text or "")
    if raw.startswith(LOGIN_PREFIX):
        raw = raw[len(LOGIN_PREFIX):]
    return json.loads(raw)


def _is_login_expired_code(code) -> bool:
    return code not in (0, None, "0")


def cmd_login(argv: list[str] | None = None) -> int:
    argv = list(argv or [])
    skip_wait = "--now" in argv
    install_file_keyring()
    interactive = sys.stdin.isatty() and not skip_wait
    if interactive:
        print("【登录前两件小事，避免报“二维码过期”】")
        print("  1. 先在手机浏览器打开 https://account.xiaomi.com 登录好你的小米账号；")
        print("  2. 登录这 1 分钟先关闭 VPN / 海外代理，保证 Termux 与浏览器走同一网络。")
        try:
            input("准备好后按回车生成确认链接……")
        except (EOFError, KeyboardInterrupt):
            print("\n已取消登录。")
            return 1

    state_dir, _, _, _ = get_state_paths(load_user_config())
    url_file = state_dir / "login_url.txt"
    max_attempts = 3
    confirmed = None
    try:
        for attempt in range(1, max_attempts + 1):
            params = {
                "_qrsize": "480",
                "qs": "%3Fsid%3Dxiaomiio%26_json%3Dtrue",
                "callback": "https://sts.api.io.mi.com/sts",
                "_hasLogo": "false",
                "sid": "xiaomiio",
                "serviceParam": "",
                "_locale": "zh_CN",
                "_dc": str(int(time.time() * 1000)),
            }
            with httpx.Client(
                timeout=20.0,
                headers={"User-Agent": BROWSER_UA},
                follow_redirects=True,
            ) as client:
                try:
                    resp = client.get(LOGIN_URL_ENDPOINT, params=params)
                    data = _strip_login_prefix(resp.text)
                except Exception as exc:
                    print(f"请求小米登录服务失败（第 {attempt}/{max_attempts} 次）: {exc}")
                    if interactive and attempt < max_attempts:
                        ans = input("按回车重试，或输入 q 退出: ").strip().lower()
                        if ans == "q":
                            return 1
                        continue
                    return 1

                login_url = data.get("loginUrl", "")
                lp = data.get("lp", "")
                expires_in = int(data.get("timeout", 300) or 300)
                if not login_url or not lp:
                    print("小米没有返回登录会话，稍后重试。返回字段：", list(data)[:8])
                    return 1

                try:
                    if state_dir.parent.exists():
                        state_dir.mkdir(parents=True, exist_ok=True)
                        url_file.write_text(login_url + "\n", encoding="utf-8")
                except OSError:
                    pass

                print(f"\n[第 {attempt}/{max_attempts} 次] 即将打开浏览器前往小米登录页——请由本人完成登录并点「确认并登录」（约 {expires_in} 秒有效）。")
                print("如果浏览器未自动弹出，直接复制下面链接（也已临时存到 login_url.txt，退出自动删）：")
                print(f"  {login_url}")
                if shutil.which("termux-open-url"):
                    subprocess.run(["termux-open-url", login_url], check=False)

                deadline = time.time() + expires_in + 10
                expired_reason = ""
                while time.time() < deadline:
                    try:
                        r = client.get(lp, timeout=65.0)
                    except httpx.ReadTimeout:
                        remain = max(0, int(deadline - time.time()))
                        print(f"  ……等待确认（还剩 {remain} 秒）", flush=True)
                        time.sleep(1)
                        continue
                    except httpx.HTTPError as exc:
                        print(f"  网络抖动：{exc}，稍候继续等待…", flush=True)
                        time.sleep(2)
                        continue

                    if r.status_code == 408:
                        time.sleep(1)
                        continue
                    if r.status_code in (400, 404, 410):
                        expired_reason = f"服务端返回 HTTP {r.status_code}（链接已过期）"
                        break
                    if r.status_code != 200:
                        time.sleep(2)
                        continue
                    try:
                        body = _strip_login_prefix(r.text)
                    except ValueError:
                        time.sleep(1)
                        continue
                    if body.get("code") == 0 and body.get("userId"):
                        confirmed = body
                        break
                    if _is_login_expired_code(body.get("code")):
                        expired_reason = f"小米返回过期/失效（code={body.get('code')}）"
                        break
                    remain = max(0, int(deadline - time.time()))
                    print(f"  ……等待确认（还剩 {remain} 秒）", flush=True)
                    time.sleep(1)

            if confirmed:
                break
            reason_txt = expired_reason or "等待超时"
            print(f"本次登录未完成：{reason_txt}。")
            if interactive and attempt < max_attempts:
                try:
                    ans = input("链接已过期，按回车立刻换一条新链接（输入 q 退出）: ").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    return 1
                if ans == "q":
                    return 1
            else:
                break
    finally:
        try:
            if url_file.exists():
                url_file.unlink()
        except OSError:
            pass

    if not confirmed:
        print("本次登录未成功。请确认浏览器已登录 account.xiaomi.com 且暂时关闭代理，稍后再试: python poll.py login")
        return 1

    user_id = str(confirmed["userId"])
    pass_token = confirmed.get("passToken", "")
    if not pass_token:
        print("小米未返回 passToken，请勿连续频繁重试，稍后再试。")
        return 1

    from mi_fitness_mcp.auth import save_mi_fitness_token
    save_mi_fitness_token(user_id, pass_token)
    from mi_fitness_mcp.config import save_config
    save_config(build_mi_config())
    print("登录成功！凭据已安全存入 Termux 私有目录（chmod 600）。")
    return 0


# ---------- 生理期与天气（可选扩展） ----------

async def probe_menstruation(adapter, start_date: str, end_date: str, cursor: dict) -> dict | None:
    """复用已有会话探测女性健康记录；接口不支持则记住并跳过，绝不额外登录。"""
    if cursor.get("menstruation_supported") is False:
        return None
    if not hasattr(adapter, "_fetch_key"):
        return None
    for key in ("menstruation", "women_health"):
        try:
            items = await adapter._fetch_key(key, start_date, end_date)
            if items:
                latest = items[-1]
                raw_val = latest.get("value", "{}")
                payload = json.loads(raw_val) if isinstance(raw_val, str) else (raw_val or {})
                ts = latest.get("time")
                cursor["menstruation_supported"] = True
                return {
                    "key": key,
                    "timestamp": datetime.fromtimestamp(int(ts), tz=TZ).isoformat() if ts else None,
                    "summary": payload,
                }
        except Exception as exc:
            msg = str(exc).lower()
            if "invalid" in msg or "not support" in msg or "400" in msg:
                continue
            return None
    return None


async def _resolve_weather_coords(wcfg: dict, cursor: dict) -> tuple[str, float, float] | None:
    city = str(wcfg.get("city") or "").strip()
    lat = _to_num(wcfg.get("lat"))
    lon = _to_num(wcfg.get("lon"))
    if lat is not None and lon is not None:
        return city or "本地", float(lat), float(lon)
    if not city:
        return None
    geo_cache = cursor.get("weather_geo") or {}
    if geo_cache.get("city") == city and geo_cache.get("lat") is not None and geo_cache.get("lon") is not None:
        return city, float(geo_cache["lat"]), float(geo_cache["lon"])
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                "https://geocoding-api.open-meteo.com/v1/search",
                params={"name": city, "count": 1, "language": "zh", "format": "json"},
            )
            r.raise_for_status()
            results = r.json().get("results") or []
            if results:
                first = results[0]
                rlat, rlon = float(first["latitude"]), float(first["longitude"])
                cursor["weather_geo"] = {"city": city, "lat": rlat, "lon": rlon}
                return city, rlat, rlon
    except Exception:
        pass
    return None


async def fetch_weather(now: datetime, cursor: dict, cfg: dict | None = None) -> dict | None:
    """按 config.json 中的 weather 配置拉取 Open-Meteo 天气（免账号免 Key）。"""
    cfg = cfg if cfg is not None else load_user_config()
    wcfg = cfg.get("weather")
    if not isinstance(wcfg, dict) or not wcfg.get("enabled"):
        return None
    if not (wcfg.get("city") or (wcfg.get("lat") is not None and wcfg.get("lon") is not None)):
        return None

    refresh_secs = int((_to_num(wcfg.get("refresh_minutes")) or 60) * 60)
    cache = cursor.get("weather_cache")
    if isinstance(cache, dict) and cache.get("updated_at"):
        dt = _parse_dt(cache["updated_at"])
        if dt and (now - dt).total_seconds() < refresh_secs:
            if not wcfg.get("city") or cache.get("city") == wcfg.get("city"):
                return cache

    resolved = await _resolve_weather_coords(wcfg, cursor)
    if not resolved:
        return cache if isinstance(cache, dict) else None
    city, lat, lon = resolved

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": lat,
                    "longitude": lon,
                    "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m",
                    "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                    "timezone": "Asia/Shanghai",
                    "forecast_days": 1,
                },
            )
            r.raise_for_status()
            body = r.json()
        cur = body.get("current") or {}
        daily = body.get("daily") or {}
        code = int(cur.get("weather_code", 0))
        cond, is_rainy = WMO_WEATHER_MAP.get(code, (f"天气码{code}", code >= 51))
        weather = {
            "city": city,
            "condition": cond,
            "weather_code": code,
            "is_rainy": is_rainy,
            "temp_c": _to_num(cur.get("temperature_2m")),
            "feels_like_c": _to_num(cur.get("apparent_temperature")),
            "humidity": _to_num(cur.get("relative_humidity_2m")),
            "wind_kmh": _to_num(cur.get("wind_speed_10m")),
            "today_min_c": _to_num((daily.get("temperature_2m_min") or [None])[0]),
            "today_max_c": _to_num((daily.get("temperature_2m_max") or [None])[0]),
            "precip_prob_max": _to_num((daily.get("precipitation_probability_max") or [None])[0]),
            "updated_at": now.isoformat(),
        }
        cursor["weather_cache"] = weather
        return weather
    except Exception:
        if isinstance(cache, dict) and cache.get("updated_at"):
            dt = _parse_dt(cache["updated_at"])
            if dt and (now - dt).total_seconds() <= 3 * 3600:
                return cache
        return None


# ---------- 基线统计与全维状态快照 ----------

def _summarize_stages(sleep_dict: dict | None) -> dict | None:
    if not sleep_dict:
        return None
    out = {}
    for st in sleep_dict.get("stages") or []:
        name = st.get("stage")
        mins = st.get("minutes")
        if name and mins is not None:
            out[name] = out.get(name, 0) + int(mins)
    return out or None


def compute_baseline(q, now: datetime) -> dict:
    """统计最近 BASELINE_DAYS 天：静息心率、主睡眠时间、日步数范围。"""
    days = [(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(BASELINE_DAYS + 1)]
    resting, onsets, wakes, steps_list, days_with_data = [], [], [], [], 0

    for d in sorted(set(days)):
        day_hrs = []
        for s in q.get_heart_rate_samples(d, d) or []:
            bpm = _to_num(s.get("bpm"))
            if bpm is None or bpm <= 0:
                continue
            day_hrs.append(bpm)
            st_type = s.get("sample_type", "passive")
            hhmm = (s.get("timestamp") or "")[11:16]
            if st_type == "resting" or (st_type == "passive" and "02:00" <= hhmm < "05:00"):
                resting.append(bpm)

        sleep_sessions = q.get_sleep_sessions(d, d, include_naps=False) or []
        for ss in sleep_sessions:
            st = ss.get("start_at") or ""
            en = ss.get("end_at") or ""
            if len(st) >= 16 and (("18:00" <= st[11:16] <= "23:59") or ("00:00" <= st[11:16] < "06:00")):
                onsets.append(st[11:16])
            if len(en) >= 16:
                wakes.append(en[11:16])

        day_steps = 0
        for ds in q.get_daily_summaries(d, d) or []:
            st_num = _to_num(ds.get("steps"))
            if st_num:
                day_steps = max(day_steps, st_num)
        if day_steps > 0:
            steps_list.append(day_steps)

        if day_hrs or sleep_sessions or day_steps > 0:
            days_with_data += 1

    mean = sum(resting) / len(resting) if resting else None
    std = (sum((h - mean) ** 2 for h in resting) / len(resting)) ** 0.5 if mean and len(resting) > 1 else None
    return {
        "schema": 1,
        "computed_at": now.isoformat(),
        "days_of_data": days_with_data,
        "ready": bool(days_with_data >= BASELINE_DAYS and mean),
        "resting_hr_mean": round(mean, 1) if mean else None,
        "resting_hr_std": round(std, 1) if std else None,
        "sleep_onset_typical": _median(onsets),
        "wake_typical": _median(wakes),
        "steps_daily_median": _median(steps_list),
        "steps_daily_min": min(steps_list) if steps_list else None,
        "steps_daily_max": max(steps_list) if steps_list else None,
    }


def _age_minutes(ts_str: str | None, now: datetime) -> int | None:
    dt = _parse_dt(ts_str)
    if not dt:
        return None
    return max(0, int((now - dt).total_seconds() // 60))


# ---------- 1) 我来过（守夜留痕） ----------

def ensure_presence_file(path: Path) -> None:
    """保证共享目录的守夜留痕本存在，供静默唤醒后写一句话。"""
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# 守夜留痕（我来过）\n\n"
        "> 夜间静默守护或白天安静看完状态不打算打扰时，可以把当下的念头留在这里。\n"
        "> 约定格式：`- YYYY-MM-DD HH:MM | 想留的话`\n\n"
    )
    path.write_text(header, encoding="utf-8")


def append_presence_note(note: str, path: Path, now: datetime | None = None) -> dict:
    msg = " ".join(str(note or "").splitlines()).strip()
    if not msg:
        return {"ok": False, "error": "empty_note"}
    now = now or local_now()
    ensure_presence_file(path)
    line = f"- {now.strftime('%Y-%m-%d %H:%M')} | {msg}\n"
    with path.open("a", encoding="utf-8") as f:
        f.write(line)
    return {"ok": True, "at": now.isoformat(), "line": line.strip(), "path": str(path)}


def _read_recent_presence(path: Path, limit: int = 3) -> list[str]:
    if not path.exists():
        return []
    try:
        entries = [ln.strip() for ln in path.read_text("utf-8").splitlines() if ln.strip().startswith("- ")]
        return entries[-limit:]
    except OSError:
        return []


# ---------- 2) 距上次说话 / 唤醒间隙 ----------

def _format_gap_duration(seconds: float) -> str:
    sec = max(0, int(seconds))
    if sec < 60:
        return "不到 1 分钟"
    if sec < 3600:
        return f"{sec // 60} 分钟"
    if sec < 86400:
        return f"{sec // 3600} 小时 {(sec % 3600) // 60} 分"
    return f"{sec // 86400} 天 {(sec % 86400) // 3600} 小时"


def record_last_chat_timestamp(path: Path, now: datetime | None = None, source: str = "chat") -> dict:
    now = now or local_now()
    cur = _load_json(path, {})
    if not isinstance(cur, dict):
        cur = {}
    cur["last_chat_at"] = now.isoformat()
    cur["updated_by"] = source
    _save_json(path, cur)
    return {"ok": True, **cur}


def _read_last_chat_dt(path: Path, now: datetime | None = None) -> datetime | None:
    if not path.exists():
        return None
    cur_now = now or local_now()
    try:
        raw = path.read_text("utf-8").strip()
    except OSError:
        return None
    parsed: datetime | None = None
    if raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                candidates = []
                for k in ("last_chat_at", "last_user_at", "last_ai_at", "updated_at", "at"):
                    dt = _parse_dt(obj.get(k))
                    if dt:
                        candidates.append(dt)
                parsed = max(candidates) if candidates else None
            elif isinstance(obj, str):
                parsed = _parse_dt(obj)
        except ValueError:
            parsed = _parse_dt(raw)
    if parsed and parsed <= cur_now + timedelta(minutes=10):
        return parsed
    # If a timestamp was written >10m in the future, fall back to file mtime
    try:
        mtime_dt = datetime.fromtimestamp(path.stat().st_mtime, tz=TZ)
        if mtime_dt <= cur_now + timedelta(minutes=10):
            return mtime_dt
    except OSError:
        pass
    return None


def build_interaction_info(now: datetime, cursor: dict, last_chat_file: Path) -> dict:
    chat_dt = _read_last_chat_dt(last_chat_file, now=now)
    vocal_dt = _parse_dt(cursor.get("last_vocal_wake_at"))
    wake_dt = _parse_dt(cursor.get("last_wake_at"))
    return {
        "last_chat_at": chat_dt.isoformat() if chat_dt else None,
        "gap_since_chat": _format_gap_duration((now - chat_dt).total_seconds()) if (chat_dt and now >= chat_dt) else None,
        "last_vocal_wake_at": vocal_dt.isoformat() if vocal_dt else None,
        "gap_since_vocal_wake": _format_gap_duration((now - vocal_dt).total_seconds()) if (vocal_dt and now >= vocal_dt) else None,
        "last_wake_at": wake_dt.isoformat() if wake_dt else None,
        "gap_since_wake": _format_gap_duration((now - wake_dt).total_seconds()) if (wake_dt and now >= wake_dt) else None,
    }


def mark_wake_timestamps(now: datetime, events: list[dict], cursor: dict) -> None:
    cursor["last_wake_at"] = now.isoformat()
    if any(not ev.get("quiet") for ev in events):
        cursor["last_vocal_wake_at"] = now.isoformat()


# ---------- 3) 夜间睡眠过程曲线 ----------

def _infer_sleep_stage_map(items: list[dict], stages_summary) -> dict[int, str]:
    modern = {1: "awake", 2: "deep", 3: "light", 4: "rem", 5: "awake"}
    legacy = {1: "deep", 2: "light", 3: "light", 4: "awake", 5: "rem"}
    if isinstance(stages_summary, list):
        stages_summary = {
            str(s.get("stage")): int(_to_num(s.get("minutes")) or 0)
            for s in stages_summary
            if isinstance(s, dict) and s.get("stage")
        }
    if not items or not isinstance(stages_summary, dict) or not stages_summary:
        return modern

    def score_mapping(mp: dict[int, str]) -> int:
        totals = {"deep": 0, "light": 0, "rem": 0}
        for it in items:
            st = mp.get(int(it.get("state") or 0), "light")
            if st in totals:
                mins = max(0, int((int(it.get("end_time", 0)) - int(it.get("start_time", 0))) // 60))
                totals[st] += mins
        return sum(abs(totals[k] - int(stages_summary.get(k) or 0)) for k in totals)

    return modern if score_mapping(modern) <= score_mapping(legacy) else legacy


async def fetch_sleep_raw_detail(adapter, yesterday: str, today: str, sleep_info: dict | None, cursor: dict) -> dict | None:
    if not sleep_info or not sleep_info.get("sleep_id"):
        return None
    sid = str(sleep_info["sleep_id"])
    cache = cursor.setdefault("sleep_raw_cache", {})
    if sid in cache and isinstance(cache[sid], dict):
        return cache[sid]
    fetch_fn = getattr(adapter, "_fetch_key", None)
    parse_fn = getattr(adapter, "_parse_value", None)
    if not fetch_fn or not parse_fn:
        return None
    try:
        recs = await asyncio.wait_for(fetch_fn("sleep", yesterday, today), timeout=15)
    except Exception:
        return None
    if not recs:
        return None
    target_bed = _parse_dt(sleep_info.get("start_at"))
    best_pv = None
    best_diff = None
    for rec in recs:
        try:
            pv = parse_fn(rec)
        except Exception:
            continue
        if not isinstance(pv, dict):
            continue
        bt = _to_num(pv.get("bedtime") or pv.get("device_bedtime"))
        diff = abs(bt - target_bed.timestamp()) if (bt and target_bed) else 0
        if best_pv is None or (best_diff is not None and diff < best_diff):
            best_pv = pv
            best_diff = diff
    if not best_pv:
        return None
    detail = {
        "items": best_pv.get("items") if isinstance(best_pv.get("items"), list) else [],
        "awake_count": best_pv.get("awake_count"),
        "sleep_efficiency": best_pv.get("sleep_efficiency"),
        "avg_breath": best_pv.get("avg_breath"),
        "avg_hrv": best_pv.get("avg_hrv"),
        "min_hrv": best_pv.get("min_hrv"),
        "max_hrv": best_pv.get("max_hrv"),
        "hrv_median": best_pv.get("hrv_median"),
    }
    cache[sid] = detail
    if len(cache) > 7:
        for old_k in sorted(cache.keys())[:-7]:
            cache.pop(old_k, None)
    return detail


def _summarize_spo2_curve(samples: list[dict], win_start: datetime, win_end: datetime) -> tuple[list[dict], list[str]]:
    curve = []
    for s in samples:
        dt = _parse_dt(s.get("timestamp"))
        val = _to_num(s.get("spo2_pct", s.get("value")))
        if dt and val is not None and win_start <= dt <= win_end:
            curve.append((dt, int(round(val))))
    curve.sort(key=lambda x: x[0])
    dips: list[str] = []
    low_start = None
    low_min = None
    for dt, val in curve:
        if val < 94:
            if low_start is None:
                low_start = dt
                low_min = val
            else:
                low_min = min(low_min, val)
        elif low_start is not None and val >= 95:
            dips.append(f"{low_start.strftime('%H:%M')} 降到 {low_min}% → {dt.strftime('%H:%M')} 回升 {val}%")
            low_start = None
            low_min = None
    if low_start is not None:
        dips.append(f"{low_start.strftime('%H:%M')} 降到 {low_min}%")
    compact = [{"t": dt.strftime("%H:%M"), "v": val} for dt, val in curve[-96:]]
    return compact, dips


def _summarize_hr_segments(samples: list[dict], start_dt: datetime, end_dt: datetime, step_minutes: int = 30) -> list[dict]:
    pts = []
    for s in samples:
        dt = _parse_dt(s.get("timestamp"))
        bpm = _to_num(s.get("bpm"))
        if dt and bpm is not None and start_dt <= dt <= end_dt:
            pts.append((dt, bpm))
    if not pts:
        return []
    pts.sort(key=lambda x: x[0])
    buckets: dict[int, list[float]] = {}
    for dt, bpm in pts:
        idx = int((dt - start_dt).total_seconds() // (step_minutes * 60))
        buckets.setdefault(idx, []).append(bpm)
    segs = []
    for idx in sorted(buckets.keys()):
        b_start = start_dt + timedelta(minutes=idx * step_minutes)
        b_end = min(end_dt, b_start + timedelta(minutes=step_minutes))
        vals = buckets[idx]
        segs.append({
            "t": f"{b_start.strftime('%H:%M')}-{b_end.strftime('%H:%M')}",
            "min": int(round(min(vals))),
            "avg": round(sum(vals) / len(vals), 1),
            "max": int(round(max(vals))),
        })
    return segs


def build_sleep_process(q, sleep_info: dict, raw_detail: dict | None = None) -> dict | None:
    start_dt = _parse_dt(sleep_info.get("start_at"))
    end_dt = _parse_dt(sleep_info.get("end_at"))
    if not start_dt or not end_dt or end_dt <= start_dt:
        return None

    win_start = start_dt - timedelta(minutes=60)
    win_end = end_dt + timedelta(minutes=15)
    d_start = win_start.strftime("%Y-%m-%d")
    d_end = win_end.strftime("%Y-%m-%d")
    spo2_samples = q.get_spo2_samples(d_start, d_end) or []
    hr_samples = q.get_heart_rate_samples(d_start, d_end) or []

    spo2_curve, spo2_dips = _summarize_spo2_curve(spo2_samples, win_start, win_end)
    hr_segments = _summarize_hr_segments(hr_samples, start_dt, end_dt)

    timeline = []
    meta = {}
    if isinstance(raw_detail, dict):
        items = raw_detail.get("items") or []
        stage_map = _infer_sleep_stage_map(items, sleep_info.get("stages") or {})
        for it in items:
            s_ts = _to_num(it.get("start_time"))
            e_ts = _to_num(it.get("end_time"))
            if s_ts is None or e_ts is None or e_ts <= s_ts:
                continue
            s_dt = datetime.fromtimestamp(int(s_ts), tz=TZ)
            e_dt = datetime.fromtimestamp(int(e_ts), tz=TZ)
            timeline.append({
                "start": s_dt.strftime("%H:%M"),
                "end": e_dt.strftime("%H:%M"),
                "minutes": int((int(e_ts) - int(s_ts)) // 60),
                "stage": stage_map.get(int(it.get("state") or 0), "light"),
            })
        for k in ("awake_count", "sleep_efficiency", "avg_breath"):
            if raw_detail.get(k) is not None:
                meta[k] = raw_detail.get(k)
        if raw_detail.get("avg_hrv") is not None:
            meta["hrv"] = {
                "avg": raw_detail.get("avg_hrv"),
                "median": raw_detail.get("hrv_median"),
                "min": raw_detail.get("min_hrv"),
                "max": raw_detail.get("max_hrv"),
            }

    bits = []
    if timeline:
        bits.append(f"分期 {len(timeline)} 段")
    if meta.get("awake_count") is not None:
        bits.append(f"中途醒来 {meta['awake_count']} 次")
    if meta.get("sleep_efficiency") is not None:
        bits.append(f"睡眠效率 {meta['sleep_efficiency']}%")
    if meta.get("avg_breath") is not None:
        bits.append(f"呼吸 {meta['avg_breath']} 次/分")
    if isinstance(meta.get("hrv"), dict):
        hrv_d = meta["hrv"]
        bits.append(f"夜间 HRV 均值 {hrv_d['avg']}" + (f"（中位 {hrv_d['median']}）" if hrv_d.get("median") is not None else ""))
    if spo2_dips:
        bits.append("血氧波动：" + "；".join(spo2_dips[:3]))
    elif spo2_curve:
        vals = [p["v"] for p in spo2_curve]
        bits.append(f"夜间血氧 {min(vals)}%~{max(vals)}%")
    if hr_segments:
        lo = min(s["min"] for s in hr_segments)
        hi = max(s["max"] for s in hr_segments)
        bits.append(f"睡期心率 {lo}~{hi} bpm")

    return {
        **meta,
        "timeline": timeline,
        "spo2_curve": spo2_curve,
        "spo2_dips": spo2_dips,
        "hr_segments": hr_segments,
        "narrative": "，".join(bits) if bits else "",
    }


def build_state(
    q,
    now: datetime,
    synced: list,
    failed: list,
    baseline: dict,
    menstruation: dict | None,
    cursor: dict,
    weather: dict | None = None,
    cfg: dict | None = None,
    sleep_raw_detail: dict | None = None,
) -> dict:
    cfg = cfg if cfg is not None else load_user_config()
    presence_file, last_chat_file = get_extra_state_paths(cfg)
    today = now.strftime("%Y-%m-%d")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    week_ago = (now - timedelta(days=7)).strftime("%Y-%m-%d")

    hr_two_days = q.get_heart_rate_samples(yesterday, today) or []
    hr_list = [s for s in hr_two_days if str(s.get("timestamp") or "").startswith(today)]
    hr_passive_all = [s for s in hr_two_days if s.get("sample_type", "passive") in ("passive", "active") and _to_num(s.get("bpm"))]
    hr_passive = [s for s in hr_list if s.get("sample_type", "passive") in ("passive", "active") and _to_num(s.get("bpm"))]
    hr_resting = [s for s in hr_list if s.get("sample_type") == "resting" and _to_num(s.get("bpm"))]
    hr_latest = hr_passive[-1] if hr_passive else (hr_list[-1] if hr_list else None)
    if hr_latest is None and hr_passive_all:
        cand = hr_passive_all[-1]
        cand_age = _age_minutes(cand.get("timestamp"), now)
        if cand_age is not None and cand_age <= 360:
            hr_latest = cand
    hr_bpms = [_to_num(s.get("bpm")) for s in hr_passive if _to_num(s.get("bpm"))]

    spo2_list = q.get_spo2_samples(today, today) or []
    spo2_latest = spo2_list[-1] if spo2_list else None
    spo2_vals = [v for v in (_to_num(s.get("spo2_pct", s.get("value"))) for s in spo2_list) if v is not None]

    stress_list = q.get_stress_samples(today, today) or []
    stress_latest = stress_list[-1] if stress_list else None
    stress_vals = [v for v in (_to_num(s.get("stress_score", s.get("value"))) for s in stress_list) if v is not None]

    all_sleeps = q.get_sleep_sessions(yesterday, today, include_naps=True) or []
    main_sleeps = [s for s in all_sleeps if not s.get("is_nap")]
    naps_today = [s for s in all_sleeps if s.get("is_nap") and str(s.get("end_at") or "").startswith(today)]
    last_main_sleep = main_sleeps[-1] if main_sleeps else None

    daily = q.get_daily_summaries(today, today) or []
    summary = daily[-1] if daily else None
    workouts_today = q.get_workouts(today, today) or []
    abnormal_today = q.get_abnormal_heart_beat_events(today, today) or []
    body_list = q.get_body_measurements(week_ago, today) or []
    body_latest = body_list[-1] if body_list else None

    state = {
        "schema": 2,
        "source": "body-sense-bridge",
        "updated_at": now.isoformat(),
        "heart_rate": None,
        "spo2": None,
        "stress": None,
        "sleep_last_night": None,
        "naps_today": [
            {
                "sleep_id": n.get("sleep_id"),
                "start_at": n.get("start_at"),
                "end_at": n.get("end_at"),
                "minutes": n.get("time_asleep_minutes") or n.get("duration_minutes"),
            }
            for n in naps_today
        ],
        "today_activity": None,
        "workouts_today": [
            {
                "workout_id": w.get("workout_id"),
                "activity_type": w.get("activity_type"),
                "start_at": w.get("start_at"),
                "end_at": w.get("end_at"),
                "duration_minutes": w.get("duration_minutes"),
                "distance_m": _to_num(w.get("distance_m")),
                "calories_kcal": _to_num(w.get("calories_kcal")),
                "avg_hr": w.get("avg_heart_rate_bpm"),
                "max_hr": w.get("max_heart_rate_bpm"),
            }
            for w in workouts_today
        ],
        "abnormal_heart_rate_today": abnormal_today,
        "body_measurement_latest": body_latest,
        "menstruation": menstruation,
        "weather": weather,
        "baseline": {
            "days_of_data": baseline.get("days_of_data", 0),
            "ready": baseline.get("ready", False),
            "resting_hr_mean": baseline.get("resting_hr_mean"),
            "sleep_onset_typical": baseline.get("sleep_onset_typical"),
            "wake_typical": baseline.get("wake_typical"),
            "steps_daily_median": baseline.get("steps_daily_median"),
        },
        "recent_events": cursor.get("recent_events", [])[:8],
        "recent_presence": _read_recent_presence(presence_file, limit=3),
        "interaction": build_interaction_info(now, cursor, last_chat_file),
        "sync": {
            "ok": True,
            "synced": synced,
            "failed": failed,
            "hr_samples_today": len(hr_list),
        },
    }

    if hr_latest:
        state["heart_rate"] = {
            "bpm": _to_num(hr_latest.get("bpm")),
            "timestamp": hr_latest.get("timestamp"),
            "age_minutes": _age_minutes(hr_latest.get("timestamp"), now),
            "sample_type": hr_latest.get("sample_type", "passive"),
            "resting_bpm_today": _to_num(hr_resting[-1].get("bpm")) if hr_resting else baseline.get("resting_hr_mean"),
            "today_min": min(hr_bpms) if hr_bpms else None,
            "today_max": max(hr_bpms) if hr_bpms else None,
            "today_avg": round(sum(hr_bpms) / len(hr_bpms), 1) if hr_bpms else None,
        }
    if spo2_latest:
        state["spo2"] = {
            "value": _to_num(spo2_latest.get("spo2_pct", spo2_latest.get("value"))),
            "timestamp": spo2_latest.get("timestamp"),
            "age_minutes": _age_minutes(spo2_latest.get("timestamp"), now),
            "today_min": min(spo2_vals) if spo2_vals else None,
            "today_max": max(spo2_vals) if spo2_vals else None,
        }
    if stress_latest:
        state["stress"] = {
            "value": _to_num(stress_latest.get("stress_score", stress_latest.get("value"))),
            "level": stress_latest.get("level"),
            "timestamp": stress_latest.get("timestamp"),
            "age_minutes": _age_minutes(stress_latest.get("timestamp"), now),
            "today_avg": round(sum(stress_vals) / len(stress_vals), 1) if stress_vals else None,
            "today_max": max(stress_vals) if stress_vals else None,
        }
    if last_main_sleep:
        sl_obj = {
            "sleep_id": last_main_sleep.get("sleep_id"),
            "start_at": last_main_sleep.get("start_at"),
            "end_at": last_main_sleep.get("end_at"),
            "duration_minutes": last_main_sleep.get("duration_minutes"),
            "time_asleep_minutes": last_main_sleep.get("time_asleep_minutes"),
            "time_awake_minutes": last_main_sleep.get("time_awake_minutes"),
            "sleep_score": last_main_sleep.get("sleep_score"),
            "stages": _summarize_stages(last_main_sleep),
        }
        proc = build_sleep_process(q, sl_obj, sleep_raw_detail)
        if proc:
            sl_obj["process"] = proc
        state["sleep_last_night"] = sl_obj
    if summary:
        act = {"date": summary.get("date")}
        for k in ("steps", "distance_m", "active_kcal", "total_kcal", "floors", "active_minutes"):
            if summary.get(k) is not None:
                act[k] = _to_num(summary.get(k))
        act = {k: v for k, v in act.items() if v is not None}
        if act:
            state["today_activity"] = act

    return state


# ---------- 本地状态变化 & 异常判断 ----------

def _cooldown_ok(cursor: dict, key: str, now: datetime, hours: float = ALERT_COOLDOWN_HOURS) -> bool:
    last = cursor.get("cooldowns", {}).get(key)
    if not last:
        return True
    dt = _parse_dt(last)
    if not dt:
        return True
    return (now - dt).total_seconds() >= hours * 3600


def _mark_cooldown(cursor: dict, key: str, now: datetime) -> None:
    cursor.setdefault("cooldowns", {})[key] = now.isoformat()


def _format_sleep_brief(sl: dict) -> str:
    st = str(sl.get("start_at") or "")[11:16]
    en = str(sl.get("end_at") or "")[11:16]
    mins = sl.get("time_asleep_minutes") or sl.get("duration_minutes") or 0
    hrs = f"{mins // 60}h{mins % 60:02d}m" if mins else "未知"
    parts = [f"昨晚 {st or '?'} 入睡，{en or '?'} 醒来（睡着 {hrs}"]
    if sl.get("sleep_score") is not None:
        parts.append(f"得分 {sl['sleep_score']}")
    stages = sl.get("stages") or {}
    st_desc = " ".join(
        f"{k}:{v}m"
        for k, v in (("深睡", stages.get("deep")), ("浅睡", stages.get("light")), ("REM", stages.get("rem")))
        if v
    )
    if st_desc:
        parts.append(st_desc)
    return "，".join(parts) + "）"


def _sleep_window_seen(sl: dict, seen_ids: set[str], seen_windows: list[list[int]]) -> bool:
    sid = str(sl.get("sleep_id") or "")
    if sid and sid in seen_ids:
        return True
    end_dt = _parse_dt(sl.get("end_at"))
    if end_dt is None:
        return False
    end_ts = int(end_dt.timestamp())
    for win in seen_windows:
        if not isinstance(win, (list, tuple)) or len(win) < 2:
            continue
        if abs(end_ts - int(win[1])) <= 45 * 60:
            return True
    return False


def _mark_sleep_window_seen(sl: dict, seen_ids: set[str], seen_windows: list[list[int]]) -> None:
    sid = str(sl.get("sleep_id") or "")
    if sid:
        seen_ids.add(sid)
    st_dt = _parse_dt(sl.get("start_at"))
    en_dt = _parse_dt(sl.get("end_at"))
    if en_dt is not None:
        s_ts = int(st_dt.timestamp()) if st_dt else int(en_dt.timestamp())
        e_ts = int(en_dt.timestamp())
        if not any(isinstance(w, (list, tuple)) and len(w) >= 2 and abs(e_ts - int(w[1])) <= 45 * 60 for w in seen_windows):
            seen_windows.append([s_ts, e_ts])


def _detect_sleep_onset_curve(
    q,
    now: datetime,
    state: dict,
    baseline: dict,
    cursor: dict,
    last_chat_file: Path,
) -> dict | None:
    cur_min = now.hour * 60 + now.minute
    if not (cur_min >= 22 * 60 or cur_min < 7 * 60 + 30):
        return None

    # No onset alert if user chatted within the last 30 minutes
    chat_dt = _read_last_chat_dt(last_chat_file, now=now)
    if chat_dt is not None and 0 <= (now - chat_dt).total_seconds() < 30 * 60:
        return None

    # No onset alert right after waking up (<2h)
    sl = state.get("sleep_last_night")
    if isinstance(sl, dict) and sl.get("end_at"):
        sl_end = _parse_dt(sl.get("end_at"))
        if sl_end is not None and -600 <= (now - sl_end).total_seconds() <= 2 * 3600:
            return None

    # Non-blocking step guard: only veto if today_activity shows active walking (>15 steps)
    act_info = state.get("today_activity")
    today = now.strftime("%Y-%m-%d")
    if isinstance(act_info, dict) and cursor.get("last_steps_day") == today:
        prev_steps = _to_num(cursor.get("last_steps"))
        cur_steps = _to_num(act_info.get("steps"))
        if prev_steps is not None and cur_steps is not None and (cur_steps - prev_steps) > 15:
            return None

    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    pts: list[tuple[datetime, float]] = []
    for s in q.get_heart_rate_samples(yesterday, today) or []:
        if s.get("sample_type", "passive") not in ("passive", "active"):
            continue
        dt = _parse_dt(s.get("timestamp"))
        bpm = _to_num(s.get("bpm"))
        if dt is None or bpm is None or bpm <= 0 or dt > now:
            continue
        if (now - dt).total_seconds() <= 150 * 60:
            pts.append((dt, float(bpm)))
    if not pts:
        return None
    pts.sort(key=lambda x: x[0])
    latest_dt = pts[-1][0]
    latest_age = int((now - latest_dt).total_seconds() // 60)
    if latest_age > 90:
        return None

    win_start = latest_dt - timedelta(minutes=55)
    win = [(dt, bpm) for dt, bpm in pts if dt >= win_start]
    if len(win) < 4:
        return None
    span_min = (latest_dt - win[0][0]).total_seconds() / 60.0
    if span_min < 35:
        return None

    bpms = [b for _, b in win]
    med_hr = float(_median(bpms))
    max_hr = max(bpms)
    ref_rest = float(baseline.get("resting_hr_mean") or 62.0)
    raw_std = _to_num(baseline.get("resting_hr_std"))
    ref_std = max(4.0, min(8.0, float(raw_std if raw_std is not None else 6.0)))

    med_limit = ref_rest + max(5.0, 0.8 * ref_std)
    max_limit = ref_rest + max(12.0, 2.0 * ref_std)
    calm_limit = ref_rest + max(7.0, 1.1 * ref_std)
    calm_ratio = sum(1 for b in bpms if b <= calm_limit) / len(bpms)

    if med_hr <= med_limit and max_hr <= max_limit and calm_ratio >= 0.75:
        return {
            "median_bpm": round(med_hr, 1),
            "max_bpm": round(max_hr, 1),
            "sample_count": len(bpms),
            "span_minutes": int(round(span_min)),
            "latest_age": latest_age,
        }
    return None


def evaluate_events(q, now: datetime, state: dict, baseline: dict, cursor: dict, cfg: dict | None = None) -> list[dict]:
    """检测状态变化与异常；首轮仅初始化游标，避免拿历史数据刷屏。"""
    cfg = cfg if cfg is not None else load_user_config()
    uname = str(cfg.get("user_name") or "你")
    data_gap_mins = int(_to_num(cfg.get("data_gap_minutes")) or DEFAULT_DATA_GAP_MINUTES)
    quiet_now = is_quiet_hours(now, cfg)
    _, last_chat_file = get_extra_state_paths(cfg)

    initialized = bool(cursor.get("initialized"))
    seen_sleeps = set(cursor.get("seen_sleep_ids", []))
    seen_sleep_windows = [list(w) for w in (cursor.get("seen_sleep_windows") or []) if isinstance(w, (list, tuple)) and len(w) >= 2]
    seen_workouts = set(cursor.get("seen_workout_ids", []))
    seen_abnormals = set(cursor.get("seen_abnormal_ids", []))
    events: list[dict] = []

    today = now.strftime("%Y-%m-%d")
    hhmm = now.strftime("%H:%M")
    hr_info = state.get("heart_rate") or {}
    act_info = state.get("today_activity") or {}
    cur_steps = _to_num(act_info.get("steps")) or 0
    prev_steps = _to_num(cursor.get("last_steps"))
    if cursor.get("last_steps_day") != today:
        prev_steps = None

    # 1. 主睡眠醒来（raw 与 daily_report 按 45 分钟醒来窗口自动去重，不重复报）
    sl = state.get("sleep_last_night")
    if sl and sl.get("sleep_id"):
        if not _sleep_window_seen(sl, seen_sleeps, seen_sleep_windows):
            _mark_sleep_window_seen(sl, seen_sleeps, seen_sleep_windows)
            end_dt = _parse_dt(sl.get("end_at"))
            fresh = end_dt is not None and (now - end_dt).total_seconds() <= 12 * 3600
            dur = int(_to_num(sl.get("time_asleep_minutes")) or _to_num(sl.get("duration_minutes")) or 0)
            if initialized and fresh and dur >= 90 and event_enabled(cfg, "wake_up"):
                is_early_brief = ("00:00" <= hhmm < "06:30") and dur < 180
                events.append({
                    "reason": "wake_up",
                    "priority": "normal",
                    "quiet": is_early_brief,
                    "message": f"{uname}醒啦：{_format_sleep_brief(sl)}",
                })
        else:
            seen_sleeps.add(str(sl["sleep_id"]))

    # 2. 小睡醒来
    for nap in state.get("naps_today") or []:
        nid = nap.get("sleep_id")
        if nid and not _sleep_window_seen(nap, seen_sleeps, seen_sleep_windows):
            _mark_sleep_window_seen(nap, seen_sleeps, seen_sleep_windows)
            end_dt = _parse_dt(nap.get("end_at"))
            fresh = end_dt is not None and (now - end_dt).total_seconds() <= 6 * 3600
            if initialized and fresh and event_enabled(cfg, "nap_wake"):
                st = str(nap.get("start_at") or "")[11:16]
                en = str(nap.get("end_at") or "")[11:16]
                events.append({
                    "reason": "nap_wake",
                    "priority": "normal",
                    "quiet": False,
                    "message": f"{uname}刚小睡醒来（{st}-{en}，{nap.get('minutes') or '?'} 分钟）",
                })
        elif nid:
            seen_sleeps.add(str(nid))

    # 3. 单次运动完成
    for w in state.get("workouts_today") or []:
        wid = w.get("workout_id")
        if wid and wid not in seen_workouts:
            seen_workouts.add(wid)
            end_dt = _parse_dt(w.get("end_at"))
            fresh = end_dt is not None and (now - end_dt).total_seconds() <= 6 * 3600
            if initialized and fresh and event_enabled(cfg, "workout_done"):
                dist = f"，{w['distance_m']/1000:.2f} km" if w.get("distance_m") else ""
                hr_seg = f"，均心率 {w['avg_hr']}" if w.get("avg_hr") else ""
                events.append({
                    "reason": "workout_done",
                    "priority": "normal",
                    "quiet": False,
                    "message": f"新运动记录：{w.get('activity_type','运动')} {w.get('duration_minutes','?')} 分钟{dist}{hr_seg}",
                })

    # 4. 异常心搏事件
    for ab in state.get("abnormal_heart_rate_today") or []:
        aid = ab.get("event_id")
        if aid and aid not in seen_abnormals:
            seen_abnormals.add(aid)
            if initialized and event_enabled(cfg, "abnormal_hr_event"):
                st = str(ab.get("start_at") or "")[11:16]
                events.append({
                    "reason": "abnormal_hr",
                    "priority": "high",
                    "quiet": False,
                    "message": f"异常心搏提示：{st} 附近持续约 {ab.get('duration_seconds', '?')} 秒",
                })

    # 5. 明显活动/步数跃升
    if initialized and prev_steps is not None and event_enabled(cfg, "activity_active"):
        step_delta = cur_steps - prev_steps
        if step_delta >= STEPS_ACTIVE_DELTA and _cooldown_ok(cursor, "activity_active", now, hours=2):
            _mark_cooldown(cursor, "activity_active", now)
            bpm = hr_info.get("bpm")
            bpm_txt = f"，当前心率 {int(bpm)} bpm" if bpm else ""
            events.append({
                "reason": "activity_active",
                "priority": "normal",
                "quiet": quiet_now,
                "message": f"{uname}刚明显活动起来（最近新增 {int(step_delta)} 步，今日累计 {int(cur_steps)} 步{bpm_txt}）",
            })

    # 6. 夜间入睡倾向（基于心率曲线窗口 + 对话静默守卫；强制 quiet=True 不吵醒）
    onset_info = _detect_sleep_onset_curve(q, now, state, baseline, cursor, last_chat_file)
    if initialized and onset_info and event_enabled(cfg, "sleep_onset"):
        if _cooldown_ok(cursor, "sleep_onset", now, hours=8):
            _mark_cooldown(cursor, "sleep_onset", now)
            events.append({
                "reason": "sleep_onset",
                "priority": "normal",
                "quiet": True,
                "message": (
                    f"{uname}可能已经入睡了（近 {onset_info['span_minutes']} 分钟心率中位 "
                    f"{onset_info['median_bpm']} bpm，{onset_info['sample_count']} 条平稳样本；请勿发震动通知打扰）"
                ),
            })

    # 7. 凌晨清醒提醒（需 >=2 条样本且最新样本 <=45m）
    if initialized and "02:00" <= hhmm < "05:30" and event_enabled(cfg, "late_awake"):
        hr_samples = q.get_heart_rate_samples(today, today) or []
        night_hrs = [
            _to_num(s.get("bpm")) for s in hr_samples
            if _to_num(s.get("bpm")) and (s.get("timestamp") or "")[11:16] >= "02:00"
            and s.get("sample_type", "passive") == "passive"
        ]
        m = baseline.get("resting_hr_mean") or 63
        hr_age = hr_info.get("age_minutes")
        if (
            len(night_hrs) >= 2
            and hr_age is not None
            and hr_age <= 45
            and min(night_hrs[-2:]) >= m + 15
            and _cooldown_ok(cursor, "late_awake", now, hours=4)
        ):
            _mark_cooldown(cursor, "late_awake", now)
            events.append({
                "reason": "late_awake",
                "priority": "normal",
                "quiet": True,
                "message": f"凌晨 {hhmm} {uname}似乎还没睡（近期心率在 {int(min(night_hrs[-2:]))} bpm 左右）",
            })

    # 8. 心率持续偏高/偏低
    if initialized and hr_info and event_enabled(cfg, "hr_abnormal"):
        hr_samples = [
            s for s in (q.get_heart_rate_samples(today, today) or [])
            if s.get("sample_type", "passive") == "passive" and _to_num(s.get("bpm"))
        ]
        m = baseline.get("resting_hr_mean") if baseline.get("ready") else None
        need_n = HR_SUSTAIN_SAMPLES if m else 3
        high_th = (m + HR_HIGH_DELTA) if m else HR_FALLBACK_HIGH
        low_th = (m - HR_LOW_DELTA) if m else HR_FALLBACK_LOW
        if len(hr_samples) >= need_n:
            vals = [_to_num(s["bpm"]) for s in hr_samples[-need_n:]]
            recent_workout = any(
                (now - (_parse_dt(w.get("end_at")) or now)).total_seconds() <= 30 * 60
                for w in (state.get("workouts_today") or [])
            )
            if not recent_workout and all(v >= high_th for v in vals) and _cooldown_ok(cursor, "hr_high", now, hours=4):
                _mark_cooldown(cursor, "hr_high", now)
                events.append({
                    "reason": "hr_high",
                    "priority": "high",
                    "quiet": False,
                    "message": f"静息心率持续偏高：近 {need_n} 条非运动样本都在 {int(high_th)} bpm 以上（最新 {int(vals[-1])} bpm）",
                })
            elif all(v <= low_th for v in vals) and _cooldown_ok(cursor, "hr_low", now, hours=4):
                _mark_cooldown(cursor, "hr_low", now)
                events.append({
                    "reason": "hr_low",
                    "priority": "high",
                    "quiet": False,
                    "message": f"心率持续偏低：近 {need_n} 条样本都在 {int(low_th)} bpm 以下（最新 {int(vals[-1])} bpm）",
                })

    # 9. 血氧偏低
    spo2 = state.get("spo2")
    if initialized and spo2 and _to_num(spo2.get("value")) is not None and (spo2.get("age_minutes") or 999) <= 90 and event_enabled(cfg, "spo2_low"):
        val = float(spo2["value"])
        if val < SPO2_LOW and _cooldown_ok(cursor, "spo2_low", now, hours=4):
            _mark_cooldown(cursor, "spo2_low", now)
            events.append({
                "reason": "spo2_low",
                "priority": "high" if val < 90 else "normal",
                "quiet": val >= 90 and quiet_now,
                "message": f"血氧偏低：最新 {int(val)}%（低于 {SPO2_LOW}%）",
            })

    # 10. 压力偏高
    stress = state.get("stress")
    if initialized and stress and _to_num(stress.get("value")) is not None and (stress.get("age_minutes") or 999) <= 60 and event_enabled(cfg, "stress_high"):
        val = float(stress["value"])
        if val >= STRESS_HIGH and _cooldown_ok(cursor, "stress_high", now, hours=4):
            _mark_cooldown(cursor, "stress_high", now)
            events.append({
                "reason": "stress_high",
                "priority": "normal",
                "quiet": quiet_now,
                "message": f"手环压力指数偏高：{int(val)}（{stress.get('level')}），值得留意放松",
            })

    # 11. 步数里程碑
    if initialized and cur_steps >= 5000 and event_enabled(cfg, "steps_milestone"):
        milestone_day = cursor.get("milestone_day")
        milestone_val = int(cursor.get("milestone_val") or 0) if milestone_day == today else 0
        target = max([m for m in (5000, 8000, 10000) if cur_steps >= m], default=0)
        if target > milestone_val:
            cursor["milestone_day"] = today
            cursor["milestone_val"] = target
            events.append({
                "reason": "steps_milestone",
                "priority": "normal",
                "quiet": quiet_now,
                "message": f"今日步数突破 {target} 步（当前 {int(cur_steps)} 步）",
            })

    # 12. 生理期状态更新
    mens = state.get("menstruation")
    if mens:
        mens_sig = json.dumps(mens.get("summary"), sort_keys=True, ensure_ascii=False)
        if initialized and mens_sig != cursor.get("last_menstruation_sig") and event_enabled(cfg, "menstruation_update"):
            events.append({
                "reason": "menstruation_update",
                "priority": "normal",
                "quiet": quiet_now,
                "message": f"生理期记录有更新：{mens_sig[:120]}",
            })
        cursor["last_menstruation_sig"] = mens_sig

    # 13. 白天数据断更提醒
    if initialized and "08:00" <= hhmm <= "23:00" and hr_info and (hr_info.get("age_minutes") or 0) > data_gap_mins and event_enabled(cfg, "data_gap"):
        if _cooldown_ok(cursor, "data_gap", now, hours=4):
            _mark_cooldown(cursor, "data_gap", now)
            events.append({
                "reason": "data_gap",
                "priority": "normal",
                "quiet": False,
                "message": f"手环数据已 {hr_info['age_minutes']} 分钟未更新（可能摘下充电、蓝牙断开或运动健康被清理后台）",
            })

    # 14. 天气突变（白天转雨/雪/雷暴或气温骤降）
    w = state.get("weather")
    if isinstance(w, dict) and w.get("condition"):
        prev_rainy = cursor.get("last_weather_rainy")
        prev_temp = _to_num(cursor.get("last_weather_temp_c"))
        cur_rainy = bool(w.get("is_rainy"))
        cur_temp = _to_num(w.get("temp_c"))
        drop_th = float(_to_num((cfg.get("weather") or {}).get("temp_drop_alert_c")) or DEFAULT_WEATHER_DROP_C)
        if initialized and "07:30" <= hhmm <= "22:30" and event_enabled(cfg, "weather_alert"):
            if prev_rainy is False and cur_rainy and _cooldown_ok(cursor, "weather_rain", now, hours=6):
                _mark_cooldown(cursor, "weather_rain", now)
                events.append({
                    "reason": "weather_alert",
                    "priority": "normal",
                    "quiet": False,
                    "message": f"{w.get('city', '本地')}转为{w['condition']}（当前 {cur_temp}°C），出门注意带伞",
                })
            elif prev_temp is not None and cur_temp is not None and (prev_temp - cur_temp) >= drop_th and _cooldown_ok(cursor, "weather_drop", now, hours=6):
                _mark_cooldown(cursor, "weather_drop", now)
                events.append({
                    "reason": "weather_alert",
                    "priority": "normal",
                    "quiet": False,
                    "message": f"{w.get('city', '本地')}降温明显（从 {prev_temp}°C 降至 {cur_temp}°C，{w['condition']}），注意添衣",
                })
        cursor["last_weather_rainy"] = cur_rainy
        if cur_temp is not None:
            cursor["last_weather_temp_c"] = cur_temp

    cursor["initialized"] = True
    cursor["seen_sleep_ids"] = sorted(seen_sleeps)[-60:]
    cursor["seen_sleep_windows"] = sorted(seen_sleep_windows, key=lambda w: int(w[1]))[-60:]
    cursor["seen_workout_ids"] = sorted(seen_workouts)[-60:]
    cursor["seen_abnormal_ids"] = sorted(seen_abnormals)[-60:]
    cursor["last_steps"] = cur_steps
    cursor["last_steps_day"] = today

    # 15. 随机想念窗口（每天随机挑 1~2 个白天闲暇时点温柔问 AI 要不要说话）
    rc_ev = evaluate_random_checkin(now, state, cursor, cfg)
    if rc_ev:
        events.append(rc_ev)

    if events:
        hist = cursor.get("recent_events", [])
        stamp = now.strftime("%m-%d %H:%M")
        for ev in events:
            hist.insert(0, f"[{stamp}] {ev['reason']}: {ev['message']}")
        cursor["recent_events"] = hist[:20]

    return events


def _hhmm_to_minutes(hhmm: str, default: int) -> int:
    try:
        h, m = str(hhmm).strip().split(":")
        return max(0, min(23, int(h))) * 60 + max(0, min(59, int(m)))
    except Exception:
        return default


def _minutes_to_hhmm(mins: int) -> str:
    return f"{mins // 60:02d}:{mins % 60:02d}"


def _ensure_daily_checkin_plan(cursor: dict, today: str, rc_cfg: dict) -> list[str]:
    plan = cursor.get("checkin_plan") or {}
    count = max(0, min(4, int(_to_num(rc_cfg.get("daily_count")) or 2)))
    start_m = _hhmm_to_minutes(rc_cfg.get("window_start", "10:00"), 600)
    end_m = _hhmm_to_minutes(rc_cfg.get("window_end", "22:00"), 1320)
    gap_m = max(60, int((_to_num(rc_cfg.get("min_gap_hours")) or 3) * 60))

    if plan.get("day") == today and isinstance(plan.get("times"), list):
        return plan["times"]

    if count == 0 or end_m <= start_m + 30:
        cursor["checkin_plan"] = {"day": today, "times": [], "fired": []}
        return []

    chosen: list[int] = []
    for _ in range(80):
        if len(chosen) >= count:
            break
        cand = random.randint(start_m, end_m)
        if all(abs(cand - x) >= gap_m for x in chosen):
            chosen.append(cand)
    times = [_minutes_to_hhmm(m) for m in sorted(chosen)]
    cursor["checkin_plan"] = {"day": today, "times": times, "fired": []}
    return times


def evaluate_random_checkin(now: datetime, state: dict, cursor: dict, cfg: dict) -> dict | None:
    rc_cfg = cfg.get("random_checkin") or {}
    if not isinstance(rc_cfg, dict) or not rc_cfg.get("enabled"):
        return None
    if is_quiet_hours(now, cfg):
        return None

    today = now.strftime("%Y-%m-%d")
    times = _ensure_daily_checkin_plan(cursor, today, rc_cfg)
    plan = cursor["checkin_plan"]
    fired = set(plan.get("fired") or [])
    now_m = now.hour * 60 + now.minute

    for t_str in times:
        if t_str in fired:
            continue
        t_m = _hhmm_to_minutes(t_str, -1)
        if 0 <= (now_m - t_m) <= 90:
            fired.add(t_str)
            plan["fired"] = sorted(fired)
            uname = str(cfg.get("user_name") or "你")
            return {
                "reason": "random_checkin",
                "priority": "normal",
                "quiet": False,
                "message": f"自由想念时刻（{now.strftime('%H:%M')}）：现在没有异常告警，只是给 AI 一个随机闲暇窗口决定要不要和{uname}说句话",
            }
    return None


# ---------- 前端投递插座（Operit / 通用 Intent / Webhook / 纯文件） ----------

def build_wake_prompt(events: list[dict], state: dict, cfg: dict | None = None) -> str:
    cfg = cfg if cfg is not None else load_user_config()
    _, state_file, _, _ = get_state_paths(cfg)
    presence_file, last_chat_file = get_extra_state_paths(cfg)
    lines = ["[身体感知唤醒]"]
    for ev in events:
        lines.append(f"- {ev['message']}")

    inter = state.get("interaction") or {}
    if inter.get("gap_since_chat"):
        ts_hint = str(inter.get("last_chat_at") or "")[11:16]
        lines.append(f"互动间隙：距上次真实对话已过 {inter['gap_since_chat']}" + (f"（上次 {ts_hint}）" if ts_hint else ""))
    elif inter.get("gap_since_vocal_wake"):
        lines.append(f"互动间隙：距上次有声唤醒已过 {inter['gap_since_vocal_wake']}（暂未见聊天登记）")

    hr = state.get("heart_rate") or {}
    act = state.get("today_activity") or {}
    spo2 = state.get("spo2") or {}
    stress = state.get("stress") or {}
    w = state.get("weather") or {}
    snap = []
    if hr.get("bpm") is not None:
        snap.append(f"心率 {int(hr['bpm'])} bpm({hr.get('age_minutes', '?')}m前)")
    if spo2.get("value") is not None:
        snap.append(f"血氧 {int(spo2['value'])}%")
    if stress.get("value") is not None:
        snap.append(f"压力 {int(stress['value'])}({stress.get('level')})")
    if act.get("steps") is not None:
        snap.append(f"步数 {int(act['steps'])}")
    if w.get("condition") and w.get("temp_c") is not None:
        rng = ""
        if w.get("today_min_c") is not None and w.get("today_max_c") is not None:
            rng = f"，今日{int(round(w['today_min_c']))}~{int(round(w['today_max_c']))}°C"
        snap.append(f"天气 {w.get('city', '')} {w['condition']} {w['temp_c']}°C(体感{w.get('feels_like_c', '?')}°C{rng})")
    if snap:
        lines.append("当前快照：" + " | ".join(snap))

    any_quiet = all(ev.get("quiet") for ev in events)
    only_checkin = len(events) == 1 and events[0].get("reason") == "random_checkin"
    has_wake_up = any(ev.get("reason") == "wake_up" for ev in events)
    proc_narr = ((state.get("sleep_last_night") or {}).get("process") or {}).get("narrative")
    if proc_narr and (has_wake_up or any_quiet):
        lines.append("夜间过程：" + proc_narr)

    recent_pres = state.get("recent_presence") or []
    if recent_pres and (any_quiet or only_checkin or has_wake_up):
        lines.append("上次留痕：" + recent_pres[-1])

    if any_quiet:
        lines.append(
            f"核心数据已全部附在上方，无需调用 read_file 读取 {state_file}。当前为夜间/静默事件，请勿创建系统日程或发震动通知打扰。"
            f"如果你想留下“我来过”的痕迹，可向 {presence_file} 追加一行（格式：- YYYY-MM-DD HH:MM | 想留的话），写完仍只回复 [SILENT] 即可；不写就直接回 [SILENT]。"
        )
    elif only_checkin:
        uname = str(cfg.get("user_name") or "你")
        lines.append(
            f"核心数据已全部附在上方，无需调用 read_file 读取 {state_file} 或修改 {last_chat_file}。结合当前状态、互动间隙和天气，如果你此刻想对{uname}说句贴心话或轻震一下手环，直接自然回复即可；"
            f"如果不想打扰，也可先往 {presence_file} 追加一行留痕，再只回复 [SILENT]。"
        )
    else:
        lines.append(
            f"核心数据已全部附在上方，无需调用 read_file 读取 {state_file} 或修改 {last_chat_file}。请直接根据上方信息自然回复{str(cfg.get('user_name') or '你')}即可（如已开启通知转发，你的回复通知会推送至手环，无需额外创建系统日程；若确实需要读文件，注意 Operit 的 read_file 参数名为 path 而非 file_path）。"
        )
    return "\n".join(lines)


def _run_am(args: list[str]) -> tuple[bool, str]:
    for cmd in ("am", "termux-am"):
        bin_path = shutil.which(cmd)
        if not bin_path:
            continue
        try:
            r = subprocess.run([bin_path, *args], capture_output=True, text=True, timeout=20)
            if r.returncode == 0:
                return True, cmd
        except Exception:
            continue
    return False, ""


def _build_am_intent_args(cfg: dict, prompt: str, events: list[dict], state_file: Path, alert_file: Path) -> list[str]:
    mode = cfg.get("wake_mode", "operit_intent")
    if mode in ("operit_intent", "external_chat"):
        op = cfg.get("operit") or {}
        pkg = str(op.get("package") or "com.ai.assistance.operit")
        args = [
            "broadcast", "-a", OPERIT_EXTERNAL_CHAT_ACTION, "-p", pkg,
            "--es", "message", prompt,
            "--es", "request_id", f"body-{int(time.time())}",
            "--ez", "create_if_none", "true",
            "--ez", "show_floating", "true" if op.get("show_floating") else "false",
            "--ez", "stop_after", "false",
            "--el", "timeout_ms", str(int(op.get("timeout_ms") or 45000)),
        ]
        if op.get("chat_id"):
            args.extend(["--es", "chat_id", str(op["chat_id"])])
        elif op.get("group"):
            args.extend(["--es", "group", str(op["group"])])
        return args

    if mode in ("operit_workflow", "workflow"):
        op = cfg.get("operit") or {}
        pkg = str(op.get("package") or "com.ai.assistance.operit")
        return [
            "broadcast", "-a", OPERIT_WORKFLOW_ACTION, "-p", pkg,
            "--es", "event", events[0]["reason"],
            "--es", "message", prompt,
            "--es", "state_file", str(state_file),
            "--es", "alert_file", str(alert_file),
        ]

    # 通用 Android Intent 模板（可用于 RikkaHub/Aru/Tasker/MacroDroid）
    icfg = cfg.get("android_intent") or {}
    action = str(icfg.get("action") or "").strip()
    if not action:
        return []
    args = ["broadcast", "-a", action]
    if icfg.get("package"):
        args.extend(["-p", str(icfg["package"])])
    if icfg.get("component"):
        args.extend(["-n", str(icfg["component"])])
    subs = {
        "message": prompt,
        "reason": events[0]["reason"],
        "state_file": str(state_file),
        "alert_file": str(alert_file),
        "timestamp": local_now().isoformat(),
    }
    extras = icfg.get("extras") or {}
    if isinstance(extras, dict):
        for k, v in extras.items():
            if isinstance(v, bool):
                args.extend(["--ez", str(k), "true" if v else "false"])
            elif isinstance(v, int):
                args.extend(["--ei", str(k), str(v)])
            else:
                val = str(v)
                for sk, sv in subs.items():
                    val = val.replace("{" + sk + "}", sv)
                args.extend(["--es", str(k), val])
    return args


def _post_webhook(cfg: dict, prompt: str, events: list[dict], state: dict) -> bool:
    wh = cfg.get("webhook") or {}
    url = str(wh.get("url") or "").strip()
    if not url:
        print("webhook.url 未配置，跳过投递")
        return False
    payload = {
        "schema": 2,
        "source": "body-sense-bridge",
        "timestamp": local_now().isoformat(),
        "message": prompt,
        "quiet": all(ev.get("quiet") for ev in events),
        "events": events,
    }
    if wh.get("include_state"):
        payload["state"] = state
    headers = {"Content-Type": "application/json"}
    if isinstance(wh.get("headers"), dict):
        for k, v in wh["headers"].items():
            headers[str(k)] = str(v)
    timeout = float(_to_num(wh.get("timeout_seconds")) or 15)
    try:
        with httpx.Client(timeout=timeout) as client:
            r = client.post(url, json=payload, headers=headers)
            r.raise_for_status()
        print(f"已通过 webhook 投递（HTTP {r.status_code}）")
        return True
    except Exception as exc:
        print(f"webhook 投递失败: {exc}")
        return False


def push_to_frontend(events: list[dict], state: dict, cfg: dict | None = None) -> bool:
    """按 config.json 的 wake_mode 把事件送往目标前端。"""
    cfg = cfg if cfg is not None else load_user_config()
    _, state_file, _, alert_file = get_state_paths(cfg)
    mode = str(cfg.get("wake_mode", "operit_intent")).strip()
    if mode == "file_only":
        print("当前为 file_only 模式，已仅更新本地快照与 alert.json")
        return True

    prompt = build_wake_prompt(events, state, cfg)
    if mode == "webhook":
        return _post_webhook(cfg, prompt, events, state)

    args = _build_am_intent_args(cfg, prompt, events, state_file, alert_file)
    if not args:
        print(f"wake_mode={mode} 配置不完整，已写入 alert.json 兜底")
        return False
    ok, cmd = _run_am(args)
    print(f"已通过 {cmd} ({mode}) 唤醒前端" if ok else f"{mode} 广播未送达（已写入 alert.json）")
    return ok


def record_and_push_events(now: datetime, events: list[dict], state: dict, cfg: dict | None = None, cursor: dict | None = None) -> None:
    if not events:
        return
    cfg = cfg if cfg is not None else load_user_config()
    _, _, _, alert_file = get_state_paths(cfg)
    now_ts = now.isoformat()
    box = _load_json(alert_file, {"schema": 2, "alerts": []})
    new_items = [
        {
            "id": f"{now.strftime('%Y%m%d%H%M%S')}-{ev['reason']}",
            "time": now_ts,
            "reason": ev["reason"],
            "priority": ev.get("priority", "normal"),
            "quiet": bool(ev.get("quiet", False)),
            "message": ev["message"],
        }
        for ev in events
    ]
    box["alerts"] = (new_items + box.get("alerts", []))[:30]
    box["updated_at"] = now_ts
    _save_json(alert_file, box)

    title = str(cfg.get("notify_title") or "Body Sense")
    allow_local = cfg.get("enable_local_notify_on_high", True)
    has_high = any(ev.get("priority") == "high" and not ev.get("quiet") for ev in events)
    if allow_local and has_high:
        notify(title, events[0]["message"], high=True)

    push_to_frontend(events, state, cfg)
    if isinstance(cursor, dict):
        mark_wake_timestamps(now, events, cursor)


# ---------- 容错补同步（日报未结算或拆分睡眠出错时，自动走 raw sleep / raw steps） ----------

def _parse_sleep_record_to_model(
    user_id: str,
    region: str,
    seg: dict,
    *,
    sleep_id: str,
    source_record_id: str,
    collected_at: datetime,
    sleep_score: int | None = None,
    default_is_nap: bool = False,
):
    from mi_fitness_mcp.models import SleepSession, SleepStage

    bed_ts = _to_num(seg.get("bedtime") or seg.get("device_bedtime") or seg.get("start_time"))
    wake_ts = _to_num(seg.get("wake_up_time") or seg.get("device_wake_up_time") or seg.get("end_time"))
    if bed_ts is None or wake_ts is None or wake_ts <= bed_ts:
        return None
    start_at = datetime.fromtimestamp(int(bed_ts), tz=TZ)
    end_at = datetime.fromtimestamp(int(wake_ts), tz=TZ)
    awake_min = max(0, int(_to_num(seg.get("sleep_awake_duration") or seg.get("awake_duration")) or 0))
    deep_min = _to_num(seg.get("sleep_deep_duration") or seg.get("deep_duration"))
    light_min = _to_num(seg.get("sleep_light_duration") or seg.get("light_duration"))
    rem_min = _to_num(seg.get("sleep_rem_duration") or seg.get("rem_duration"))

    stages = []
    for sname, smin in (("deep", deep_min), ("light", light_min), ("rem", rem_min)):
        if smin is not None and smin >= 0:
            stages.append(SleepStage(stage=sname, minutes=int(smin)))

    dur = _to_num(seg.get("duration"))
    if dur is None or dur <= 0:
        if stages:
            dur = sum(st.minutes for st in stages)
        else:
            dur = max(0, int((wake_ts - bed_ts) // 60) - awake_min)
    dur_int = int(dur)
    if dur_int <= 0:
        return None

    if "is_nap" in seg:
        is_nap = bool(seg.get("is_nap"))
    else:
        st_hour = start_at.hour
        is_nap = default_is_nap or (dur_int < 180 and 9 <= st_hour < 20)

    sc = _to_num(sleep_score if sleep_score is not None else seg.get("sleep_score"))
    sc_int = int(sc) if (sc is not None and 0 < sc <= 100) else None
    return SleepSession(
        id=f"mi_fitness_sleep_{sleep_id}",
        provider="mi_fitness",
        source_type="cloud_session",
        source_record_id=source_record_id,
        user_id=user_id or "unknown",
        timezone="Asia/Shanghai" if region in ("", "cn") else "UTC",
        collected_at=collected_at,
        sleep_id=sleep_id,
        start_at=start_at,
        end_at=end_at,
        duration_minutes=dur_int,
        time_asleep_minutes=dur_int,
        time_awake_minutes=awake_min,
        sleep_score=sc_int,
        is_nap=is_nap,
        stages=stages,
    )


async def _fallback_sync_sleep(adapter, db, user_id: str, yesterday: str, today: str) -> int:
    region = getattr(adapter, "region", "cn") or "cn"
    batch = []

    fetch_dr = getattr(adapter, "_fetch_daily_reports", None)
    parse_fn = getattr(adapter, "_parse_value", None)
    if fetch_dr and parse_fn:
        try:
            dr_items = await fetch_dr("sleep", yesterday, today)
            by_day: dict[str, tuple[tuple[int, int], dict]] = {}
            for item in dr_items or []:
                ts = _to_num(item.get("time"))
                if ts is None:
                    continue
                day = datetime.fromtimestamp(int(ts), tz=TZ).date().isoformat()
                if not (yesterday <= day <= today):
                    continue
                rank = (int(item.get("update_time", 0) or 0), int(item.get("watermark", 0) or 0))
                if day not in by_day or rank > by_day[day][0]:
                    by_day[day] = (rank, item)
            for day, (_, item) in sorted(by_day.items()):
                try:
                    payload = parse_fn(item)
                    segs = payload.get("segment_details")
                    if not isinstance(segs, list) or not segs:
                        continue
                    collected = datetime.fromtimestamp(int(item.get("update_time") or item["time"]), tz=TZ)
                    for idx, seg in enumerate(sorted(segs, key=lambda s: int(s.get("bedtime") or 0))):
                        model = _parse_sleep_record_to_model(
                            user_id,
                            region,
                            seg,
                            sleep_id=f"daily_report_{day}_{idx}",
                            source_record_id=f"daily_report:{day}",
                            collected_at=collected,
                            sleep_score=payload.get("sleep_score") if len(segs) == 1 else None,
                        )
                        if model is not None:
                            batch.append(model)
                except Exception:
                    continue
        except Exception:
            pass

    fetch_key = getattr(adapter, "_fetch_key", None)
    if fetch_key and parse_fn:
        try:
            raw_items = await fetch_key("sleep", yesterday, today)
            for item in raw_items or []:
                try:
                    payload = parse_fn(item)
                    if not isinstance(payload, dict):
                        continue
                    bed_ts = _to_num(payload.get("bedtime") or payload.get("device_bedtime") or payload.get("start_time"))
                    wake_ts = _to_num(payload.get("wake_up_time") or payload.get("device_wake_up_time") or payload.get("end_time"))
                    if bed_ts is None or wake_ts is None or wake_ts <= bed_ts:
                        continue
                    end_day = datetime.fromtimestamp(int(wake_ts), tz=TZ).date().isoformat()
                    if not (yesterday <= end_day <= today):
                        continue
                    ts = _to_num(item.get("update_time") or item.get("time") or wake_ts)
                    collected = datetime.fromtimestamp(int(ts), tz=TZ)
                    model = _parse_sleep_record_to_model(
                        user_id,
                        region,
                        payload,
                        sleep_id=f"raw_{int(bed_ts)}_{int(wake_ts)}",
                        source_record_id=f"raw:{int(bed_ts)}",
                        collected_at=collected,
                    )
                    if model is not None:
                        batch.append(model)
                except Exception:
                    continue
        except Exception:
            pass

    if batch:
        await asyncio.to_thread(db.insert_records_batch, "sleep", batch)
    return len(batch)


async def _fallback_sync_daily_activity(adapter, db, user_id: str, yesterday: str, today: str) -> int:
    from mi_fitness_mcp.models import DailyActivity

    region = getattr(adapter, "region", "cn") or "cn"
    fetch_dr = getattr(adapter, "_fetch_daily_reports", None)
    fetch_key = getattr(adapter, "_fetch_key", None)
    parse_fn = getattr(adapter, "_parse_value", None)
    batch = []
    have_days: set[str] = set()

    if fetch_dr and parse_fn:
        steps_by_day: dict[str, tuple[tuple[int, int], dict]] = {}
        kcal_by_day: dict[str, tuple[tuple[int, int], dict]] = {}
        for key, target in (("steps", steps_by_day), ("calories", kcal_by_day)):
            try:
                for item in (await fetch_dr(key, yesterday, today)) or []:
                    ts = _to_num(item.get("time"))
                    if ts is None:
                        continue
                    day = datetime.fromtimestamp(int(ts), tz=TZ).date().isoformat()
                    if not (yesterday <= day <= today):
                        continue
                    rank = (int(item.get("update_time", 0) or 0), int(item.get("watermark", 0) or 0))
                    if day not in target or rank > target[day][0]:
                        target[day] = (rank, item)
            except Exception:
                continue
        for day, (_, step_item) in sorted(steps_by_day.items()):
            try:
                sp = parse_fn(step_item)
                if "steps" not in sp:
                    continue
                cp = parse_fn(kcal_by_day[day][1]) if day in kcal_by_day else {}
                batch.append(DailyActivity(
                    id=f"mi_fitness_activity_{day}",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    source_record_id=f"daily_report:{day}",
                    user_id=user_id or "unknown",
                    timezone="Asia/Shanghai" if region in ("", "cn") else "UTC",
                    collected_at=datetime.fromtimestamp(int(step_item["time"]), tz=TZ),
                    date=day,
                    steps=int(_to_num(sp.get("steps")) or 0),
                    distance_m=float(_to_num(sp.get("distance")) or 0.0),
                    active_kcal=float(_to_num(cp.get("calories")) or 0.0),
                ))
                have_days.add(day)
            except Exception:
                continue

    if today not in have_days and fetch_key and parse_fn:
        try:
            raw_steps = await fetch_key("steps", today, today) or []
            total_steps = 0
            total_dist = 0.0
            latest_ts = None
            for item in raw_steps:
                try:
                    p = parse_fn(item)
                    st_val = _to_num(p.get("steps") or p.get("step"))
                    if st_val and st_val > 0:
                        total_steps += int(st_val)
                    dist_val = _to_num(p.get("distance"))
                    if dist_val and dist_val > 0:
                        total_dist += float(dist_val)
                    ts_val = _to_num(item.get("time"))
                    if ts_val and (latest_ts is None or ts_val > latest_ts):
                        latest_ts = ts_val
                except Exception:
                    continue
            if total_steps > 0:
                batch.append(DailyActivity(
                    id=f"mi_fitness_activity_{today}",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    source_record_id=f"raw_steps:{today}",
                    user_id=user_id or "unknown",
                    timezone="Asia/Shanghai" if region in ("", "cn") else "UTC",
                    collected_at=datetime.fromtimestamp(int(latest_ts or time.time()), tz=TZ),
                    date=today,
                    steps=total_steps,
                    distance_m=total_dist,
                    active_kcal=0.0,
                ))
        except Exception:
            pass

    if batch:
        await asyncio.to_thread(db.insert_records_batch, "daily_activity", batch)
    return len(batch)


# ---------- 主同步循环 ----------

async def poll_once() -> dict:
    from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
    from mi_fitness_mcp.auth import load_mi_fitness_token
    from mi_fitness_mcp.services.query_service import QueryService
    from mi_fitness_mcp.services.sync_service import SyncService
    from mi_fitness_mcp.storage import Database

    user_id, pass_token = load_mi_fitness_token()
    if not user_id or not pass_token:
        raise RuntimeError("尚未登录（凭据为空）。请先运行: python poll.py login")

    cfg = load_user_config()
    state_dir, state_file, baseline_file, _ = get_state_paths(cfg)
    presence_file, _ = get_extra_state_paths(cfg)
    mi_cfg = build_mi_config()
    db = Database(mi_cfg.database_path)
    adapter = MiFitnessCloudAdapter(user_id=user_id, pass_token=pass_token, region=mi_cfg.region)

    connected = adapter.connect()
    if inspect.isawaitable(connected):
        connected = await connected
    if not connected:
        last_err = str(getattr(adapter, "last_error", "") or "")
        net_markers = ("ConnectError", "Timeout", "NetworkError", "RemoteProtocolError", "OSError", "gaierror", "TLS", "SSL")
        if any(m in last_err for m in net_markers):
            raise ConnectionError(f"网络暂不可达（{last_err}），下轮重试")
        raise RuntimeError(f"小米会话连接失败：可能凭据已过期，需重新 login（{last_err or 'unknown'}）")

    try:
        sync = SyncService(adapter, db)
        now = local_now()
        today = now.strftime("%Y-%m-%d")
        yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        week_ago = (now - timedelta(days=7)).strftime("%Y-%m-%d")

        data_types = []
        try:
            avail = adapter.get_available_data_types()
            if inspect.isawaitable(avail):
                avail = await avail
            if avail:
                data_types = [d if isinstance(d, str) else str(getattr(d, "value", d)) for d in avail]
        except Exception:
            pass
        if not data_types:
            data_types = FALLBACK_DATA_TYPES

        synced, failed = [], []
        sleep_sync_failed = False
        activity_sync_failed = False
        for dt in data_types:
            try:
                r = sync.sync_data_type(dt, yesterday, today)
                res = await r if inspect.isawaitable(r) else r
                if isinstance(res, dict) and res.get("status") not in (None, "ok"):
                    err_msg = res.get("error") or res.get("error_code") or res.get("status")
                    failed.append(f"{dt}: {err_msg}")
                    if dt == "sleep":
                        sleep_sync_failed = True
                    elif dt == "daily_activity":
                        activity_sync_failed = True
                else:
                    synced.append(dt)
            except Exception as exc:
                failed.append(f"{dt}: {exc}")
                if dt == "sleep":
                    sleep_sync_failed = True
                elif dt == "daily_activity":
                    activity_sync_failed = True

        q = QueryService(db, user_id)

        if sleep_sync_failed or not (q.get_sleep_sessions(today, today, include_naps=True) or []):
            rec_count = await _fallback_sync_sleep(adapter, db, user_id, yesterday, today)
            if sleep_sync_failed and rec_count > 0:
                failed = [f for f in failed if not f.startswith("sleep:")]
                synced.append("sleep(fallback)")

        if activity_sync_failed or not (q.get_daily_summaries(today, today) or []):
            act_count = await _fallback_sync_daily_activity(adapter, db, user_id, yesterday, today)
            if activity_sync_failed and act_count > 0:
                failed = [f for f in failed if not f.startswith("daily_activity:")]
                synced.append("daily_activity(fallback)")

        cursor = _load_json(CURSOR_FILE, {})
        if not isinstance(cursor, dict):
            cursor = {}

        mens = await probe_menstruation(adapter, week_ago, today, cursor)
        weather = await fetch_weather(now, cursor, cfg)

        baseline = _load_json(baseline_file, {})
        if not isinstance(baseline, dict) or baseline.get("computed_day") != today:
            baseline = compute_baseline(q, now)
            baseline["computed_day"] = today
            _save_json(baseline_file, baseline)

        ensure_presence_file(presence_file)
        all_sleeps_preview = q.get_sleep_sessions(yesterday, today, include_naps=True) or []
        main_sleeps_preview = [s for s in all_sleeps_preview if not s.get("is_nap")]
        last_main_preview = main_sleeps_preview[-1] if main_sleeps_preview else None
        sleep_raw_detail = await fetch_sleep_raw_detail(adapter, yesterday, today, last_main_preview, cursor)

        state = build_state(q, now, synced, failed, baseline, mens, cursor, weather, cfg=cfg, sleep_raw_detail=sleep_raw_detail)
        events = evaluate_events(q, now, state, baseline, cursor, cfg)
        state["recent_events"] = cursor.get("recent_events", [])[:8]

        state_dir.mkdir(parents=True, exist_ok=True)
        _save_json(state_file, state)
        _save_json(CURSOR_FILE, cursor)

        BASE_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps({
                "at": now.isoformat(),
                "hr": state["heart_rate"]["bpm"] if state["heart_rate"] else None,
                "hr_age_min": state["heart_rate"]["age_minutes"] if state["heart_rate"] else None,
                "spo2": state["spo2"]["value"] if state["spo2"] else None,
                "stress": state["stress"]["value"] if state["stress"] else None,
                "steps": (state["today_activity"] or {}).get("steps"),
                "sleep_min": state["sleep_last_night"]["duration_minutes"] if state["sleep_last_night"] else None,
                "events": [e["reason"] for e in events],
                "failed": failed,
            }, ensure_ascii=False) + "\n")

        if events:
            print("⚠️ 状态变化: " + "；".join(e["message"] for e in events))
            record_and_push_events(now, events, state, cfg, cursor=cursor)
            _save_json(CURSOR_FILE, cursor)

        return state
    finally:
        close_fn = getattr(adapter, "close", None)
        if close_fn:
            res = close_fn()
            if inspect.isawaitable(res):
                await res


# ---------- 下行敲手腕（AI 主动震动手环发通知） ----------

def _is_sleeping_now(now: datetime, cfg: dict) -> bool:
    if is_quiet_hours(now, cfg):
        return True
    cursor = _load_json(CURSOR_FILE, {})
    onset_ts = (cursor.get("cooldowns") or {}).get("sleep_onset")
    onset_dt = _parse_dt(onset_ts)
    if onset_dt and 0 <= (now - onset_dt).total_seconds() <= 8 * 3600:
        _, state_file, _, _ = get_state_paths(cfg)
        st = _load_json(state_file, {})
        sl_end = _parse_dt(((st.get("sleep_last_night") or {}).get("end_at")))
        if not sl_end or sl_end < onset_dt:
            return True
    return False


def send_wrist_ping(
    message: str,
    title: str | None = None,
    force: bool = False,
    cfg: dict | None = None,
) -> tuple[bool, dict]:
    """通过 Termux:API 发送高优先级通知（由手环官方通道震动提醒）；静默时段自动保护。"""
    cfg = cfg if cfg is not None else load_user_config()
    now = local_now()
    msg = str(message or "").strip()
    if not msg:
        return False, {"ok": False, "error": "empty_message"}

    if not force and _is_sleeping_now(now, cfg):
        return False, {"ok": False, "deferred": True, "reason": "quiet_or_sleeping"}

    final_title = str(title or cfg.get("notify_title") or "Body Sense").strip()
    notify(final_title, msg, high=True)

    _, _, _, alert_file = get_state_paths(cfg)
    box = _load_json(alert_file, {"schema": 2, "alerts": []})
    box["alerts"] = ([{
        "id": f"{now.strftime('%Y%m%d%H%M%S')}-wrist_ping",
        "time": now.isoformat(),
        "reason": "wrist_ping",
        "priority": "normal",
        "quiet": False,
        "message": f"{final_title}: {msg}",
    }] + box.get("alerts", []))[:30]
    box["updated_at"] = now.isoformat()
    _save_json(alert_file, box)
    return True, {"ok": True, "title": final_title, "sent_at": now.isoformat()}


def start_notify_server(cfg: dict | None = None) -> ThreadingHTTPServer | None:
    """在后台线程启动轻量 HTTP 接收口，供本机或局域网 AI 主动敲手腕。"""
    cfg = cfg if cfg is not None else load_user_config()
    scfg = cfg.get("notify_server") or {}
    if not isinstance(scfg, dict) or not scfg.get("enabled"):
        return None

    host = str(scfg.get("host") or "127.0.0.1").strip()
    port = int(_to_num(scfg.get("port")) or 18765)
    token = str(scfg.get("token") or "").strip()
    if host not in ("127.0.0.1", "localhost", "::1") and not token:
        print("安全保护：notify_server 绑定非本机地址时必须配置 token，已自动回退到 127.0.0.1")
        host = "127.0.0.1"

    class NotifyHandler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, obj: dict) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            if not token:
                return True
            hdr = self.headers.get("X-Bridge-Token") or ""
            if not hdr:
                auth = self.headers.get("Authorization") or ""
                if auth.lower().startswith("bearer "):
                    hdr = auth[7:].strip()
            return bool(hdr) and hmac.compare_digest(hdr, token)

        def do_GET(self):
            if self.path.split("?")[0] == "/health":
                self._send_json(200, {"ok": True, "quiet_now": is_quiet_hours(local_now(), load_user_config())})
            else:
                self._send_json(404, {"ok": False, "error": "not_found"})

        def do_POST(self):
            path = self.path.split("?")[0]
            if path not in ("/ping", "/notify", "/presence", "/heartbeat"):
                self._send_json(404, {"ok": False, "error": "not_found"})
                return
            if not self._check_auth():
                self._send_json(401, {"ok": False, "error": "unauthorized"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 32768:
                    if path == "/heartbeat" and length == 0:
                        body = {}
                    else:
                        raise ValueError("invalid content length")
                else:
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    if not isinstance(body, dict):
                        raise ValueError("json object expected")
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return

            cur_cfg = load_user_config()
            pres_path, chat_path = get_extra_state_paths(cur_cfg)
            if path == "/presence":
                res = append_presence_note(str(body.get("note") or body.get("message") or ""), path=pres_path)
                self._send_json(200 if res.get("ok") else 400, res)
                return
            if path == "/heartbeat":
                res = record_last_chat_timestamp(path=chat_path, source=str(body.get("source") or "http"))
                self._send_json(200, res)
                return

            ok, res = send_wrist_ping(
                message=str(body.get("message") or ""),
                title=body.get("title"),
                force=bool(body.get("force", False)),
                cfg=cur_cfg,
            )
            self._send_json(200 if (ok or res.get("deferred")) else 400, res)

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer((host, port), NotifyHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    print(f"下行敲手腕监听已启动: http://{host}:{srv.server_address[1]}/ping")
    return srv


# ---------- 命令行入口 ----------

async def cmd_once() -> int:
    install_file_keyring()
    cfg = load_user_config()
    state_dir, state_file, _, _ = get_state_paths(cfg)
    if not (HOME / "storage").exists() and str(state_dir).startswith(str(HOME / "storage")):
        print("尚未授予 Termux 存储权限。请先运行一次: termux-setup-storage 并允许")
        return 1
    state = await poll_once()
    hr = state.get("heart_rate")
    sl = state.get("sleep_last_night")
    act = state.get("today_activity") or {}
    w = state.get("weather") or {}
    print("本轮完成。")
    print(f"  最新心率: {int(hr['bpm'])} bpm（{hr['age_minutes']} 分钟前）" if hr else "  今天尚无心率样本")
    if state.get("spo2") or state.get("stress"):
        print(f"  血氧: {(state.get('spo2') or {}).get('value', '-')}% | 压力: {(state.get('stress') or {}).get('value', '-')}")
    if act:
        print(f"  今日步数: {act.get('steps', 0)} | 运动记录: {len(state.get('workouts_today') or [])} 条")
    if sl:
        print(f"  昨晚睡眠: {sl['time_asleep_minutes']} 分钟睡着，得分 {sl['sleep_score']}")
    if w:
        print(f"  天气: {w.get('city','')} {w.get('condition')} {w.get('temp_c')}°C")
    print(f"  状态文件: {state_file}")
    return 0


async def cmd_run() -> int:
    install_file_keyring()
    cfg = load_user_config()
    state_dir, _, _, _ = get_state_paths(cfg)
    if not (HOME / "storage").exists() and str(state_dir).startswith(str(HOME / "storage")):
        print("尚未授予 Termux 存储权限。请先运行一次: termux-setup-storage 并允许")
        return 1
    interval = get_poll_interval_seconds(cfg)
    title = str(cfg.get("notify_title") or "Body Sense")
    last_notify = 0.0
    srv = start_notify_server(cfg)
    print(f"常驻循环开始：每 {interval // 60} 分钟一轮（模式: {cfg.get('wake_mode', 'operit_intent')}）。Ctrl+C 停止。")
    try:
        while True:
            try:
                state = await poll_once()
                hr = state.get("heart_rate")
                stamp = local_now().strftime("%H:%M")
                if hr:
                    print(f"[{stamp}] OK  心率 {int(hr['bpm'])} bpm（{hr['age_minutes']} 分钟前）")
                else:
                    print(f"[{stamp}] OK（今天尚无心率样本）")
            except RuntimeError as exc:
                print(f"[{local_now():%H:%M}] 需要处理: {exc}")
                if time.time() - last_notify > 4 * 3600:
                    notify(title, f"需要处理：{exc}。打开 Termux 运行 poll.py login", high=True)
                    last_notify = time.time()
                await asyncio.sleep(30 * 60)
                continue
            except Exception as exc:
                print(f"[{local_now():%H:%M}] 本轮跳过（网络或临时故障）: {exc}")
            await asyncio.sleep(interval)
    finally:
        if srv is not None:
            srv.shutdown()
            srv.server_close()


def cmd_status() -> int:
    cfg = load_user_config()
    _, state_file, _, _ = get_state_paths(cfg)
    state = _load_json(state_file, None)
    if not isinstance(state, dict):
        print(f"未找到状态文件：{state_file}")
        return 1
    print(json.dumps(state, ensure_ascii=False, indent=2))
    return 0


def cmd_doctor() -> int:
    """5 项健康自检，便于首次部署快速排错。"""
    install_file_keyring()
    cfg = load_user_config()
    state_dir, state_file, _, _ = get_state_paths(cfg)
    print("=== body-sense-bridge 健康体检 ===")

    # 1. 存储目录可写性
    storage_ok = True
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        probe = state_dir / ".doctor_probe"
        probe.write_text("ok", "utf-8")
        probe.unlink()
    except Exception as exc:
        storage_ok = False
        print(f"[FAIL] 状态目录不可写 ({state_dir}): {exc}")
    if storage_ok:
        print(f"[ OK ] 状态目录可写: {state_dir}")

    # 2. 登录凭据
    uid, tok = None, None
    try:
        from mi_fitness_mcp.auth import load_mi_fitness_token
        uid, tok = load_mi_fitness_token()
    except Exception as exc:
        print(f"[FAIL] 无法读取凭据模块: {exc}")
    if uid and tok:
        print(f"[ OK ] 小米登录凭据已保存 (user_id={str(uid)[:3]}***)")
    else:
        print("[WARN] 小米尚未登录，请运行: python poll.py login")

    # 3. 唤醒插座状态
    mode = str(cfg.get("wake_mode", "operit_intent"))
    if mode in ("operit_intent", "operit_workflow", "android_intent", "external_chat", "workflow"):
        am_bin = shutil.which("am") or shutil.which("termux-am")
        if am_bin:
            print(f"[ OK ] 唤醒模式 {mode}，广播命令可用: {am_bin}")
        else:
            print(f"[WARN] 唤醒模式 {mode}，但当前环境未找到 am / termux-am")
    elif mode == "webhook":
        url = str((cfg.get("webhook") or {}).get("url") or "")
        print(f"[{' OK ' if url else 'FAIL'}] 唤醒模式 webhook -> {url or '未配置 url'}")
    else:
        print(f"[ OK ] 唤醒模式 {mode}")

    # 4. 天气配置
    wcfg = cfg.get("weather") or {}
    if wcfg.get("enabled"):
        print(f"[ OK ] 天气已启用: city={wcfg.get('city', '-')}")
    else:
        print("[INFO] 天气模块未启用（可在 config.json 中设 weather.enabled = true）")

    # 5. 最近一次状态
    st = _load_json(state_file, None)
    if isinstance(st, dict) and st.get("updated_at"):
        print(f"[ OK ] 最近一次快照时间: {st['updated_at']}")
    else:
        print("[INFO] 尚未产生 state.json（可运行一次 python poll.py once）")
    return 0


def cmd_test_wake() -> int:
    cfg = load_user_config()
    _, state_file, _, _ = get_state_paths(cfg)
    state = _load_json(state_file, {})
    events = [{
        "reason": "test_wake",
        "priority": "normal",
        "quiet": False,
        "message": "这是一次 body-sense-bridge 通路测试：确认前端已收到身体感知唤醒。",
    }]
    ok = push_to_frontend(events, state if isinstance(state, dict) else {}, cfg)
    return 0 if ok else 1


def cmd_ping(argv: list[str]) -> int:
    force = "--force" in argv
    title = None
    msg_parts = []
    i = 0
    while i < len(argv):
        if argv[i] == "--force":
            i += 1
        elif argv[i] == "--title" and i + 1 < len(argv):
            title = argv[i + 1]
            i += 2
        else:
            msg_parts.append(argv[i])
            i += 1
    msg = " ".join(msg_parts).strip()
    if not msg:
        print('用法: python poll.py ping "想说的话" [--title 标题] [--force]')
        return 1
    ok, res = send_wrist_ping(msg, title=title, force=force)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if ok else 1


def cmd_presence(argv: list[str]) -> int:
    msg = " ".join(argv).strip()
    if not msg:
        print('用法: python poll.py presence "此刻想留的一句话"')
        return 1
    pres_path, _ = get_extra_state_paths(load_user_config())
    res = append_presence_note(msg, path=pres_path)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


def cmd_chat_mark(argv: list[str]) -> int:
    src = argv[0].strip() if argv else "cli"
    _, chat_path = get_extra_state_paths(load_user_config())
    res = record_last_chat_timestamp(path=chat_path, source=src or "cli")
    print(json.dumps(res, ensure_ascii=False))
    return 0


def main() -> int:
    valid = ("login", "once", "run", "status", "doctor", "test-wake", "ping", "presence", "chat-mark")
    if len(sys.argv) < 2 or sys.argv[1] not in valid:
        print(__doc__)
        return 1
    cmd = sys.argv[1]
    if cmd == "login":
        return cmd_login(sys.argv[2:])
    if cmd == "status":
        return cmd_status()
    if cmd == "doctor":
        return cmd_doctor()
    if cmd == "test-wake":
        return cmd_test_wake()
    if cmd == "ping":
        return cmd_ping(sys.argv[2:])
    if cmd == "presence":
        return cmd_presence(sys.argv[2:])
    if cmd == "chat-mark":
        return cmd_chat_mark(sys.argv[2:])
    return asyncio.run(cmd_once() if cmd == "once" else cmd_run())


if __name__ == "__main__":
    sys.exit(main())
