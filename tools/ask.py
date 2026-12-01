"""Send a CSV/TXT of questions to the running relay, wait for the answers, save results.
Usage:  python ask.py questions.csv [--out results.csv] [--url http://localhost:8000] [--timeout 900]
CSV columns: id, question, expected_file (optional). Plain .txt = one question per line."""
import argparse, csv, io, os, sys, time
import requests

ap = argparse.ArgumentParser()
ap.add_argument("file")
ap.add_argument("--out", default="copilot_results.csv")
ap.add_argument("--url", default="http://localhost:8000")
ap.add_argument("--timeout", type=int, default=900)
a = ap.parse_args()

key = os.environ.get("RELAY_API_KEY")
if not key:
    for line in open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"), encoding="utf-8"):
        if line.startswith("RELAY_API_KEY="):
            key = line.split("=", 1)[1].strip().strip('"')
H = {"x-api-key": key}
text = open(a.file, encoding="utf-8-sig").read()
items = []
first = text.splitlines()[0].lower() if text.strip() else ""
if any(w in first for w in ("question", "שאלה", "text")):
    for r in csv.DictReader(io.StringIO(text)):
        r = {k.strip().lower(): (v or "").strip() for k, v in r.items() if k}
        q = r.get("question") or r.get("שאלה") or r.get("text")
        if q:
            items.append({"question": q, "id": r.get("id") or r.get("qid", ""),
                          "expected": r.get("expected_file") or r.get("expected_files") or r.get("gold") or ""})
else:
    items = [{"question": l.strip()} for l in text.splitlines() if l.strip()]

n = requests.post(a.url + "/api/enqueue", json={"items": items}, headers=H).json()["added"]
print(f"queued {n} questions")
t0 = time.time()
while time.time() - t0 < a.timeout:
    st = requests.get(a.url + "/api/state", headers=H).json()["items"][-n:]
    done = sum(1 for i in st if i["status"] == "done")
    print(f"\r{done}/{n} answered ({int(time.time()-t0)}s)", end="", flush=True)
    if done == n:
        break
    time.sleep(3)
print()
open(a.out, "wb").write(requests.get(a.url + "/api/results.csv", headers=H).content)
print("saved", a.out)
