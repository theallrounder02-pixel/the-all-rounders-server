#!/usr/bin/env python3
"""
THE ALL ROUNDERS — Free Fire Team Voice | REAL multiplayer server
==================================================================
One file. Python 3 stdlib only (nothing to install).

Run:   python3 server.py            (listens on 0.0.0.0:3000)
Then teammates open:  http://<your-ip>:3000/?room=ALLROUNDERS
(on the same Wi-Fi / phone hotspot), or the HTTPS preview/tunnel link
from anywhere — browsers need HTTPS (or localhost) for mic permission.

What this server does:
  * Serves the app (index.html)
  * Signaling for REAL WebRTC voice/video/screen-share between devices
    (join / leave / offers / answers / ICE candidates / presence)
  * Team chat + tournament controls (lock room, captain-only talk,
    spectator mode) enforced server-side. Only Captain/IGL/Coach can
    change room controls; a locked room rejects new joins.
Media itself flows directly between the players' browsers (WebRTC),
so voice latency = pure internet path (typically 30–80 ms).

Endpoints (JSON):
  GET  /api/health
  POST /api/join      {room, name, role}            -> {id, room, peers, meta, seq}
  GET  /api/poll?room=&id=&since=                   -> {events, peers, meta, gone}
  POST /api/signal    {room, from, to, payload}     (to = peer id, or "all")
  POST /api/chat      {room, from, text, chan}
  POST /api/control   {room, from, action, value}   (privileged roles only)
  POST /api/leave     {room, id}
"""
import json, os, time, threading, urllib.request, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

PORT = int(os.environ.get("PORT", "3000"))  # Render/cloud hosts assign $PORT
HOST = "0.0.0.0"
ROOT = Path(__file__).resolve().parent
PRIVILEGED = {"Captain / IGL", "Coach"}
PEER_TTL = 18          # seconds without a poll = left the room
MAX_EVENTS = 300

lock = threading.Lock()
rooms = {}             # roomCode -> {peers:{}, events:[], seq:int, meta:{}}
next_peer_num = [1]    # monotonically increasing ids p1, p2, ...

# ---------------------------------------------------------------- state
def get_room(code):
    if code not in rooms:
        rooms[code] = {"peers": {}, "events": [], "seq": 0,
                       "meta": {"locked": False, "captainOnly": False,
                                "spectate": False, "priority": True}}
    return rooms[code]

def emit(room, ev):
    room["seq"] += 1
    ev["seq"] = room["seq"]
    ev["ts"] = int(time.time() * 1000)
    room["events"].append(ev)
    if len(room["events"]) > MAX_EVENTS:
        room["events"] = room["events"][-MAX_EVENTS:]
    return ev

def prune(room):
    now = time.time()
    dead = [pid for pid, p in room["peers"].items() if now - p["seen"] > PEER_TTL]
    for pid in dead:
        p = room["peers"].pop(pid)
        emit(room, {"type": "peer-left", "id": pid, "name": p["name"]})

def peer_list(room):
    return [{"id": p["id"], "name": p["name"], "role": p["role"]} for p in room["peers"].values()]

def clean_room(code):
    return "".join(ch for ch in (code or "ALLROUNDERS").upper() if ch.isalnum() or ch in "-_")[:24] or "ALLROUNDERS"

# ---- Google login profiles (set GOOGLE_CLIENT_ID env on Render) ----
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "288879355287-mcggge1g9h5mlk1v3hneujc6i43pd7uj.apps.googleusercontent.com")  # baked fallback; env var can override
PROFILES_FILE = ROOT / "profiles.json"
ALLOWED_ROLES = {"Captain / IGL", "Rusher", "Sniper", "Support", "Coach", "Spectator", "Member"}

def load_profiles():
    try:
        data = json.loads(PROFILES_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def save_profiles(data):
    try:
        PROFILES_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        pass

def google_verify(id_token):
    """Verify a Google ID token with Google's tokeninfo endpoint."""
    if not id_token:
        raise ValueError("missing token")
    url = "https://oauth2.googleapis.com/tokeninfo?id_token=" + urllib.parse.quote(id_token)
    with urllib.request.urlopen(url, timeout=12) as r:
        info = json.loads(r.read().decode("utf-8"))
    if "email" not in info or "sub" not in info:
        raise ValueError("invalid token")
    if GOOGLE_CLIENT_ID and info.get("aud") != GOOGLE_CLIENT_ID:
        raise ValueError("audience mismatch")
    return info

# ---------------------------------------------------------------- handler
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # helpers -------------------------------------------------------
    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8", "replace"))
        except Exception:
            return {}

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # GET ------------------------------------------------------------
    def do_GET(self):
        u = urlparse(self.path)
        path = u.path

        if path == "/api/health":
            with lock:
                n = sum(len(r["peers"]) for r in rooms.values())
            return self.send_json({"ok": True, "app": "THE ALL ROUNDERS",
                                    "rooms": len(rooms), "peers": n})

        if path == "/api/poll":
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            code = clean_room(q.get("room", "ALLROUNDERS"))
            pid = q.get("id", "")
            try:
                since = int(q.get("since", "0"))
            except ValueError:
                since = 0
            with lock:
                room = get_room(code)
                prune(room)
                gone = pid not in room["peers"] if pid else True
                if not gone:
                    room["peers"][pid]["seen"] = time.time()
                events = [e for e in room["events"] if e["seq"] > since]
                if not room["peers"]:
                    rooms.pop(code, None)
                return self.send_json({"events": events, "peers": peer_list(room),
                                        "meta": room["meta"], "gone": gone,
                                        "seq": room["seq"]})

        # static files
        name = "index.html" if path in ("/", "") else path.lstrip("/")
        if name not in ("index.html", "manifest.webmanifest", "README.md", "THE-ALL-ROUNDERS.apk", "logo.png"):
            return self.send_json({"error": "not found"}, 404)
        f = ROOT / name
        if not f.exists():
            return self.send_json({"error": "missing file"}, 404)
        data = f.read_bytes()
        ctype = ("text/html; charset=utf-8" if name.endswith(".html")
                 else "application/manifest+json" if name.endswith("webmanifest")
                 else "image/png" if name.endswith(".png")
                 else "application/vnd.android.package-archive" if name.endswith(".apk")
                 else "text/plain; charset=utf-8")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    # POST ------------------------------------------------------------
    def do_POST(self):
        path = urlparse(self.path).path
        body = self.read_json()
        code = clean_room(body.get("room", "ALLROUNDERS"))

        if path == "/api/join":
            name = str(body.get("name") or "Player").strip()[:32] or "Player"
            role = str(body.get("role") or "Player").strip()[:32]
            captain_rejected = ""
            if role == "Captain / IGL":
                captain_email = os.environ.get("CAPTAIN_EMAIL", "").strip().lower()
                ok_cap = False
                if captain_email:
                    try:
                        _info = google_verify(str(body.get("idToken") or ""))
                        ok_cap = (str(_info.get("email") or "").strip().lower() == captain_email)
                    except Exception:
                        ok_cap = False
                if not ok_cap:
                    role = "Member"
                    captain_rejected = "not_configured" if not captain_email else "not_captain"
            with lock:
                room = get_room(code)
                prune(room)
                if room["meta"]["locked"] and role not in PRIVILEGED and room["peers"]:
                    return self.send_json({"error": "🔒 Room is locked by the Captain/IGL. Ask for an unlock or a fresh invite link."}, 403)
                pid = "p%d" % next_peer_num[0]
                next_peer_num[0] += 1
                room["peers"][pid] = {"id": pid, "name": name, "role": role, "seen": time.time()}
                emit(room, {"type": "peer-joined", "peer": {"id": pid, "name": name, "role": role}})
                return self.send_json({"id": pid, "room": code, "peers": peer_list(room),
                                        "meta": room["meta"], "seq": room["seq"],
                                        "captainRejected": captain_rejected})

        if path == "/api/signal":
            frm, to = body.get("from"), body.get("to")
            payload = body.get("payload") or {}
            with lock:
                room = get_room(code)
                prune(room)
                if frm not in room["peers"]:
                    return self.send_json({"error": "not in room"}, 400)
                if to != "all" and to not in room["peers"]:
                    return self.send_json({"error": "peer gone"}, 400)
                emit(room, {"type": "signal", "from": frm, "to": to, "payload": payload})
            return self.send_json({"ok": True})

        if path == "/api/chat":
            frm = body.get("from")
            text = str(body.get("text") or "").strip()[:500]
            chan = str(body.get("chan") or "general")[:32]
            with lock:
                room = get_room(code)
                prune(room)
                p = room["peers"].get(frm)
                if not p or not text:
                    return self.send_json({"error": "join first / empty message"}, 400)
                emit(room, {"type": "chat", "from": frm, "name": p["name"],
                            "role": p["role"], "text": text, "chan": chan})
            return self.send_json({"ok": True})

        if path == "/api/control":
            frm = body.get("from")
            action = body.get("action")
            raw_value = body.get("value")
            with lock:
                room = get_room(code)
                p = room["peers"].get(frm)
                if not p or p["role"] not in PRIVILEGED:
                    return self.send_json({"error": "Only Captain/IGL or Coach can change room controls."}, 403)
                if action == "kick":
                    target = str(raw_value or "")
                    if target in room["peers"] and target != frm:
                        room["peers"].pop(target)
                        emit(room, {"type": "control", "action": "kick", "value": {"id": target}, "by": p["name"]})
                    return self.send_json({"ok": True})
                if action == "forceMute":
                    v = raw_value if isinstance(raw_value, dict) else {}
                    emit(room, {"type": "control", "action": "forceMute",
                                "value": {"id": str(v.get("id", "")), "muted": bool(v.get("muted"))}, "by": p["name"]})
                    return self.send_json({"ok": True})
                value = bool(raw_value)
                if action in room["meta"]:
                    room["meta"][action] = value
                emit(room, {"type": "control", "action": action, "value": value, "by": p["name"]})
            return self.send_json({"ok": True, "meta": room["meta"]})

        if path == "/api/google-login":
            id_token = body.get("idToken") or ""
            want_role = str(body.get("role") or "Support")
            try:
                info = google_verify(id_token)
            except Exception as e:
                return self.send_json({"error": "Google login verify failed: " + str(e)}, 401)
            sub = info["sub"]
            with lock:
                profiles = load_profiles()
                prof = profiles.get(sub)
                if not prof:
                    prof = {"sub": sub, "email": info.get("email", ""),
                            "name": info.get("name", "Player"),
                            "picture": info.get("picture", ""),
                            "role": want_role if want_role in ALLOWED_ROLES else "Support"}
                # Google is authoritative for name/photo; role stays as saved
                prof["email"] = info.get("email", prof.get("email", ""))
                prof["name"] = info.get("name", prof.get("name", "Player"))
                prof["picture"] = info.get("picture", prof.get("picture", ""))
                profiles[sub] = prof
                save_profiles(profiles)
            _cap_env = os.environ.get("CAPTAIN_EMAIL", "").strip().lower()
            is_cap = bool(_cap_env) and str(info.get("email", "")).strip().lower() == _cap_env
            return self.send_json({"ok": True, "profile": prof, "isCaptain": is_cap})

        if path == "/api/leave":
            pid = body.get("id")
            with lock:
                room = get_room(code)
                p = room["peers"].pop(pid, None)
                if p:
                    emit(room, {"type": "peer-left", "id": pid, "name": p["name"]})
                if not room["peers"]:
                    rooms.pop(code, None)
            return self.send_json({"ok": True})

        return self.send_json({"error": "unknown endpoint"}, 404)


if __name__ == "__main__":
    srv = ThreadingHTTPServer((HOST, PORT), H)
    print("=" * 58)
    print("  THE ALL ROUNDERS — Free Fire Team Voice (REAL server)")
    print(f"  Listening on http://0.0.0.0:{PORT}")
    print("  Teammates on your Wi-Fi/hotspot:  http://<your-PC-IP>:3000/?room=ALLROUNDERS")
    print("  (mic needs HTTPS or localhost — see README if a phone blocks it)")
    print("=" * 58, flush=True)
    srv.serve_forever()
