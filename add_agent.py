"""Add (or show) a Copilot agent that serves the TalpiChat queue together with the others.

    python add_agent.py agent2 "שם בעל החשבון"      -> adds agent2 to agents.json + creates its own key in .env
    python add_agent.py --list                      -> lists the agents and the address each flow must read

The key is written to .env (line AGENT_KEY_<NAME>=...) and is NOT printed. Open .env yourself and paste
that value into the new agent's custom connector (header x-api-key). Restart start.bat once so the relay
knows the new key. Changes to agents.json itself (enabled / max_inflight / daily_quota) apply without restart.
"""
import json, re, secrets, sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
AGENTS, ENV, URLF = BASE / "agents.json", BASE / ".env", BASE / "tunnel_url.txt"
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


def load():
    if AGENTS.exists():
        return json.loads(AGENTS.read_text(encoding="utf-8"))
    return {"agents": [{"name": "main", "owner": "", "enabled": True, "max_inflight": 10, "daily_quota": 1100}]}


def key_names():
    if not ENV.exists():
        return set()
    return {l.split("=", 1)[0].strip()[len("AGENT_KEY_"):].lower()
            for l in ENV.read_text(encoding="utf-8").splitlines() if l.strip().startswith("AGENT_KEY_")}


def show(data):
    url = URLF.read_text(encoding="utf-8").strip() if URLF.exists() else "<כתובת המנהרה>"
    keys = key_names()
    print(f"\nכתובת הגשר: {url}\n")
    for a in data["agents"]:
        n = a["name"]
        rss = f"{url}/pending.rss" + ("" if n == "main" else f"?agent={n}")
        if n == "main":
            key = "RELAY_API_KEY (המפתח הראשי)"
        elif n in keys:
            key = f".env -> AGENT_KEY_{n.upper()}"
        else:
            key = f"אין מפתח משלו (אפשר RELAY_API_KEY, או: python add_agent.py {n})"
        print(f"- {n:8} {'פעיל ' if a.get('enabled', True) else 'מושהה'}  {a.get('owner', '')}")
        print(f"    RSS ב-flow:       {rss}")
        print(f"    Host ב-connector: {url.split('//', 1)[-1]}   מפתח: {key}")


def add(name, owner):
    if not NAME_RE.match(name) or name.lower() == "main":
        raise SystemExit("שם לא תקין: אותיות באנגלית, ספרות, - או _ (ולא main)")
    name = name.lower()
    data = load()
    entry = next((a for a in data["agents"] if a["name"].lower() == name), None)
    if entry is None:
        data["agents"].append({"name": name, "owner": owner, "enabled": True, "max_inflight": 10, "daily_quota": 1100})
        print(f"נוסף ל-agents.json: {name}")
    elif owner:
        entry["owner"] = owner
    AGENTS.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    if name not in key_names():
        text = ENV.read_text(encoding="utf-8") if ENV.exists() else ""
        ENV.write_text(text.rstrip("\n") + f"\nAGENT_KEY_{name.upper()}={secrets.token_urlsafe(32)}\n", encoding="utf-8")
        print(f"נוצר מפתח חדש ב-.env בשורה AGENT_KEY_{name.upper()} (לא מוצג כאן). הפעל מחדש את start.bat.")
    show(data)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] != "--list":
        add(sys.argv[1], " ".join(sys.argv[2:]))
    else:
        show(load())
