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
import json, os, time, threading, urllib.request, urllib.parse, secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

PORT = int(os.environ.get("PORT", "3000"))  # Render/cloud hosts assign $PORT
HOST = "0.0.0.0"
ROOT = Path(__file__).resolve().parent
PRIVILEGED = {"Captain / IGL", "Coach"}
PEER_TTL = 45          # seconds without a poll = left the room
MAX_EVENTS = 300
MAX_PEERS = 16
MAX_ROOMS = 100
REC_TTL = 1800
KICK_TTL = 600
GLOBAL_RECS = {}       # recId -> {data,dur,ts,room,toks} (survives room emptying)
_join_hits = {}        # ip -> [join timestamps]

lock = threading.Lock()
rooms = {}             # roomCode -> {peers:{}, events:[], seq:int, meta:{}}
next_peer_num = [1]    # monotonically increasing ids p1, p2, ...

# ---------------------------------------------------------------- state
def get_room(code):
    if code not in rooms:
        rooms[code] = {"peers": {}, "events": [], "seq": 0,
                       "meta": {"locked": False, "captainOnly": False,
                                "spectate": False, "priority": True}, "library": [], "music": None, "brief": None, "recs": {}, "kicked": {}}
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

def _norm_name(n):
    return " ".join(str(n or "").strip().lower().split())

def _kick_key_id(pid):
    return "id:" + str(pid)

def _is_kicked(room, name, pid):
    _k = (room or {}).get("kicked") or {}
    _now = time.time()
    for _key in (_norm_name(name), _kick_key_id(pid)):
        _u = _k.get(_key, 0)
        if _u and _now < _u:
            return True
    return False

def _check_tok(peer, tok):
    import hmac as _hmac
    return bool(peer) and bool(tok) and _hmac.compare_digest(str(peer.get("tok") or ""), str(tok or ""))

def _turn_obj():
    _raw = os.environ.get("TURN_URL", "").strip()
    _urls = [_u.strip() for _u in _raw.replace(";", ",").split(",") if _u.strip()]
    if not _urls:
        return {}
    return {"url": (_urls[0] if len(_urls) == 1 else _urls),
            "user": os.environ.get("TURN_USERNAME", "").strip(),
            "pass": os.environ.get("TURN_CREDENTIAL", "").strip()}

def _sweep():
    while True:
        time.sleep(30)
        try:
            with lock:
                _now = time.time()
                for _code in list(rooms.keys()):
                    _r = rooms[_code]
                    prune(_r)
                    _k = _r.get("kicked") or {}
                    for _kk in list(_k.keys()):
                        if _k[_kk] <= _now:
                            _k.pop(_kk, None)
                    if not _r["peers"]:
                        rooms.pop(_code, None)
                for _rid in list(GLOBAL_RECS.keys()):
                    if _now - GLOBAL_RECS[_rid].get("ts", 0) > REC_TTL:
                        GLOBAL_RECS.pop(_rid, None)
                for _ip in list(_join_hits.keys()):
                    _join_hits[_ip] = [_t for _t in _join_hits[_ip] if _now - _t < 60]
                    if not _join_hits[_ip]:
                        _join_hits.pop(_ip, None)
        except Exception:
            pass

threading.Thread(target=_sweep, daemon=True).start()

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
        _tmp = PROFILES_FILE.with_suffix(".json.tmp")
        _tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(_tmp, PROFILES_FILE)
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
# ---- music search proxy (JioSaavn web API -> full-song URLs) ----
_music_cache = {}

def _saavn_decrypt(enc):
    import base64
    try:
        raw = base64.b64decode(enc)
    except Exception:
        return ""
    raw = raw[:len(raw) // 8 * 8]
    if not raw:
        return ""
    out = None
    try:
        from Crypto.Cipher import DES as _DES
        out = _DES.new(b"38346591", _DES.MODE_ECB).decrypt(raw)
    except Exception:
        try:
            import subprocess
            for _args in (["openssl", "enc", "-des-ecb", "-d", "-K", "3338333436353931", "-nopad", "-provider", "legacy", "-provider", "default"],
                          ["openssl", "enc", "-des-ecb", "-d", "-K", "3338333436353931", "-nopad"]):
                _p = subprocess.run(_args, input=raw, capture_output=True, timeout=10)
                if _p.returncode == 0 and _p.stdout:
                    out = _p.stdout
                    break
        except Exception:
            out = None
    if not out:
        return ""
    try:
        _pad = out[-1]
        if 1 <= _pad <= 8:
            out = out[:-_pad]
    except Exception:
        pass
    return out.decode("utf-8", "replace")

def _saavn_search(query):
    out = []
    try:
        import urllib.parse as _up
        _url = ("https://www.jiosaavn.com/api.php?__call=search.getResults&n=12&q="
                + _up.quote(query) + "&_format=json&_marker=0&api_version=4&ctx=web6dot0")
        _req = urllib.request.Request(_url, headers={
            "User-Agent": "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36",
            "Accept": "application/json",
            "Referer": "https://www.jiosaavn.com/"})
        with urllib.request.urlopen(_req, timeout=12) as _r:
            _j = json.loads(_r.read().decode("utf-8", "replace"))
        _results = _j.get("results") or []
    except Exception:
        return out
    for _x in _results[:10]:
        try:
            _mi = _x.get("more_info") or {}
            _enc = _mi.get("encrypted_media_url") or _x.get("encrypted_media_url") or ""
            if not _enc:
                continue
            _u = _saavn_decrypt(_enc)
            if _u.startswith("http"):
                out.append({"title": str(_x.get("title") or "Unknown"),
                            "artist": str(_mi.get("music") or _mi.get("primary_artists") or ""),
                            "url": _u,
                            "dur": _mi.get("duration") or ""})
        except Exception:
            continue
    return out

class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30

    def log_message(self, fmt, *args):
        try:
            _msg = fmt % args
            if '"' in _msg and (' 4' in _msg or ' 5' in _msg):
                print(_msg, flush=True)
        except Exception:
            pass

    # helpers -------------------------------------------------------
    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode()
        _gz = False
        if len(body) > 1024 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            try:
                import gzip as _gzip
                body = _gzip.compress(body)
                _gz = True
            except Exception:
                pass
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if _gz:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(self), microphone=(self), display-capture=(self)")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            if n > 20 * 1024 * 1024:
                self.close_connection = True
                return {}
            _d = json.loads(self.rfile.read(n).decode("utf-8", "replace"))
            return _d if isinstance(_d, dict) else {}
        except Exception:
            return {}

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # HEAD -----------------------------------------------------------
    def do_HEAD(self):
        path = urlparse(self.path).path
        name = "index.html" if path in ("/", "") else path.lstrip("/")
        f = ROOT / name
        if name not in ("index.html", "manifest.webmanifest", "README.md", "THE-ALL-ROUNDERS.apk", "logo.png", "icon-192.png", "icon-512.png", "sunset3.jpg", "warroom.jpg", "cinema.jpg", "rnnoise-sync.js") or not f.exists():
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8" if name.endswith(".html") else "application/octet-stream")
        self.send_header("Content-Length", str(f.stat().st_size))
        self.end_headers()

    # GET ------------------------------------------------------------
    def do_GET(self):
        u = urlparse(self.path)
        path = u.path

        if path == "/api/music/search":
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            query = (q.get("q") or "").strip()[:80]
            if not query:
                return self.send_json({"songs": []})
            _key = query.lower()
            _now = int(time.time())
            _ent = _music_cache.get(_key)
            if _ent and _now - _ent[0] < 600:
                return self.send_json({"songs": _ent[1]})
            _songs = _saavn_search(query)
            if _songs:
                if len(_music_cache) > 60:
                    _music_cache.clear()
                _music_cache[_key] = (_now, _songs)
            return self.send_json({"songs": _songs})

        if path == "/api/turn":
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            code = clean_room(q.get("room", "ALLROUNDERS"))
            _ok = False
            with lock:
                _room = rooms.get(code)
                if _room:
                    prune(_room)
                    _ok = _check_tok(_room["peers"].get(q.get("id", "")), q.get("tok", ""))
            if not _ok:
                return self.send_json({"error": "join first"}, 401)
            return self.send_json(_turn_obj())

        if path == "/api/version":
            build = ""
            try:
                import re as _re
                _txt = (ROOT / "index.html").read_text(encoding="utf-8", errors="replace")[:2000000]
                _m = _re.search(r"__TarBuild\s*=\s*'([^']+)'", _txt)
                if _m:
                    build = _m.group(1)
            except Exception:
                pass
            return self.send_json({"build": build, "app": "THE ALL ROUNDERS"})

        if path == "/api/health":
            with lock:
                n = sum(len(r["peers"]) for r in rooms.values())
            return self.send_json({"ok": True, "app": "THE ALL ROUNDERS",
                                    "rooms": len(rooms), "peers": n})

        if path == "/api/recfile":
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            code = clean_room(q.get("room", "ALLROUNDERS"))
            rid = q.get("id", "")
            pid = q.get("pid", "")
            tok = q.get("tok", "")
            with lock:
                rec = GLOBAL_RECS.get(rid)
                fresh = bool(rec) and int(time.time()) - rec.get("ts", 0) <= REC_TTL
                data = rec["data"] if fresh else b""
                _ok = False
                if fresh:
                    _snap = rec.get("toks") or {}
                    if _snap.get(pid) and _check_tok({"tok": _snap.get(pid)}, tok):
                        _ok = True
                    _room = rooms.get(code)
                    if _room:
                        prune(_room)
                        for _pp in _room["peers"].values():
                            if _check_tok(_pp, tok):
                                _ok = True
                                break
            if not fresh:
                return self.send_json({"error": "recording expired ya nahi mili"}, 404)
            if not _ok:
                return self.send_json({"error": "bad token"}, 401)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(data)
            except Exception:
                pass
            return

        if path == "/api/poll":
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            code = clean_room(q.get("room", "ALLROUNDERS"))
            pid = q.get("id", "")
            try:
                since = int(q.get("since", "0"))
            except ValueError:
                since = 0
            tok = q.get("tok", "")
            with lock:
                room = get_room(code)
                prune(room)
                _peer = room["peers"].get(pid) if pid else None
                _bad = bool(pid) and _peer is not None and not _check_tok(_peer, tok)
                _kicked = _is_kicked(room, "", pid) if pid else False
                gone = pid not in room["peers"] if pid else True
                if not gone and not _bad:
                    room["peers"][pid]["seen"] = time.time()
                events = []
                for e in room["events"]:
                    if e["seq"] <= since:
                        continue
                    if e.get("type") == "signal":
                        _to = e.get("to")
                        if _to not in (None, "all", pid) and e.get("from") != pid:
                            continue
                    events.append(e)
                _pdata = {"events": events, "peers": peer_list(room), "meta": dict(room["meta"]),
                          "gone": gone, "seq": room["seq"], "kicked": bool(_kicked)}
                if not room["peers"]:
                    rooms.pop(code, None)
            if _bad:
                return self.send_json({"error": "bad token"}, 401)
            return self.send_json(_pdata)

        # static files
        name = "index.html" if path in ("/", "") else path.lstrip("/")
        if name not in ("index.html", "manifest.webmanifest", "README.md", "THE-ALL-ROUNDERS.apk", "logo.png", "icon-192.png", "icon-512.png", "sunset3.jpg", "warroom.jpg", "cinema.jpg", "rnnoise-sync.js"):
            return self.send_json({"error": "not found"}, 404)
        f = ROOT / name
        if not f.exists():
            return self.send_json({"error": "missing file"}, 404)
        data = f.read_bytes()
        ctype = ("text/html; charset=utf-8" if name.endswith(".html")
                 else "application/manifest+json" if name.endswith("webmanifest")
                 else "text/javascript; charset=utf-8" if name.endswith(".js")
                 else "image/png" if name.endswith(".png")
                 else "image/jpeg" if name.endswith(".jpg")
                 else "application/vnd.android.package-archive" if name.endswith(".apk")
                 else "text/plain; charset=utf-8")
        _gz = False
        if "gzip" in (self.headers.get("Accept-Encoding") or "") and name.endswith((".html", ".js", ".webmanifest")) and len(data) > 1024:
            try:
                import gzip as _g
                data = _g.compress(data)
                _gz = True
            except Exception:
                pass
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        if _gz:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(self), microphone=(self), display-capture=(self)")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        self.send_header("Content-Length", str(len(data)))
        if name.endswith((".png", ".js")):
            self.send_header("Cache-Control", "public, max-age=86400")
        elif name.endswith(".webmanifest"):
            self.send_header("Cache-Control", "public, max-age=3600")
        else:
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
            if role not in ALLOWED_ROLES:
                role = "Member"
            if role in PRIVILEGED:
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
            _ip = self.client_address[0] if self.client_address else "?"
            _nowj = time.time()
            _hits = [_t for _t in _join_hits.get(_ip, []) if _nowj - _t < 60]
            if len(_hits) >= 30:
                return self.send_json({"error": "too many joins — thoda ruko"}, 429)
            _hits.append(_nowj)
            _join_hits[_ip] = _hits
            if code not in rooms and len(rooms) >= MAX_ROOMS:
                return self.send_json({"error": "server busy hai — thoda baad try karo"}, 429)
            _jresp = None
            _jcode = 200
            with lock:
                room = get_room(code)
                prune(room)
                if room["meta"]["locked"] and role not in PRIVILEGED and room["peers"]:
                    _jresp = {"error": "🔒 Room is locked by the Captain/IGL. Ask for an unlock or a fresh invite link."}
                    _jcode = 403
                elif _is_kicked(room, name, ""):
                    _jresp = {"error": "🚫 Aapko is room se kick kiya gaya tha — 10 minute baad try karo.", "kicked": True}
                    _jcode = 403
                elif len(room["peers"]) >= MAX_PEERS:
                    _jresp = {"error": "Room full hai (max %d players) — captain se pucho." % MAX_PEERS}
                    _jcode = 403
                else:
                    pid = "p%d" % next_peer_num[0]
                    next_peer_num[0] += 1
                    room["peers"][pid] = {"id": pid, "name": name, "role": role, "seen": time.time(), "tok": secrets.token_urlsafe(24)}
                    emit(room, {"type": "peer-joined", "peer": {"id": pid, "name": name, "role": role}})
                    _mus = None
                    _m = room.get("music")
                    if _m:
                        if _m.get("act") == "play":
                            _mus = {"act": "play", "kind": _m.get("kind"), "ref": _m.get("ref"),
                                    "title": _m.get("title"), "artist": _m.get("artist"), "by": _m.get("by"),
                                    "pos": round(float(_m.get("pos") or 0) + (time.time() - float(_m.get("ts") or time.time())), 2)}
                        elif _m.get("act") == "pause":
                            _mus = {"act": "cue", "kind": _m.get("kind"), "ref": _m.get("ref"),
                                    "title": _m.get("title"), "artist": _m.get("artist"), "by": _m.get("by"),
                                    "pos": float(_m.get("pos") or 0)}
                    _jresp = {"id": pid, "room": code, "peers": peer_list(room),
                              "meta": dict(room["meta"]), "seq": room["seq"], "music": _mus,
                              "brief": (dict(room["brief"]) if isinstance(room.get("brief"), dict) else room.get("brief")),
                              "captainRejected": captain_rejected, "role": role,
                              "tok": room["peers"][pid]["tok"], "turn": _turn_obj()}
            return self.send_json(_jresp if _jresp is not None else {"error": "join failed"}, _jcode)

        if path == "/api/signal":
            frm, to = body.get("from"), body.get("to")
            payload = body.get("payload") or {}
            with lock:
                room = get_room(code)
                prune(room)
                if frm not in room["peers"]:
                    return self.send_json({"error": "not in room"}, 400)
                if not _check_tok(room["peers"].get(frm), body.get("tok", "")):
                    return self.send_json({"error": "bad token"}, 401)
                try:
                    if len(json.dumps(payload)) > 65536:
                        return self.send_json({"error": "signal too big"}, 413)
                except Exception:
                    pass
                if to != "all" and to not in room["peers"]:
                    return self.send_json({"error": "peer gone"}, 400)
                if isinstance(payload, dict) and payload.get("kind") == "music":
                    _d = payload.get("data") or {}
                    _act = str(_d.get("act") or "")
                    try:
                        if _act == "play":
                            room["music"] = {"act": "play", "kind": str(_d.get("kind") or "link")[:16],
                                             "ref": str(_d.get("ref") or "")[:700], "title": str(_d.get("title") or "")[:120],
                                             "artist": str(_d.get("artist") or "")[:80], "by": str(_d.get("by") or "")[:40],
                                             "pos": float(_d.get("pos") or 0), "ts": time.time()}
                        elif _act == "resume" and room.get("music"):
                            room["music"]["act"] = "play"
                            room["music"]["pos"] = float(_d.get("pos") or room["music"].get("pos") or 0)
                            room["music"]["ts"] = time.time()
                        elif _act == "pause" and room.get("music"):
                            room["music"]["act"] = "pause"
                            room["music"]["pos"] = float(_d.get("pos") or 0)
                        elif _act == "seek" and room.get("music"):
                            room["music"]["pos"] = float(_d.get("pos") or 0)
                            room["music"]["ts"] = time.time()
                        elif _act == "stop":
                            room["music"] = None
                    except Exception:
                        pass
                if isinstance(payload, dict) and payload.get("kind") == "brief" and (room["peers"].get(frm) or {}).get("role") in PRIVILEGED:
                    _d = payload.get("data") or {}
                    if _d.get("act") == "pointers":
                        try:
                            _items = [str(x)[:300] for x in (_d.get("items") or [])][:40]
                            if _items:
                                room["brief"] = {"items": _items, "title": str(_d.get("title") or "Meeting Pointers")[:80], "ts": _d.get("ts") or int(time.time() * 1000)}
                        except Exception:
                            pass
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
                if not _check_tok(p, body.get("tok", "")):
                    return self.send_json({"error": "bad token"}, 401)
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
                if not p or not _check_tok(p, body.get("tok", "")):
                    return self.send_json({"error": "bad token"}, 401)
                if p["role"] not in PRIVILEGED:
                    return self.send_json({"error": "Only Captain/IGL or Coach can change room controls."}, 403)
                if action == "kick":
                    target = str(raw_value or "")
                    if target in room["peers"] and target != frm:
                        _kp = room["peers"].pop(target)
                        _ck = room.setdefault("kicked", {})
                        _ck[_norm_name(_kp.get("name"))] = time.time() + KICK_TTL
                        _ck[_kick_key_id(target)] = time.time() + KICK_TTL
                        emit(room, {"type": "control", "action": "kick", "value": {"id": target}, "by": p["name"]})
                    return self.send_json({"ok": True})
                if action == "clearChat":
                    room["events"] = [e for e in room["events"] if e.get("type") != "chat"]
                    emit(room, {"type": "control", "action": "chatCleared", "value": True, "by": p["name"]})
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
                _cmeta = dict(room["meta"])
            return self.send_json({"ok": True, "meta": _cmeta})

        if path == "/api/recupload":
            import base64 as _b64
            rid = str(body.get("id") or "")[:48]
            try:
                dur = int(body.get("dur") or 0)
            except Exception:
                dur = 0
            _rresp = None
            _rcode = 200
            with lock:
                room = get_room(code)
                p = room["peers"].get(body.get("from"))
                if not p or not _check_tok(p, body.get("tok", "")):
                    _rresp = {"error": "bad token / join first"}
                    _rcode = 401
                elif p["role"] not in PRIVILEGED:
                    _rresp = {"error": "sirf captain recording bhej sakta hai"}
                    _rcode = 403
                elif not rid:
                    _rresp = {"error": "id missing"}
                    _rcode = 400
            if _rresp is not None:
                return self.send_json(_rresp, _rcode)
            _b64s = str(body.get("data") or "")
            if len(_b64s) > 17 * 1024 * 1024:
                return self.send_json({"error": "recording bahut badi hai"}, 413)
            try:
                raw = _b64.b64decode(_b64s)
            except Exception:
                return self.send_json({"error": "bad data"}, 400)
            if not raw:
                return self.send_json({"error": "empty recording"}, 400)
            if len(raw) > 12 * 1024 * 1024:
                return self.send_json({"error": "recording bahut badi hai"}, 413)
            _gone = False
            with lock:
                room = get_room(code)
                if body.get("from") not in room["peers"]:
                    _gone = True
                else:
                    GLOBAL_RECS[rid] = {"data": raw, "dur": dur, "ts": int(time.time()), "room": code,
                                        "toks": {_pid: _pp.get("tok", "") for _pid, _pp in room["peers"].items()}}
                    while len(GLOBAL_RECS) > 6:
                        GLOBAL_RECS.pop(next(iter(GLOBAL_RECS)), None)
                    _old = room.get("recs") or {}
                    for _k in list(_old.keys()):
                        _old.pop(_k, None)
                    emit(room, {"type": "signal", "from": body.get("from"), "to": "all",
                                "payload": {"kind": "recReady", "data": {"id": rid, "dur": dur, "size": len(raw)}}})
            if _gone:
                return self.send_json({"error": "session gaya — dobara join karke recording bhejo"}, 401)
            return self.send_json({"ok": True, "size": len(raw)})


            id_token = body.get("idToken") or ""
            want_role = str(body.get("role") or "Support")
            try:
                info = google_verify(id_token)
            except Exception as e:
                return self.send_json({"error": "Google login verify failed: " + str(e)}, 401)
            sub = info["sub"]
            _safe_role = want_role if want_role in ALLOWED_ROLES else "Support"
            _ce0 = os.environ.get("CAPTAIN_EMAIL", "").strip().lower()
            if _safe_role in PRIVILEGED and not (_ce0 and str(info.get("email") or "").strip().lower() == _ce0):
                _safe_role = "Member"
            with lock:
                profiles = load_profiles()
                prof = profiles.get(sub)
                if not prof:
                    prof = {"sub": sub, "email": info.get("email", ""),
                            "name": info.get("name", "Player"),
                            "picture": info.get("picture", ""),
                            "role": _safe_role}
                if prof.get("role") in PRIVILEGED and not (_ce0 and str(prof.get("email") or "").strip().lower() == _ce0):
                    prof["role"] = "Member"
                # Google is authoritative for name/photo; role stays as saved
                prof["email"] = info.get("email", prof.get("email", ""))
                prof["name"] = info.get("name", prof.get("name", "Player"))
                prof["picture"] = info.get("picture", prof.get("picture", ""))
                profiles[sub] = prof
                save_profiles(profiles)
            _cap_env = os.environ.get("CAPTAIN_EMAIL", "").strip().lower()
            is_cap = bool(_cap_env) and str(info.get("email", "")).strip().lower() == _cap_env
            return self.send_json({"ok": True, "profile": prof, "isCaptain": is_cap})

        if path == "/api/library":
            act = body.get("action")
            frm = body.get("from")
            _cap_ok = False
            if act == "del" and body.get("idToken"):
                _ce = os.environ.get("CAPTAIN_EMAIL", "").strip().lower()
                if _ce:
                    try:
                        _info = google_verify(str(body.get("idToken")))
                        _cap_ok = str(_info.get("email", "")).strip().lower() == _ce
                    except Exception:
                        _cap_ok = False
            with lock:
                room = get_room(code)
                prune(room)
                if frm not in room["peers"]:
                    return self.send_json({"error": "not in room"}, 400)
                if not _check_tok(room["peers"].get(frm), body.get("tok", "")):
                    return self.send_json({"error": "bad token"}, 401)
                lib = room.setdefault("library", [])
                if act == "list":
                    return self.send_json({"ok": True, "library": lib})
                if act == "add":
                    e = body.get("entry") or {}
                    title = str(e.get("title") or "")[:120].strip()
                    kind = str(e.get("kind") or "link")[:16]
                    ref = str(e.get("ref") or "")[:700].strip()
                    if not title or not ref or kind not in ("saavn", "youtube", "link"):
                        return self.send_json({"error": "bad entry"}, 400)
                    if any(x.get("kind") == kind and x.get("ref") == ref for x in lib):
                        return self.send_json({"ok": True, "library": lib, "dup": True})
                    lib.append({"eid": "s" + str(int(time.time() * 1000))[-9:], "title": title,
                                "artist": str(e.get("artist") or "")[:80], "kind": kind, "ref": ref,
                                "by": room["peers"][frm]["name"], "ts": int(time.time())})
                    if len(lib) > 300:
                        del lib[0:len(lib) - 300]
                    return self.send_json({"ok": True, "library": lib})
                if act == "del":
                    if not _cap_ok:
                        return self.send_json({"error": "captain only"}, 403)
                    room["library"] = [x for x in lib if x.get("eid") != str(body.get("eid") or "")]
                    return self.send_json({"ok": True, "library": room["library"]})
                return self.send_json({"error": "bad action"}, 400)

        if path == "/api/leave":
            pid = body.get("id")
            with lock:
                room = get_room(code)
                _vp = room["peers"].get(pid)
                p = room["peers"].pop(pid, None) if _check_tok(_vp, body.get("tok", "")) else None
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
