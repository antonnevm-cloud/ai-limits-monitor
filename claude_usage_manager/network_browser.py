"""One-use loopback page for measurements in the browser chosen by the user."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import re
import secrets
import sqlite3
import threading
import time

from .network_active import current_epoch, read_settings, save_browser_result
from .network_policy import Policy, direct_policy
from .network_probes import STUN_HOST, STUN_PORT, http, ip_address


DNS_SOURCE = "https://dnsleak.dev"
_HOST = re.compile(r"[a-z0-9-]{1,63}\.t\.dnsleak\.dev\.?")
_TEST = re.compile(r"[A-Za-z0-9_-]{6,80}")


_PAGE = """<!doctype html>
<html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>AI Limits Monitor - проверка браузера</title>
<style>
body { background:#151922; color:#e4e9f4; font:1rem system-ui; margin:4rem auto; max-width:42rem; padding:0 1rem; }
button { font:inherit; padding:.6rem 1rem; } pre { white-space:pre-wrap; }
</style>
<h1>Проверка браузера</h1>
<p>ipify увидит адрес браузера. Для проверки DNS сервис dnsleak.dev выдаст одноразовые имена.
Он увидит адрес запроса, адреса опрашивающих его DNS-серверов и переданную ими подсеть, если они ее сообщают.
Результат сохранится в локальной истории AI Limits Monitor.</p>
<p>Локальный режим WebRTC собирает кандидатов без внешнего сервера. Расширенный режим обращается
к STUN-серверу Cloudflare, если политика это допускает. Cloudflare в таком случае увидит адрес запроса.
Доступ к камере и микрофону не требуется.</p>
<button id="run">Локальная проверка</button>
<button id="extended">Расширенная проверка с STUN</button>
<pre id="result" aria-live="polite"></pre>
<script nonce="PAGE_NONCE">
const button = document.querySelector('#run');
const extended = document.querySelector('#extended');
const result = document.querySelector('#result');
async function address(url) {
    try {
        const reply = await fetch(url, {credentials: 'omit', cache: 'no-store', redirect: 'error',
            signal: AbortSignal.timeout(6000)});
        return reply.ok ? {ip:(await reply.json()).ip, state:'ok'} : {state:'http'};
    } catch (error) {
        return {state:error.name === 'TimeoutError' ? 'timeout' : 'unavailable'};
    }
}
async function observeDNS(names) {
    for (let first = 0; first < names.length; first += 4) {
        await Promise.all(names.slice(first, first + 4).map((name) =>
            fetch('https://' + name + '/', {credentials:'omit',
                cache:'no-store', redirect:'error', signal:AbortSignal.timeout(2600)}).catch(() => null)));
    }
}
async function ice(stun) {
    if (!window.RTCPeerConnection) return {state:'unsupported', candidates:[]};
    const candidates = [];
    let peer;
    try {
        peer = new RTCPeerConnection({iceServers: stun ? [{urls:stun}] : []});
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
async function run(mode) {
    button.disabled = true;
    extended.disabled = true;
    result.textContent = 'Идут проверки...';
    try {
        const started = await fetch(location.pathname + '/start', {method:'POST', credentials:'omit',
            headers:{'Content-Type':'application/json'}, body:JSON.stringify({mode}),
            signal:AbortSignal.timeout(28000)});
        if (!started.ok) throw new Error('test unavailable');
        const config = await started.json();
        const [ipv4, ipv6, rtc] = await Promise.all([
            address('https://api.ipify.org?format=json'), address('https://api6.ipify.org?format=json'),
            config.externalAllowed || mode === 'local' ?
                ice(config.externalAllowed ? config.stun : null) : Promise.resolve({state:'unavailable', candidates:[]}),
            observeDNS(config.names)
        ]);
        const reply = await fetch(location.pathname, {method:'POST', credentials:'omit',
            headers:{'Content-Type':'application/json'}, signal:AbortSignal.timeout(26000),
            body:JSON.stringify({ipv4:ipv4.ip, ipv6:ipv6.ip, ipv4_state:ipv4.state, ipv6_state:ipv6.state, ...rtc})});
        result.textContent = reply.ok ? 'Результат сохранен. Его можно открыть в разделе "Сетевая безопасность".'
            : 'Результат не сохранен. Проверь, что сбор работает и маршрут не изменился.';
    } catch { result.textContent = 'Сеанс проверки завершился. Открой новую проверку из приложения.'; }
}
button.addEventListener('click', () => run('local'));
extended.addEventListener('click', () => {
    if (confirm('Внешний STUN-сервер Cloudflare увидит адрес этого запроса. Запустить расширенную проверку?'))
        run('external');
});
</script></html>"""


def _sanitize(payload):
    state = payload.get("state")
    if state not in ("ok", "unsupported", "timeout", "unavailable"):
        raise ValueError("invalid browser state")
    candidates = []
    raw_candidates = payload.get("candidates")
    for item in raw_candidates[:24] if isinstance(raw_candidates, list) else ():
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
    result = {"status": state, "scope": "browser", "candidates": candidates}
    for family in (4, 6):
        key = f"ipv{family}"
        value = ip_address(payload.get(key), family)
        outcome = payload.get(key + "_state")
        result[key] = value
        result[key + "_state"] = ("ok" if value else outcome if outcome in ("http", "timeout", "unavailable")
                                  else "unavailable")
    return result


def _browser_family(agent):
    if "Edg/" in agent:
        return "edge"
    if "Chrome/" in agent and not any(mark in agent for mark in ("OPR/", "Vivaldi/", "YaBrowser/")):
        return "chrome"
    return "other"


def _dns_start(transport):
    reply = transport(DNS_SOURCE + "/api/new")
    if reply["status"] in {"timeout", "tcp", "connection_closed"}:
        reply = transport(DNS_SOURCE + "/api/new")
    if reply["status"] != "ok":
        return None, (), reply["status"]
    data = reply.get("data") or {}
    identity, names = data.get("testId"), data.get("hostnames")
    if not isinstance(identity, str) or not _TEST.fullmatch(identity) or not isinstance(names, list) or not 1 <= len(names) <= 24:
        return None, (), "invalid_response"
    if any(not isinstance(name, str) or not _HOST.fullmatch(name) for name in names) or len(set(names)) != len(names):
        return None, (), "invalid_response"
    return identity, tuple(name.rstrip(".") for name in names), "ok"


def _dns_result(transport, identity, names, status):
    result = {"status": status, "source": DNS_SOURCE, "requested": len(names), "observed": 0,
              "resolvers": [], "doh": "not_observable"}
    if identity is None:
        return result
    for attempt in range(2):
        reply = transport(f"{DNS_SOURCE}/api/result/{identity}")
        if reply["status"] != "ok":
            result["status"] = reply["status"]
            return result
        data = reply.get("data") or {}
        observed = data.get("lookups")
        if type(observed) is not int or not 0 <= observed <= len(names):
            result["status"] = "invalid_response"
            return result
        if observed >= len(names) or attempt:
            break
        time.sleep(0.6)
    records = data.get("resolvers")
    for resolver in records[:24] if isinstance(records, list) else ():
        if isinstance(resolver, dict) and resolver.get("role") != "observer":
            address = ip_address(resolver.get("ip") or resolver.get("address"))
            operator = resolver.get("operator")
            operator = "".join(ch for ch in operator if ch.isprintable())[:96] if isinstance(operator, str) else None
            if address:
                result["resolvers"].append({"address": address, "operator": operator})
    result["observed"] = observed
    complete = result["resolvers"] and observed == len(names) and not data.get("truncated")
    result["status"] = "ok" if complete else "partial" if observed else "no_observation"
    return result


def start_browser_check(folder, *, transport=http, policy_reader=direct_policy):
    epoch = current_epoch(folder)
    if epoch is None or not read_settings(folder)["enabled"]:
        raise ValueError("wait for the active collector")
    key = "/" + secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(18)
    page = _PAGE.replace("PAGE_NONCE", nonce).encode()
    done = threading.Event()
    session = {"mode": "local", "started": False, "browser": "other", "policy": Policy("unsupported", "local_mode"),
               "identity": None, "names": (), "dns_status": "unsupported"}

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(3)
            super().setup()

        def log_message(self, *_):
            pass

        def _valid(self):
            return self.headers.get("Host") == host and not done.is_set()

        def do_GET(self):
            if self.path != key or not self._valid():
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            self.send_header("Content-Security-Policy",
                             f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; "
                             "connect-src 'self' https://api.ipify.org https://api6.ipify.org "
                             "https://*.t.dnsleak.dev; frame-ancestors 'none'")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def do_POST(self):
            if self.path not in {key, key + "/start"} or not self._valid() or self.headers.get("Origin") != "http://" + host:
                self.send_error(403)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 8192 or self.headers.get_content_type() != "application/json":
                    raise ValueError("invalid browser request")
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise ValueError("invalid browser payload")
            except (OSError, ValueError, TypeError, AttributeError):
                self.send_error(400)
                return
            if self.path.endswith("/start"):
                self._start(data)
                return
            try:
                result = _sanitize(data)
            except ValueError:
                self.send_error(400)
                return
            if not read_settings(folder)["enabled"] or current_epoch(folder) != epoch:
                self.send_error(409)
                done.set()
                return
            policy = session["policy"]
            result["mode"] = session["mode"]
            result["browser"] = session["browser"]
            result["dns"] = _dns_result(transport, session["identity"], session["names"], session["dns_status"])
            if session["mode"] == "external":
                result["stun"] = {"status": policy.status, "reason": policy.reason, "source": STUN_HOST}
                if policy.status != "ok":
                    result.update(status=policy.status, candidates=[])
                elif not any(candidate["type"] == "srflx" for candidate in result["candidates"]):
                    result["stun"]["status"] = "no_external_candidate"
            try:
                allowed = read_settings(folder)["enabled"] and save_browser_result(folder, epoch, result)
            except sqlite3.Error:
                allowed = False
            self.send_response(204 if allowed else 409)
            self.end_headers()
            done.set()

        def _start(self, data):
            mode = data.get("mode")
            if mode not in ("local", "external") or session["started"]:
                self.send_error(409)
                return
            if not read_settings(folder)["enabled"] or current_epoch(folder) != epoch:
                self.send_error(409)
                return
            browser = _browser_family(self.headers.get("User-Agent", ""))
            policy = policy_reader(browser=browser) if mode == "external" else Policy("unsupported", "local_mode")
            identity, names, status = _dns_start(transport)
            session.update(mode=mode, browser=browser, started=True, policy=policy,
                           identity=identity, names=names, dns_status=status)
            config = {"names": names, "externalAllowed": policy.status == "ok"}
            if config["externalAllowed"]:
                config["stun"] = f"stun:{STUN_HOST}:{STUN_PORT}"
            encoded = json.dumps(config).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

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
