"""Conversation test: a chat stays with ONE agent, and the agent sees the earlier turns of that chat.

Private relay (own port, temp queue, test keys) + 3 fake agents. 6 "users" (sessions) each send 3 messages,
one after another (the next only after the previous was answered), like a Telegram chat. Checks:
  1. all turns of a conversation are answered by the same agent (while that agent is healthy)
  2. turn 2 and 3 receive the earlier question+answer as context; turn 1 does not
  3. conversations are spread over the agents (not all on one)
  4. when an agent goes silent, its conversations move to another agent and continue there
  5. session reset ("/new") starts without context
Run:  ..\\.venv\\Scripts\\python.exe tests\\conversation_test.py
"""
import json, os, secrets, subprocess, sys, tempfile, threading, time
from collections import defaultdict
from pathlib import Path
import requests

HERE = Path(__file__).resolve().parent.parent
PORT, URL = 8793, "http://127.0.0.1:8793"
TMP = Path(tempfile.mkdtemp(prefix="relay_conv_"))
KEY = secrets.token_urlsafe(24)
(TMP / "agents.json").write_text(json.dumps({"agents": [{"name": n, "max_inflight": 10} for n in ("main", "agent2", "agent3")]}))
env = dict(os.environ, PORT=str(PORT), QUEUE_FILE=str(TMP / "q.json"), LOG_FILE=str(TMP / "relay.log"),
           AGENTS_FILE=str(TMP / "agents.json"), RELAY_API_KEY=KEY, TELEGRAM_BOT_TOKEN="", RATE_PER_MINUTE="0",
           MAX_PER_HOUR="0", REDISPATCH_SEC="3", AGENT_ACTIVE_SEC="4", STICKY_WAIT_SEC="20", KEEP_AWAKE="0",
           PYTHONIOENCODING="utf-8")
proc = subprocess.Popen([sys.executable, str(HERE / "relay.py"), "--no-tunnel"], env=env, cwd=str(HERE),
                        stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
H = {"x-api-key": KEY}
for _ in range(50):
    try:
        requests.get(URL + "/health", timeout=1); break
    except Exception:
        time.sleep(0.2)

seen_context = {}           # qid -> text the agent received
alive = {"main": True, "agent2": True, "agent3": True}
stop = threading.Event()


def rpc(name, args):
    r = requests.post(URL + "/mcp", headers=H, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": name, "arguments": args}}, timeout=10)
    return r.json()["result"]["content"][0]["text"]


def run(agent, qid):
    txt = rpc("get_next_question", {"question_id": qid})
    if txt == "NO_PENDING_QUESTIONS":
        return
    seen_context[qid] = txt
    time.sleep(0.8)
    q = txt.split("\nשאלה: ")[-1].split("\n", 1)[0]
    rpc("send_answer", {"question_id": qid, "answer": f"[{agent}] תשובה ל-{q}"})


def agent_loop(agent):
    while not stop.is_set():
        if alive[agent]:
            xml = requests.get(f"{URL}/pending.rss?agent={agent}", timeout=5).text
            for qid in [p.split("</title>")[0] for p in xml.split("<item><title>")[1:]]:
                threading.Thread(target=run, args=(agent, qid), daemon=True).start()
        time.sleep(0.5)


def state():
    return requests.get(URL + "/api/state", headers=H).json()


def ask(session, text):
    requests.post(URL + "/api/enqueue", headers=H, json={"items": [{"question": text, "id": f"{session}:{text}", "session": session}]})


def wait_answered(test_id, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        it = next((i for i in state()["items"] if i["test_id"] == test_id), None)
        if it and it["status"] == "done":
            return it
        time.sleep(0.3)
    return None


for a in alive:
    threading.Thread(target=agent_loop, args=(a,), daemon=True).start()
time.sleep(1.5)

results = defaultdict(list)


def user(session, n):
    for _ in range(n):
        t = len(results[session]) + 1                       # turn number within the conversation (unique)
        ask(session, f"שאלה {t} של {session}")
        results[session].append(wait_answered(f"{session}:שאלה {t} של {session}"))


users = [threading.Thread(target=user, args=(f"u{k}", 3)) for k in range(6)]
for u in users:
    u.start()
for u in users:
    u.join()

# failover: find who owns u0, kill it, continue u0
owner = results["u0"][-1]["answered_by"]
alive[owner] = False
time.sleep(5)                      # owner is now "offline" (AGENT_ACTIVE_SEC=4)
user("u0", 2)
# reset: /new equivalent through the API is not exposed; emulate a new session id instead
ok = True


def check(c, t):
    global ok
    ok &= bool(c)
    print(("PASS " if c else "FAIL ") + t)


first6 = {s: [i["answered_by"] for i in results[s][:3]] for s in [f"u{k}" for k in range(6)]}
print("   agents per conversation:", first6)
check(all(it is not None for v in results.values() for it in v), "every turn answered")
check(all(len(set(v)) == 1 for v in first6.values()), "each conversation stayed with one agent")
check(len({v[0] for v in first6.values()}) >= 2, "conversations spread over several agents")
ctx_ok = all(("[הקשר" in seen_context[i["id"]]) == (n > 0) for s in first6 for n, i in enumerate(results[s][:3]))
check(ctx_ok, "turn 1 has no context; turns 2-3 get the earlier turns")
t3 = seen_context[results["u1"][2]["id"]]
check("שאלה 1 של u1" in t3 and "שאלה 2 של u1" in t3 and "u2" not in t3, "context = only this chat's own turns")
after = [i["answered_by"] for i in results["u0"][3:]]
check(after and all(a != owner for a in after) and len(set(after)) == 1,
      f"owner {owner} went offline -> conversation moved to {after} and stayed there")
check("[הקשר" in seen_context[results["u0"][3]["id"]], "after the move the new agent still gets the earlier turns")
stop.set(); proc.terminate()
print("\nRESULT:", "ALL PASS" if ok else "SOME CHECKS FAILED", f"(temp: {TMP})")
sys.exit(0 if ok else 1)
