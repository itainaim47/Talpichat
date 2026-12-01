"""Load-balancing test for several Copilot agents - WITHOUT Copilot, Telegram or the real queue.

Starts a private relay (own port, temp queue, temp agents.json, random test keys) and plays 4 fake agents:
  main   - reads /pending.rss with NO ?agent (= the existing flow), uses the main key
  agent2 - uses its OWN key (AGENT_KEY_AGENT2)
  agent3 - main key; paused half-way through by editing agents.json
  agent4 - "dead": its flow polls but the agent never fetches -> its questions must move to others
Checks: every question answered exactly once, by the agent it was handed to, answers never mixed,
fair split, max_inflight respected, dead/paused agents handled, personal links removed.

Run:  ..\\.venv\\Scripts\\python.exe tests\\multi_agent_test.py      (a few minutes; touches nothing real)
"""
import json, os, random, secrets, subprocess, sys, tempfile, threading, time
from collections import Counter, defaultdict
from pathlib import Path
import requests

HERE = Path(__file__).resolve().parent.parent
PORT = 8790
URL = f"http://127.0.0.1:{PORT}"
TMP = Path(tempfile.mkdtemp(prefix="relay_test_"))
MAIN_KEY, KEY2 = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
N_QUESTIONS, MAX_INFLIGHT = 60, 4
AGENTS_FILE = TMP / "agents.json"


def write_agents(agent3_enabled=True):
    AGENTS_FILE.write_text(json.dumps({"agents": [
        {"name": n, "enabled": (agent3_enabled if n == "agent3" else True), "max_inflight": MAX_INFLIGHT, "daily_quota": 1000}
        for n in ("main", "agent2", "agent3", "agent4")]}), encoding="utf-8")


write_agents()
env = dict(os.environ, PORT=str(PORT), QUEUE_FILE=str(TMP / "queue.json"), LOG_FILE=str(TMP / "relay.log"),
           AGENTS_FILE=str(AGENTS_FILE), RELAY_API_KEY=MAIN_KEY, AGENT_KEY_AGENT2=KEY2, TELEGRAM_BOT_TOKEN="",
           RATE_PER_MINUTE="0", MAX_PER_HOUR="0", REDISPATCH_SEC="4", AGENT_ACTIVE_SEC="6",
           STALE_SECONDS="60", AGENT_PROBE_SEC="10", KEEP_AWAKE="0", PYTHONIOENCODING="utf-8")
proc = subprocess.Popen([sys.executable, str(HERE / "relay.py"), "--no-tunnel"], env=env, cwd=str(HERE),
                        stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
for _ in range(50):
    try:
        requests.get(URL + "/health", timeout=1); break
    except Exception:
        time.sleep(0.2)
else:
    proc.kill(); raise SystemExit("relay did not start")

lock = threading.Lock()
handed, answered_by, inflight, max_inflight, errors = {}, {}, Counter(), Counter(), []
stop = threading.Event()


def rpc(key, name, args):
    r = requests.post(URL + "/mcp", headers={"x-api-key": key}, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": name, "arguments": args}}, timeout=10)
    return r.json()["result"]["content"][0]["text"]


def run_question(agent, key, qid):
    """One agent run = what Copilot does after TELEGRAM_POLL <qid>."""
    txt = rpc(key, "get_next_question", {"question_id": qid})
    if txt == "NO_PENDING_QUESTIONS":
        return
    question = txt.split("שאלה: ", 1)[1].split("\n", 1)[0]
    with lock:
        inflight[agent] += 1
        max_inflight[agent] = max(max_inflight[agent], inflight[agent])
    time.sleep(random.uniform(1.0, 2.5))                     # "searching SharePoint"
    ans = f"[{agent}] תשובה ל: {question}"
    if "אישית" in question:
        ans += " ראה https://contoso-my.sharepoint.com/personal/someone/Documents/x.docx ו-https://contoso.sharepoint.com/sites/talpiotiaf/DocLib/a.docx"
    res = rpc(key, "send_answer", {"question_id": qid, "answer": ans})
    with lock:
        inflight[agent] -= 1
        if not res.startswith("sent"):
            errors.append(f"{agent} {qid}: {res}")
        if qid in answered_by:
            errors.append(f"{qid} answered twice ({answered_by[qid]}, {agent})")
        answered_by[qid] = agent


def agent_loop(agent, key, dead=False, rss_param=True):
    while not stop.is_set():
        url = URL + "/pending.rss" + (f"?agent={agent}" if rss_param else "")
        xml = requests.get(url, timeout=5).text
        for qid in [p.split("</title>")[0] for p in xml.split("<item><title>")[1:]]:
            with lock:
                handed.setdefault(qid, []).append(agent)
            if not dead:
                threading.Thread(target=run_question, args=(agent, key, qid), daemon=True).start()
        time.sleep(1.0)                                       # = the flow's 10-second check, sped up


qs = [{"id": f"T{i:03d}", "question": f"שאלה מספר {i}" + (" על תיקייה אישית" if i % 15 == 0 else "")} for i in range(N_QUESTIONS)]
print(requests.post(URL + "/api/enqueue", headers={"x-api-key": MAIN_KEY}, json={"items": qs}).json())
threads = [threading.Thread(target=agent_loop, args=a, daemon=True) for a in
           [("main", MAIN_KEY, False, False), ("agent2", KEY2, False, True), ("agent3", MAIN_KEY, False, True), ("agent4", MAIN_KEY, True, True)]]
for t in threads:
    t.start()
time.sleep(8)
write_agents(agent3_enabled=False)                            # pause agent3 while running
paused_at = time.time()
with lock:
    before_pause = Counter(a for v in handed.values() for a in v)["agent3"]

deadline = time.time() + 180
while time.time() < deadline:
    st = requests.get(URL + "/api/state", headers={"x-api-key": MAIN_KEY}).json()
    if all(i["status"] == "done" for i in st["items"]):
        break
    time.sleep(1)
stop.set()
st = requests.get(URL + "/api/state", headers={"x-api-key": MAIN_KEY}).json()
proc.terminate()

items = {i["test_id"]: i for i in st["items"]}
id2test = {i["id"]: i["test_id"] for i in st["items"]}
ok = True


def check(cond, text):
    global ok
    ok &= bool(cond)
    print(("PASS " if cond else "FAIL ") + text)


done = [i for i in st["items"] if i["status"] == "done"]
check(len(done) == N_QUESTIONS, f"all questions answered: {len(done)}/{N_QUESTIONS}")
check(not errors, f"no double answers / NO_MATCH ({errors[:3]})")
mixed = [t for t, i in items.items() if f"שאלה מספר {int(t[1:])}" not in i["answer"]]
check(not mixed, f"every answer belongs to its own question (mixed: {mixed[:3]})")
wrong_agent = [i["id"] for i in done if f"[{i['answered_by']}]" not in i["answer"]]
check(not wrong_agent, "answered_by = the agent that really answered")
dist = Counter(i["answered_by"] for i in done)
print("   answers per agent:", dict(dist))
check(dist["agent4"] == 0, "dead agent4 answered nothing")
check(min(dist["main"], dist["agent2"]) >= N_QUESTIONS * 0.2, "load is shared between the live agents")
check(all(v <= MAX_INFLIGHT for v in max_inflight.values()), f"max_inflight respected {dict(max_inflight)}")
a4 = next(a for a in st["agents"] if a["name"] == "agent4")
check(a4["misses"] >= 1, f"agent4 misses counted ({a4['misses']}) and its questions moved to others")
late3 = [i for i in done if i["answered_by"] == "agent3" and i["taken_at"] > paused_at + 2]
check(not late3, f"paused agent3 got nothing new after the pause (had {before_pause} before)")
pers = [i for i in done if "אישית" in i["text"]]
check(pers and all("-my.sharepoint.com" not in i["answer"] and "DocLib/a.docx" in i["answer"] for i in pers),
      f"personal links removed, normal links kept ({len(pers)} questions)")
check(all(i.get("personal_links_removed") == 1 for i in pers), "removal is recorded on the item")
print("   agents:", [(a["name"], a["answered_today"], a["misses"]) for a in st["agents"]])
print("\nRESULT:", "ALL PASS" if ok else "SOME CHECKS FAILED", f"(temp files: {TMP})")
sys.exit(0 if ok else 1)
