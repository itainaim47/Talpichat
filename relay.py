"""
TalpiChat <-> Copilot Studio bridge: queue + minimal MCP server + web UI (+ optional Telegram).

How it works (the agent pulls the work, nobody calls the agent):
  you / Telegram  ->  queue  ->  /pending.rss  ->  Power Automate flow (every minute, RSS gate)
  ->  Copilot agent "TELEGRAM_POLL <id>"  ->  MCP tool get_next_question  -> search SharePoint
  ->  MCP tool send_answer  ->  stored here (and sent back to Telegram if the question came from there).

Drop-in compatible with the old relay.py: same MCP tools (get_next_question, send_answer),
same /pending.rss, same x-api-key header. No `mcp` package needed (hand-written JSON-RPC),
so there is no FastMCP/v1/v2 version problem. Needs only: starlette, uvicorn, requests.

Run:   python relay.py
UI:    http://localhost:8000/ui?key=<RELAY_API_KEY>
"""
import csv
import hmac
import io
import json
import os
import random
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote
from xml.sax.saxutils import escape

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

BASE = Path(__file__).resolve().parent


# ---------------------------------------------------------------- config
def load_env():
    f = BASE / ".env"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()
API_KEY = os.environ.get("RELAY_API_KEY", "")
PORT = int(os.environ.get("PORT", "8000"))
STALE_SECONDS = int(os.environ.get("STALE_SECONDS", "300"))
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_ALLOWED = {x.strip() for x in os.environ.get("ALLOWED_TELEGRAM_IDS", "").split(",") if x.strip()}
TG_POLL = int(os.environ.get("TG_POLL_SECONDS", "5"))      # getUpdates long-poll seconds (short: some networks drop idle requests)
TG_PROXY = os.environ.get("TELEGRAM_PROXY", "")            # ONLY an IT-approved proxy, e.g. http://proxy.corp:8080 (empty = system default)
# Pacing: questions are RELEASED to the agent slowly, so Copilot usage never spikes.
RATE = float(os.environ.get("RATE_PER_MINUTE", "5"))      # average questions released per minute
REDISPATCH_SEC = float(os.environ.get("REDISPATCH_SEC", "90"))  # re-offer an untaken question after this long
JITTER = float(os.environ.get("JITTER", "0.5"))            # +-50% random variation of the gap between releases
MAX_PER_HOUR = int(os.environ.get("MAX_PER_HOUR", "300"))   # hard hourly ceiling
QUEUE_FILE = Path(os.environ.get("QUEUE_FILE", str(BASE / "queue.json")))
# Several Copilot agents (each under a different Microsoft user) can serve the same queue.
# Each agent's flow reads /pending.rss?agent=<name>; the relay hands every question to exactly one agent.
AGENTS_FILE = Path(os.environ.get("AGENTS_FILE", str(BASE / "agents.json")))
AGENT_ACTIVE_SEC = float(os.environ.get("AGENT_ACTIVE_SEC", "75"))      # agent counts as online if it polled this recently
MAX_INFLIGHT = int(os.environ.get("MAX_INFLIGHT_PER_AGENT", "10"))       # default: questions one agent works on at once
DAILY_QUOTA = int(os.environ.get("DAILY_QUOTA_PER_AGENT", "1100"))       # default: agent runs per day (Copilot limit ~1,200)
SICK_AFTER = int(os.environ.get("AGENT_SICK_AFTER_MISSES", "3"))         # missed questions in a row -> agent is "sick"
PROBE_SEC = float(os.environ.get("AGENT_PROBE_SEC", "300"))              # a sick agent gets one test question this often
# Conversations: every Telegram chat sticks to ONE agent, and the agent gets the recent turns of that chat.
SESSION_MINUTES = float(os.environ.get("SESSION_MINUTES", "60"))        # chat idle this long -> new conversation (any agent)
STICKY_WAIT_SEC = float(os.environ.get("STICKY_WAIT_SEC", "120"))       # wait this long for the chat's own agent, then move
CONTEXT_TURNS = int(os.environ.get("CONTEXT_TURNS", "3"))                # previous question+answer pairs sent with a question
AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
AGENT_KEYS = {k[len("AGENT_KEY_"):].lower(): v for k, v in os.environ.items()
              if k.startswith("AGENT_KEY_") and len(v) >= 12}           # optional own MCP key per agent
# Links to personal locations are removed from every answer (OneDrive, personal folders in the portal).
PERSONAL_PATTERNS = [x.strip().lower() for x in os.environ.get(
    "PERSONAL_URL_PATTERNS", "-my.sharepoint.com,/personal/,/doclib3/,תיקיות אישיות,תיקייה אישית,תיקיה אישית").split(",") if x.strip()]
LOG_FILE = Path(os.environ.get("LOG_FILE", str(BASE / "relay.log")))
URL_RE = re.compile(r"https?://[^\s)>\]\"'<]+")


TOKEN_RE = re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}")  # shape of a Telegram bot token


def redact(text):
    """Never let secrets reach the console or relay.log. requests puts the full URL (= the bot token)
    into ConnectionError messages, e.g. 'Max retries exceeded with url: /bot<TOKEN>/getUpdates'."""
    text = str(text)
    for secret in (TG_TOKEN, API_KEY, *AGENT_KEYS.values()):
        if secret:
            text = text.replace(secret, "<secret>")
    return TOKEN_RE.sub("<secret>", text)


def log(msg):
    line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {redact(msg)}"
    print(line, flush=True)
    try:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


_AGENTS_CACHE = {"mtime": None, "data": {}}


def load_agents_config():
    """agents.json: {"agents": [{"name": "main", "enabled": true, "max_inflight": 10, "daily_quota": 1100, "owner": "..."}]}
    Re-read automatically when the file changes (no restart needed to add or pause an agent)."""
    try:
        mtime = AGENTS_FILE.stat().st_mtime
    except FileNotFoundError:
        return {}
    if mtime != _AGENTS_CACHE["mtime"]:
        try:
            data = json.loads(AGENTS_FILE.read_text(encoding="utf-8"))
            _AGENTS_CACHE["data"] = {a["name"].lower(): a for a in data.get("agents", []) if AGENT_NAME_RE.match(a.get("name", ""))}
        except Exception as e:
            log(f"agents.json unreadable ({e}); keeping the previous settings")
        _AGENTS_CACHE["mtime"] = mtime
    return _AGENTS_CACHE["data"]


def sanitize_answer(text):
    """Remove links that point to personal locations. Returns (clean_text, removed_count)."""
    removed = 0

    def drop(m):
        nonlocal removed
        if any(p in unquote(m.group(0)).lower() for p in PERSONAL_PATTERNS):
            removed += 1
            return "[קישור לתיקייה אישית הוסר]"
        return m.group(0)
    clean = URL_RE.sub(drop, text or "")
    if removed:
        clean += "\n\n(הוסרו קישורים לתיקיות אישיות – תלפיצ'אט לא מציג תוכן אישי.)"
    return clean, removed


# ---------------------------------------------------------------- queue
class Queue:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.items = []
        self.counter = 0
        self.next_release_at = 0.0
        self.release_log = []
        self.agents = {}   # name -> counters (persisted with the queue)
        self.sessions = {}  # chat_id -> {"agent", "last", "reset_at"}: which agent owns the conversation
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                self.items, self.counter = data["items"], data["counter"]
                self.agents = data.get("agents", {})
                self.sessions = data.get("sessions", {})
            except Exception:
                pass

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"items": self.items, "counter": self.counter, "agents": self.agents,
                                  "sessions": self.sessions},
                                  ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    # ---- agents (load balancing)
    def _agent(self, name):
        name = (name or "main").lower()
        cfg = load_agents_config().get(name, {})
        a = self.agents.setdefault(name, {"last_seen": 0, "misses": 0})
        today = datetime.now().strftime("%Y-%m-%d")
        if a.get("day") != today:
            a.update(day=today, runs_today=0, answered_today=0, sum_sec=0.0)
        a["enabled"] = bool(cfg.get("enabled", True))
        a["max_inflight"] = int(cfg.get("max_inflight", MAX_INFLIGHT))
        a["daily_quota"] = int(cfg.get("daily_quota", DAILY_QUOTA))
        a["owner"] = cfg.get("owner", "")
        return a

    def _inflight(self, name):
        return sum(1 for i in self.items if (i["status"] == "pending" and i.get("assigned_to") == name)
                   or (i["status"] == "taken" and i.get("taken_by") == name))

    def _capacity(self, name):
        a = self._agent(name)
        if not a["enabled"]:
            return 0
        cap = min(a["max_inflight"] - self._inflight(name), a["daily_quota"] - a["runs_today"])
        if a["misses"] >= SICK_AFTER:  # agent keeps missing questions: one test question every PROBE_SEC
            cap = min(cap, 1 - self._inflight(name)) if time.time() - a.get("last_probe", 0) >= PROBE_SEC else 0
        return max(0, cap)

    def _expire_assignments(self, now):
        """A question offered to an agent but not fetched within REDISPATCH_SEC goes back to the pool."""
        for it in self.items:
            if it["status"] == "pending" and it.get("assigned_to") and now - it.get("rss_at", 0) > REDISPATCH_SEC:
                a = self._agent(it["assigned_to"])
                a["misses"] += 1
                it.setdefault("missed_by", []).append(it["assigned_to"])
                log(f"{it['id']}: agent {it['assigned_to']} did not fetch it in {REDISPATCH_SEC:.0f}s -> back to pool")
                it["assigned_to"] = None

    def agents_summary(self):
        with self.lock:
            now = time.time()
            names = set(self.agents) | set(load_agents_config()) | {"main"}
            out = []
            for n in sorted(names):
                a = self._agent(n)
                out.append({"name": n, "enabled": a["enabled"], "owner": a["owner"],
                            "online": now - a["last_seen"] <= AGENT_ACTIVE_SEC,
                            "last_seen_sec": round(now - a["last_seen"]) if a["last_seen"] else None,
                            "inflight": self._inflight(n), "max_inflight": a["max_inflight"],
                            "runs_today": a["runs_today"], "answered_today": a["answered_today"],
                            "daily_quota": a["daily_quota"], "misses": a["misses"],
                            "avg_sec": round(a["sum_sec"] / a["answered_today"]) if a["answered_today"] else None})
            return out

    def _release(self):
        """Release at most ~RATE questions/minute (randomised gaps, hourly cap). Only released ones are visible to the agent."""
        now = time.time()
        self.release_log = [t for t in self.release_log if now - t < 3600]
        waiting = [i for i in self.items if i["status"] == "pending" and not i["released"]]
        changed = False
        if RATE <= 0:  # RATE_PER_MINUTE=0 -> no pacing: every waiting question is visible at once
            for it in waiting:
                it["released"], it["released_at"] = True, now
                changed = True
            waiting = []
        while waiting and now >= self.next_release_at and (MAX_PER_HOUR <= 0 or len(self.release_log) < MAX_PER_HOUR):
            it = waiting.pop(0)
            it["released"], it["released_at"] = True, now
            self.release_log.append(now)
            self.next_release_at = now + (60.0 / RATE) * random.uniform(1 - JITTER, 1 + JITTER)
            changed = True
        if changed:
            self._save()

    def unreleased(self):
        with self.lock:
            return sum(1 for i in self.items if i["status"] == "pending" and not i["released"])

    def _requeue_stale(self):
        now = time.time()
        for it in self.items:
            if it["status"] == "taken" and now - it["taken_at"] > STALE_SECONDS:
                it["status"] = "pending"
                it["retries"] = it.get("retries", 0) + 1
                if it.get("taken_by"):
                    self._agent(it["taken_by"])["misses"] += 1
                    it.setdefault("missed_by", []).append(it["taken_by"])
                it["assigned_to"] = it["taken_by"] = None
                log(f"Requeued stale {it['id']}")

    def add(self, text, test_id="", expected="", source="web", chat_id=None, msg_id=None):
        with self.lock:
            self.counter += 1
            it = dict(id=f"Q{self.counter:04d}", test_id=test_id, text=text, expected=expected,
                      source=source, chat_id=chat_id, msg_id=msg_id, status="pending", released=False,
                      assigned_to=None, taken_by=None, answered_by=None,
                      created=time.time(), taken_at=0, answered_at=0, answer="", urls=[], retries=0)
            self.items.append(it)
            self._save()
            log(f"Queued {it['id']} ({source}) {text[:60]!r}")
            return it

    def pending(self):
        with self.lock:
            self._requeue_stale()
            self._release()
            return [i for i in self.items if i["status"] == "pending" and i["released"]]

    # ---- conversations (sticky routing)
    def _session(self, it, now):
        """The live session of the item's chat, or None (no chat / idle longer than SESSION_MINUTES)."""
        if it.get("chat_id") is None:
            return None
        ss = self.sessions.get(str(it["chat_id"]))
        if ss and ss.get("agent") and now - ss.get("last", 0) <= SESSION_MINUTES * 60:
            return ss
        return None

    def _owner_available(self, name, now):
        a = self._agent(name)
        return a["enabled"] and now - a["last_seen"] <= AGENT_ACTIVE_SEC and a["misses"] < SICK_AFTER

    def _eligible(self, it, agent, now):
        """'own' = this chat's conversation belongs to this agent; 'free' = no owner;
        'fallback' = owner is offline / paused / failing / too slow, so another agent takes over; None = wait for the owner."""
        ss = self._session(it, now)
        if not ss:
            return "free"
        if ss["agent"] == agent:
            return "own"
        if (not self._owner_available(ss["agent"], now) or ss["agent"] in it.get("missed_by", [])
                or now - it.get("released_at", it["created"]) > STICKY_WAIT_SEC):
            return "fallback"
        return None

    def reset_session(self, chat_id):
        with self.lock:
            self.sessions[str(chat_id)] = {"agent": None, "last": 0, "reset_at": time.time()}
            self._save()

    def context_for(self, it):
        """Previous turns of the same chat (same conversation) to send with the question."""
        if CONTEXT_TURNS <= 0 or it.get("chat_id") is None:
            return []
        with self.lock:
            ss = self.sessions.get(str(it["chat_id"]), {})
            since = max(ss.get("reset_at", 0), it["created"] - SESSION_MINUTES * 60)
            prev = [i for i in self.items if i.get("chat_id") == it["chat_id"] and i["status"] == "done"
                    and i["id"] != it["id"] and since <= i["created"] < it["created"]]
            return prev[-CONTEXT_TURNS:]

    def dispatch(self, agent="main"):
        """Questions for /pending.rss?agent=<name>. Every question goes to exactly ONE agent (assigned_to).
        Fair share: the free questions are split evenly between the agents that are online, and no agent
        gets more than its free capacity (max_inflight, daily_quota). A question the agent does not fetch
        within REDISPATCH_SEC returns to the pool and preferably goes to a different agent."""
        with self.lock:
            now = time.time()
            agent = (agent or "main").lower()
            self._agent(agent)["last_seen"] = now
            self._requeue_stale()
            self._release()
            self._expire_assignments(now)
            pool = [i for i in self.items if i["status"] == "pending" and i["released"] and not i.get("assigned_to")]
            cap = self._capacity(agent)
            if not pool or cap <= 0:
                self._save()
                return []
            kind = {i["id"]: self._eligible(i, agent, now) for i in pool}
            own = sorted([i for i in pool if kind[i["id"]] == "own"], key=lambda i: i["created"])
            free = [i for i in pool if kind[i["id"]] in ("free", "fallback")]
            online = [n for n in self.agents if now - self.agents[n]["last_seen"] <= AGENT_ACTIVE_SEC and self._capacity(n) > 0]
            share = -(-len(free) // max(1, len(online)))          # ceil: fair share of the questions nobody owns
            free.sort(key=lambda i: (agent in i.get("missed_by", []), i["created"]))
            out = (own + free[:share])[:cap]                      # the agent's own conversations first
            a = self._agent(agent)
            for i in out:
                if i.get("chat_id") is not None:                  # this chat's conversation now belongs to this agent
                    prev = (self.sessions.get(str(i["chat_id"])) or {})
                    if kind[i["id"]] == "fallback" and prev.get("agent"):
                        log(f"{i['id']}: chat moved from {prev['agent']} to {agent} (owner unavailable or slow)")
                    self.sessions[str(i["chat_id"])] = {**prev, "agent": agent, "last": now}
            if a["misses"] >= SICK_AFTER and out:
                a["last_probe"] = now
                log(f"Agent {agent} missed {a['misses']} questions in a row - sending it one test question")
            for i in out:
                i["assigned_to"], i["rss_at"] = agent, now
                a["runs_today"] += 1
            if out:
                log(f"Dispatch -> {agent}: {', '.join(i['id'] for i in out)} (free {len(free)}, online {len(online)})")
            self._save()
            return out

    def take(self, qid="", caller=None):
        """caller = agent name when the agent uses its own key (AGENT_KEY_<NAME>), else None."""
        with self.lock:
            self._requeue_stale()
            self._release()
            ok = lambda i: i["status"] == "pending" and i["released"]
            if qid:
                it = next((i for i in self.items if i["id"] == qid and ok(i)), None)
            else:  # no id: never steal a question that was handed to another agent
                mine = lambda i: not i.get("assigned_to") or i.get("assigned_to") == caller
                it = next((i for i in self.items if ok(i) and mine(i)), None)
            if it:
                who = caller or it.get("assigned_to") or "main"
                it["status"], it["taken_at"], it["taken_by"] = "taken", time.time(), who
                self._agent(who)["misses"] = 0   # it works
                self._save()
                log(f"Handed {it['id']} to {who}")
            return it

    def answer(self, answer, qid=""):
        with self.lock:
            it = None
            if qid:
                it = next((i for i in self.items if i["id"] == qid), None)
            if not it:  # fallback ONLY when unambiguous; with parallel runs a guess could mix up answers
                taken = [i for i in self.items if i["status"] == "taken"]
                it = taken[0] if len(taken) == 1 else None
            if not it:
                return None
            answer, removed = sanitize_answer(answer)
            if removed:
                it["personal_links_removed"] = removed
                log(f"{it['id']}: removed {removed} link(s) to personal folders")
            it["status"] = "done"
            it["answered_at"] = time.time()
            it["answer"] = answer
            who = it.get("taken_by") or it.get("assigned_to") or "main"
            it["answered_by"] = who
            if it.get("chat_id") is not None:
                ss = self.sessions.setdefault(str(it["chat_id"]), {})
                ss.update(agent=who, last=it["answered_at"])
            a = self._agent(who)
            a["answered_today"] += 1
            a["sum_sec"] += it["answered_at"] - (it.get("taken_at") or it["created"])
            it["urls"] = sorted(set(URL_RE.findall(answer)))
            if it["source"] == "telegram":
                it["tg_outbox"] = True  # delivered by the Telegram worker thread (never inside the MCP request)
            self._save()
            log(f"Answered {it['id']} by {who} in {it['answered_at'] - (it.get('taken_at') or it['created']):.0f}s "
                f"(waited {(it.get('taken_at') or it['created']) - it['created']:.0f}s in queue), {len(it['urls'])} links")
            return it

    def outbox(self):
        with self.lock:
            return [i for i in self.items if i.get("tg_outbox")]

    def mark_delivered(self, it, note=""):
        with self.lock:
            it["tg_outbox"] = False
            if note:
                it["tg_note"] = note
            self._save()

    def requeue_stuck(self):
        with self.lock:
            n = 0
            for it in self.items:
                if it["status"] == "taken" or (it["status"] == "pending" and it.get("assigned_to")):
                    n += it["status"] == "taken"
                    it["status"], it["assigned_to"], it["taken_by"] = "pending", None, None
            self._save()
            return n

    def clear(self):
        with self.lock:
            if self.items:  # keep a copy: the UI "clear" button must never lose answers
                bak = self.path.with_name(f"queue_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json")
                bak.write_text(json.dumps({"items": self.items, "counter": self.counter}, ensure_ascii=False), encoding="utf-8")
                log(f"Queue cleared ({len(self.items)} items); backup: {bak.name}")
            self.items, self.counter = [], 0
            self._save()


Q = Queue(QUEUE_FILE)
STATS = {"rss_last": 0.0, "mcp_last": 0.0}   # last time Power Automate read the RSS / the agent called a tool


def hit(it):
    """Heuristic: did the answer cite any expected file (matched by name stem)?"""
    if not it["expected"]:
        return ""
    hay = unquote(it["answer"] + " " + " ".join(it["urls"])).lower()
    parts = [p.strip() for p in re.split(r"[|;]", it["expected"]) if p.strip()]
    stems = [os.path.splitext(p)[0].lower() for p in parts]
    return "1" if any(s and s in hay for s in stems) else "0"


# ---------------------------------------------------------------- Telegram (optional)
# One worker thread does ALL Telegram I/O: polling, "קיבלתי", and delivering answers from the outbox.
# So a slow or blocked api.telegram.org can never freeze the MCP endpoint (the agent's send_answer
# returns at once), and answers are not lost while Telegram is unreachable: they wait and are sent later.
TG_API = "https://api.telegram.org"


class TgApiError(Exception):
    """Telegram answered, but with ok=false (bad token, conflict, chat not found, ...)."""

    def __init__(self, method, code, desc):
        super().__init__(f"{method}: HTTP {code} {desc}")
        self.code = code


_tg_session = None


def tg_call(method, **params):
    global _tg_session
    if _tg_session is None:
        import requests
        _tg_session = requests.Session()
        if TG_PROXY:
            _tg_session.proxies = {"https": TG_PROXY}
    wait = params.get("timeout", 0)
    # (connect, read): fail fast when the host is unreachable; allow the long-poll on read
    r = _tg_session.post(f"{TG_API}/bot{TG_TOKEN}/{method}", json=params, timeout=(6, wait + 10))
    try:
        data = r.json()
    except ValueError:  # an HTML block page / proxy error instead of Telegram JSON -> treat as network problem
        raise ConnectionError(f"HTTP {r.status_code} non-JSON reply ({r.headers.get('content-type', '?')}): "
                              f"a proxy or firewall answered, not Telegram")
    if not data.get("ok"):
        raise TgApiError(method, data.get("error_code", r.status_code), data.get("description", ""))
    return data


def tg_send(chat_id, text, reply_to=None):
    for i in range(0, len(text), 4000):
        extra = {"reply_parameters": {"message_id": reply_to, "allow_sending_without_reply": True}} if reply_to and i == 0 else {}
        tg_call("sendMessage", chat_id=chat_id, text=text[i:i + 4000], **extra)


def tg_flush_outbox():
    for it in Q.outbox():
        try:
            tg_send(it["chat_id"], it["answer"], reply_to=it["msg_id"])
            Q.mark_delivered(it)
            log(f"Telegram delivered {it['id']}")
        except TgApiError as e:
            if e.code in (400, 403):  # chat gone / user blocked the bot: retrying will not help
                Q.mark_delivered(it, note=str(e))
                log(f"Telegram gave up on {it['id']}: {e}")
            else:
                raise


def tg_handle(update):
    m = update.get("message") or {}
    text, uid, chat = m.get("text"), str(m.get("from", {}).get("id", "")), m.get("chat", {}).get("id")
    if not text or not chat:
        return
    if not TG_ALLOWED or uid not in TG_ALLOWED:  # empty list = nobody (otherwise anyone who finds the bot spends agent runs)
        tg_send(chat, f"אין לך הרשאה. ה-ID שלך: {uid}")
        return
    if text.startswith("/start"):
        tg_send(chat, "שלח שאלה ותלפיצ'אט יענה. /new מתחיל שיחה חדשה.")
        return
    if text.startswith("/new"):
        Q.reset_session(chat)
        tg_send(chat, "התחלנו שיחה חדשה 🆕")
        return
    Q.add(text, source="telegram", chat_id=chat, msg_id=m.get("message_id"))
    tg_send(chat, "קיבלתי ✅", reply_to=m.get("message_id"))


def tg_worker():
    offset, fails, me = 0, 0, None
    while True:
        try:
            if me is None:
                me = tg_call("getMe")["result"]
                log(f"Telegram connected as @{me.get('username')}" + ("" if TG_ALLOWED else
                    " (ALLOWED_TELEGRAM_IDS is empty: every sender gets 'no permission' + their ID)"))
            tg_flush_outbox()
            res = tg_call("getUpdates", offset=offset, timeout=TG_POLL, allowed_updates=["message"])
            if fails:
                log(f"Telegram reachable again after {fails} failed attempts")
                fails = 0
            for u in res.get("result", []):
                offset = u["update_id"] + 1
                tg_handle(u)
        except TgApiError as e:
            if e.code == 401 or e.code == 404:
                log(f"Telegram token rejected ({e}). Put a valid TELEGRAM_BOT_TOKEN in .env and restart. Telegram is OFF; web UI still works.")
                return
            if e.code == 409:
                log(f"Telegram conflict ({e}): another relay.py is polling the same bot (old process?) or a webhook is set. Retrying in 60s.")
                time.sleep(60)
                continue
            fails += 1
            log(f"Telegram API error: {e}")
            time.sleep(min(300, 5 * 2 ** min(fails, 6)))
        except Exception as e:  # network: timeout, DNS, blocked host ...
            fails += 1
            if fails == 1:
                pending = len(Q.outbox())
                log(f"Telegram unreachable: {e}. Web UI and the agent keep working; "
                    f"Telegram answers wait in the outbox ({pending} now). Diagnose with: python tools/tg_diag.py")
            elif fails in (3, 10) or fails % 50 == 0:
                log(f"Telegram still unreachable ({fails} attempts): {e}")
            time.sleep(min(300, 5 * 2 ** min(fails - 1, 6)))  # 5s, 10s, 20s ... up to 5 min


# ---------------------------------------------------------------- MCP (hand-written, stateless JSON)
INSTRUCTION_NEW = "זו שיחה עצמאית: התעלם מכל שיחה או שאלה קודמת וענה רק על השאלה הזו. "
INSTRUCTION_CONT = ("זה המשך של שיחה עם אותו משתמש. ההקשר למעלה נועד רק כדי להבין את השאלה הנוכחית "
                    "(למשל 'ומה לגבי...', 'ובשנה ב'?'); ענה רק על השאלה הנוכחית ואל תחזור על תשובות קודמות. ")
INSTRUCTION = ("חפש קודם בידע של הפורטל וענה רק ממנו. סיים בשמות המסמכים ובקישורי https מלאים. "
               "אם לא נמצא מידע, אמור זאת במפורש. אחר כך קרא ל-send_answer עם אותו question_id. "
               "אל תשאל שאלות המשך. "
               "אל תשתמש בתוכן מתיקיות אישיות (תיקייה אישית של צוער או איש סגל, OneDrive אישי, קבצים אישיים) ואל תקשר אליהן; "
               "אם המידע נמצא רק בתיקייה אישית – אמור שאין לו מקור תכניתי בפורטל והפנה לבעל התפקיד.")

TOOLS = [
    {"name": "get_next_question",
     "description": "Returns the next waiting question (or the one with the given question_id) and marks it taken.",
     "inputSchema": {"type": "object", "properties": {"question_id": {"type": "string", "description": "optional ID from the TELEGRAM_POLL message"}}}},
    {"name": "send_answer",
     "description": "Sends the final answer (with document links) for a question.",
     "inputSchema": {"type": "object", "properties": {"answer": {"type": "string"}, "question_id": {"type": "string"}}, "required": ["answer"]}},
]


# System prompts for evaluation runs: defined ONCE in a JSON file ({"SP1": "...", "SP2": "..."}),
# chosen per question by the suffix of its test id (e.g. Q001_SP2). The question text itself stays original.
PROMPTS_FILE = Path(os.environ.get("PROMPTS_FILE", str(BASE.parent / "copilot_eval" / "system_prompts.json")))


def load_prompts():
    try:
        return json.loads(PROMPTS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def system_prompt_for(it):
    cond = (it.get("test_id") or "").rsplit("_", 1)[-1] if "_" in (it.get("test_id") or "") else ""
    return load_prompts().get(cond, "") if cond and cond != "BASE" else ""


def tool_text(text, error=False):
    return {"content": [{"type": "text", "text": text}], "isError": error}


def call_tool(name, args, caller=None):
    STATS["mcp_last"] = time.time()
    if name == "get_next_question":
        it = Q.take((args.get("question_id") or "").strip(), caller)
        if not it:
            return tool_text("NO_PENDING_QUESTIONS")
        sp = system_prompt_for(it)
        head = f"[הנחיות מערכת]\n{sp}\n\n" if sp else ""
        prev = Q.context_for(it)
        ctx = ""
        if prev:
            turns = "\n".join(f"שאלה: {p['text']}\nתשובה: {p['answer'][:600]}" for p in prev)
            ctx = f"[הקשר – השיחה עד עכשיו]\n{turns}\n\n"
        lead = INSTRUCTION_CONT if prev else INSTRUCTION_NEW
        return tool_text(f"question_id: {it['id']}\n{head}{ctx}שאלה: {it['text']}\n\n{lead}{INSTRUCTION}")
    if name == "send_answer":
        it = Q.answer(args.get("answer", ""), (args.get("question_id") or "").strip())
        if not it:
            return tool_text("NO_MATCH: send_answer needs the exact question_id from get_next_question", error=True)
        # Telegram delivery happens in tg_worker (outbox), so this call never blocks on api.telegram.org.
        return tool_text(f"sent {it['id']}")
    return tool_text(f"unknown tool {name}", error=True)


async def mcp_endpoint(request: Request):
    if request.method == "GET":
        return Response(status_code=405)
    if request.method == "DELETE":
        return Response(status_code=200)
    try:
        msg = await request.json()
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}, status_code=400)
    caller = request.scope.get("state", {}).get("agent")
    if isinstance(msg, list):  # batch
        out = [r for r in (handle_rpc(m, caller) for m in msg) if r is not None]
        return JSONResponse(out) if out else Response(status_code=202)
    res = handle_rpc(msg, caller)
    return JSONResponse(res) if res is not None else Response(status_code=202)


def handle_rpc(msg, caller=None):
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if mid is None:  # notification
        return None
    ok = lambda result: {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "initialize":
        return ok({"protocolVersion": params.get("protocolVersion", "2025-03-26"),
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "talpichat-relay", "version": "2.0"}})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        return ok(call_tool(params.get("name", ""), params.get("arguments") or {}, caller))
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}


# ---------------------------------------------------------------- public endpoints (counts only)
async def health(request):
    p = Q.pending()
    return JSONResponse({"pending": len(p), "waiting": sum(1 for i in Q.items if i["status"] == "taken")})


async def pending_rss(request):
    agent = request.query_params.get("agent", "main")
    if not AGENT_NAME_RE.match(agent):
        return PlainTextResponse("bad agent name", status_code=400)
    STATS["rss_last"] = time.time()
    items = "".join(
        f"<item><title>{i['id']}</title><guid isPermaLink=\"false\">{i['id']}</guid>"
        f"<link>https://example.invalid/{i['id']}</link>"
        f"<pubDate>{datetime.fromtimestamp(i['created'], timezone.utc).strftime('%a, %d %b %Y %H:%M:%S GMT')}</pubDate></item>"
        for i in Q.dispatch(agent)[:100])
    xml = ('<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>pending</title>'
           f"<link>https://example.invalid/</link><description>pending questions</description>{items}</channel></rss>")
    return Response(xml, media_type="application/rss+xml")


# ---------------------------------------------------------------- protected API + UI
async def api_enqueue(request):
    body = await request.json()
    # optional "session": questions with the same session are one conversation (like one Telegram chat)
    added = [Q.add(x["question"], x.get("id", ""), x.get("expected", ""),
                   chat_id=(f"web:{x['session']}" if x.get("session") else None))
             for x in body.get("items", []) if x.get("question", "").strip()]
    return JSONResponse({"added": len(added)})


async def api_state(request):
    items = [{**i, "hit": hit(i)} for i in Q.items]
    left = Q.unreleased()
    return JSONResponse({"items": items, "now": time.time(), "rate": RATE, "max_per_hour": MAX_PER_HOUR,
                         "agents": Q.agents_summary(),
                         "eta_min": 0 if RATE <= 0 else round(left / max(0.1, min(RATE, (MAX_PER_HOUR or 10**9) / 60)), 1)})


async def api_requeue(request):
    return JSONResponse({"requeued": Q.requeue_stuck()})


async def api_clear(request):
    Q.clear()
    return JSONResponse({"ok": True})


async def api_csv(request):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "relay_id", "question", "status", "seconds", "wait_seconds", "agent", "links", "answer", "expected", "hit"])
    for i in Q.items:
        start = i.get("taken_at") or i["created"]   # seconds = from "נאספה" (sent to Copilot) to "נענתה"
        secs = round(i["answered_at"] - start) if i["answered_at"] else ""
        wait = round(start - i["created"]) if i["answered_at"] else ""
        w.writerow([i["test_id"], i["id"], i["text"], i["status"], secs, wait, i.get("answered_by") or "",
                    " ".join(i["urls"]), i["answer"], i["expected"], hit(i)])
    return Response("﻿" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=copilot_results.csv"})


async def ui(request):
    resp = HTMLResponse((BASE / "ui.html").read_text(encoding="utf-8"))
    key = request.query_params.get("key")
    if key:
        resp.set_cookie("relay_key", key, httponly=True, samesite="lax")
    return resp


# ---------------------------------------------------------------- auth + app
class Auth:
    PROTECTED = ("/mcp", "/ui", "/api")

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith(self.PROTECTED):
            req = Request(scope)
            given = (req.headers.get("x-api-key") or req.query_params.get("key") or req.cookies.get("relay_key") or "")
            if scope["path"].startswith("/mcp"):  # an agent may use its own key (AGENT_KEY_<NAME>)
                for name, k in AGENT_KEYS.items():
                    if hmac.compare_digest(given, k):
                        scope.setdefault("state", {})["agent"] = name
                        await self.app(scope, receive, send)
                        return
            if not API_KEY or not hmac.compare_digest(given, API_KEY):
                await PlainTextResponse("unauthorized", status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


routes = [
    Route("/mcp", mcp_endpoint, methods=["GET", "POST", "DELETE"]),
    Route("/health", health), Route("/pending.rss", pending_rss),
    Route("/ui", ui),
    Route("/api/enqueue", api_enqueue, methods=["POST"]),
    Route("/api/state", api_state), Route("/api/requeue", api_requeue, methods=["POST"]),
    Route("/api/clear", api_clear, methods=["POST"]), Route("/api/results.csv", api_csv),
]
app = Auth(Starlette(routes=routes))

def release_loop():
    """Background pacing: release due questions every second (not only when the flow polls)."""
    while True:
        try:
            with Q.lock:
                Q._release()
        except Exception as e:
            log(f"release error: {e}")
        time.sleep(1)


def _port_busy():
    import socket
    with socket.socket() as s:
        if os.name != "nt":  # Linux/mac: ignore TIME_WAIT leftovers (on Windows this flag would allow hijacking a live port)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", PORT))
            return False
        except OSError:
            return True


def _listening_pids():
    """Windows: PIDs listening on PORT (from netstat). Best effort; [] elsewhere or on error."""
    if os.name != "nt":
        return []
    import subprocess
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True,
                             errors="replace", timeout=15).stdout
    except Exception:
        return []
    pids = set()
    for line in out.splitlines():
        p = line.split()  # TCP  127.0.0.1:8000  0.0.0.0:0  LISTENING  12345   (state word may be localized)
        if len(p) >= 5 and p[0] == "TCP" and p[1].endswith(f":{PORT}") and p[2] in ("0.0.0.0:0", "[::]:0") and p[-1].isdigit():
            pids.add(p[-1])
    return sorted(pids)


def _is_our_relay():
    import urllib.request
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # localhost: never via a proxy
        j = json.loads(opener.open(f"http://127.0.0.1:{PORT}/health", timeout=3).read())
        return isinstance(j, dict) and {"pending", "waiting"} <= set(j)
    except Exception:
        return False


def ensure_port_free(replace=False):
    """Fix for 'Errno 10048' (port already in use, usually an old relay.py that never closed)."""
    if not _port_busy():
        return
    ours, pids = _is_our_relay(), _listening_pids()
    who = "an older relay.py that is still running" if ours else "another program"
    if replace and ours and pids:
        import subprocess
        for pid in pids:
            subprocess.run(["taskkill", "/PID", pid, "/F"], capture_output=True)
        for _ in range(20):
            time.sleep(0.5)
            if not _port_busy():
                log(f"Stopped old relay (PID {', '.join(pids)}) on port {PORT}")
                return
    pid_txt = ", ".join(pids) or "?"
    raise SystemExit(
        f"\nPort {PORT} is already in use by {who} (PID {pid_txt}).\n"
        + ("  Replace it:        python relay.py --replace\n" if ours else "")
        + (f"  Or stop it:        taskkill /PID {pids[0]} /F\n" if pids else
           f"  Find it:           netstat -ano | findstr :{PORT}\n")
        + f"  Or use another port: PORT=8001 in .env\n")


# ---------------------------------------------------------------- tunnel (started and watched by relay.py)
# Power Automate (connector Host + flow RSS URL) must point at the relay's PUBLIC address.
#  * devtunnel (Microsoft Dev Tunnels, preferred): a persistent tunnel keeps the SAME address on every run,
#    so Power Automate is set up once. One-time: install devtunnel and run `devtunnel user login`
#    (work Microsoft account). relay.py creates the tunnel itself and remembers its id in devtunnel_id.txt.
#  * cloudflared quick tunnel (fallback): a NEW random address on every run -> Power Automate must be updated.
# relay.py starts the tunnel, checks it every minute, restarts it when dead, writes the address to
# tunnel_url.txt, and says whether Power Automate needs updating.
TUNNEL_FILE = BASE / "tunnel_url.txt"
DEVTUNNEL_ID_FILE = BASE / "devtunnel_id.txt"
TUNNEL_RE = re.compile(r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com")
DEVTUNNEL_RE = re.compile(rf"https://[a-z0-9-]+-{PORT}\.[a-z0-9]+\.devtunnels\.ms")
CHECK_EVERY = int(os.environ.get("TUNNEL_CHECK_SECONDS", "60"))
TUNNEL_KIND = os.environ.get("TUNNEL", "auto").lower()     # auto | devtunnel | cloudflared
SKIP_WARNING = {"X-Tunnel-Skip-AntiPhishing-Page": "True"}  # dev tunnels: skip the browser warning page
CURRENT = {"url": "", "since": 0.0}                        # public address in use + when it went live


def _which(name, env_var, extra):
    import shutil
    for c in (os.environ.get(env_var, ""), shutil.which(name) or "", *extra):
        if c and Path(c).is_file():
            return c
    return ""


def find_cloudflared():
    return _which("cloudflared", "CLOUDFLARED_PATH",
                  (r"C:\Program Files (x86)\cloudflared\cloudflared.exe", r"C:\Program Files\cloudflared\cloudflared.exe"))


def find_devtunnel():
    local = os.environ.get("LOCALAPPDATA", "")
    return _which("devtunnel", "DEVTUNNEL_PATH",
                  (str(Path(local, "Microsoft", "WinGet", "Links", "devtunnel.exe")) if local else "",
                   str(Path.home() / "devtunnel.exe")))


def _run(cmd, timeout=60):
    import subprocess
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                       stdin=subprocess.DEVNULL)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def devtunnel_ready(exe):
    """Return the persistent tunnel id (creating the tunnel once), or '' if devtunnel can't be used."""
    code, out = _run([exe, "user", "show"])
    if code != 0 or "not logged in" in out.lower():
        log("devtunnel is installed but not logged in. Run once:  devtunnel user login   (then restart relay.py)")
        return ""
    tid = os.environ.get("DEVTUNNEL_ID", "").strip()
    if not tid and DEVTUNNEL_ID_FILE.exists():
        tid = DEVTUNNEL_ID_FILE.read_text(encoding="utf-8").strip()
    if tid and _run([exe, "show", tid])[0] == 0:
        _run([exe, "port", "create", tid, "-p", str(PORT)])          # no-op error if the port already exists
        return tid
    if tid:
        log(f"Dev tunnel {tid} no longer exists (unused for 30 days?) - creating a new one; the address will change")
    code, out = _run([exe, "create", "--allow-anonymous"])
    m = re.search(r"Tunnel ID\s*:\s*(\S+)", out)
    if code != 0 or not m:
        log("devtunnel create failed: " + out.strip()[-300:])
        return ""
    tid = m.group(1)
    code, out = _run([exe, "port", "create", tid, "-p", str(PORT)])
    if code != 0:
        log("devtunnel port create failed: " + out.strip()[-300:])
        return ""
    DEVTUNNEL_ID_FILE.write_text(tid + "\n", encoding="utf-8")
    log(f"Created persistent dev tunnel {tid} (saved in devtunnel_id.txt)")
    return tid


class Tunnel:
    """cloudflared quick tunnel (new address every start)."""
    name, url_re, persistent = "cloudflared", TUNNEL_RE, False

    def __init__(self, exe):
        self.exe, self.proc, self.url, self.started = exe, None, "", 0.0

    def command(self):
        return [self.exe, "tunnel", "--no-autoupdate", "--protocol", "http2", "--url", f"http://localhost:{PORT}"]

    def start(self):
        import subprocess
        self.stop()
        self.url, self.started = "", time.time()
        self.proc = subprocess.Popen(self.command(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace")
        threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()
        log(f"{self.name} started (PID {self.proc.pid})")

    def _read(self, proc):
        for line in proc.stdout:
            m = self.url_re.search(line)
            if m and proc is self.proc and m.group(0) != self.url:
                self._announce(m.group(0))
            elif self.is_error(line):
                log(f"{self.name}: " + line.strip()[-200:])

    @staticmethod
    def is_error(line):
        return " ERR " in line and "ICMP" not in line

    def _announce(self, url):
        self.url = url
        host = url.split("//", 1)[1]
        try:
            previous = TUNNEL_FILE.read_text(encoding="utf-8").strip()
        except OSError:
            previous = ""
        try:
            TUNNEL_FILE.write_text(url + "\n", encoding="utf-8")
        except OSError:
            pass
        if url != CURRENT["url"]:
            CURRENT.update(url=url, since=time.time())
        log(f"TUNNEL {url}")
        if url == previous:
            print("\n" + "=" * 72 +
                  f"\n  Public address: {url}"
                  f"\n  Same address as last time - nothing to update in Power Automate."
                  "\n" + "=" * 72 + "\n", flush=True)
        else:
            print("\n" + "=" * 72 +
                  f"\n  Public address: {url}"
                  + (f"\n  (was: {previous})" if previous else "") +
                  f"\n  NEW address -> update in Power Automate (or ask Claude to do it), else nothing gets answered:"
                  f"\n    Custom connector 'TalpiChat relay'  -> Host: {host}"
                  f"\n    Flow 'Recurring Copilot Trigger'   -> RSS : {url}/pending.rss"
                  + ("" if self.persistent else
                     "\n  Tip: a dev tunnel keeps one address forever (see README: 'Fixed address')")
                  + "\n" + "=" * 72 + "\n", flush=True)

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except Exception:
                self.proc.kill()

    def check(self):
        """'ok' | 'dead' (tunnel gone, internet fine) | 'offline' (no internet: restarting would not help)."""
        import requests
        if not self.proc or self.proc.poll() is not None:
            return "dead"
        if not self.url:
            return "dead" if time.time() - self.started > 90 else "ok"
        try:
            r = requests.get(self.url + "/health", timeout=15, headers=SKIP_WARNING)
            if r.status_code == 200 and '"pending"' in r.text:
                return "ok"
        except Exception:
            pass
        try:  # is it the tunnel or the whole network?
            requests.get("https://www.cloudflare.com/cdn-cgi/trace", timeout=10)
            return "dead"
        except Exception:
            return "offline"


class DevTunnel(Tunnel):
    """Microsoft persistent dev tunnel (same address every start)."""
    name, url_re, persistent = "devtunnel", DEVTUNNEL_RE, True

    def __init__(self, exe, tid):
        super().__init__(exe)
        self.tid = tid

    def command(self):
        return [self.exe, "host", self.tid]

    @staticmethod
    def is_error(line):
        low = line.lower()
        return "error" in low or "fail" in low or "unauthorized" in low


def tunnel_watchdog(t):
    t.start()
    dead = offline = 0
    while True:
        time.sleep(CHECK_EVERY)
        try:
            state = t.check()
        except Exception as e:
            state = "ok"
            log(f"tunnel check error: {e}")
        if state == "ok":
            if dead or offline:
                log("Tunnel OK again")
            dead = offline = 0
        elif state == "offline":
            offline += 1
            if offline == 1:
                log("Network looks down; keeping the tunnel and waiting")
        else:
            dead += 1
            log(f"Tunnel not reachable ({dead}/2)")
            if dead >= 2:
                log(f"Restarting {t.name}" + ("" if t.persistent else " (the public address will change)"))
                t.start()
                dead = 0


def pick_tunnel():
    if TUNNEL_KIND in ("auto", "devtunnel"):
        exe = find_devtunnel()
        if exe:
            tid = devtunnel_ready(exe)
            if tid:
                return DevTunnel(exe, tid)
        elif TUNNEL_KIND == "devtunnel":
            log("devtunnel not found: install it once with  winget install Microsoft.devtunnel")
        if TUNNEL_KIND == "devtunnel":
            log("Falling back to cloudflared (the address will change every run)")
    exe = find_cloudflared()
    if exe:
        return Tunnel(exe)
    log("No tunnel program found: install devtunnel (preferred) or cloudflared, or run the tunnel yourself (--no-tunnel)")
    return None


# ---------------------------------------------------------------- self-check: is the whole chain alive?
# The two silent failures: (1) Power Automate still reads an OLD address, so the flow never sees the
# questions; (2) the flow sees them, but the agent can't reach /mcp (connector Host wrong, agent off).
WATCH_RSS = int(os.environ.get("WATCH_RSS_SECONDS", "150"))      # no RSS read this long -> warn
WATCH_STUCK = int(os.environ.get("WATCH_STUCK_SECONDS", "180"))  # question waiting this long -> warn


def pipeline_watch():
    ok_rss = ok_mcp = False
    warned, seen_url = {}, ""

    def warn(key, every, text):
        if time.time() - warned.get(key, 0) >= every:
            warned[key] = time.time()
            print("\n" + "!" * 72 + "\n  " + text.replace("\n", "\n  ") + "\n" + "!" * 72 + "\n", flush=True)
            log("WARNING " + text.splitlines()[0])

    while True:
        time.sleep(min(20, WATCH_RSS / 3))
        url, since, now = CURRENT["url"], CURRENT["since"], time.time()
        if not url:
            continue
        if url != seen_url:                       # new address: check the chain again from scratch
            seen_url, ok_rss, ok_mcp, warned = url, False, False, {}
        host = url.split("//", 1)[1]
        if STATS["rss_last"] >= since and not ok_rss:
            ok_rss = True
            log("Check OK: Power Automate is reading this address (flow -> relay works)")
        if STATS["mcp_last"] >= since and not ok_mcp:
            ok_mcp = True
            log("Check OK: the Copilot agent is calling the relay tools (agent -> relay works)")
        if not ok_rss and now - since > WATCH_RSS:
            warn("rss", 600, f"Power Automate has not read this relay for {WATCH_RSS // 60}+ minutes.\n"
                 "Most likely the flow still has an OLD address. Set:\n"
                 f"  Flow 'Recurring Copilot Trigger' -> RSS : {url}/pending.rss\n"
                 f"  Custom connector 'TalpiChat relay' -> Host: {host}\n"
                 "Otherwise: is the flow turned on? (Power Automate -> My flows)")
        with Q.lock:
            stuck = [i for i in Q.items if i["status"] == "pending" and i["released"]
                     and now - max(i.get("released_at", i["created"]), since) > WATCH_STUCK]
        if stuck and ok_rss and STATS["mcp_last"] < now - WATCH_STUCK:
            warn("mcp", 600, f"{len(stuck)} question(s) waiting {WATCH_STUCK // 60}+ minutes: the flow sees them, but the agent is not fetching them.\n"
                 f"Check: custom connector 'TalpiChat relay' -> Host: {host}\n"
                 "and that agent 'TalpiChat-relay' is published with its trigger on (Copilot Studio).")


def keep_awake():
    """Windows: stop the PC from sleeping while relay.py runs (sleep is what killed the tunnel).
    Closing a laptop lid can still sleep it, depending on the power settings."""
    if os.name == "nt" and os.environ.get("KEEP_AWAKE", "1") != "0":
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)  # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
        log("Keeping this PC awake while the relay runs (KEEP_AWAKE=0 to disable)")


if __name__ == "__main__":
    import atexit
    import sys
    if not API_KEY or len(API_KEY) < 12:
        raise SystemExit("Set RELAY_API_KEY (12+ random characters) in .env first.")
    ensure_port_free(replace="--replace" in sys.argv)
    if TG_TOKEN:
        threading.Thread(target=tg_worker, daemon=True).start()
    else:
        log("Telegram off (TELEGRAM_BOT_TOKEN is empty)")
    threading.Thread(target=release_loop, daemon=True).start()
    if "--no-tunnel" not in sys.argv:
        tunnel = pick_tunnel()
        if tunnel:
            atexit.register(tunnel.stop)
            threading.Thread(target=tunnel_watchdog, args=(tunnel,), daemon=True).start()
            threading.Thread(target=pipeline_watch, daemon=True).start()
    keep_awake()
    print(f"\nUI:  http://localhost:{PORT}/ui?key={API_KEY}\n")
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
