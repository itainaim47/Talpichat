"""Where exactly does the connection to the Telegram Bot API stop?   python tg_diag.py  [--getme]

Checks DNS -> TCP -> TLS -> HTTP for api.telegram.org, compares with control hosts, and shows the
proxy settings this PC uses. Needs no token. With --getme it also calls getMe using the token from
.env, but never prints the token. Prints a short report you can send to IT as-is (no secrets in it).
Standard library only.
"""
import http.client
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

T = 8  # seconds per step
TARGET = "api.telegram.org"
CONTROLS = ["core.telegram.org", "www.cloudflare.com", "login.microsoftonline.com"]
CTX = ssl.create_default_context()


def mask(url):
    return re.sub(r"//[^/@]+@", "//***@", url or "")


def proxy_settings():
    found = {}
    for k, v in urllib.request.getproxies().items():  # env vars + Windows registry ProxyServer
        if k in ("http", "https"):
            found[f"system/{k}"] = mask(v)
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
                try:
                    found["PAC (AutoConfigURL)"] = winreg.QueryValueEx(key, "AutoConfigURL")[0]
                except OSError:
                    pass
        except Exception:
            pass
        try:
            out = subprocess.run(["netsh", "winhttp", "show", "proxy"], capture_output=True, text=True,
                                 errors="replace", timeout=10).stdout
            line = next((l.strip() for l in out.splitlines() if "proxy" in l.lower() and ":" in l), "")
            if line:
                found["WinHTTP"] = line
        except Exception:
            pass
    return found


def step(fn):
    t0 = time.time()
    try:
        return True, fn(), time.time() - t0
    except Exception as e:
        return False, f"{type(e).__name__}: {e}", time.time() - t0


def probe(host, proxy=None):
    """Returns list of (stage, ok, detail, seconds). Stops at the first failing stage."""
    res = []
    if proxy is None:
        ok, d, s = step(lambda: sorted({a[4][0] for a in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)}))
        res.append(("DNS", ok, d, s))
        if not ok:
            return res
        ip = d[0]
        ok, d, s = step(lambda: socket.create_connection((ip, 443), timeout=T).close() or f"{ip}:443 open")
        res.append(("TCP", ok, d, s))
        if not ok:
            return res

        def tls():
            with socket.create_connection((host, 443), timeout=T) as raw:
                with CTX.wrap_socket(raw, server_hostname=host) as tl:
                    issuer = dict(x[0] for x in tl.getpeercert()["issuer"])
                    return f"{tl.version()}, cert issuer: {issuer.get('organizationName') or issuer.get('commonName')}"
        ok, d, s = step(tls)
        res.append(("TLS", ok, d, s))
        if not ok:
            return res

    def do_http():
        if proxy:
            u = urlparse(proxy)
            c = http.client.HTTPSConnection(u.hostname, u.port or 8080, timeout=T, context=CTX)
            c.set_tunnel(host, 443)
        else:
            c = http.client.HTTPSConnection(host, 443, timeout=T, context=CTX)
        c.request("GET", "/", headers={"User-Agent": "tg_diag"})
        r = c.getresponse()
        return f"HTTP {r.status} {r.reason}" + (f" -> {r.getheader('Location')}" if r.getheader("Location") else "")
    ok, d, s = step(do_http)
    res.append(("HTTP" + (" via proxy" if proxy else ""), ok, d, s))
    return res


def show(host, rows):
    print(f"\n{host}")
    for stage, ok, detail, secs in rows:
        print(f"  {'OK  ' if ok else 'FAIL'} {stage:<15} {secs:5.1f}s  {detail}")


def last_ok(rows):
    return rows[-1][1] and rows[-1][0].startswith("HTTP")


def verdict(direct, controls, via_proxy, proxy):
    stage, ok, detail, _ = direct[-1]
    controls_ok = all(last_ok(r) for r in controls.values())
    if last_ok(direct):
        return "Direct HTTPS to api.telegram.org WORKS from this PC. If relay.py still times out, run: python tg_diag.py --getme"
    if via_proxy and last_ok(via_proxy):
        return (f"Direct access fails at {stage}, but it WORKS through this PC's configured proxy.\n"
                f"  Put TELEGRAM_PROXY={proxy} in .env (this is the organisation's own proxy, not a bypass).")
    if not controls_ok:
        return f"Control hosts fail too: this is a general network problem on this PC, not something Telegram-specific."
    reason = {"DNS": "the name api.telegram.org does not resolve (blocked at DNS)",
              "TCP": "TCP port 443 to Telegram's address is blocked",
              "TLS": "the TLS handshake is cut or hangs; typical of SNI/DPI filtering of api.telegram.org"}.get(
        stage, "TLS works but the HTTP request gets no answer; typical of filtering after the handshake")
    return (f"api.telegram.org is BLOCKED on this network: {reason}. Other HTTPS hosts work.\n"
            f"  This is an organisational network decision. Do not work around it: ask IT for an exception\n"
            f"  for api.telegram.org:443 (or an approved proxy), or run the Telegram side on a server where it's allowed.")


def getme():
    env = Path(__file__).resolve().parent.parent / ".env"
    tok = next((l.split("=", 1)[1].strip().strip('"\'') for l in env.read_text(encoding="utf-8").splitlines()
                if l.startswith("TELEGRAM_BOT_TOKEN=")), "") if env.exists() else ""
    if not tok:
        print("\ngetMe: TELEGRAM_BOT_TOKEN is empty in .env, skipped.")
        return
    c = http.client.HTTPSConnection(TARGET, 443, timeout=T, context=CTX)
    ok, d, s = step(lambda: (c.request("GET", f"/bot{tok}/getMe"), c.getresponse().read().decode("utf-8", "replace"))[1])
    d = str(d).replace(tok, "<token>")
    user = re.search(r'"username":"([^"]+)"', d)
    status = "OK" if ok and '"ok":true' in d else "FAIL"
    print(f"\ngetMe: {status} in {s:.1f}s  " + (f"bot @{user.group(1)}" if user else d[:200]))


def main():
    print(f"tg_diag  {time.strftime('%Y-%m-%d %H:%M')}  host={socket.gethostname()}  python={sys.version.split()[0]}")
    proxies = proxy_settings()
    print("\nProxy settings: " + ("none found" if not proxies else ""))
    for k, v in proxies.items():
        print(f"  {k}: {v}")
    direct = probe(TARGET)
    show(TARGET, direct)
    controls = {h: probe(h) for h in CONTROLS}
    for h, rows in controls.items():
        show(h, rows)
    proxy = next((v for k, v in proxies.items() if k.startswith("system/https")), None) or \
            next((v for k, v in proxies.items() if k.startswith("system/")), None)
    via = None
    if proxy and not last_ok(direct) and "***" not in proxy:
        via = probe(TARGET, proxy=proxy if "://" in proxy else "http://" + proxy)
        show(f"{TARGET} (via system proxy {proxy})", via)
    print("\nVERDICT: " + verdict(direct, controls, via, proxy))
    if "--getme" in sys.argv:
        getme()


if __name__ == "__main__":
    main()
