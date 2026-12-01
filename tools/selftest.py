"""Pretend to be the Copilot agent: pulls waiting questions through the MCP endpoint and answers them.
Use it to verify the relay works BEFORE touching Copilot Studio.   python selftest.py"""
import os, time, requests
url = os.environ.get("RELAY_URL", "http://localhost:8000")
key = [l.split("=", 1)[1].strip() for l in open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")) if l.startswith("RELAY_API_KEY=")][0]
H = {"x-api-key": key, "content-type": "application/json", "accept": "application/json, text/event-stream"}
def rpc(method, params=None, i=[0]):
    i[0] += 1
    r = requests.post(url + "/mcp", headers=H, json={"jsonrpc": "2.0", "id": i[0], "method": method, "params": params or {}})
    return r.json()["result"]
print(rpc("initialize", {"protocolVersion": "2025-03-26"})["serverInfo"])
print([t["name"] for t in rpc("tools/list")["tools"]])
while True:
    txt = rpc("tools/call", {"name": "get_next_question", "arguments": {}})["content"][0]["text"]
    if txt == "NO_PENDING_QUESTIONS":
        break
    qid = txt.split("\n")[0].split(": ")[1]
    print("got", qid, txt.split("\n")[1])
    rpc("tools/call", {"name": "send_answer", "arguments": {"question_id": qid, "answer": "תשובת בדיקה.\nמסמך: https://contoso.sharepoint.com/sites/talpiotiaf/DocLib/%D7%A0%D7%94%D7%9C_%D7%97%D7%95%D7%9C%D7%99%D7%9D.docx"}})
print("selftest done")
