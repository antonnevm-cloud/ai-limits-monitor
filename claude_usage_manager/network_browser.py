"""One-use loopback page for measurements in the browser chosen by the user."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import secrets
import sqlite3
import threading
import time

from .network_active import current_epoch, read_settings, save_browser_result
from .network_probes import ip_address


_PAGE = """<!doctype html>
<html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>AI Limits Monitor - проверка браузера</title>
<style>
body { background:#151922; color:#e4e9f4; font:1rem system-ui; margin:4rem auto; max-width:42rem; padding:0 1rem; }
button { font:inherit; padding:.6rem 1rem; } pre { white-space:pre-wrap; }
</style>
<h1>Проверка браузера</h1>
<p>ipify увидит адрес этого браузера. WebRTC покажет доступные браузеру локальные кандидаты.
Адреса сохраняются только в локальной истории AI Limits Monitor.
Проверка WebRTC идет без внешнего сервера STUN. Разрешение на камеру и микрофон не требуется.</p>
<button id="run">Проверить</button><pre id="result" aria-live="polite"></pre>
<script nonce="PAGE_NONCE">
const button = document.querySelector('#run');
const result = document.querySelector('#result');
async function address(url) {
    try {
        const reply = await fetch(url, {credentials: 'omit', cache: 'no-store', redirect: 'error',
            signal: AbortSignal.timeout(6000)});
        return reply.ok ? (await reply.json()).ip : null;
    } catch { return null; }
}
async function ice() {
    if (!window.RTCPeerConnection) return {state:'unsupported', candidates:[]};
    const candidates = [];
    let peer;
    try {
        peer = new RTCPeerConnection({iceServers: []});
        peer.createDataChannel('diagnostics');
        let timer;
        const gathering = new Promise((resolve) => {
            timer = setTimeout(() => resolve('timeout'), 5000);
            peer.onicecandidate = (event) => {
                if (!event.candidate) resolve('ok');
                else if (candidates.length < 24)
                    candidates.push({type: event.candidate.type, address: event.candidate.address});
            };
        });
        await peer.setLocalDescription(await peer.createOffer());
        const state = await gathering;
        clearTimeout(timer);
        return {state, candidates};
    } catch { return {state:'unavailable', candidates:[]}; }
    finally { if (peer) peer.close(); }
}
button.addEventListener('click', async () => {
    button.disabled = true;
    result.textContent = 'Идут проверки...';
    const [ipv4, ipv6, rtc] = await Promise.all([
        address('https://api.ipify.org?format=json'), address('https://api6.ipify.org?format=json'), ice()]);
    try {
        const reply = await fetch(location.pathname, {method:'POST', credentials:'omit',
            headers:{'Content-Type':'application/json'}, body:JSON.stringify({ipv4, ipv6, ...rtc})});
        result.textContent = reply.ok ? 'Результат сохранен. Его можно открыть в разделе "Сетевая безопасность".'
            : 'Результат не сохранен. Проверь, что сбор работает и маршрут не изменился.';
    } catch { result.textContent = 'Сеанс проверки завершился. Открой новую проверку из приложения.'; }
});
</script></html>"""


def _sanitize(payload):
    state = payload.get("state")
    if state not in ("ok", "unsupported", "timeout", "unavailable"):
        raise ValueError("invalid browser state")
    candidates = []
    for item in payload.get("candidates", [])[:24]:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind not in ("host", "srflx", "prflx", "relay"):
            continue
        raw = item.get("address")
        address = ip_address(raw, public=False)
        if address:
            candidate = {"type": kind, "address": address,
                         "visibility": "public" if ip_address(address) else "local"}
        elif isinstance(raw, str) and raw.endswith(".local"):
            candidate = {"type": kind, "visibility": "mdns"}
        else:
            continue
        if candidate not in candidates:
            candidates.append(candidate)
    return {"status": state, "scope": "browser", "ipv4": ip_address(payload.get("ipv4"), 4),
            "ipv6": ip_address(payload.get("ipv6"), 6), "candidates": candidates}


def start_browser_check(folder):
    epoch = current_epoch(folder)
    if epoch is None or not read_settings(folder)["enabled"]:
        raise ValueError("wait for the active collector")
    key = "/" + secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(18)
    page = _PAGE.replace("PAGE_NONCE", nonce).encode()
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(3)
            super().setup()

        def log_message(self, *_):
            pass

        def _valid(self):
            return self.path == key and self.headers.get("Host") == host and not done.is_set()

        def do_GET(self):
            if not self._valid():
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; "
                             "connect-src 'self' https://api.ipify.org https://api6.ipify.org; frame-ancestors 'none'")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def do_POST(self):
            if not self._valid() or self.headers.get("Origin") != "http://" + host:
                self.send_error(403)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 8192 or self.headers.get_content_type() != "application/json":
                    raise ValueError("invalid browser request")
                result = _sanitize(json.loads(self.rfile.read(size)))
            except (OSError, ValueError, TypeError, AttributeError):
                self.send_error(400)
                return
            try:
                allowed = read_settings(folder)["enabled"] and save_browser_result(folder, epoch, result)
            except sqlite3.Error:
                allowed = False
            self.send_response(204 if allowed else 409)
            self.end_headers()
            done.set()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 0.5
    host = f"127.0.0.1:{server.server_port}"

    def serve():
        with server:
            deadline = time.monotonic() + 180
            while not done.is_set() and time.monotonic() < deadline:
                server.handle_request()

    threading.Thread(target=serve, name="ai-limits-browser-check", daemon=True).start()
    return "http://" + host + key, done
