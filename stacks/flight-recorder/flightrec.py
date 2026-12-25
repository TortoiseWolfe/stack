"""Flight recorder for a Docker Swarm. Standard library only.

    flightrec.py record   on the watched server: write every container and service event, scrubbed, to disk
    flightrec.py watch    on ANOTHER server: copy those lines, keep them, and raise the alerts

record reads Docker only through a proxy that allows three GET paths. It never asks for a container's or a
service's definition, because those carry environment values.
"""
import hmac
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API = "/v1.45"
EVENT_TYPES = ["container", "service", "node", "network", "volume", "image", "secret", "config", "daemon"]
# An allowlist: exec_* events (health checks run them all day, with their command lines) are never asked for.
EVENT_ACTIONS = ["create", "start", "die", "oom", "kill", "stop", "restart", "destroy", "health_status",
                 "pause", "unpause", "update", "remove", "delete", "prune", "rename", "pull", "load", "reload"]
# The only event attributes that are stored. Everything else (all labels) is dropped.
ATTRS = {"name": "name", "image": "image", "exitCode": "exit", "signal": "signal", "execDuration": "ran_seconds",
         "com.docker.swarm.service.name": "service", "com.docker.stack.namespace": "stack",
         "updatestate.new": "update_state", "replicas.old": "replicas_old", "replicas.new": "replicas_new",
         "image.new": "image_new", "state.new": "state_new", "availability.new": "availability_new",
         "type": "driver"}

SECRET_WORDS = (r"pass(?:word|wd|phrase)?|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|"
                r"client[_-]?key|authorization|credentials?|cookie|session[_-]?id|salt")
# A name that sounds secret, then = : => or "is". The value after it is read by value_end.
LABEL = re.compile(r"(?i)(?:" + SECRET_WORDS + r")[\w.-]{0,64}"
                   r"(?:(?:\\{0,8}[\"'])?\s*(?:=>|[:=])\s*|\s+is\s+)")
OPENING = re.compile(r"(\\{0,8})([\"'])")
CLOSING = {q: re.compile(r"(?:\\[\s\S]|[^" + q + r"\\]){0,4000}" + q) for q in "\"'"}
# An unquoted value runs to the next space: a comma or "&" may be part of the password.
PLAIN = re.compile(r"\S{0,4000}")


def value_end(text, start):
    """Where the value that begins at start stops. In doubt, the end of the line."""
    opening = OPENING.match(text, start)
    if not opening:
        end = PLAIN.match(text, start).end()
        if end - start < 4000:
            return end
    else:
        slashes, quote = opening.groups()
        if slashes:  # inside escaped JSON: it closes with the same number of backslashes
            close = re.compile(r"(?<!\\)" + re.escape(slashes + quote)).search(text, opening.end(),
                                                                                opening.end() + 400)
        else:
            close = CLOSING[quote].match(text, opening.end())
        if close:
            after = text[close.end():close.end() + 1]
            # Anything else after the quote (another quote, "!", a letter) may still be the password.
            if not after or after.isspace() or after in ",;&}])":
                return close.end()
            start = close.end()  # not a clean close: hide the rest of that line too
    end = text.find("\n", start)
    return len(text) if end < 0 else end


def hide_labelled(text):
    """Every label is judged by itself on the untouched text, and all their values are hidden together."""
    spans = []
    for label in LABEL.finditer(text):
        start = label.end()
        end = value_end(text, start)
        if end <= start:
            continue
        if spans and start <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], end)
        else:
            spans.append([start, end])
    out, at = [], 0
    for start, end in spans:
        out += [text[at:start], "<redacted>"]
        at = end
    return "".join(out) + text[at:]


# Every repeat is bounded or starts at one place per run, so a very long line cannot stall the recorder.
SCRUB = [
    (re.compile(r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----.*?(-----END [A-Z ]{0,40}PRIVATE KEY-----|\Z)", re.S),
     "<private-key>"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}"), r"\1 <redacted>"),
    (LABEL, None),  # labelled values: see hide_labelled
    (re.compile(r"(?i)(--?(?:" + SECRET_WORDS + r")[= ])\S+"), r"\1<redacted>"),
    (re.compile(r"(\b[a-z][a-z0-9+.-]{0,32}://)[^/\s:@]*:[^/\s@]+@"), r"\1<redacted>@"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,2000}\.[A-Za-z0-9_-]{4,4000}\.[A-Za-z0-9_-]*"), "<jwt>"),
    (re.compile(r"\b(?:re_|sk-|sk_|pk_live_|rk_|ghp_|gho_|ghs_|github_pat_|glpat-|xox[abprs]-|AKIA)[A-Za-z0-9_-]{12,}"),
     "<key>"),
    (re.compile(r"\$(?:2[abxy]|apr1|argon2[id]{1,2}|[156y])\$[^\s\"']{10,}"), "<hash>"),
    (re.compile(r"[\w.+-]{1,64}@[\w-]{1,64}(?:\.[\w-]{1,64}){1,8}"), "<email>"),
    # Anything long that mixes letters and digits is treated as a key, whatever it is called.
    # A slash is a boundary, so a token inside a web address is judged on its own.
    (re.compile(r"(?<![\w+=-])(?=[A-Za-z0-9+_=-]*[0-9])(?=[A-Za-z0-9+_=-]*[A-Za-z])[A-Za-z0-9+_=-]{32,}"),
     "<long-value>"),
    # Base64 keys contain slashes: long, with capitals, small letters and a digit. A plain path can match too.
    (re.compile(r"(?<![A-Za-z0-9+/])(?=[A-Za-z0-9+/]{32})(?=[A-Za-z0-9+/]*[0-9])(?=[A-Za-z0-9+/]*[A-Z])"
                r"(?=[A-Za-z0-9+/]*[a-z])[A-Za-z0-9+/]{32,}={0,2}"), "<long-value>"),
]


def scrub(text):
    for pattern, repl in SCRUB:
        text = hide_labelled(text) if pattern is LABEL else pattern.sub(repl, text)
    return text


def iso(ts=None):
    return datetime.fromtimestamp(time.time() if ts is None else ts, timezone.utc).isoformat(timespec="milliseconds")


def env_int(name, default):
    return int(os.environ.get(name) or default)


class Store:
    """Append-only JSON lines in numbered files per day, held under a day limit and a byte limit."""

    def __init__(self, root, keep_days, max_bytes):
        self.root, self.keep_days, self.max_bytes = root, keep_days, max_bytes
        self.segment = max(max_bytes // 20, 16 * 1024)
        self.lock = threading.Lock()
        os.makedirs(root, exist_ok=True)

    def files(self):
        return sorted(f for f in os.listdir(self.root) if f.startswith("events-") and f.endswith(".jsonl"))

    def _target(self):
        day = datetime.now(timezone.utc).strftime("%Y%m%d")
        todays = [f for f in self.files() if f.startswith(f"events-{day}-")]
        if todays and os.path.getsize(os.path.join(self.root, todays[-1])) < self.segment:
            return todays[-1]
        number = int(todays[-1].rsplit("-", 1)[1].split(".")[0]) + 1 if todays else 1
        return f"events-{day}-{number:05d}.jsonl"

    def add(self, record):
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        self.add_raw(line.encode())

    def add_raw(self, data):
        with self.lock:
            name = self._target()
            with open(os.path.join(self.root, name), "ab") as fh:
                fh.write(data)
            self._trim()

    def _trim(self):
        files = self.files()
        cutoff = datetime.fromtimestamp(time.time() - self.keep_days * 86400, timezone.utc).strftime("%Y%m%d")
        sizes = {f: os.path.getsize(os.path.join(self.root, f)) for f in files}
        total = sum(sizes.values())
        for f in files[:-1]:
            if f.split("-")[1] < cutoff or total > self.max_bytes:
                os.remove(os.path.join(self.root, f))
                total -= sizes[f]

    def after(self, cursor, limit=512 * 1024):
        """Whole lines after 'file:offset'. A cursor whose file was trimmed away moves to the next file."""
        name, _, off = (cursor or "").partition(":")
        offset = int(off) if off.isdigit() else 0
        with self.lock:
            files = self.files()
            # A cursor past everything here means the volume was replaced: start again rather than skip.
            if files and (name > files[-1] or (name in files and offset > os.path.getsize(os.path.join(self.root, name)))):
                name, offset = "", 0
            for f in files:
                if f < name:
                    continue
                start = offset if f == name else 0
                with open(os.path.join(self.root, f), "rb") as fh:
                    fh.seek(start)
                    data = fh.read(limit)
                data = data[: data.rfind(b"\n") + 1]
                if data:
                    return data, f"{f}:{start + len(data)}"
                if f == files[-1]:
                    return b"", f"{f}:{start}"
        return b"", cursor or ""


def state_read(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def state_write(path, value):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(value, fh)
    os.replace(tmp, path)


# ---------------------------------------------------------------- record


def docker_open(path, timeout: "float | None" = 30):
    base = os.environ["DOCKER_API"].rstrip("/")
    return urllib.request.urlopen(base + path, timeout=timeout)


def docker_json(path):
    with docker_open(path) as r:
        return json.load(r)


def unframe(data):
    """Docker log frames (8 byte header), or plain text for a container with a terminal."""
    if len(data) < 8 or data[0] not in (0, 1, 2) or data[1:4] != b"\0\0\0":
        return data.decode("utf-8", "replace")
    out, i = [], 0
    while i + 8 <= len(data):
        n = int.from_bytes(data[i + 4:i + 8], "big")
        out.append(data[i + 8:i + 8 + n])
        i += 8 + n
    return b"".join(out).decode("utf-8", "replace")


def log_tail(container_id, lines=40):
    query = urllib.parse.urlencode({"stdout": 1, "stderr": 1, "tail": lines, "timestamps": 1})
    try:
        with docker_open(f"{API}/containers/{container_id}/logs?{query}", timeout=15) as r:
            text = unframe(r.read(64 * 1024))
    except (OSError, ValueError) as err:
        return [f"(log not readable: {type(err).__name__})"]
    # Scrub the whole block first, so a key block that spans lines is caught, then cut long lines.
    return [line[:400] for line in scrub("\n".join(x[:4000] for x in text.splitlines())).splitlines()[-lines:]]


def to_record(event):
    attrs = (event.get("Actor") or {}).get("Attributes") or {}
    action = event.get("Action") or event.get("status") or ""
    rec = {"ts": iso(event["timeNano"] / 1e9), "kind": "event", "type": event.get("Type"), "action": action}
    for src, dst in ATTRS.items():
        if attrs.get(src) not in (None, ""):
            rec[dst] = scrub(str(attrs[src]).split("@sha256")[0])[:200]
    actor = (event.get("Actor") or {}).get("ID") or ""
    rec["id"] = actor[:12] if re.fullmatch(r"[0-9a-f]{64}|[a-z0-9]{25}", actor) else scrub(actor)[:100]
    return rec, actor


class Recorder:
    def __init__(self):
        root = os.environ.get("DATA", "/data")
        self.store = Store(os.path.join(root, "lines"), env_int("KEEP_DAYS", 30), env_int("MAX_MB", 200) * 1024 * 1024)
        self.state_path = os.path.join(root, "recorder-state.json")
        self.state = state_read(self.state_path)
        self.node = os.environ.get("NODE", "unknown")
        # Stacks whose failing containers have their last log lines kept. None by default; "*" means every stack.
        self.tail_stacks = {s for s in (os.environ.get("TAIL_STACKS") or "").split(",") if s}
        self.state_lock = threading.Lock()

    def may_tail(self, stack):
        return "*" in self.tail_stacks or stack in self.tail_stacks

    def add(self, rec):
        rec["node"] = self.node
        self.store.add(rec)

    def save_state(self, **changes):
        with self.state_lock:
            self.state.update(changes)
            state_write(self.state_path, self.state)

    def only(self):
        """ONLY_LABEL narrows recording to containers carrying that label (used to rehearse on a shared machine)."""
        label = os.environ.get("ONLY_LABEL")
        return {"label": [label]} if label else {}

    def containers(self):
        out = {}
        query = urllib.parse.urlencode({"all": 1, "filters": json.dumps(self.only())})
        for c in docker_json(f"{API}/containers/json?{query}"):
            out[c["Id"]] = {"name": c["Names"][0].lstrip("/"), "state": c.get("State"), "status": c.get("Status"),
                            "stack": (c.get("Labels") or {}).get("com.docker.stack.namespace")}
        return out

    def catch_up(self):
        """After a gap: which containers that were running are not running now, and what Docker says about them."""
        before = self.state.get("running") or {}
        now = self.containers()
        for cid, name in before.items():
            c = now.get(cid)
            # Swarm names a container program.slot.task: alerts must say the program.
            service = re.sub(r"\.[a-z0-9]+\.[a-z0-9]{25}$", "", name)
            if c is None:
                self.add({"ts": iso(), "kind": "found_after_gap", "name": name, "service": service, "id": cid[:12],
                          "status": "gone (removed while nothing was recording)"})
            elif c["state"] != "running":
                rec = {"ts": iso(), "kind": "found_after_gap", "name": name, "service": service, "id": cid[:12],
                       "status": c["status"]}
                if not (c["status"] or "").startswith("Exited (0)") and self.may_tail(c["stack"]):
                    rec["tail"] = log_tail(cid)
                self.add(rec)

    def guard_check(self):
        """Prove at every start that the way in is narrow. Both requests name a container that does not exist."""
        results = {}
        for _ in range(15):
            for label, method, path in (("inspect", "GET", f"{API}/containers/{'0' * 64}/json"),
                                        ("kill", "POST", f"{API}/containers/{'0' * 64}/kill")):
                req = urllib.request.Request(os.environ["DOCKER_API"].rstrip("/") + path, method=method)
                try:
                    with urllib.request.urlopen(req, timeout=10) as r:
                        results[label] = r.status
                except urllib.error.HTTPError as err:
                    results[label] = err.code
                except OSError:
                    results[label] = "unreachable"
            # On a first deploy the private network can take a while: an unanswered check proves nothing.
            if "unreachable" not in results.values():
                break
            time.sleep(2)
        refused = all(v in (403, 405) for v in results.values())
        self.add({"ts": iso(), "kind": "guard_check", "refused": refused, **results})

    def events(self):
        query = {"filters": json.dumps({"type": EVENT_TYPES, "event": EVENT_ACTIONS, **self.only()})}
        if self.state.get("last_nano"):
            secs, nano = divmod(self.state["last_nano"] + 1, 10 ** 9)
            query["since"] = f"{secs}.{nano:09d}"
        with docker_open(f"{API}/events?{urllib.parse.urlencode(query)}", timeout=None) as stream:
            self.connected = True
            for raw in stream:
                event = json.loads(raw)
                rec, actor = to_record(event)
                failed = (rec["action"] == "die" and rec.get("exit") not in ("0", None)) or rec["action"] == "oom" \
                    or rec["action"] == "health_status: unhealthy"
                if rec["type"] == "container" and failed and self.may_tail(rec.get("stack")):
                    rec["tail"] = log_tail(actor)
                self.add(rec)
                self.save_state(last_nano=event["timeNano"])

    def service_events(self, prefix):
        """With ONLY_LABEL, service events drop out (they carry no container label): ask for ours by name."""
        query = urllib.parse.urlencode({"filters": json.dumps({"type": ["service"], "service": [prefix]})})
        while True:
            try:
                with docker_open(f"{API}/events?{query}", timeout=None) as stream:
                    for raw in stream:
                        record = to_record(json.loads(raw))[0]
                        if record.get("name", "").startswith(prefix):
                            self.add(record)
            except (OSError, ValueError) as err:
                self.add({"ts": iso(), "kind": "stream_lost", "error": type(err).__name__})
            time.sleep(1)

    def readings(self):
        root = os.environ.get("DATA", "/data")
        every = env_int("READING_SECONDS", 60)
        while True:
            try:
                now = self.containers()
                disk = shutil.disk_usage(root)
                mem = dict(line.split(":", 1) for line in open("/proc/meminfo"))
                self.add({"ts": iso(), "kind": "reading",
                          "running": sum(c["state"] == "running" for c in now.values()),
                          "not_running": sum(c["state"] != "running" for c in now.values()),
                          "disk_used_gb": round(disk.used / 1e9, 2), "disk_free_gb": round(disk.free / 1e9, 2),
                          "mem_available_gb": round(int(mem["MemAvailable"].split()[0]) * 1024 / 1e9, 2),
                          "load_1m": float(open("/proc/loadavg").read().split()[0]),
                          "host_uptime_s": int(float(open("/proc/uptime").read().split()[0]))})
                self.save_state(running={cid: c["name"] for cid, c in now.items() if c["state"] == "running"})
            except (OSError, ValueError, KeyError) as err:
                self.add({"ts": iso(), "kind": "reading_failed", "error": type(err).__name__})
            time.sleep(every)

    def run(self):
        # No PULL_TOKEN means no listening port at all: the store is then read from the volume.
        token = os.environ.get("PULL_TOKEN") or ""
        if token and len(token) < 32:
            raise SystemExit("PULL_TOKEN is too short")
        if token:
            serve(self.store, token, env_int("PORT", 8080))
        last = self.state.get("last_nano")
        self.add({"ts": iso(), "kind": "recorder_start", "last_event_before": iso(last / 1e9) if last else None})
        for attempt in range(30):
            try:
                self.guard_check()
                self.catch_up()
                break
            except (OSError, ValueError):
                time.sleep(2)
        threading.Thread(target=self.readings, daemon=True).start()
        if os.environ.get("ONLY_SERVICE_PREFIX"):
            threading.Thread(target=self.service_events, args=(os.environ["ONLY_SERVICE_PREFIX"],), daemon=True).start()
        lost_at = None
        while True:
            self.connected = False
            if lost_at or last:
                since = lost_at or last / 1e9
                self.add({"ts": iso(), "kind": "gap", "from": iso(since), "to": iso(),
                          "note": "Docker holds only a few hundred past events, so some from this gap may be missing"})
                last = None
            try:
                self.events()
            except (OSError, ValueError) as err:
                self.add({"ts": iso(), "kind": "stream_lost", "error": type(err).__name__})
            lost_at = time.time()
            time.sleep(1)


def serve(store, token, port):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            given = (self.headers.get("Authorization") or "").encode()
            if url.path != "/lines" or not hmac.compare_digest(given, f"Bearer {token}".encode()):
                self.send_response(404)
                self.end_headers()
                return
            cursor = urllib.parse.parse_qs(url.query).get("after", [""])[0]
            if cursor and not re.fullmatch(r"events-\d{8}-\d{5}\.jsonl:\d+", cursor):
                cursor = ""
            data, nxt = store.after(cursor)
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("X-Next", nxt)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# ---------------------------------------------------------------- watch


class Watcher:
    """Three alerts, each an Uptime Kuma push monitor. No push at all also turns the monitor red."""

    def __init__(self, now=time.time):
        self.now = now
        self.silence = env_int("SILENCE_SECONDS", 300)
        self.n = env_int("RESTART_COUNT", 3)
        self.window = env_int("RESTART_WINDOW_SECONDS", 120)
        self.disk_gb = float(os.environ.get("DISK_GB") or 5)
        self.disk_window = env_int("DISK_WINDOW_SECONDS", 1800)
        self.ignore = re.compile(os.environ.get("IGNORE_NAMES") or r"(?!)")
        self.last_reading = 0.0
        self.stops = []      # (time, service or name)
        self.deploys = []    # (time, service)
        self.disk = []       # (time, used GB)
        self.disk_hold = (0.0, "")

    def feed(self, rec):
        ts = datetime.fromisoformat(rec["ts"]).timestamp()
        if rec["kind"] == "reading":
            self.last_reading = max(self.last_reading, ts)
            self.disk = [(t, u) for t, u in self.disk if ts - t <= self.disk_window]
            for t, used in self.disk:
                if abs(rec["disk_used_gb"] - used) >= self.disk_gb:
                    change = rec["disk_used_gb"] - used
                    self.disk_hold = (ts, f"disk {'grew' if change > 0 else 'shrank'} {abs(change):.1f} GB "
                                          f"in {int((ts - t) / 60)} min, {rec['disk_free_gb']} GB free")
                    self.disk = []
                    break
            self.disk.append((ts, rec["disk_used_gb"]))
        elif rec["kind"] == "event" and rec.get("type") == "service" and rec["action"] in ("update", "create", "remove"):
            self.deploys.append((ts, rec.get("name", "?")))
        elif (rec["kind"] == "event" and rec.get("type") == "container" and rec["action"] == "die") \
                or rec["kind"] == "found_after_gap":
            who = rec.get("service") or rec.get("name", "?")
            if not self.ignore.search(who):
                self.stops.append((ts, who))

    def judge(self):
        """{alert: (up?, message)}"""
        now = self.now()
        quiet = now - self.last_reading
        alive = (quiet <= self.silence, "readings arriving" if quiet <= self.silence else
                 f"no readings from the watched server for {int(quiet / 60)} min")
        self.stops = [s for s in self.stops if now - s[0] <= self.window]
        self.deploys = [d for d in self.deploys if now - d[0] <= self.window + 60]
        names = sorted({w for _, w in self.stops})
        if len(names) >= self.n:
            deploys = sorted({w for _, w in self.deploys})
            restarts = (False, f"{len(names)} services stopped within {self.window // 60} min: {', '.join(names[:8])}. "
                        + (f"Deploys seen: {', '.join(deploys[:5])}" if deploys else "No deploy seen"))
        else:
            restarts = (True, "no group of stops")
        at, msg = self.disk_hold
        disk = (False, msg) if msg and now - at <= env_int("DISK_HOLD_SECONDS", 600) else (True, "disk steady")
        return {"alive": alive, "restarts": restarts, "disk": disk}


def push(url, up, msg):
    query = urllib.parse.urlencode({"status": "up" if up else "down", "msg": msg[:250]})
    try:
        urllib.request.urlopen(f"{url}?{query}", timeout=10).close()
        return True
    except OSError:
        return False


def watch():
    root = os.environ.get("DATA", "/data")
    store = Store(os.path.join(root, "lines"), env_int("KEEP_DAYS", 30), env_int("MAX_MB", 200) * 1024 * 1024)
    state_path = os.path.join(root, "watch-state.json")
    cursor = state_read(state_path).get("cursor", "")
    source = os.environ["SOURCE_URL"].rstrip("/")
    token = os.environ["PULL_TOKEN"]
    urls = {k: os.environ.get(f"KUMA_{k.upper()}") for k in ("alive", "restarts", "disk")}
    watcher = Watcher()
    watcher.last_reading = time.time()  # give a fresh start one silence window before calling it silent
    every = env_int("PULL_SECONDS", 15)
    sent = {}
    while True:
        try:
            while True:
                req = urllib.request.Request(f"{source}/lines?after={urllib.parse.quote(cursor)}",
                                             headers={"Authorization": f"Bearer {token}"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    data, nxt = r.read(), r.headers.get("X-Next", cursor)
                if data:
                    store.add_raw(data)
                    for line in data.splitlines():
                        try:
                            watcher.feed(json.loads(line))
                        except (ValueError, KeyError):
                            pass
                if nxt == cursor:
                    break
                cursor = nxt
                state_write(state_path, {"cursor": cursor})
        except OSError as err:
            print(f"{iso()} pull failed: {type(err).__name__}", flush=True)
        for name, (up, msg) in watcher.judge().items():
            if sent.get(name) != up:
                print(f"{iso()} alert {name}: {'clear' if up else 'RAISED'}: {msg}", flush=True)
                sent[name] = up
            if urls[name] and not push(urls[name], up, msg):
                print(f"{iso()} could not reach the {name} monitor", flush=True)
        time.sleep(every)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "record":
        Recorder().run()
    elif mode == "watch":
        watch()
    else:
        raise SystemExit("usage: flightrec.py record | watch")
