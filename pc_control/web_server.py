"""Standard-library HTTP dashboard for Phase 3C monitoring + manual takeover.

Serves an embedded single-page UI plus a small JSON REST API backed by
:class:`pc_control.web_hub.WebHub`. Built only on `http.server` / `urllib.parse`
(no third-party web framework), bound to ``127.0.0.1`` by default and protected by
a bearer/query token.
"""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from pc_control.web_hub import WebHub

_WINDOW_RE = re.compile(r"^/api/windows/([^/]+)/(frame\.jpg|click|drag|type|hotkey|resume)$")
_CONTROL_PATHS = {"/api/control/pause", "/api/control/resume", "/api/control/stop"}
_TRUTHY = {"1", "true", "yes", "on"}


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    return str(value).strip().lower() in _TRUTHY


class _DashboardHandler(BaseHTTPRequestHandler):
    """Routes dashboard HTML, the JSON API and JPEG frames to a bound `WebHub`."""

    server_version = "pc-control-dashboard/0.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - silence access logs
        return

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    @property
    def hub(self) -> WebHub:
        return self.server.hub  # type: ignore[attr-defined]

    def _provided_token(self, query: dict[str, list[str]]) -> str | None:
        header = self.headers.get("Authorization")
        if header:
            parts = header.split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                return parts[1].strip()
        values = query.get("token")
        return values[0] if values else None

    def _authorized(self, query: dict[str, list[str]]) -> bool:
        return self.hub.verify_token(self._provided_token(query))

    def _send(self, body: bytes, content_type: str, status: int = 200) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):  # pragma: no cover - client vanished
            pass

    def _send_json(self, payload: Any, status: int = 200) -> None:
        self._send(
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
            status,
        )

    def _unauthorized(self) -> None:
        self._send_json({"error": "unauthorized"}, 401)

    def _read_json(self) -> Any:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------------ #
    # routes
    # ------------------------------------------------------------------ #
    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            return self._send(_INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")

        if path == "/api/status":
            if not self._authorized(query):
                return self._unauthorized()
            try:
                return self._send_json(self.hub.get_status())
            except Exception as exc:  # noqa: BLE001
                return self._send_json({"error": str(exc)}, 500)

        match = _WINDOW_RE.match(path)
        if match and match.group(2) == "frame.jpg":
            if not self._authorized(query):
                return self._unauthorized()
            window_id = unquote(match.group(1))
            try:
                quality = int(query.get("quality", ["75"])[0])
            except (TypeError, ValueError):
                quality = 75
            try:
                data = self.hub.get_frame_jpeg(
                    window_id,
                    som=_as_bool(query.get("som", [None])[0]),
                    refresh=_as_bool(query.get("refresh", [None])[0]),
                    quality=quality,
                )
            except KeyError:
                return self._send_json({"error": "unknown window"}, 404)
            except LookupError:
                return self._send_json({"error": "no frame available"}, 503)
            except Exception as exc:  # noqa: BLE001
                return self._send_json({"error": str(exc)}, 500)
            return self._send(data, "image/jpeg")

        return self._send_json({"error": "not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if not self._authorized(query):
            return self._unauthorized()

        body = self._read_json()
        if body is None:
            return self._send_json({"error": "invalid JSON body"}, 400)
        if not isinstance(body, dict):
            return self._send_json({"error": "body must be a JSON object"}, 400)

        if path in _CONTROL_PATHS:
            try:
                if path.endswith("pause"):
                    return self._send_json(self.hub.pause_all())
                if path.endswith("resume"):
                    return self._send_json(self.hub.resume_all())
                return self._send_json(self.hub.trigger_stop())
            except Exception as exc:  # noqa: BLE001
                return self._send_json({"error": str(exc)}, 500)

        match = _WINDOW_RE.match(path)
        if match is None or match.group(2) == "frame.jpg":
            return self._send_json({"error": "not found"}, 404)

        action = match.group(2)
        window_id = unquote(match.group(1))
        try:
            if action == "click":
                result = self.hub.takeover_click(
                    window_id,
                    float(body.get("nx", 500)),
                    float(body.get("ny", 500)),
                    button=str(body.get("button", "left")),
                    clicks=int(body.get("clicks", 1)),
                )
            elif action == "drag":
                result = self.hub.takeover_drag(
                    window_id,
                    float(body.get("start_nx", 0)),
                    float(body.get("start_ny", 0)),
                    float(body.get("end_nx", 0)),
                    float(body.get("end_ny", 0)),
                    duration=float(body.get("duration", 0.45)),
                    button=str(body.get("button", "left")),
                )
            elif action == "type":
                result = self.hub.takeover_type(
                    window_id,
                    str(body.get("text", "")),
                    press_enter=bool(body.get("press_enter", False)),
                    use_clipboard=bool(body.get("use_clipboard", False)),
                )
            elif action == "hotkey":
                keys = body.get("keys", [])
                if not isinstance(keys, list):
                    return self._send_json({"error": "keys must be a list"}, 400)
                result = self.hub.takeover_hotkey(window_id, keys)
            else:  # resume
                result = self.hub.resume_window(window_id)
        except KeyError:
            return self._send_json({"error": "unknown window"}, 404)
        except (TypeError, ValueError) as exc:
            return self._send_json({"error": f"invalid parameters: {exc}"}, 400)
        except Exception as exc:  # noqa: BLE001
            return self._send_json({"error": str(exc)}, 500)
        return self._send_json(result)


class DashboardServer:
    """Lifecycle wrapper around a background `ThreadingHTTPServer`."""

    def __init__(self, hub: WebHub, host: str = "127.0.0.1", port: int = 8765) -> None:
        self.hub = hub
        self.host = host
        self.port = int(port)
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def bound_port(self) -> int:
        """The actual listening port (resolves ``port=0`` to the OS-assigned one)."""
        if self._httpd is None:
            return self.port
        return int(self._httpd.server_address[1])

    def start(self) -> "DashboardServer":
        """Bind the socket and serve in a background daemon thread."""
        httpd = ThreadingHTTPServer((self.host, self.port), _DashboardHandler)
        httpd.hub = self.hub  # type: ignore[attr-defined]
        httpd.daemon_threads = True
        self._httpd = httpd
        self._thread = threading.Thread(
            target=httpd.serve_forever, name="pc-control-dashboard", daemon=True
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        """Shut the server down and release the port (idempotent)."""
        httpd, thread = self._httpd, self._thread
        self._httpd = None
        self._thread = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                httpd.server_close()
            except Exception:  # noqa: BLE001
                pass
        if thread is not None:
            thread.join(timeout=2.0)

    def __enter__(self) -> "DashboardServer":
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.stop()
        return False


_INDEX_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
<title>pc-control 监控与接管</title>
<style>
  * { box-sizing: border-box; }
  body { margin: 0; font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
         background: #11151c; color: #e6edf3; }
  header { position: sticky; top: 0; z-index: 5; display: flex; flex-wrap: wrap; gap: 8px;
           align-items: center; padding: 10px 14px; background: #161b22; border-bottom: 1px solid #263140; }
  header h1 { font-size: 16px; margin: 0 10px 0 0; }
  #metrics { font-size: 12px; color: #8b98a5; margin-right: auto; }
  button { background: #21262d; color: #e6edf3; border: 1px solid #30363d; border-radius: 6px;
           padding: 6px 10px; font-size: 13px; cursor: pointer; }
  button:hover { background: #30363d; }
  button.danger { border-color: #6e2b2b; color: #ff9a9a; }
  main#cards { display: grid; gap: 12px; padding: 14px;
               grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); }
  .card { border: 1px solid #263140; border-radius: 10px; overflow: hidden; background: #161b22;
          cursor: pointer; }
  .card.alert { border-color: #e5534b; box-shadow: 0 0 0 2px rgba(229, 83, 75, 0.35); }
  .card.offline { opacity: 0.6; }
  .thumb { display: block; width: 100%; background: #0b0e13; aspect-ratio: 16 / 9; object-fit: contain; }
  .meta { display: flex; justify-content: space-between; padding: 8px 10px; font-size: 13px; }
  .reason { padding: 0 10px 8px; color: #ff9a9a; font-size: 12px; }
  #zoom { position: fixed; inset: 0; background: rgba(5, 8, 12, 0.96); z-index: 10;
          display: flex; flex-direction: column; }
  #zoom.hidden, .hidden { display: none !important; }
  #zoom header { position: static; }
  #zoom-stage { position: relative; flex: 1; display: flex; align-items: center; justify-content: center;
                overflow: hidden; }
  #zoom-img { max-width: 100%; max-height: 100%; touch-action: none; user-select: none;
              -webkit-user-select: none; }
  #zoom-canvas { position: absolute; left: 0; top: 0; pointer-events: auto;
                 cursor: crosshair; touch-action: none; }
  #zoom-body { position: relative; display: flex; align-items: center; justify-content: center;
               flex: 1; overflow: hidden; }
  #zoom-tools { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; padding: 10px 14px;
                background: #161b22; border-top: 1px solid #263140; }
  #type-text { flex: 1; min-width: 140px; padding: 8px; border-radius: 6px; border: 1px solid #30363d;
               background: #0d1117; color: #e6edf3; font-size: 16px; }
  #zoom-err { color: #ff9a9a; font-size: 12px; min-height: 16px; padding: 0 14px 8px; }
  label.toggle { font-size: 13px; display: flex; align-items: center; gap: 4px; }
</style>
</head>
<body>
<header>
  <h1>pc-control</h1>
  <span id="metrics">连接中…</span>
  <button id="btn-pause">暂停</button>
  <button id="btn-resume">恢复</button>
  <button id="btn-stop" class="danger">停止</button>
  <button id="btn-token">Token</button>
</header>
<main id="cards"></main>

<div id="zoom" class="hidden">
  <header>
    <button id="zoom-close">← 返回</button>
    <h1 id="zoom-title"></h1>
    <label class="toggle"><input type="checkbox" id="som-toggle"> SoM</label>
    <button id="zoom-refresh">手动刷新</button>
    <button id="zoom-resume">验证通过并恢复运行</button>
  </header>
  <div id="zoom-body">
    <img id="zoom-img" alt="window frame">
    <canvas id="zoom-canvas"></canvas>
  </div>
  <div id="zoom-tools">
    <input id="type-text" placeholder="输入验证码 / 文字" autocomplete="off">
    <label class="toggle"><input type="checkbox" id="press-enter"> 回车</label>
    <button id="btn-send">发送</button>
    <button data-key="enter">Enter</button>
    <button data-key="esc">Esc</button>
    <button data-key="backspace">Backspace</button>
  </div>
  <div id="zoom-err"></div>
</div>

<script>
var TOKEN_KEY = "pc_control_token";
var token = (function () {
  var q = new URLSearchParams(location.search).get("token");
  if (q) { try { sessionStorage.setItem(TOKEN_KEY, q); } catch (e) {} return q; }
  try { return sessionStorage.getItem(TOKEN_KEY) || ""; } catch (e) { return ""; }
})();

function askToken() {
  var t = window.prompt("请输入访问 Token", token || "");
  if (t) {
    token = t;
    try { sessionStorage.setItem(TOKEN_KEY, t); } catch (e) {}
    resumePolling();
  }
}

function api(path, options) {
  options = options || {};
  var headers = {};
  if (token) { headers["Authorization"] = "Bearer " + token; }
  if (options.body) { headers["Content-Type"] = "application/json"; }
  return fetch(path, { method: options.method || "GET", headers: headers, body: options.body })
    .then(function (resp) {
      if (resp.status === 401) {
        // Stop the periodic polling so a stale token does not pop the prompt
        // endlessly; only a fresh token (prompt / Token button) resumes it.
        authPaused = true;
        stopPolling();
        askToken();
        throw new Error("unauthorized");
      }
      return resp;
    });
}

function frameUrl(wid, refresh) {
  return "/api/windows/" + encodeURIComponent(wid) + "/frame.jpg?token=" +
    encodeURIComponent(token) + "&som=" + (somOn ? 1 : 0) + "&refresh=" + (refresh ? 1 : 0) +
    "&t=" + Date.now();
}

var authPaused = false;
var dashStatus = null;
var pollTimer = null;
var somOn = false;
var zoomWid = null;
var dragging = false;
var startX = 0, startY = 0;

function startPolling() {
  if (pollTimer !== null) { return; }
  pollTimer = setInterval(refreshStatus, 1500);
}

function stopPolling() {
  if (pollTimer !== null) { clearInterval(pollTimer); pollTimer = null; }
}

function resumePolling() {
  authPaused = false;
  refreshStatus();
  startPolling();
}

function refreshStatus() {
  if (authPaused) { return; }
  api("/api/status").then(function (r) { return r.json(); }).then(function (s) {
    dashStatus = s; renderCards();
  }).catch(function () {});
}

function renderCards() {
  var root = document.getElementById("cards");
  if (!dashStatus) { return; }
  root.innerHTML = "";
  (dashStatus.windows || []).forEach(function (w) {
    var card = document.createElement("div");
    card.className = "card" + (w.state === "PAUSED_VERIFY" ? " alert" : "") +
      (w.state === "OFFLINE" ? " offline" : "");
    var img = document.createElement("img");
    img.className = "thumb";
    if (w.has_frame) { img.src = frameUrl(w.window_id, false); }
    var meta = document.createElement("div");
    meta.className = "meta";
    var name = document.createElement("b"); name.textContent = w.window_id;
    var st = document.createElement("span");
    st.textContent = w.state + (w.last_outcome ? " · " + w.last_outcome : "");
    meta.appendChild(name); meta.appendChild(st);
    card.appendChild(img); card.appendChild(meta);
    if (w.verify_reason) {
      var reason = document.createElement("div");
      reason.className = "reason";
      reason.textContent = "验证提示: " + w.verify_reason;
      card.appendChild(reason);
    }
    card.onclick = function () { openZoom(w.window_id); };
    root.appendChild(card);
  });
  var m = dashStatus.metrics || {};
  document.getElementById("metrics").textContent =
    "cycles=" + (m.cycles || 0) + "  io=" + (m.completed_io_count || 0) +
    "  conflicts=" + (m.io_conflict_count || 0) + "  paused=" + dashStatus.paused;
}

function openZoom(wid) {
  zoomWid = wid;
  document.getElementById("zoom").classList.remove("hidden");
  document.getElementById("zoom-title").textContent = wid;
  document.getElementById("zoom-err").textContent = "";
  var img = document.getElementById("zoom-img");
  img.onload = syncCanvas;
  loadZoomFrame(false);
}

function closeZoom() {
  document.getElementById("zoom").classList.add("hidden");
  zoomWid = null;
}

function loadZoomFrame(refresh) {
  if (!zoomWid) { return; }
  document.getElementById("zoom-img").src = frameUrl(zoomWid, refresh);
}

function syncCanvas() {
  var img = document.getElementById("zoom-img");
  var rect = img.getBoundingClientRect();
  var canvas = document.getElementById("zoom-canvas");
  var body = document.getElementById("zoom-body").getBoundingClientRect();
  canvas.width = rect.width;
  canvas.height = rect.height;
  canvas.style.left = (rect.left - body.left) + "px";
  canvas.style.top = (rect.top - body.top) + "px";
}

function clearCanvas() {
  var canvas = document.getElementById("zoom-canvas");
  var ctx = canvas.getContext("2d");
  ctx.clearRect(0, 0, canvas.width, canvas.height);
}

function drawLine(x1, y1, x2, y2) {
  clearCanvas();
  var canvas = document.getElementById("zoom-canvas");
  var ctx = canvas.getContext("2d");
  ctx.strokeStyle = "#e5534b";
  ctx.lineWidth = 2;
  ctx.beginPath();
  ctx.moveTo(x1, y1);
  ctx.lineTo(x2, y2);
  ctx.stroke();
}

function localPoint(evt) {
  var rect = document.getElementById("zoom-img").getBoundingClientRect();
  return { x: evt.clientX - rect.left, y: evt.clientY - rect.top, w: rect.width, h: rect.height };
}

function onDown(evt) {
  if (!zoomWid) { return; }
  var p = localPoint(evt);
  dragging = true; startX = p.x; startY = p.y;
  syncCanvas();
  drawLine(p.x, p.y, p.x, p.y);
  evt.currentTarget.setPointerCapture(evt.pointerId);
}

function onMove(evt) {
  if (!dragging) { return; }
  var p = localPoint(evt);
  drawLine(startX, startY, p.x, p.y);
}

function onUp(evt) {
  if (!dragging) { return; }
  dragging = false;
  var p = localPoint(evt);
  var dx = p.x - startX, dy = p.y - startY;
  var dist = Math.sqrt(dx * dx + dy * dy);
  clearCanvas();
  var w = p.w || 1, h = p.h || 1;
  if (dist < 10) {
    postAction("click", { nx: Math.round(startX / w * 1000), ny: Math.round(startY / h * 1000) });
  } else {
    postAction("drag", {
      start_nx: Math.round(startX / w * 1000), start_ny: Math.round(startY / h * 1000),
      end_nx: Math.round(p.x / w * 1000), end_ny: Math.round(p.y / h * 1000)
    });
  }
}

function showErr(e) {
  document.getElementById("zoom-err").textContent = String((e && e.message) || e || "");
}

function postAction(sub, payload) {
  if (!zoomWid) { return Promise.resolve(); }
  return api("/api/windows/" + encodeURIComponent(zoomWid) + "/" + sub, {
    method: "POST", body: JSON.stringify(payload || {})
  }).then(function (resp) {
    return resp.json().then(function (json) {
      if (!resp.ok) { throw new Error(json.error || ("HTTP " + resp.status)); }
      return json;
    });
  }).then(function (json) {
    loadZoomFrame(true);
    return json;
  }).catch(function (e) { showErr(e); });
}

function control(action) {
  api("/api/control/" + action, { method: "POST", body: "{}" })
    .then(function () { refreshStatus(); }).catch(showErr);
}

function bind() {
  var canvas = document.getElementById("zoom-canvas");
  canvas.style.touchAction = "none";
  canvas.addEventListener("pointerdown", onDown);
  canvas.addEventListener("pointermove", onMove);
  canvas.addEventListener("pointerup", onUp);
  canvas.addEventListener("pointercancel", function () { dragging = false; clearCanvas(); });

  document.getElementById("zoom-close").onclick = closeZoom;
  document.getElementById("zoom-refresh").onclick = function () { loadZoomFrame(true); };
  document.getElementById("zoom-resume").onclick = function () {
    postAction("resume", {}).then(function () { closeZoom(); refreshStatus(); });
  };
  document.getElementById("som-toggle").onchange = function (e) {
    somOn = e.target.checked; loadZoomFrame(true);
  };
  document.getElementById("btn-send").onclick = function () {
    postAction("type", {
      text: document.getElementById("type-text").value,
      press_enter: document.getElementById("press-enter").checked
    });
  };
  document.getElementById("type-text").addEventListener("keydown", function (e) {
    if (e.key === "Enter") { e.preventDefault(); document.getElementById("btn-send").click(); }
  });
  Array.prototype.forEach.call(document.querySelectorAll("button[data-key]"), function (b) {
    b.onclick = function () { postAction("hotkey", { keys: [b.getAttribute("data-key")] }); };
  });

  document.getElementById("btn-pause").onclick = function () { control("pause"); };
  document.getElementById("btn-resume").onclick = function () { control("resume"); };
  document.getElementById("btn-stop").onclick = function () {
    if (window.confirm("确认停止自动化运行？")) { control("stop"); }
  };
  document.getElementById("btn-token").onclick = askToken;
  window.addEventListener("resize", syncCanvas);
}

bind();
refreshStatus();
startPolling();
</script>
</body>
</html>
"""
