#!/usr/bin/env python3
"""SMTP pass-through that counts what each app sends. One port per app.

It stores no mail and holds no credential: the app's own sign-in goes upstream over verified TLS.
Counting runs beside forwarding and may fail without touching it.
"""
import asyncio
import datetime
import email.header
import fcntl
import json
import os
import signal
import ssl
import sys

APPS = dict((int(p), a) for p, a in (x.split("=") for x in os.environ["APPS"].split(",")))
UPSTREAM_HOST = os.environ.get("UPSTREAM_HOST") or "smtp.resend.com"
UPSTREAM_PORT = int(os.environ.get("UPSTREAM_PORT") or 587)
UPSTREAM_TLS = os.environ.get("UPSTREAM_STARTTLS") != "0"
DATA_DIR = os.environ.get("DATA_DIR", "/data")
HEALTH_PORT = int(os.environ.get("HEALTH_PORT") or 2500)

LINES_PER_DAY = 5000
KEEP_LINES_DAYS = 35
KEEP_TOTALS_DAYS = 400

# First match wins. The subject is read in memory to pick one of these words and is never kept.
SUBJECT_KINDS = (
    ("sign-in", ("password", "reset your", "recover", "verify", "verification", "sign in", "log in", "login",
                 "one-time", "security code", "two-factor")),
    ("invite", ("invit", "welcome", "account was created", "set up your account")),
    ("share", ("shared", "share with you")),
    ("digest", ("activity", "digest", "summary", "notification", "reminder", "mentioned")),
)
APP_KINDS = {"authentik": "sign-in", "kuma": "alert", "website": "website", "bigcapital": "accounting"}

active = set()


def kind_of(app, subject):
    if app == "kuma":
        return "alert"
    try:
        text = str(email.header.make_header(email.header.decode_header(subject))).lower()
    except Exception:
        text = ""
    for kind, words in SUBJECT_KINDS:
        if any(w in text for w in words):
            return kind
    return APP_KINDS.get(app, "other")


def write_record(now, app, kind, recipients, result):
    day = now.strftime("%Y-%m-%d")
    line = json.dumps({"time": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "app": app, "kind": kind,
                       "recipients": recipients, "result": result})
    print(line, flush=True)
    with open(os.path.join(DATA_DIR, ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = os.path.join(DATA_DIR, "totals.json")
        try:
            with open(path) as f:
                totals = json.load(f)
        except (OSError, ValueError):
            totals = {}
        row = totals.setdefault(day, {}).setdefault(app, {"sent": 0, "refused": 0, "messages": 0, "lines": 0})
        row["messages"] += 1
        row[result] += recipients
        if sum(r["lines"] for r in totals[day].values()) < LINES_PER_DAY:
            with open(os.path.join(DATA_DIR, f"sends-{day}.jsonl"), "a") as f:
                f.write(line + "\n")
            row["lines"] += 1
        oldest = (now - datetime.timedelta(days=KEEP_TOTALS_DAYS)).strftime("%Y-%m-%d")
        totals = {d: v for d, v in totals.items() if d >= oldest}
        with open(path + ".new", "w") as f:
            json.dump(totals, f)
        os.replace(path + ".new", path)
        cutoff = (now - datetime.timedelta(days=KEEP_LINES_DAYS)).strftime("%Y-%m-%d")
        for name in os.listdir(DATA_DIR):
            if name.startswith("sends-") and name[6:16] < cutoff:
                os.remove(os.path.join(DATA_DIR, name))


def count(app, subject, recipients, result):
    """Hand the record to a thread and return. Nothing here may stop or delay a message."""
    def job():
        try:
            write_record(datetime.datetime.now(datetime.timezone.utc), app, kind_of(app, subject), recipients, result)
        except Exception as e:  # disk full, unreadable file, anything
            print("count failed:", type(e).__name__, file=sys.stderr, flush=True)
    try:
        asyncio.get_running_loop().run_in_executor(None, job)
    except Exception as e:
        print("count failed:", type(e).__name__, file=sys.stderr, flush=True)


async def read_reply(reader):
    lines = []
    while True:
        line = await asyncio.wait_for(reader.readline(), 120)
        if not line:
            raise ConnectionError("upstream closed")
        lines.append(line)
        if len(line) < 4 or line[3:4] != b"-":
            return lines


def ok(reply):
    return reply[-1][:1] == b"2"


async def open_upstream():
    reader, writer = await asyncio.wait_for(asyncio.open_connection(UPSTREAM_HOST, UPSTREAM_PORT, limit=1 << 20), 30)
    if not ok(await read_reply(reader)):
        raise ConnectionError("upstream greeting")
    if UPSTREAM_TLS:
        for command in (b"EHLO mail-count\r\n", b"STARTTLS\r\n"):
            writer.write(command)
            if not ok(await read_reply(reader)):
                raise ConnectionError("upstream refused " + command.split()[0].decode())
        if reader._buffer:  # plaintext queued here would be read as if it came over TLS
            raise ConnectionError("upstream sent data before TLS")
        await writer.start_tls(ssl.create_default_context(), server_hostname=UPSTREAM_HOST)
    return reader, writer


class Session:
    def __init__(self, app, down_r, down_w, up_r, up_w):
        self.app, self.down_r, self.down_w, self.up_r, self.up_w = app, down_r, down_w, up_r, up_w
        self.reset()

    def reset(self):
        self.accepted = self.rejected = 0

    def flush(self):
        """Recipients of a message that never got as far as its text."""
        if self.accepted or self.rejected:
            count(self.app, "", self.accepted + self.rejected, "refused")
        self.reset()

    async def tell(self, lines):
        self.down_w.write(b"".join(lines))
        await self.down_w.drain()

    async def ask(self, line):
        self.up_w.write(line)
        await self.up_w.drain()
        return await read_reply(self.up_r)

    async def client_line(self):
        return await asyncio.wait_for(self.down_r.readline(), 300)

    async def run(self):
        await self.tell([b"220 mail-count ESMTP\r\n"])
        while True:
            line = await self.client_line()
            if not line:
                return
            verb = line.split()[0].upper() if line.split() else b""
            if verb in (b"STARTTLS", b"BDAT"):
                await self.tell([b"502 5.5.1 not offered here\r\n"])
            elif verb == b"EHLO":
                reply = await self.ask(line)
                if ok(reply):
                    keep = [x for x in reply if not x[4:].upper().startswith((b"STARTTLS", b"PIPELINING", b"CHUNKING"))]
                    keep = [x[:3] + (b" " if i == len(keep) - 1 else b"-") + x[4:] for i, x in enumerate(keep)]
                    reply = keep
                await self.tell(reply)
            elif verb == b"AUTH":
                reply = await self.ask(line)
                while reply[-1].startswith(b"334"):
                    await self.tell(reply)
                    reply = await self.ask(await self.client_line())
                if not ok(reply):
                    count(self.app, "", 0, "refused")
                await self.tell(reply)
            elif verb == b"MAIL":
                self.flush()
                reply = await self.ask(line)
                if not ok(reply):
                    count(self.app, "", 0, "refused")
                await self.tell(reply)
            elif verb == b"RCPT":
                reply = await self.ask(line)
                if ok(reply):
                    self.accepted += 1
                else:
                    self.rejected += 1
                await self.tell(reply)
            elif verb == b"DATA":
                await self.data(line)
            else:
                if verb in (b"RSET", b"QUIT", b"HELO"):
                    self.flush()
                await self.tell(await self.ask(line))
                if verb == b"QUIT":
                    return

    async def data(self, line):
        reply = await self.ask(line)
        await self.tell(reply)
        if not reply[-1].startswith(b"354"):
            self.flush()
            return
        subject, in_headers, in_subject = b"", True, False
        while True:
            chunk = await self.client_line()
            if not chunk:
                raise ConnectionError("client left mid message")
            if in_headers:
                if chunk in (b"\r\n", b"\n"):
                    in_headers = False
                elif chunk[:8].lower() == b"subject:":
                    subject, in_subject = chunk[8:508].strip(), True
                elif in_subject and chunk[:1] in (b" ", b"\t"):
                    subject = (subject + b" " + chunk[:500].strip())[:500]
                else:
                    in_subject = False
            self.up_w.write(chunk)
            await self.up_w.drain()
            if chunk in (b".\r\n", b".\n"):
                break
        subject = subject.decode("utf-8", "replace")
        accepted, rejected = self.accepted, self.rejected
        self.reset()
        try:
            reply = await read_reply(self.up_r)
        except Exception:
            count(self.app, subject, accepted + rejected, "refused")
            raise
        if accepted:
            count(self.app, subject, accepted, "sent" if ok(reply) else "refused")
        if rejected:
            count(self.app, subject, rejected, "refused")
        await self.tell(reply)


async def handle(app, down_r, down_w):
    task = asyncio.current_task()
    active.add(task)
    up_w = session = None
    try:
        try:
            up_r, up_w = await open_upstream()
        except Exception as e:
            print("upstream unreachable:", type(e).__name__, file=sys.stderr, flush=True)
            count(app, "", 0, "refused")
            down_w.write(b"421 4.3.0 mail relay cannot reach the mail service, try again\r\n")
            await down_w.drain()
            return
        session = Session(app, down_r, down_w, up_r, up_w)
        await session.run()
    except Exception as e:
        print(f"{app}: connection ended: {type(e).__name__}", file=sys.stderr, flush=True)
    finally:
        if session:
            session.flush()
        for w in (up_w, down_w):
            if w:
                w.close()
        active.discard(task)


async def health(_reader, writer):
    writer.write(b"ok\n")
    writer.close()


async def main():
    state = os.path.join(DATA_DIR, "state")  # written by the totals service, which is not root
    os.makedirs(state, exist_ok=True)
    os.chmod(state, 0o777)
    servers =[await asyncio.start_server(health, "0.0.0.0", HEALTH_PORT)]
    for port, app in APPS.items():
        servers.append(await asyncio.start_server(
            lambda r, w, app=app: handle(app, r, w), "0.0.0.0", port, limit=1 << 20))
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    print("relaying", APPS, "to", UPSTREAM_HOST, UPSTREAM_PORT, "tls" if UPSTREAM_TLS else "NO TLS", flush=True)
    await stop.wait()
    for s in servers:
        s.close()
    if active:  # let messages in flight finish
        await asyncio.wait(active, timeout=20)


if __name__ == "__main__":
    asyncio.run(main())
