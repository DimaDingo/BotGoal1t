import asyncio
import os
import sqlite3
import sys
import hashlib
import html
import re
from datetime import datetime, timezone

import httpx
import requests
from dotenv import load_dotenv
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.request import HTTPXRequest
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

load_dotenv()

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

def _parse_chat_id(raw: str):
    raw = (raw or "").strip()
    if raw.lstrip("-").isdigit():
        return int(raw)
    return raw

# чат для команд
CHAT_ID = _parse_chat_id(os.getenv("TELEGRAM_CHAT_ID") or "")

# куда постить сигналы (по умолчанию туда же, где команды)
POST_CHAT_ID = _parse_chat_id(os.getenv("TELEGRAM_POST_CHAT_ID") or "") or CHAT_ID

JSON_URL = os.getenv("SPIN_JSON_URL")
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", 20))

# фиксируем окно по умолчанию 18-25, но оставляем возможность менять командой /set_minute
ALERT_MINUTE_FROM = int(os.getenv("ALERT_MINUTE_FROM", 18))
ALERT_MINUTE_TO = int(os.getenv("ALERT_MINUTE_TO", 25))
_ALERT_MINUTE_LEGACY = os.getenv("ALERT_MINUTE")

LEAGUES_PAGE_SIZE = int(os.getenv("LEAGUES_PAGE_SIZE", 25))
PRINT_CYCLE_STATS = (os.getenv("PRINT_CYCLE_STATS", "0") or "").strip().lower() in ("1", "true", "yes", "on")

# Режим счёта:
# 0 (по умолчанию) — сигналим только при 0:0 (если счёт известен; если FS пустой — допускаем, но аккуратно фиксируем базу позже)
# 1 — разрешить сигнал при любом счёте
DEFAULT_ALLOW_NONZERO_SCORE = int(os.getenv("ALLOW_NONZERO_SCORE", "0") or "0")

# --- strictness (качество сигналов) ---
MIN_SIGNAL_SCORE = int(float(os.getenv("MIN_SIGNAL_SCORE", "70") or "70"))  # минимум 0..100 для отправки
HIGH_SIGNAL_SCORE = int(float(os.getenv("HIGH_SIGNAL_SCORE", "82") or "82"))  # граница "Высокая"
TOP_SIGNALS_PER_CYCLE = int(float(os.getenv("TOP_SIGNALS_PER_CYCLE", "3") or "3"))  # максимум новых сигналов за цикл

HELP_TEXT = (
    "<b>Команды:</b>\n"
    "/leagues — список лиг (вкл/выкл)\n"
    "/status — текущие настройки\n"
    "/set_minute 18-25 — окно минуты сигнала\n"
    "/set_allow_score 0|1 — 0: только 0:0, 1: любой счёт\n"
    "/help — эта справка"
)

if not BOT_TOKEN or not CHAT_ID or not JSON_URL:
    raise RuntimeError("ENV error: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID / SPIN_JSON_URL")

# ---------------- Telegram (factory) ----------------
def make_bot() -> Bot:
    req = HTTPXRequest(
        connect_timeout=20,
        read_timeout=30,
        write_timeout=30,
        pool_timeout=30,
    )
    return Bot(token=BOT_TOKEN, request=req)

bot = make_bot()

# cache for /status (кандидаты до окна)
LAST_SNAPSHOT_AT = 0
LAST_CANDIDATES = []  # list[dict]


# ---------------- Spinbetter HTTP ----------------
session = requests.Session()
retries = Retry(
    total=5,
    connect=5,
    read=5,
    backoff_factor=0.8,
    status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=frozenset(["GET"]),
)
adapter = HTTPAdapter(max_retries=retries)
session.mount("https://", adapter)
session.mount("http://", adapter)

# ---------------- DB ----------------
conn = sqlite3.connect("state.db", check_same_thread=False)
cur = conn.cursor()

# alerts table: one row per signalled match (tracked until goal/HT)
cur.execute("""
CREATE TABLE IF NOT EXISTS alerts (
    match_id TEXT PRIMARY KEY,
    message_id INTEGER,
    post_chat_id TEXT,
    closed INTEGER DEFAULT 0,

    base_total INTEGER DEFAULT 0,
    base_fixed INTEGER DEFAULT 1,
    score_known_at_signal INTEGER DEFAULT 1,

    last_total INTEGER DEFAULT 0,
    goal_posted INTEGER DEFAULT 0,

    base_text TEXT DEFAULT ''
)
""")

# upgrades for older DBs (safe)
def _try_alter(sql):
    try:
        cur.execute(sql)
    except Exception:
        pass

_try_alter("ALTER TABLE alerts ADD COLUMN post_chat_id TEXT")
_try_alter("ALTER TABLE alerts ADD COLUMN base_total INTEGER DEFAULT 0")
_try_alter("ALTER TABLE alerts ADD COLUMN base_fixed INTEGER DEFAULT 1")
_try_alter("ALTER TABLE alerts ADD COLUMN score_known_at_signal INTEGER DEFAULT 1")
_try_alter("ALTER TABLE alerts ADD COLUMN last_total INTEGER DEFAULT 0")
_try_alter("ALTER TABLE alerts ADD COLUMN goal_posted INTEGER DEFAULT 0")
_try_alter("ALTER TABLE alerts ADD COLUMN base_text TEXT DEFAULT ''")

cur.execute("""
CREATE TABLE IF NOT EXISTS leagues (
    league_name TEXT PRIMARY KEY,
    enabled INTEGER DEFAULT 1
)
""")

cur.execute("""
CREATE TABLE IF NOT EXISTS league_map (
    league_id TEXT PRIMARY KEY,
    league_name TEXT UNIQUE
)
""")

cur.execute("""
CREATE TABLE IF NOT EXISTS bot_meta (
    k TEXT PRIMARY KEY,
    v TEXT
)
""")

conn.commit()

def now_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

# ---------------- helpers (meta/settings) ----------------
def meta_get(k):
    cur.execute("SELECT v FROM bot_meta WHERE k=?", (k,))
    r = cur.fetchone()
    return r[0] if r else None

def meta_set(k, v):
    cur.execute("INSERT OR REPLACE INTO bot_meta (k,v) VALUES (?,?)", (k, v))
    conn.commit()

def get_settings():
    """Runtime settings: prefer saved values from bot_meta, fallback to env."""
    if _ALERT_MINUTE_LEGACY and (os.getenv("ALERT_MINUTE_FROM") is None and os.getenv("ALERT_MINUTE_TO") is None):
        try:
            base = int(float(_ALERT_MINUTE_LEGACY))
            env_from, env_to = base, base + 7
        except Exception:
            env_from, env_to = ALERT_MINUTE_FROM, ALERT_MINUTE_TO
    else:
        env_from, env_to = ALERT_MINUTE_FROM, ALERT_MINUTE_TO

    mf = meta_get("alert_min_from")
    mt = meta_get("alert_min_to")
    an = meta_get("allow_nonzero_score")

    try:
        s_from = int(mf) if mf is not None else int(env_from)
    except Exception:
        s_from = int(env_from)

    try:
        s_to = int(mt) if mt is not None else int(env_to)
    except Exception:
        s_to = int(env_to)

    try:
        allow_nonzero = int(an) if an is not None else int(DEFAULT_ALLOW_NONZERO_SCORE)
    except Exception:
        allow_nonzero = int(DEFAULT_ALLOW_NONZERO_SCORE)

    # safety bounds
    s_from = max(1, min(s_from, 44))
    s_to = max(s_from, min(s_to, 45))
    allow_nonzero = 1 if int(allow_nonzero) == 1 else 0

    return s_from, s_to, allow_nonzero


def get_strict_settings():
    """Настройки строгости: prefer saved values from bot_meta, fallback to env."""
    ms = meta_get("min_signal_score")
    hs = meta_get("high_signal_score")
    tk = meta_get("top_signals_per_cycle")

    try:
        min_score = int(ms) if ms is not None else int(MIN_SIGNAL_SCORE)
    except Exception:
        min_score = int(MIN_SIGNAL_SCORE)

    try:
        high_score = int(hs) if hs is not None else int(HIGH_SIGNAL_SCORE)
    except Exception:
        high_score = int(HIGH_SIGNAL_SCORE)

    try:
        topk = int(tk) if tk is not None else int(TOP_SIGNALS_PER_CYCLE)
    except Exception:
        topk = int(TOP_SIGNALS_PER_CYCLE)

    min_score = max(0, min(min_score, 100))
    high_score = max(min_score, min(high_score, 100))
    topk = max(1, min(topk, 20))
    return min_score, high_score, topk

def set_strict_settings(min_score: int, high_score: int, topk: int):
    min_score = max(0, min(int(min_score), 100))
    high_score = max(min_score, min(int(high_score), 100))
    topk = max(1, min(int(topk), 20))
    meta_set("min_signal_score", str(min_score))
    meta_set("high_signal_score", str(high_score))
    meta_set("top_signals_per_cycle", str(topk))
    return min_score, high_score, topk

def set_minute_window(v_from: int, v_to: int):
    v_from = max(1, min(int(v_from), 44))
    v_to = max(v_from, min(int(v_to), 45))
    meta_set("alert_min_from", str(v_from))
    meta_set("alert_min_to", str(v_to))
    return v_from, v_to

def set_allow_nonzero(v: int):
    v = 1 if int(v) == 1 else 0
    meta_set("allow_nonzero_score", str(v))
    return v

# ---------------- state (alerts) ----------------
def get_state(mid):
    cur.execute("""
        SELECT
            message_id, post_chat_id, closed,
            base_total, base_fixed, score_known_at_signal,
            last_total, goal_posted, base_text
        FROM alerts
        WHERE match_id=?
    """, (mid,))
    return cur.fetchone()

def save_alert(mid, msg_id, post_chat_id, base_total, base_fixed, score_known_at_signal, last_total, base_text):
    cur.execute("""
        INSERT OR REPLACE INTO alerts
        (match_id,message_id,post_chat_id,closed,base_total,base_fixed,score_known_at_signal,last_total,goal_posted,base_text)
        VALUES (?,?,?,0,?,?,?,?,0,?)
    """, (mid, msg_id, str(post_chat_id), int(base_total or 0), int(base_fixed or 0), int(score_known_at_signal or 0), int(last_total or 0), str(base_text or "")))
    conn.commit()

def update_tracking(mid, last_total=None, goal_posted=None, base_total=None, base_fixed=None):
    sets = []
    args = []
    if last_total is not None:
        sets.append("last_total=?")
        args.append(int(last_total))
    if goal_posted is not None:
        sets.append("goal_posted=?")
        args.append(int(goal_posted))
    if base_total is not None:
        sets.append("base_total=?")
        args.append(int(base_total))
    if base_fixed is not None:
        sets.append("base_fixed=?")
        args.append(int(base_fixed))
    if not sets:
        return
    args.append(mid)
    cur.execute(f"UPDATE alerts SET {', '.join(sets)} WHERE match_id=?", tuple(args))
    conn.commit()

def close_alert(mid):
    cur.execute("UPDATE alerts SET closed=1 WHERE match_id=?", (mid,))
    conn.commit()

# ---------------- leagues ----------------
def ensure_league_id(name):
    name = (name or "").strip()
    if not name:
        return None
    lid = hashlib.sha1(name.encode("utf-8")).hexdigest()[:10]
    cur.execute(
        "INSERT OR IGNORE INTO league_map (league_id, league_name) VALUES (?,?)",
        (lid, name),
    )
    cur.execute(
        "INSERT OR IGNORE INTO leagues (league_name, enabled) VALUES (?,1)",
        (name,),
    )
    conn.commit()
    return lid

def toggle_league(lid):
    cur.execute("SELECT league_name FROM league_map WHERE league_id=?", (lid,))
    r = cur.fetchone()
    if not r:
        return None, None
    name = r[0]
    cur.execute("SELECT enabled FROM leagues WHERE league_name=?", (name,))
    e_row = cur.fetchone()
    e = e_row[0] if e_row else 1
    new = 0 if e else 1
    cur.execute("UPDATE leagues SET enabled=? WHERE league_name=?", (new, name))
    conn.commit()
    return name, bool(new)

def list_leagues():
    cur.execute("""
        SELECT league_name, enabled
        FROM leagues
        ORDER BY enabled DESC, league_name COLLATE NOCASE
    """)
    out = []
    for name, en in cur.fetchall():
        lid = ensure_league_id(name)
        if lid:
            out.append((name, en, lid))
    return out

def build_leagues_keyboard(page=0):
    rows = list_leagues()
    if not rows:
        return None

    page_size = max(5, min(int(LEAGUES_PAGE_SIZE), 60))
    pages = max(1, (len(rows) + page_size - 1) // page_size)
    page = max(0, min(int(page), pages - 1))
    start = page * page_size
    chunk = rows[start:start + page_size]

    kb = []
    for name, en, lid in chunk:
        mark = "🟢" if en else "🔴"
        kb.append([
            InlineKeyboardButton(
                f"{mark} {name}"[:64],
                callback_data=f"lg:t:{lid}:{page}"
            )
        ])

    prev_page = page - 1 if page > 0 else 0
    next_page = page + 1 if page < pages - 1 else pages - 1

    kb.append([
        InlineKeyboardButton("⬅️", callback_data=f"lg:p:{prev_page}"),
        InlineKeyboardButton(f"{page+1}/{pages}", callback_data="lg:noop"),
        InlineKeyboardButton("➡️", callback_data=f"lg:p:{next_page}")
    ])

    kb.append([
        InlineKeyboardButton("❌ Закрыть", callback_data="lg:close")
    ])

    return InlineKeyboardMarkup(kb)

# ---------------- telegram wrappers ----------------
async def tg_send(text, kb=None, chat_id=None):
    try:
        return await bot.send_message(
            chat_id=(CHAT_ID if chat_id is None else chat_id),
            text=text,
            reply_markup=kb,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except Exception as e:
        print("TG SEND ERROR:", e)

async def tg_edit(mid, text, kb=None, chat_id=None):
    try:
        await bot.edit_message_text(
            chat_id=(CHAT_ID if chat_id is None else chat_id),
            message_id=mid,
            text=text,
            reply_markup=kb,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except Exception as e:
        # ignore harmless "message is not modified"
        msg = str(e)
        if "message is not modified" in msg.lower():
            return
        print("TG EDIT ERROR:", e)

# ---------------- feed parsing (Spinbetter) ----------------
def _to_int(v):
    try:
        if v is None:
            return None
        if isinstance(v, bool):
            return int(v)
        return int(float(v))
    except Exception:
        return None

def parse_minute(sc: dict):
    if not isinstance(sc, dict):
        return None
    # Prefer SC.SLS like "прошло 24 мин"
    sls = sc.get("SLS")
    if isinstance(sls, str):
        m = re.search(r"(\d{1,3})", sls)
        if m:
            return _to_int(m.group(1))
    # Fallback: SC.T if it ever is minute (not always true)
    mm = _to_int(sc.get("T") or sc.get("t"))
    return mm

def parse_period(sc: dict):
    if not isinstance(sc, dict):
        return None
    p = _to_int(sc.get("CP"))
    if p is not None:
        return p
    cps = sc.get("CPS")
    if isinstance(cps, str):
        if "1" in cps:
            return 1
        if "2" in cps:
            return 2
    return None

def get_score_from_sc(sc: dict):
    """
    Returns (score_known, sh, sa).
    SpinBetter:
      - most often score in SC.FS: {S1: <home>, S2: <away>} (S2 can be missing)
      - sometimes also present in SC.PS for Key=1 (1T) Value.S1/Value.S2
    """
    if not isinstance(sc, dict):
        return False, 0, 0

    fs = sc.get("FS") if isinstance(sc.get("FS"), dict) else None
    if isinstance(fs, dict) and fs:
        sh = _to_int(fs.get("S1")) or 0
        sa = _to_int(fs.get("S2")) or 0
        return True, sh, sa

    # fallback: PS array with period score
    ps = sc.get("PS")
    if isinstance(ps, list):
        for it in ps:
            if not isinstance(it, dict):
                continue
            if it.get("Key") == 1:
                v = it.get("Value") if isinstance(it.get("Value"), dict) else {}
                if isinstance(v, dict) and (("S1" in v) or ("S2" in v)):
                    sh = _to_int(v.get("S1")) or 0
                    sa = _to_int(v.get("S2")) or 0
                    # if both absent -> unknown
                    if ("S1" in v) or ("S2" in v):
                        return True, sh, sa

    return False, 0, 0

def extract_stat_by_id(sc: dict):
    """
    Returns dict id->(s1,s2) as ints where possible.
    SB: SC.ST = [{Key:0, Value:[{ID:59, S1:"2", S2:"1", ...}, ...]}]
    """
    out = {}
    if not isinstance(sc, dict):
        return out
    st = sc.get("ST")
    if not isinstance(st, list):
        return out
    for grp in st:
        if not isinstance(grp, dict):
            continue
        vals = grp.get("Value")
        if not isinstance(vals, list):
            continue
        for it in vals:
            if not isinstance(it, dict):
                continue
            sid = _to_int(it.get("ID"))
            if sid is None:
                continue
            s1 = _to_int(it.get("S1"))
            s2 = _to_int(it.get("S2"))
            out[sid] = (s1, s2)
    return out

def compute_goal_features(sc: dict):
    """
    Builds features for goal probability using SB stats.
    IDs:
      93 xG (optional)
      58 dangerous attacks
      59 shots on target
      60 shots off target ("Удары в сторону ворот")
      70 corners
      71 red cards
    """
    stats = extract_stat_by_id(sc)
    def tot(sid):
        a,b = stats.get(sid, (None, None))
        return (a or 0) + (b or 0), (a or 0), (b or 0)

    xg_tot, xg_h, xg_a = tot(93)
    dang_tot, dang_h, dang_a = tot(58)
    sot_tot, sot_h, sot_a = tot(59)
    off_tot, off_h, off_a = tot(60)
    cor_tot, cor_h, cor_a = tot(70)
    red_tot, red_h, red_a = tot(71)

    return {
        "xg_tot": xg_tot, "xg_h": xg_h, "xg_a": xg_a,
        "dang_tot": dang_tot, "dang_h": dang_h, "dang_a": dang_a,
        "sot_tot": sot_tot, "sot_h": sot_h, "sot_a": sot_a,
        "off_tot": off_tot, "off_h": off_h, "off_a": off_a,
        "cor_tot": cor_tot, "cor_h": cor_h, "cor_a": cor_a,
        "red_tot": red_tot, "red_h": red_h, "red_a": red_a,
        "has_stats": True if stats else False,
    }


def should_signal_score(minute: int, period: int, allow_nonzero: int, score_known: bool, sh: int, sa: int, feats: dict,
                        win_from: int, win_to: int, min_score: int):
    """Возвращает (ok, why, score)."""
    ok, why = should_signal(minute, period, allow_nonzero, score_known, sh, sa, feats)
    if not ok:
        return False, why, 0
    # score-based strictness
    score = compute_signal_score(feats, int(minute))
    if int(score) < int(min_score):
        return False, f"score<{int(min_score)}", int(score)
    return True, why, int(score)

def should_signal(minute: int, period: int, allow_nonzero: int, score_known: bool, sh: int, sa: int, feats: dict):
    """
    Fixed signal logic for 1T goal:
      - only 1T
      - minute in [window]
      - stats present
      - by default only 0:0 (allow_nonzero=0)
      - filters + 2-of-3 triggers
    """
    if period != 1:
        return False, "not_1t"
    if minute is None:
        return False, "no_minute"
    win_from, win_to, _allow = get_settings()
    if not (win_from <= int(minute) <= win_to):
        return False, "out_window"

    if not feats.get("has_stats"):
        return False, "no_stats"

    # score constraint
    if int(allow_nonzero) != 1:
        # strict 0:0 only if score known; if unknown -> allow but mark as unknown-at-signal
        if score_known and (int(sh) != 0 or int(sa) != 0):
            return False, "score_not_0_0"

    # filters
    if int(feats.get("red_tot") or 0) >= 1:
        return False, "red_card"

    sot_tot = int(feats.get("sot_tot") or 0)
    off_tot = int(feats.get("off_tot") or 0)
    xg_tot = float(feats.get("xg_tot") or 0)
    dang_tot = int(feats.get("dang_tot") or 0)
    cor_tot = int(feats.get("cor_tot") or 0)

    if sot_tot == 0 and off_tot <= 2:
        return False, "dead_game"
    if xg_tot < 0.35 and dang_tot < 14:
        return False, "low_pressure"

    # 2-of-3
    hits = 0
    reasons = []

    # A) xG
    if xg_tot >= 0.60:
        hits += 1
        reasons.append("xG")
    # B) shots
    if sot_tot >= 2 or (sot_tot >= 1 and off_tot >= 5):
        hits += 1
        reasons.append("SOT")
    # C) pressure
    if dang_tot >= 20 or (dang_tot >= 16 and cor_tot >= 3):
        hits += 1
        reasons.append("PRESS")

    if hits >= 2:
        return True, "+".join(reasons) if reasons else "ok"
    return False, "no_score"
def would_signal_now_without_window(period, allow_nonzero, score_known, sh, sa, feats):
    """Та же логика что у сигнала, но без проверки окна минут."""
    if period != 1:
        return False, "not_1t"
    if not feats.get("has_stats"):
        return False, "no_stats"

    if int(allow_nonzero) != 1:
        if score_known and (int(sh) != 0 or int(sa) != 0):
            return False, "score_not_0_0"

    if int(feats.get("red_tot") or 0) >= 1:
        return False, "red_card"

    sot_tot = int(feats.get("sot_tot") or 0)
    off_tot = int(feats.get("off_tot") or 0)
    try:
        xg_tot = float(feats.get("xg_tot") or 0)
    except Exception:
        xg_tot = 0.0
    dang_tot = int(feats.get("dang_tot") or 0)
    cor_tot = int(feats.get("cor_tot") or 0)

    if sot_tot == 0 and off_tot <= 2:
        return False, "dead_game"
    if xg_tot < 0.35 and dang_tot < 14:
        return False, "low_pressure"

    hits, reasons = compute_hits_and_reasons(feats)
    if hits >= 2:
        return True, "+".join(reasons) if reasons else "ok"

    return False, "no_score"


def extract_match(ev: dict, league_name: str):
    """Extractor for match fields from Spinbetter live feed."""
    if not isinstance(ev, dict):
        return None

    mid = ev.get("I")
    if mid is None:
        return None
    mid = str(mid)

    home = str(ev.get("O1") or "?")
    away = str(ev.get("O2") or "?")

    sc = ev.get("SC") if isinstance(ev.get("SC"), dict) else {}

    period = parse_period(sc)
    minute = parse_minute(sc)

    score_known, sh, sa = get_score_from_sc(sc)
    score_inferred = False
    # В SpinBetter часто FS пустой в 1Т даже при 0:0. В таком случае считаем счёт 0:0 для отображения/фильтров,
    # но НЕ фиксируем базу до первого появления реального счёта (score_known остаётся False).
    if not score_known:
        score_inferred = True
        sh, sa = 0, 0
    feats = compute_goal_features(sc)

    return {
        "mid": mid,
        "league": league_name or "?",
        "home": home,
        "away": away,
        "minute": minute,
        "period": period,
        "score_known": score_known,
        "score_inferred": score_inferred,
        "sh": sh,
        "sa": sa,
        "feats": feats,
        "raw_sc": sc,
    }

def league_enabled(league_name: str) -> bool:
    if not league_name:
        return True
    cur.execute("SELECT enabled FROM leagues WHERE league_name=?", (league_name,))
    r = cur.fetchone()
    if r is None:
        cur.execute("INSERT OR IGNORE INTO leagues (league_name, enabled) VALUES (?,1)", (league_name,))
        conn.commit()
        return True
    return bool(r[0])

# ---------------- commands ----------------
async def handle_command(txt):
    t = (txt or "").strip()

    if t == "/help":
        await tg_send(HELP_TEXT)
        return

    if t == "/leagues":
        kb = build_leagues_keyboard(0)
        if not kb:
            await tg_send("ℹ️ Список лиг ещё не загружен")
        else:
            await tg_send("📋 Лиги:", kb)
        return

    if t.startswith("/set_minute"):
        parts = t.split(maxsplit=1)
        if len(parts) < 2:
            a, b, _ = get_settings()
            await tg_send(f"Текущее окно: {a}-{b}\nПример: /set_minute 18-25")
            return

        arg = parts[1].strip()
        if "-" in arg:
            p = arg.split("-", 1)
            try:
                v_from = int(p[0].strip())
                v_to = int(p[1].strip())
            except Exception:
                await tg_send("❌ Неверный формат. Пример: /set_minute 18-25")
                return
        else:
            try:
                v_from = int(arg)
            except Exception:
                await tg_send("❌ Неверный формат. Пример: /set_minute 18")
                return
            v_to = v_from + 7

        v_from, v_to = set_minute_window(v_from, v_to)
        await tg_send(f"✅ Окно сигнала установлено: {v_from}-{v_to}")
        return

    if t.startswith("/setscore"):
        parts = t.split()
        try:
            ms = int(parts[1]) if len(parts) > 1 else MIN_SIGNAL_SCORE
            hs = int(parts[2]) if len(parts) > 2 else HIGH_SIGNAL_SCORE
            tk = int(parts[3]) if len(parts) > 3 else TOP_SIGNALS_PER_CYCLE
            ms, hs, tk = set_strict_settings(ms, hs, tk)
            await tg_send(f"✅ Строгость обновлена: min_score={ms}, high≥{hs}, top_per_cycle={tk}")
        except Exception:
            await tg_send("❌ Формат: /setscore <min_score> <high_score> <top_per_cycle>  (пример: /setscore 70 82 3)")
        return

    if t.startswith("/set_allow_score"):
        parts = t.split(maxsplit=1)
        if len(parts) < 2:
            _, _, allow = get_settings()
            await tg_send(f"Текущий режим: {allow}\n0 — только 0:0\n1 — любой счёт\nПример: /set_allow_score 1")
            return
        try:
            v = int(parts[1].strip())
        except Exception:
            await tg_send("❌ Неверный формат. Пример: /set_allow_score 0")
            return
        v = set_allow_nonzero(v)
        await tg_send("✅ Режим обновлён: " + ("любой счёт" if v == 1 else "только 0:0"))
        return

    if t == "/status":
        a, b, allow = get_settings()
        min_score, high_score, topk = get_strict_settings()
        lines = []
        if LAST_CANDIDATES:
            try:
                age = int(datetime.now(timezone.utc).timestamp()) - int(LAST_SNAPSHOT_AT or 0)
            except Exception:
                age = 0
            lines.append(f"\n<b>Кандидаты до окна</b> (до {a}′), снимок {age} сек назад:")
            for c in LAST_CANDIDATES:
                scr = f"{c['sh']}:{c['sa']}" if c.get("score_known") else "н/д"
                f = c.get("feats") or {}
                feats_line = html.escape(_fmt_feats(f), quote=False)
                sc = compute_signal_score(f, int(c.get('minute') or 0))
                conf = confidence_label_by_score(sc, min_score, high_score)
                lines.append(
                    f"• {html.escape(c.get('league',''), quote=False)}\n"
                    f"  {html.escape(c.get('home',''), quote=False)} — {html.escape(c.get('away',''), quote=False)} "
                    f"({int(c.get('minute') or 0)}′) счёт {scr}\n"
                    f"  {feats_line}\n"
                    f"  🧠 {html.escape(pretty_triggers(c.get('why','')), quote=False)} | 🔥 {html.escape(conf, quote=False)}"
                )
        else:
            lines.append("\n<b>Кандидаты до окна</b>: пока нет (нужен хотя бы один цикл парсинга).")

        await tg_send(
            "Статус:\n"
            f"interval: {CHECK_INTERVAL} sec\n"
            f"window (1T): {a}-{b}\n"
            f"allow_nonzero_score: {allow}\n"
            f"min_score: {min_score} (high≥{high_score})\n"
            f"top_per_cycle: {topk}\n"
            f"signals_to: {POST_CHAT_ID}\n"
            + "\n".join(lines)
        )
        return

async def handle_callback(cq):
    data = cq.data or ""
    mid = cq.message.message_id

    try:
        await bot.answer_callback_query(cq.id)
    except Exception:
        pass

    parts = data.split(":")
    if len(parts) < 2 or parts[0] != "lg":
        return

    if parts[1] == "noop":
        return

    if parts[1] == "close":
        await tg_edit(mid, "✅ Список лиг закрыт.", None)
        return

    if parts[1] == "p" and len(parts) >= 3:
        try:
            page = int(parts[2])
        except Exception:
            page = 0
        kb = build_leagues_keyboard(page)
        await tg_edit(mid, "📋 Лиги:", kb)
        return

    if parts[1] == "t" and len(parts) >= 4:
        lid = parts[2]
        try:
            page = int(parts[3])
        except Exception:
            page = 0

        name, _ = toggle_league(lid)
        kb = build_leagues_keyboard(page)
        await tg_edit(mid, f"📋 {name}", kb)
        return

# ---------------- updates loop ----------------
async def updates_loop():
    global bot
    offset = int(meta_get("upd") or 0)
    consecutive_net_errors = 0

    while True:
        try:
            updates = await bot.get_updates(offset=offset + 1, timeout=20)
            consecutive_net_errors = 0

            for u in updates:
                offset = u.update_id
                meta_set("upd", str(offset))

                if u.message:
                    await handle_command(u.message.text or "")

                if u.callback_query:
                    await handle_callback(u.callback_query)

        except (httpx.ReadError, httpx.ConnectError) as e:
            consecutive_net_errors += 1
            print(f"UPDATES LOOP ERROR: {type(e).__name__}: {e}")
            await asyncio.sleep(min(2 * consecutive_net_errors, 20))

            if consecutive_net_errors >= 5:
                try:
                    bot = make_bot()
                except Exception as e2:
                    print("BOT RECREATE ERROR:", e2)
                consecutive_net_errors = 0

        except Exception as e:
            print("UPDATES LOOP ERROR:", e)
            await asyncio.sleep(2)

        await asyncio.sleep(1)

# ---------------- main loop ----------------
def _fmt_feats(feats: dict):
    """
    Русская строка со статами + иконки.
    feats keys: xg_tot, sot_tot, off_tot, dang_tot, cor_tot, red_tot
    """
    if not feats:
        return ""
    parts = []

    # xG (может отсутствовать/быть 0)
    try:
        xg = float(feats.get("xg_tot") or 0)
    except Exception:
        xg = 0.0
    if xg > 0:
        parts.append(f"📈 xG: {xg:.2f}".rstrip("0").rstrip("."))

    parts.append(f"🎯 Удары в створ: {int(feats.get('sot_tot') or 0)}")
    parts.append(f"🥅 Удары мимо: {int(feats.get('off_tot') or 0)}")
    parts.append(f"⚡ Опасные атаки: {int(feats.get('dang_tot') or 0)}")
    parts.append(f"🚩 Угловые: {int(feats.get('cor_tot') or 0)}")

    red = int(feats.get("red_tot") or 0)
    if red > 0:
        parts.append(f"🟥 Красные: {red}")

    return " | ".join(parts)

def compute_signal_score(feats: dict, minute: int | None = None) -> int:
    """Сводная оценка 0..100 по темпу/качеству атак (тоталы по матчу)."""
    if not feats:
        return 0
    try:
        xg = float(feats.get('xg_tot') or 0)
    except Exception:
        xg = 0.0
    sot = int(feats.get('sot_tot') or 0)
    off = int(feats.get('off_tot') or 0)
    dang = int(feats.get('dang_tot') or 0)
    cor = int(feats.get('cor_tot') or 0)
    shots = sot + off

    s = 0.0
    s += min(xg / 1.10, 1.0) * 40.0
    s += min(sot / 4.0, 1.0) * 25.0
    s += min(shots / 10.0, 1.0) * 10.0
    s += min(dang / 32.0, 1.0) * 20.0
    s += min(cor / 6.0, 1.0) * 5.0

    if minute is not None:
        try:
            m = int(minute)
            if 0 <= m <= 45:
                s += min(max(m - 18, 0) / 7.0, 1.0) * 3.0
        except Exception:
            pass

    return int(max(0, min(100, round(s))))

def confidence_label_by_score(score: int, min_score: int, high_score: int) -> str:
    score = int(score or 0)
    if score >= int(high_score):
        return "🟢 Высокая"
    if score >= int(min_score):
        return "🟡 Средняя"
    return "🔴 Низкая"

def pretty_triggers(why: str) -> str:
    """Перевод триггеров на русский + иконки."""
    if not why:
        return ""
    m = {
        "xG": "📈 xG",
        "SOT": "🎯 Удары в створ",
        "PRESS": "⚡ Давление",
        "ok": "✅ По условиям",
        "no_score": "—",
    }
    parts = []
    for p in str(why).split("+"):
        p = p.strip()
        if not p:
            continue
        parts.append(m.get(p, p))
    return ", ".join(parts)

def compute_hits_and_reasons(feats: dict):
    """Возвращает (hits:int, reasons:list[str]) по тем же правилам, что и сигнал."""
    if not feats:
        return 0, []
    sot_tot = int(feats.get("sot_tot") or 0)
    off_tot = int(feats.get("off_tot") or 0)
    try:
        xg_tot = float(feats.get("xg_tot") or 0)
    except Exception:
        xg_tot = 0.0
    dang_tot = int(feats.get("dang_tot") or 0)
    cor_tot = int(feats.get("cor_tot") or 0)

    hits = 0
    reasons = []

    if xg_tot >= 0.60:
        hits += 1
        reasons.append("xG")
    if sot_tot >= 2 or (sot_tot >= 1 and off_tot >= 5):
        hits += 1
        reasons.append("SOT")
    if dang_tot >= 20 or (dang_tot >= 16 and cor_tot >= 3):
        hits += 1
        reasons.append("PRESS")

    return hits, reasons

def confidence_label(hits: int) -> str:
    """Человекочитаемая уверенность по числу совпадений."""
    hits = int(hits or 0)
    if hits >= 3:
        return "🟢 Высокая"
    if hits == 2:
        return "🟡 Средняя"
    return "🔴 Низкая"


async def run():
    await tg_send("🟢 <b>Goal1T (SpinBetter) запущен</b>\n\n" + HELP_TEXT)

    while True:
        try:
            r = session.get(JSON_URL, timeout=(10, 45))
            data = r.json()

            win_from, win_to, allow_nonzero = get_settings()
            min_score, high_score, topk = get_strict_settings()

            pre_candidates = []

            sent_new_this_cycle = 0

            stats = {
                "extracted": 0,
                "after_league": 0,
                "first_half": 0,
                "in_window": 0,
                "sent_new": 0,
                "closed_or_edited": 0,
                "tracked_checked": 0,
            }

            seen_mids = set()

            # read matches
            for e in (data.get("Value", []) if isinstance(data, dict) else []):
                if not isinstance(e, dict):
                    continue

                ln = e.get("L")
                if isinstance(ln, str) and ln.strip():
                    ln = ln.strip()
                    ensure_league_id(ln)
                    if not league_enabled(ln):
                        continue

                stats["after_league"] += 1

                m = extract_match(e, ln)
                if not m:
                    continue

                stats["extracted"] += 1
                mid = m["mid"]

                if mid in seen_mids:
                    continue
                seen_mids.add(mid)

                minute = m.get("minute")
                period = m.get("period")
                score_known = bool(m.get("score_known"))
                score_inferred = bool(m.get("score_inferred"))
                sh = int(m.get("sh") or 0)
                sa = int(m.get("sa") or 0)
                feats = m.get("feats") or {}

                # collect кандидатов до окна (для /status)
                if period == 1 and minute is not None and int(minute) < int(win_from):
                    ok2, why2 = would_signal_now_without_window(period, allow_nonzero, (score_known or score_inferred), sh, sa, feats)
                    if ok2:
                        pre_candidates.append({
                            "league": m.get("league") or "",
                            "home": m.get("home") or "",
                            "away": m.get("away") or "",
                            "minute": int(minute),
                            "sh": int(sh or 0),
                            "sa": int(sa or 0),
                            "score_known": bool(score_known),
                            "feats": feats,
                            "why": why2,
                        })

                # track only 1T matches
                if period != 1:
                    # if moved to 2T, close any open alert as "no goal" if not yet closed and not won
                    st = get_state(mid)
                    if st and int(st[2] or 0) == 0:
                        msg_id, post_chat_id, _closed, base_total, base_fixed, score_known_at_signal, last_total, goal_posted, base_text = st
                        # if goal not posted => mark loss on 2T
                        if int(goal_posted or 0) == 0 and int(period or 0) == 2:
                            lg = html.escape(str(m.get("league") or ""), quote=False)
                            hname = html.escape(str(m.get("home") or ""), quote=False)
                            aname = html.escape(str(m.get("away") or ""), quote=False)
                            new_text = tr.get("base_text", "")
                            new_text += f"""

❌ <b>Гол в 1-м тайме не забит</b> ❌
📊 <b>Счёт:</b> {sh}:{sa}"""
                            await tg_edit(msg_id, new_text, chat_id=(post_chat_id or CHAT_ID))
                            close_alert(mid)
                            stats["closed_or_edited"] += 1
                    continue

                if minute is None:
                    continue

                stats["first_half"] += 1

                # 1) send signal
                ok, why, sc_score = should_signal_score(minute, period, allow_nonzero, (score_known or score_inferred), sh, sa, feats, win_from, win_to, min_score)
                st = get_state(mid)

                if ok:
                    stats["in_window"] += 1
                    if not st:
                        # base score
                        base_total = sh + sa
                        base_fixed = 1 if score_known else 0
                        score_known_at_signal = 1 if score_known else 0

                        lg = html.escape(str(m.get("league") or ""), quote=False)
                        hname = html.escape(str(m.get("home") or ""), quote=False)
                        aname = html.escape(str(m.get("away") or ""), quote=False)

                        # Если счёт не отдали в FS, мы показываем 0:0 (как значение по умолчанию для 1Т),
                        # но базу всё равно фиксируем только когда счёт появится в ленте.
                        scr_txt = f"{sh}:{sa}" if (score_known or score_inferred) else "н/д"
                        if score_known:
                            score_note = ""
                        elif score_inferred:
                            score_note = " (в ленте счёт не отдан — показываем 0:0 по умолчанию, база зафиксируется при первом появлении)"
                        else:
                            score_note = " (счёт пока недоступен — база зафиксируется при первом появлении)"
                        
                        text = f"""⚽️ <b>Сигнал: гол в 1-м тайме</b>

🌍 <b>Лига:</b> {lg}
🏟 <b>Матч:</b> {hname} — {aname}
🕒 <b>Минута:</b> {minute}′
📊 <b>Счёт:</b> {scr_txt}{score_note}

📌 <b>Статистика:</b>
{html.escape(_fmt_feats(feats), quote=False)}

🧠 <b>Причины:</b> {html.escape(pretty_triggers(why), quote=False)}
🔥 <b>Уверенность:</b> {confidence_label_by_score(sc_score, min_score, high_score)}
📌 <b>Оценка:</b> {int(sc_score)}/100
⏱ <b>Окно сигнала:</b> {win_from}–{win_to}′"""

                        if sent_new_this_cycle >= int(topk):
                            continue

                        msg = await tg_send(text, chat_id=POST_CHAT_ID)
                        if msg:
                            sent_new_this_cycle += 1
                            save_alert(
                                mid=mid,
                                msg_id=msg.message_id,
                                post_chat_id=POST_CHAT_ID,
                                base_total=base_total,
                                base_fixed=base_fixed,
                                score_known_at_signal=score_known_at_signal,
                                last_total=base_total,
                                base_text=text,
                            )
                            stats["sent_new"] += 1
                    else:
                        # already tracked
                        pass

                # 2) tracking / edits (only if alert exists and not closed)
                st = get_state(mid)
                if not st:
                    continue
                if int(st[2] or 0) != 0:
                    continue

                stats["tracked_checked"] += 1

                msg_id, post_chat_id, _closed, base_total, base_fixed, score_known_at_signal, last_total, goal_posted, base_text = st
                base_total = int(base_total or 0)
                last_total = int(last_total or 0)
                goal_posted = int(goal_posted or 0)
                base_fixed = int(base_fixed or 0)
                score_known_at_signal = int(score_known_at_signal or 0)

                current_total = sh + sa

                # If score was unknown at signal time, fix base_total on first known score
                if score_known and base_fixed == 0:
                    update_tracking(mid, base_total=current_total, base_fixed=1, last_total=current_total)
                    base_total = current_total
                    base_fixed = 1
                    last_total = current_total

                # Goal detected (score increased relative to base_total) while still 1T
                if score_known and goal_posted == 0 and current_total > base_total:
                    lg = html.escape(str(m.get("league") or ""), quote=False)
                    hname = html.escape(str(m.get("home") or ""), quote=False)
                    aname = html.escape(str(m.get("away") or ""), quote=False)
                    new_text = (base_text or "")
                    new_text += f"\n\n✅ <b>Гол в 1-м тайме забит</b> ✅\n📊 <b>Счёт:</b> {sh}:{sa}"
                    await tg_edit(msg_id, new_text, chat_id=(post_chat_id or CHAT_ID))
                    update_tracking(mid, last_total=current_total, goal_posted=1)
                    close_alert(mid)
                    stats["closed_or_edited"] += 1
                    continue

                # Goal отменён (счёт откатился назад) — только если мы успели отметить гол и не закрыли (редкий кейс),
                # либо если ты захочешь держать матч открытым после гола: тогда этот блок реально полезен.
                if score_known and goal_posted == 1 and (current_total <= base_total or current_total < last_total):
                    await tg_edit(msg_id, base_text, chat_id=(post_chat_id or CHAT_ID))
                    update_tracking(mid, last_total=current_total, goal_posted=0)
                    stats["closed_or_edited"] += 1
                    continue

                # update last_total for monotonic tracking
                if score_known and current_total != last_total:
                    update_tracking(mid, last_total=current_total)

                # halftime guard (fallback): if minute >= 46 treat as HT/2T soon
                if int(minute) >= 46:
                    lg = html.escape(str(m.get("league") or ""), quote=False)
                    hname = html.escape(str(m.get("home") or ""), quote=False)
                    aname = html.escape(str(m.get("away") or ""), quote=False)
                    new_text = (base_text or "")
                    new_text += f"\n\n❌ <b>Гол в 1-м тайме не забит</b> ❌\n📊 <b>Счёт:</b> {sh}:{sa}"
                    await tg_edit(msg_id, new_text, chat_id=(post_chat_id or CHAT_ID))
                    close_alert(mid)
                    stats["closed_or_edited"] += 1
                    continue

            global LAST_SNAPSHOT_AT, LAST_CANDIDATES
            try:
                pre_candidates.sort(key=lambda x: x.get('minute', 0), reverse=True)
                LAST_CANDIDATES = pre_candidates[:10]
                LAST_SNAPSHOT_AT = int(datetime.now(timezone.utc).timestamp())
            except Exception:
                pass

            if PRINT_CYCLE_STATS:
                try:
                    print(
                        f"CYCLE stats: extracted={stats['extracted']} after_league={stats['after_league']} "
                        f"first_half={stats['first_half']} in_window={stats['in_window']} sent_new={stats['sent_new']} "
                        f"tracked_checked={stats['tracked_checked']} closed_or_edited={stats['closed_or_edited']}"
                    )
                except Exception:
                    pass

        except Exception as e:
            print("LOOP ERROR:", e)

        await asyncio.sleep(CHECK_INTERVAL)

async def main():
    asyncio.create_task(updates_loop())
    await run()

if __name__ == "__main__":
    asyncio.run(main())
