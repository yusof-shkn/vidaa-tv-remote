#!/usr/bin/env python3
"""tv: control the Hisense VIDAA TV over its local MQTT/TLS remote protocol.

The daemon (`tv daemon`, run by systemd as tvremote.service) keeps one paired
connection open, follows the TV when its IP changes and refreshes the login
token. Every other command talks to the daemon over a Unix socket, so key
presses are instant.

Protocol notes come from github.com/tombabolewski/vidaa-control and
github.com/Empi9245/Sidee (tested on the same firmware, V0000.09.60A.Q0707).
State (TV address, pairing tokens) and the client certificates live in
$TVREMOTE_HOME, by default ~/.local/share/tvremote.
"""
import argparse
import hashlib
import json
import os
import re
import socket
import socketserver
import ssl
import subprocess
import sys
import threading
import time

HOME = os.environ.get("TVREMOTE_HOME") or os.path.expanduser("~/.local/share/tvremote")  # state, certs, venv
STATE_FILE = os.path.join(HOME, "state.json")
CERT = os.path.join(HOME, "certs", "vidaa_client.pem")
KEYFILE = os.path.join(HOME, "certs", "vidaa_client.key")
SOCK = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "tvremote.sock")
PORT = 36669

PATTERN = "38D65DC30F45109A369A86FCE866A85B"
SUFFIX = "h!i@s#$v%i^d&a*a"
XOR = 0x56981477_2B03A968

KEYS = {
    "up": "KEY_UP", "down": "KEY_DOWN", "left": "KEY_LEFT", "right": "KEY_RIGHT",
    "ok": "KEY_OK", "enter": "KEY_OK", "back": "KEY_RETURNS", "home": "KEY_HOME",
    "menu": "KEY_MENU", "settings": "KEY_MENU", "exit": "KEY_EXIT", "info": "KEY_INFO",
    "power": "KEY_POWER", "mute": "KEY_MUTE", "volup": "KEY_VOLUMEUP", "voldown": "KEY_VOLUMEDOWN",
    "chup": "KEY_CHANNELUP", "chdown": "KEY_CHANNELDOWN", "play": "KEY_PLAY", "pause": "KEY_PAUSE",
    "stop": "KEY_STOP", "ff": "KEY_FORWARDS", "rew": "KEY_BACK", "subtitle": "KEY_SUBTITLE",
    "red": "KEY_RED", "green": "KEY_GREEN", "yellow": "KEY_YELLOW", "blue": "KEY_BLUE",
    **{str(i): f"KEY_{i}" for i in range(10)},
}

# What the daemon listens to. The TV refuses wildcards and silently drops
# subscriptions made before pairing, so these are exact topics.
REPLY_TOPICS = [
    "/remoteapp/mobile/{c}/ui_service/data/" + x for x in (
        "authentication", "authenticationcode", "authenticationcodeclose", "tokenissuance",
        "sourcelist", "applist", "capability")
] + [
    "/remoteapp/mobile/{c}/platform_service/data/" + x for x in (
        "tokenissuance", "gettvinfo", "getdeviceinfo", "getchannellistinfo", "channellist",
        "picturesetting")
] + [
    "/remoteapp/mobile/broadcast/ui_service/state",
    "/remoteapp/mobile/broadcast/platform_service/actions/volumechange",
    "/remoteapp/mobile/broadcast/platform_service/actions/tvsleep",
    "/remoteapp/mobile/broadcast/platform_service/data/picturesetting",
]


def md5(s):
    return hashlib.md5(s.encode()).hexdigest().upper()


def load_state():
    with open(STATE_FILE) as f:
        return json.load(f)


def save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE_FILE)


def client_id(uuid):
    return f"{uuid}$his${md5(f'{PATTERN}${uuid}')[:6]}_vidaacommon_001"


def login(uuid, token=None):
    """(client_id, username, password). Without a token: first-contact login."""
    ts = int(time.time())
    user = f"his${ts ^ XOR}"
    if token:
        return client_id(uuid), user, token
    value = f"his{sum(int(d) for d in str(ts)) % 10}{SUFFIX}"
    return client_id(uuid), user, md5(f"{ts}${md5(value)[:6]}")


def mqtt_client(uuid, token=None):
    import paho.mqtt.client as mqtt
    cid, user, pw = login(uuid, token)
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cid, protocol=mqtt.MQTTv311)
    c.username_pw_set(user, pw)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # the TV's certificate is self-signed
    ctx.load_cert_chain(CERT, KEYFILE)
    c.tls_set_context(ctx)
    return c, cid


def connect(host, uuid, token=None, wait=8):
    """Connect and wait for the broker's answer. Returns (client, cid, rc_text)."""
    c, cid = mqtt_client(uuid, token)
    res = {}
    c.on_connect = lambda cl, ud, fl, rc, pr: res.setdefault("rc", rc)
    c.connect(host, PORT, keepalive=30)
    c.loop_start()
    end = time.time() + wait
    while "rc" not in res and time.time() < end:
        time.sleep(0.05)
    rc = res.get("rc")
    text = "timeout" if rc is None else str(rc)
    if text != "Success":
        c.loop_stop()
        c.disconnect()
    return c, cid, text


def find_tv(mac, subnet_hint):
    """The TV's IP from its MAC, after waking the ARP table with a ping sweep."""
    base = ".".join(subnet_hint.split(".")[:3])
    procs = [subprocess.Popen(["ping", "-c1", "-W1", f"{base}.{i}"], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) for i in range(1, 255)]
    for p in procs:
        p.wait()
    out = subprocess.run(["ip", "neigh"], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if mac.lower() in line.lower():
            return line.split()[0]
    return None


def wake_on_lan(mac):
    pkt = bytes.fromhex("ff" * 6 + mac.replace(":", "") * 16)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    for port in (7, 9):
        s.sendto(pkt, ("255.255.255.255", port))
    s.close()


# ---------------------------------------------------------------- daemon ---

class Daemon:
    def __init__(self):
        self.st = load_state()
        self.client = None
        self.cid = None
        self.connected = False
        self.cv = threading.Condition()
        self.msgs = []  # (seq, topic, payload)
        self.seq = 0
        self.state = {}
        self.volume = None
        self.note = "starting"

    def log(self, msg):
        print(time.strftime("%H:%M:%S"), msg, flush=True)
        self.note = msg

    # incoming
    def on_message(self, c, u, m):
        payload = m.payload.decode(errors="replace")
        with self.cv:
            self.seq += 1
            self.msgs.append((self.seq, m.topic, payload))
            del self.msgs[:-300]
            try:
                data = json.loads(payload) if payload.strip() else None
            except ValueError:
                data = None
            if m.topic.endswith("ui_service/state") and isinstance(data, dict):
                self.state = data
            elif m.topic.endswith("volumechange") and isinstance(data, dict):
                if data.get("volume_type") == 0:
                    self.volume = data.get("volume_value")
            elif m.topic.endswith("tokenissuance") and isinstance(data, dict) and data.get("accesstoken"):
                self.take_tokens(data)
            self.cv.notify_all()

    def on_disconnect(self, *a):
        with self.cv:
            self.connected = False
            self.cv.notify_all()

    def take_tokens(self, tok):
        now = time.time()
        self.st["access"] = tok["accesstoken"]
        self.st["refresh"] = tok.get("refreshtoken", self.st.get("refresh"))
        self.st["access_exp"] = now + float(tok.get("accesstoken_duration_day", 2)) * 86400
        self.st["refresh_exp"] = now + float(tok.get("refreshtoken_duration_day", 30)) * 86400
        save_state(self.st)
        self.log("login token renewed")

    def topic(self, t):
        return t.replace("{client}", self.cid).replace("{c}", self.cid)

    # connection
    def try_connect(self):
        st = self.st
        token = st["access"]
        expired = time.time() > st.get("access_exp", 0)
        if expired:
            token = st.get("refresh")  # the TV accepts the refresh token as a password too
        c, cid, rc = connect(st["host"], st["uuid"], token)
        if rc != "Success":
            return rc
        self.client, self.cid = c, cid
        c.on_message = self.on_message
        c.on_disconnect = self.on_disconnect
        c.reconnect_delay_set(1, 5)
        for t in REPLY_TOPICS:
            c.subscribe(self.topic(t))
        self.connected = True
        self.log(f"connected to TV at {st['host']}")
        if expired or time.time() > st.get("access_exp", 0) - 6 * 3600:
            self.request_token()
        return rc

    def request_token(self):
        self.client.publish(self.topic("/remoteapp/tv/platform_service/{c}/data/gettoken"),
                            json.dumps({"refreshtoken": self.st.get("refresh", "")}))

    def drop(self):
        if self.client:
            self.client.loop_stop()
            try:
                self.client.disconnect()
            except Exception:
                pass
        self.client = None
        self.connected = False

    def run(self):
        threading.Thread(target=self.serve, daemon=True).start()
        fails = 0
        while True:
            if self.connected:
                if time.time() > self.st.get("access_exp", 0) - 6 * 3600 and \
                        time.time() - self.st.get("last_token_req", 0) > 600:
                    self.st["last_token_req"] = time.time()
                    self.request_token()
                with self.cv:
                    self.cv.wait(5)
                continue
            self.drop()
            try:
                rc = self.try_connect()
            except OSError as e:
                rc = f"unreachable ({e.strerror or e})"
            if self.connected:
                fails = 0
                continue
            fails += 1
            if "authori" in rc.lower() or "password" in rc.lower():
                self.log(f"TV refused the login ({rc}): run `tv pair`")
                time.sleep(60)
                self.st = load_state()  # `tv pair` writes new tokens
                continue
            self.log(f"TV not reachable at {self.st['host']}: {rc}")
            if fails % 3 == 0:
                ip = find_tv(self.st["mac"], self.st["host"])
                if ip and ip != self.st["host"]:
                    self.st["host"] = ip
                    save_state(self.st)
                    self.log(f"TV moved to {ip}")
                    continue
            time.sleep(min(30, 3 * fails))

    # socket API
    def serve(self):
        if os.path.exists(SOCK):
            os.unlink(SOCK)
        daemon = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                for line in self.rfile:
                    try:
                        resp = daemon.handle(json.loads(line))
                    except Exception as e:  # keep serving whatever one request did
                        resp = {"ok": False, "error": str(e)}
                    self.wfile.write((json.dumps(resp) + "\n").encode())

        srv = socketserver.ThreadingUnixStreamServer(SOCK, Handler)
        os.chmod(SOCK, 0o600)
        srv.serve_forever()

    def handle(self, req):
        op = req.get("op")
        if op == "messages":  # everything the TV sent after sequence number `since`
            with self.cv:
                return {"ok": True, "seq": self.seq,
                        "messages": [{"seq": n, "topic": t.replace(self.cid or "-", "{c}"), "payload": p}
                                     for n, t, p in self.msgs if n > req.get("since", 0)]}
        if op == "status":
            return {"ok": True, "connected": self.connected, "host": self.st["host"],
                    "state": self.state, "volume": self.volume, "note": self.note}
        if not self.connected:
            return {"ok": False, "error": f"TV not connected ({self.note})"}
        if op == "publish":
            self.client.publish(self.topic(req["topic"]), req.get("payload", ""))
            return {"ok": True}
        if op == "request":
            with self.cv:
                start = self.seq
            self.client.publish(self.topic(req["topic"]), req.get("payload", ""))
            end = time.time() + req.get("timeout", 6)
            with self.cv:
                while time.time() < end:
                    for seq, topic, payload in self.msgs:
                        if seq > start and topic.endswith(req["reply"]) and payload.strip():
                            return {"ok": True, "payload": payload}
                    self.cv.wait(max(0.0, end - time.time()))
            return {"ok": False, "error": "the TV did not answer"}
        if op == "subscribe":
            self.client.subscribe(self.topic(req["topic"]))
            return {"ok": True}
        return {"ok": False, "error": f"unknown op {op}"}


# ---------------------------------------------------------------- client ---

def call(req, start=True):
    for attempt in range(40):
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(req.get("timeout", 6) + 4)
            s.connect(SOCK)
            s.sendall((json.dumps(req) + "\n").encode())
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
            s.close()
            return json.loads(data)
        except (FileNotFoundError, ConnectionRefusedError):
            if not start:
                return {"ok": False, "connected": False, "error": "tvremote service is not running"}
            if attempt == 0:
                subprocess.run(["systemctl", "--user", "start", "tvremote.service"])
            time.sleep(0.2)
    return {"ok": False, "error": "tvremote service did not start (journalctl --user -u tvremote)"}


def must(resp):
    if not resp.get("ok"):
        sys.exit(f"tv: {resp.get('error')}")
    return resp


def query(action, service="platform_service", reply=None, payload="", timeout=6):
    r = must(call({"op": "request", "topic": f"/remoteapp/tv/{service}/{{c}}/actions/{action}",
                   "payload": payload, "reply": reply or f"data/{action}", "timeout": timeout}))
    return json.loads(r["payload"])


def press(*names):
    for n in names:
        key = KEYS.get(n.lower(), n.upper() if n.upper().startswith("KEY_") else None)
        if not key:
            sys.exit(f"tv: unknown key {n!r}. Keys: {', '.join(sorted(KEYS))}")
        must(call({"op": "publish", "topic": "/remoteapp/tv/remote_service/{c}/actions/sendkey",
                   "payload": key}))


def apps():
    return query("applist", "ui_service", "ui_service/data/applist")


def match(items, name, fields):
    name = name.lower()
    for exact in (True, False):
        for it in items:
            vals = [str(it.get(f, "")).lower() for f in fields]
            if (name in vals) if exact else any(name in v for v in vals):
                return it
    return None


def launch(app):
    must(call({"op": "publish", "topic": "/remoteapp/tv/ui_service/{c}/actions/launchapp",
               "payload": json.dumps({"appId": app["appId"], "name": app["name"], "url": app["url"],
                                      "storeType": app.get("storeType", 99), "urlType": 37,
                                      "appName": app["name"], "appUrl": app["url"]})}))


def cmd_status(waybar):
    r = call({"op": "status"}, start=not waybar)
    if not waybar:
        print(json.dumps(r, indent=1))
        return
    if not r.get("connected"):
        print(json.dumps({"text": "󰔂", "class": "off",
                          "tooltip": "TV: not connected\nClick: open the TV remote"}, ensure_ascii=False))
        return
    st = r.get("state") or {}
    where = st.get("displayname") or st.get("sourcename") or st.get("statetype") or "on"
    vol = r.get("volume")
    tip = f"TV: {where.replace('▶', '').strip()}" + (f"\nVolume: {vol}" if vol is not None else "")
    print(json.dumps({"text": "󰔂", "class": "on",
                      "tooltip": tip + "\nClick: remote · Scroll: volume · Right-click: power"},
                     ensure_ascii=False))


def mac_of(host):
    """The MAC address of `host` on the local network (pings it first so it is in the ARP table)."""
    subprocess.run(["ping", "-c1", "-W2", host], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    out = subprocess.run(["ip", "neigh", "show", host], capture_output=True, text=True).stdout
    m = re.search(r"lladdr ([0-9a-f:]{17})", out)
    return m.group(1) if m else None


def cmd_setup(host):
    """First run (or the TV got a new address): remember the TV's IP and MAC, and make this computer's
    client id. Keeps an existing pairing."""
    mac = mac_of(host)
    if not mac:
        sys.exit(f"tv: no answer from {host}. Is the TV on and on the same network as this computer? "
                 "(TV: Settings > Connection > Network Information shows its IP address)")
    os.makedirs(HOME, exist_ok=True)
    st = load_state() if os.path.exists(STATE_FILE) else {
        "uuid": ":".join(f"{b:02x}" for b in os.urandom(6)), "access": "", "refresh": ""}
    st.update(host=host, mac=mac)
    save_state(st)
    print(f"Saved the TV at {host} ({mac}).")
    if not st.get("access"):
        print("Next: run `tv pair` and type the code the TV shows.")


def cmd_pair():
    """Pair again (new code on screen). Stops the service while pairing."""
    if not os.path.exists(STATE_FILE):
        sys.exit("tv: run `tv setup <TV-IP>` first")
    st = load_state()
    subprocess.run(["systemctl", "--user", "stop", "tvremote.service"])
    c, cid, rc = connect(st["host"], st["uuid"])
    if rc != "Success":
        sys.exit(f"tv: TV refused the first-contact login: {rc}")
    got = {}
    c.on_message = lambda cl, ud, m: got.setdefault(m.topic.rsplit("/", 1)[-1], m.payload.decode())
    for t in REPLY_TOPICS:
        c.subscribe(t.replace("{c}", cid))
    time.sleep(1)
    c.publish(f"/remoteapp/tv/ui_service/{cid}/actions/vidaa_app_connect",
              json.dumps({"app_version": 2, "connect_result": 0, "device_type": "Mobile App"}))
    pin = input("Type the 4-digit code shown on the TV: ").strip()
    c.publish(f"/remoteapp/tv/ui_service/{cid}/actions/authenticationcode",
              json.dumps({"authNum": int(pin)}))  # the TV only accepts it as a number
    time.sleep(2)
    c.publish(f"/remoteapp/tv/platform_service/{cid}/data/gettoken", json.dumps({"refreshtoken": ""}))
    c.publish(f"/remoteapp/tv/ui_service/{cid}/actions/authenticationcodeclose", "")
    end = time.time() + 10
    while "tokenissuance" not in got and time.time() < end:
        time.sleep(0.1)
    c.loop_stop()
    c.disconnect()
    if "tokenissuance" not in got:
        sys.exit(f"tv: pairing failed: {got.get('authenticationcode', 'no answer')}")
    tok = json.loads(got["tokenissuance"])
    now = time.time()
    st.update(access=tok["accesstoken"], refresh=tok["refreshtoken"],
              access_exp=now + float(tok.get("accesstoken_duration_day", 2)) * 86400,
              refresh_exp=now + float(tok.get("refreshtoken_duration_day", 30)) * 86400)
    save_state(st)
    # start the connection service now and at every login
    subprocess.run(["systemctl", "--user", "enable", "--now", "tvremote.service"], stderr=subprocess.DEVNULL)
    print("Paired.")


def cmd_tile(app_id, name, url, icon):
    payload = {"type": "app_install", "app_info": {
        "Title": name, "StoreType": 99, "mediaId": app_id, "Id": app_id, "Image": icon,
        "URL": url, "configUrlDownload": 0, "configUrl": ""}}
    must(call({"op": "publish", "topic": "/remoteapp/tv/ui_service/{c}/actions/uievent",
               "payload": json.dumps(payload)}))
    time.sleep(6)
    found = [a for a in apps() if str(a.get("appId", "")).lower() == app_id.lower()]
    print("tile added" if found else "the TV did not list the new tile (yet)")


def rofi_pick(options, prompt):
    r = subprocess.run(["rofi", "-dmenu", "-i", "-p", prompt], input="\n".join(options),
                       capture_output=True, text=True)
    return r.stdout.strip() or None


# ---------------------------------------------------------------- typing ---
# Typing works like the VIDAA/RemoteNOW phone app's keyboard (read from RemoteNOW's code, tested on this TV
# with the camera 2026-12-05): publish "Lit_<character>" to remote_service/{c}/actions/input, one character
# per message (only the first character after "Lit_" counts, and the TV trims spaces). Space, delete and
# enter are the words "Lit_SPACE", "Lit_BACKSPACE" and "Lit_ENTER". The text goes into whatever search box
# has the focus on the TV: VIDAA search, YouTube, Netflix and other apps. "Lit_ENTER" submits VIDAA search;
# inside YouTube and Netflix it acts like OK on the focused item (their results show while you type).
# Careful: in YouTube a delete in an empty box acts as Back.
# (txtinputdata/bwsinputdata, used by the open-source integrations, do nothing on this TV.)
INPUT_TOPIC = "/remoteapp/tv/remote_service/{c}/actions/input"
INPUT_WORDS = {" ": "SPACE", "\b": "BACKSPACE", "\n": "ENTER"}


def type_chars(text):
    """Type `text` into the focused text box on the TV ("\\b" deletes one character, "\\n" is Enter)."""
    for ch in text:
        if not (ch.isprintable() or ch in INPUT_WORDS):
            continue
        must(call({"op": "publish", "topic": INPUT_TOPIC, "payload": "Lit_" + INPUT_WORDS.get(ch, ch)}))
        time.sleep(0.03)


def cmd_type(text, enter=False, delete=0):
    type_chars("\b" * delete + text + ("\n" if enter else ""))


def cmd_remote():
    """Full-screen keyboard remote (SUPER+D). Plain keys type into the TV's focused search box; arrows,
    Enter and Esc move around; everything else is on Ctrl."""
    import curses
    import locale
    locale.setlocale(locale.LC_ALL, "")

    def ctrl(c):
        return chr(ord(c) & 0x1F)

    press_keys = {
        curses.KEY_UP: "up", curses.KEY_DOWN: "down", curses.KEY_LEFT: "left", curses.KEY_RIGHT: "right",
        "\x1b": "back", curses.KEY_HOME: "home", ctrl("h"): "home", curses.KEY_END: "exit",
        ctrl("g"): "menu", ctrl("p"): "power", ctrl("x"): "mute",
        curses.KEY_PPAGE: "chup", curses.KEY_NPAGE: "chdown",
        "kUP5": "volup", "kDN5": "voldown", "kLFT5": "rew", "kRIT5": "ff",
    }
    enter_keys = ("\n", "\r", curses.KEY_ENTER)
    open_keys = {ctrl("y"): ("YouTube", "youtube"), ctrl("n"): ("Netflix", "netflix"),
                 ctrl("s"): ("Spotify", "spotify"), ctrl("t"): ("TV Channels", "tv channels")}

    move_rows = [("Esc", "back", "back"), ("Ctrl+H", "TV home", "home"), ("End", "close a menu", "exit"),
                 ("Ctrl+G", "settings", "menu"), ("Ctrl+P", "power", "power")]
    open_rows = [("Ctrl+Y", "YouTube", "o:YouTube"), ("Ctrl+N", "Netflix", "o:Netflix"),
                 ("Ctrl+S", "Spotify", "o:Spotify"), ("Ctrl+T", "TV Channels", "o:TV Channels"),
                 ("Ctrl+A", "any app…", "o:app"), ("Ctrl+E", "input / HDMI…", "o:input")]
    sound_rows = [("Ctrl+↑", "louder", "volup"), ("Ctrl+↓", "quieter", "voldown"),
                  ("Ctrl+X", "mute", "mute"), ("PgUp", "channel +", "chup"), ("PgDn", "channel −", "chdown"),
                  ("Ctrl+Space", "play / pause", "playpause"), ("Ctrl+← →", "rewind / forward", "seek")]
    W, H = 104, 25  # layout size in cells; tv-remote-window opens kitty full screen at a large font

    def ui(scr):
        curses.curs_set(0)
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_GREEN, -1)
        curses.init_pair(2, curses.COLOR_RED, -1)
        curses.init_pair(3, curses.COLOR_YELLOW, -1)
        curses.init_pair(4, curses.COLOR_BLACK, curses.COLOR_GREEN)
        GREEN, RED, AMBER = curses.color_pair(1), curses.color_pair(2), curses.color_pair(3)
        DIM, BOLD = curses.A_DIM, curses.A_BOLD
        LIT = curses.color_pair(4) | BOLD
        curses.set_escdelay(25)
        curses.raw()  # Ctrl+S, Ctrl+Q and Ctrl+C reach the remote instead of the terminal

        # text: what was typed into the TV box since the last move (so Ctrl+U deletes exactly that much;
        # an extra delete in YouTube's empty box would go Back)
        s = {"lit": None, "until": 0.0, "last": "ready", "status": {}, "poll": 0.0,
             "text": "", "playing": True}

        def put(y, x, text, attr=0):
            try:
                scr.addstr(y, x, text, attr)
            except curses.error:
                pass  # window smaller than the layout: draw what fits

        def cap(y, x, label, action):
            on = s["lit"] == action and time.time() < s["until"]
            put(y, x, f" {label} ", LIT if on else curses.A_REVERSE)
            return x + len(label) + 2

        def table(y, x, title, rows, keyw):
            put(y, x, title, DIM | BOLD)
            for i, (key, label, action) in enumerate(rows):
                nx = cap(y + 2 + i, x, key.ljust(keyw), action)
                put(y + 2 + i, nx + 1, label)

        def draw():
            h, w = scr.getmaxyx()
            ox, oy = max(0, (w - W) // 2), max(0, (h - H) // 2)
            scr.erase()
            st = s["status"].get("state") or {}
            where = st.get("displayname") or st.get("sourcename") or st.get("name") or ""
            where = {"input": "keyboard open", "remote_launcher": "home"}.get(st.get("statetype"), where)
            where = where.replace("▶", "").strip()
            put(oy, ox, "󰔂  HISENSE TV", GREEN | BOLD)
            if s["status"].get("connected"):
                right = "● connected" + (f"  ·  {where}" if where else "")
                if s["status"].get("volume") is not None:
                    right += f"  ·  vol {s['status']['volume']}"
                put(oy, ox + W - len(right), right, GREEN)
            else:
                right = "○ not connected"
                put(oy, ox + W - len(right), right, RED)
            put(oy + 1, ox, "─" * W, DIM)

            put(oy + 3, ox, "TYPE ON THE TV", GREEN | BOLD)
            hint = "select a search box on the TV (YouTube, Netflix, VIDAA search…), then just type"
            put(oy + 3, ox + W - len(hint), hint, DIM)
            lit_box = s["lit"] == "type" and time.time() < s["until"]
            frame = GREEN if lit_box else DIM
            put(oy + 4, ox, "┌" + "─" * (W - 2) + "┐", frame)
            shown = s["text"][-(W - 8):]
            put(oy + 5, ox, "│", frame)
            put(oy + 5, ox + 2, "› ", GREEN | BOLD)
            put(oy + 5, ox + 4, shown, BOLD)
            put(oy + 5, ox + 4 + len(shown), "█", GREEN)
            put(oy + 5, ox + W - 1, "│", frame)
            put(oy + 6, ox, "└" + "─" * (W - 2) + "┘", frame)
            x = ox + 2
            for key, label, action in (("⌫", "delete a letter", "del"), ("Ctrl+U", "delete what you typed", "clear"),
                                       ("Enter", "search / OK", "ok")):
                x = cap(oy + 7, x, key, action)
                put(oy + 7, x + 1, label, DIM)
                x += len(label) + 5

            cy = oy + 10
            put(cy, ox, "MOVE", DIM | BOLD)
            cap(cy + 2, ox + 6, "↑", "up")
            cap(cy + 3, ox + 1, "←", "left")
            cap(cy + 3, ox + 5, "OK", "ok")
            cap(cy + 3, ox + 10, "→", "right")
            cap(cy + 4, ox + 6, "↓", "down")
            for i, (key, label, action) in enumerate(move_rows):
                nx = cap(cy + 6 + i, ox, key.ljust(6), action)
                put(cy + 6 + i, nx + 1, label)
            table(cy, ox + 34, "OPEN", open_rows, 6)
            table(cy, ox + 66, "SOUND · CHANNELS · PLAY", sound_rows, 10)

            put(oy + H - 3, ox, "─" * W, DIM)
            put(oy + H - 2, ox, f"› {s['last']}"[: W - 16], AMBER if s["last"].startswith("!") else GREEN)
            put(oy + H - 2, ox + W - 12, "Ctrl+Q close", DIM)
            scr.refresh()

        def flash(action, msg):
            s["lit"], s["until"], s["last"] = action, time.time() + 0.35, msg

        def open_app(label, name):
            app = match(apps(), name, ["name"])
            if not app:
                raise SystemExit(f"! {label} is not on the TV")
            launch(app)
            s["text"] = ""
            flash("o:" + label, f"opened {label}")

        while True:
            if time.time() - s["poll"] > 2:
                s["status"], s["poll"] = call({"op": "status"}), time.time()
            draw()
            scr.timeout(150 if time.time() < s["until"] else 2000)
            try:
                ch = scr.get_wch()
            except curses.error:
                continue  # timeout: redraw with fresh status
            if isinstance(ch, int):
                name = curses.keyname(ch).decode()
                ch = name if name in press_keys else ch
            try:
                if ch in (ctrl("q"), ctrl("c")):
                    return
                if ch in enter_keys:
                    st = call({"op": "status"}).get("state") or {}
                    if s["text"] and st.get("statetype") == "input":
                        type_chars("\n")  # VIDAA's own keyboard: Enter submits the search
                        flash("ok", f"searching for “{s['text'][-40:]}”")
                    elif s["text"]:
                        # In YouTube/Netflix, Enter would press the focused on-screen key (an extra
                        # letter); their results already show as you type.
                        flash("ok", "the results are already on the TV: pick one with the arrows")
                    else:
                        press("ok")
                        flash("ok", "sent KEY_OK")
                    s["text"] = ""
                elif ch in press_keys:
                    key = press_keys[ch]
                    press(key)
                    if key in ("up", "down", "left", "right", "back", "home", "exit", "power"):
                        s["text"] = ""  # moved away: the TV box may be a different one now
                    flash({"rew": "seek", "ff": "seek"}.get(key, key), f"sent {KEYS[key]}")
                elif ch in open_keys:
                    open_app(*open_keys[ch])
                elif ch == "\x00":  # Ctrl+Space
                    press("pause" if s["playing"] else "play")
                    s["playing"] = not s["playing"]
                    flash("playpause", "paused" if not s["playing"] else "playing")
                elif ch == ctrl("a"):
                    al = apps()
                    pick = rofi_pick([a["name"] for a in al], "TV app")
                    if pick:
                        launch(match(al, pick, ["name"]))
                        s["text"] = ""
                        flash("o:app", f"opened {pick}")
                elif ch == ctrl("e"):
                    srcs = query("sourcelist", "ui_service", "ui_service/data/sourcelist")
                    pick = rofi_pick([x["displayname"].replace("▶", "").strip() for x in srcs], "TV input")
                    if pick:
                        cmd_input(pick)
                        s["text"] = ""
                        flash("o:input", f"switched to {pick}")
                elif ch == ctrl("u"):
                    type_chars("\b" * len(s["text"]))
                    flash("clear", f"deleted {len(s['text'])} letters" if s["text"] else "nothing typed here yet")
                    s["text"] = ""
                elif ch in (curses.KEY_BACKSPACE, "\x7f"):
                    type_chars("\b")
                    s["text"] = s["text"][:-1]
                    flash("del", "deleted a letter")
                elif isinstance(ch, str) and ch.isprintable():
                    type_chars(ch)
                    s["text"] += ch
                    flash("type", f"typed “{s['text'][-40:]}”")
            except SystemExit as e:
                s["last"] = str(e).removeprefix("tv: ")

    curses.wrapper(ui)


def cmd_input(name):
    srcs = query("sourcelist", "ui_service", "ui_service/data/sourcelist")
    s = match(srcs, name.replace("▶", "").strip(), ["sourceid", "sourcename", "displayname"])
    if not s:
        sys.exit("tv: no input called " + name + ". Inputs: " +
                 ", ".join(x["sourceid"] for x in srcs))
    must(call({"op": "publish", "topic": "/remoteapp/tv/ui_service/{c}/actions/changesource",
               "payload": json.dumps({"sourceid": s["sourceid"], "sourcename": s["sourcename"]})}))


def main():
    p = argparse.ArgumentParser(prog="tv", description="Control the Hisense TV.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("daemon", help="run the connection service (systemd runs this)")
    s = sub.add_parser("status", help="connection and what the TV shows")
    s.add_argument("--waybar", action="store_true")
    s = sub.add_parser("key", help="press remote keys, e.g. tv key up up ok")
    s.add_argument("keys", nargs="+")
    s = sub.add_parser("vol", help="tv vol up|down|<0-100>")
    s.add_argument("level")
    sub.add_parser("mute")
    sub.add_parser("power", help="toggle standby (wakes a sleeping TV over the network)")
    s = sub.add_parser("input", help="tv input tv|hdmi1|hdmi2|hdmi3|av")
    s.add_argument("name")
    sub.add_parser("inputs")
    s = sub.add_parser("app", help="open an app by name, e.g. tv app youtube")
    s.add_argument("name", nargs="+")
    sub.add_parser("apps")
    sub.add_parser("info", help="model, software, network")
    sub.add_parser("remote", help="full-screen keyboard remote (SUPER+D)")
    s = sub.add_parser("type", help="type into the TV's focused search box (YouTube, Netflix, VIDAA search...): "
                                    "tv type real madrid [--enter] [--delete N]")
    s.add_argument("text", nargs="*")
    s.add_argument("--enter", action="store_true", help="press Enter after the text")
    s.add_argument("--delete", type=int, default=0, metavar="N", help="delete N characters first")
    s = sub.add_parser("setup", help="first run: tv setup <TV-IP> (also when the TV got a new address)")
    s.add_argument("host")
    sub.add_parser("pair", help="pair with the code shown on the TV screen")
    s = sub.add_parser("tile", help="add a web-app tile to the TV home screen")
    s.add_argument("app_id")
    s.add_argument("name")
    s.add_argument("url")
    s.add_argument("icon", nargs="?", default="")
    s = sub.add_parser("watch", help="print what the TV sends; --since N, --wait seconds")
    s.add_argument("--since", type=int, default=-1)
    s.add_argument("--wait", type=float, default=0)
    s = sub.add_parser("raw", help="publish a raw topic ({c} = client id)")
    s.add_argument("topic")
    s.add_argument("payload", nargs="?", default="")
    a = p.parse_args()

    if a.cmd == "daemon":
        Daemon().run()
    elif a.cmd == "status":
        cmd_status(a.waybar)
    elif a.cmd == "key":
        press(*a.keys)
    elif a.cmd == "vol":
        if a.level in ("up", "down"):
            press("vol" + a.level)
        else:
            must(call({"op": "publish", "topic": "/remoteapp/tv/platform_service/{c}/actions/changevolume",
                       "payload": str(int(a.level))}))
    elif a.cmd == "mute":
        press("mute")
    elif a.cmd == "power":
        r = call({"op": "status"})
        if r.get("connected"):
            press("power")
        else:
            wake_on_lan(load_state()["mac"])
            print("TV not connected: sent a wake-up packet")
    elif a.cmd == "input":
        cmd_input(a.name)
    elif a.cmd == "type":
        cmd_type(" ".join(a.text), a.enter, a.delete)
    elif a.cmd == "inputs":
        for s in query("sourcelist", "ui_service", "ui_service/data/sourcelist"):
            print(f"{s['sourceid']:<14} {s['displayname'].replace('▶', '').strip()}")
    elif a.cmd == "app":
        name = " ".join(a.name)
        app = match(apps(), name, ["name", "appId"])
        if not app:
            sys.exit(f"tv: no app matching {name!r} (see `tv apps`)")
        launch(app)
    elif a.cmd == "apps":
        for x in apps():
            print(f"{x['appId']:>6}  {x['name']}")
    elif a.cmd == "info":
        info = {**query("getdeviceinfo"), **query("gettvinfo")}
        for k in ("model_name", "tv_name", "tv_version", "chipplatform", "ip", "network_type",
                  "wlan0", "country", "language", "tuner_num"):
            if k in info:
                print(f"{k:<14} {info[k]}")
    elif a.cmd == "remote":
        cmd_remote()
    elif a.cmd == "setup":
        cmd_setup(a.host)
    elif a.cmd == "pair":
        cmd_pair()
    elif a.cmd == "tile":
        cmd_tile(a.app_id, a.name, a.url, a.icon)
    elif a.cmd == "watch":
        since = a.since if a.since >= 0 else call({"op": "messages", "since": 10**12})["seq"]
        time.sleep(a.wait)
        r = must(call({"op": "messages", "since": since}))
        for m in r["messages"]:
            print(m["seq"], m["topic"].rsplit("/", 2)[-1], m["payload"].replace("\n", " ")[:400])
        print("seq", r["seq"])
    elif a.cmd == "raw":
        must(call({"op": "publish", "topic": a.topic, "payload": a.payload}))


if __name__ == "__main__":
    main()
