#!/usr/bin/env python3
"""
Inject a vocabulary prompt into Nextcloud's speech-to-text requests.

Whisper takes an optional prompt that biases decoding toward expected words.
Measured on identical audio 2026-08-29: without it, base-en wrote "Chata Nuga",
"Chatahoga" and "Chata Nougah" on three of four runs; with it, "Chattanooga".

We cannot set it where it belongs. LocalAI reads the prompt from the REQUEST
only -- `prompt := c.FormValue("prompt")`, with no model-config fallback, unlike
`language` and `translate` which do fall back. And integration_openai has no
setting for an STT prompt, so Nextcloud never sends one. This sits between them
and adds it.

Deliberately does NOT parse the multipart body. It reads the boundary from the
Content-Type and splices one extra part on the front, which is valid multipart
and cannot corrupt the audio payload -- the failure mode a parse-and-rebuild
would risk on every recording.

STREAMS the body through in fixed-size blocks and never holds a recording in
memory. The first version read the whole upload with rfile.read(length), which
worked on the short test clips it was written against and failed on the first
real meeting: a 278 MB recording into a 128 MB container, surfacing to Nextcloud
as "cURL error 56: Recv failure: Connection reset by peer" with nothing in this
process's own log, because the request died mid-body rather than raising. Memory
here is now flat regardless of recording length; a two-hour call is the same
cost as a two-minute one.
"""
import hmac
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

UPSTREAM = os.environ.get("UPSTREAM", "http://localai:8080")
PROMPT = os.environ.get("STT_PROMPT", "").strip()
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "9040"))
# Whisper's prompt window is small; overlong prompts crowd out the audio context
# and start leaking into the transcript. Keep it to vocabulary.
MAX_PROMPT = int(os.environ.get("STT_PROMPT_MAX_CHARS", "800"))
# Streaming block size. Flat memory: this is the most of a recording held at once.
BLOCK = int(os.environ.get("STT_STREAM_BLOCK", "1048576"))
# A transcript, not a media file. Bounded so the response cannot blow up the proxy.
MAX_RESPONSE = int(os.environ.get("STT_MAX_RESPONSE", str(32 * 1024 * 1024)))
# whisper-base on CPU runs slower than realtime. A two-hour recording is the
# planning ceiling, so the default allows four hours of processing rather than
# the 30 minutes that silently bounded the first version.
UPSTREAM_TIMEOUT = int(os.environ.get("STT_UPSTREAM_TIMEOUT", "14400"))
FFMPEG = os.environ.get("FFMPEG_BIN", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE_BIN", "ffprobe")
FFMPEG_TIMEOUT = int(os.environ.get("STT_FFMPEG_TIMEOUT", "3600"))
TMPDIR = os.environ.get("STT_TMPDIR", "/tmp")
# Access key. When set, a request must carry "Authorization: Bearer <key>" or it
# gets 401 before any of its body is read, so a keyless caller costs no processor
# time once the proxy has a public name. Unset keeps the old open behaviour.
API_KEY = os.environ.get("STT_API_KEY", "").strip()


# ---- speaker names (card 113, ticket 66) ---------------------------------------
# The recorder writes when each person's own microphone was active into the
# recording as one tag, SPEAKING: {"v":1,"ev":[[seconds, "display name",
# 1 starts / 0 stops], ...]}. Names come from that and from nothing else: each
# word's time is matched to whose microphone was active then. For such a recording
# the speech model is asked for word times and told not to guess at voices. The
# words are the transcriber's own; only where a line breaks and whose name it
# carries is decided here. A recording without the tag goes through untouched.
#
# A microphone is reported late, more when it stops than when it starts (the
# browser waits for half a second of quiet, then another second, before "stopped").
NAME_LEAD = float(os.environ.get("STT_NAME_LEAD", "1.0"))     # seconds a start is moved back
NAME_TRIM = float(os.environ.get("STT_NAME_TRIM", "2.2"))     # seconds a stop is moved back
NAME_PAUSE = float(os.environ.get("STT_NAME_PAUSE", "0.15"))  # a longer pause lets the name change
# Talked over: when two microphones cover a stretch about equally (the second has
# at least this share of the first), it stays with whoever was already talking.
NAME_TIE = float(os.environ.get("STT_NAME_TIE", "0.75"))
NAME_NEAR = float(os.environ.get("STT_NAME_NEAR", "2.0"))     # no microphone active: the nearest this close
NAME_MAX_LEN = 60
# What the proxy sets itself on a recording it will name.
NAME_FIELDS = ("diarize", "timestamp_granularities", "timestamp_granularities[]")


def _clean_name(name):
    name = re.sub(r"[\x00-\x1f\x7f:\s]+", " ", str(name)).strip()
    return name[:NAME_MAX_LEN].strip()


def marks(events):
    """The usable events of the tag as (seconds, name, 1|0), oldest first."""
    out = []
    for ev in events:
        try:
            seconds, name, flag = float(ev[0]), _clean_name(ev[1]), int(ev[2])
        except (IndexError, KeyError, TypeError, ValueError):
            continue
        if name:
            out.append((seconds, name, flag))
    return sorted(out, key=lambda m: m[0])


def speaking_intervals(events, end_of_audio):
    """{name: [[start, end], ...]}: when each microphone was active, late reports allowed for."""
    open_at, out = {}, {}
    for seconds, name, flag in marks(events):
        if flag and name not in open_at:
            open_at[name] = seconds - NAME_LEAD
        elif not flag and name in open_at:
            start = open_at.pop(name)
            out.setdefault(name, []).append([start, max(start + 0.1, seconds - NAME_TRIM)])
    for name, start in open_at.items():
        out.setdefault(name, []).append([start, end_of_audio])
    return out


def _overlap(a0, a1, intervals):
    return sum(max(0.0, min(a1, b1) - max(a0, b0)) for b0, b1 in intervals)


def _stretches(units):
    """Indexes of units said in one go: cut at a pause and after the end of a sentence."""
    stretch = [0]
    for i in range(1, len(units)):
        before = units[i - 1]
        if (units[i]["start"] - before["end"] > NAME_PAUSE
                or before["text"].rstrip().endswith((".", "?", "!"))):
            yield stretch
            stretch = []
        stretch.append(i)
    yield stretch


def name_units(units, intervals):
    """One name (or None) for each word, from the microphones alone."""
    names, last = [None] * len(units), None
    for stretch in _stretches(units):
        a0 = units[stretch[0]]["start"]
        a1 = max(units[stretch[-1]]["end"], a0 + 0.08)
        cover = {name: _overlap(a0, a1, spans) for name, spans in intervals.items()}
        most = max(cover.values())
        if most > 0:
            close = [name for name in cover if cover[name] >= NAME_TIE * most]
            pick = last if last in close else max(close, key=cover.get)
        else:
            gap, who = min((max(b0 - a1, a0 - b1), name)
                           for name, spans in intervals.items() for b0, b1 in spans)
            pick = who if gap <= NAME_NEAR else None
        for i in stretch:
            names[i] = pick
        last = pick or last
    return names


def _unit(item):
    return {"start": float(item.get("start") or 0), "end": float(item.get("end") or 0),
            "text": str(item.get("text") or "").strip()}


def name_the_speakers(response, events):
    """Rebuild the lines of a verbose_json transcription with a name on each.

    Returns (response, names used). The words, joined, are what the lines said before.
    """
    segments = response.get("segments") if isinstance(response, dict) else None
    if not isinstance(segments, list):
        return response, []
    lines = [_unit(sg) for sg in segments if isinstance(sg, dict)]
    lines = [line for line in lines if line["text"]]
    words = [_unit(w) for w in response.pop("words", None) or [] if isinstance(w, dict)]
    said = " ".join(line["text"] for line in lines).split()
    # Word times are used only when they spell out exactly what the lines say;
    # otherwise each line is named whole.
    units = words if [w["text"] for w in words] == said else lines
    if not units:
        return response, []
    intervals = speaking_intervals(events, max(u["end"] for u in units))
    if not intervals:
        return response, []
    built = []
    for unit, name in zip(units, name_units(units, intervals)):
        if built and built[-1].get("speaker") == name:
            built[-1]["end"] = unit["end"]
            built[-1]["text"] += " " + unit["text"]
            continue
        line = {"id": len(built), "start": unit["start"], "end": unit["end"], "text": unit["text"]}
        if name:
            line["speaker"] = name
        built.append(line)
    response["segments"] = built
    log("  names from talking marks: %d %s, %d lines" %
        (len(units), "words" if units is words else "whole lines", len(built)))
    return response, sorted({line["speaker"] for line in built if "speaker" in line})


def read_speaking_tag(path):
    """The recorder's SPEAKING tag as a list of events, or [] when there is none."""
    try:
        r = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format_tags:stream_tags", "-of", "json", path],
                           capture_output=True, timeout=120)
        info = json.loads(r.stdout or b"{}")
    except Exception:                                   # noqa: BLE001
        return []
    tags = dict(info.get("format", {}).get("tags", {}))
    for st in info.get("streams", []):
        tags.update(st.get("tags", {}))
    for k, v in tags.items():
        if k.upper() == "SPEAKING":
            try:
                data = json.loads(v)
                return data.get("ev", []) if data.get("v") == 1 else []
            except Exception:                           # noqa: BLE001
                return []
    return []


def key_ok(header_value):
    """True when no key is configured, or the header carries exactly that key."""
    if not API_KEY:
        return True
    value = (header_value or "").strip()
    if not value.lower().startswith("bearer "):
        return False
    return hmac.compare_digest(value[7:].strip().encode(), API_KEY.encode())

_up = urlsplit(UPSTREAM)
UP_HOST, UP_PORT = _up.hostname, _up.port or 80


def log(msg):
    print(msg, file=sys.stderr, flush=True)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "stt-prompt-proxy"

    def log_message(self, fmt, *args):
        log("  %s" % (fmt % args))

    # ---- multipart helpers ---------------------------------------------------
    # Scan on DISK, never in memory. The body is a recording; a two-hour call is
    # the planning ceiling and none of it is held.

    @staticmethod
    def _split_parts(path, boundary):
        """Yield (headers_bytes, start, end) for each part, by byte offset."""
        delim = b"--" + boundary
        with open(path, "rb") as f:
            data_positions, buf, pos = [], b"", 0
            while True:
                chunk = f.read(BLOCK)
                if not chunk:
                    break
                buf += chunk
                while True:
                    i = buf.find(delim)
                    if i < 0:
                        break
                    data_positions.append(pos + i)
                    buf = buf[i + len(delim):]
                    pos = pos + i + len(delim)
                keep = len(delim)
                if len(buf) > keep:
                    pos += len(buf) - keep
                    buf = buf[-keep:]
        with open(path, "rb") as f:
            for n, off in enumerate(data_positions[:-1]):
                f.seek(off + len(delim))
                head = f.read(8192)
                if head.startswith(b"--"):
                    continue
                hdr_end = head.find(b"\r\n\r\n")
                if hdr_end < 0:
                    continue
                headers = head[:hdr_end]
                body_start = off + len(delim) + hdr_end + 4
                body_end = data_positions[n + 1] - 2   # strip the CRLF before the delimiter
                yield headers, body_start, body_end

    def _transcode(self, src, dst):
        """webm/mkv -> 16 kHz mono wav, which is what whisper wants anyway."""
        cmd = [FFMPEG, "-nostdin", "-loglevel", "error", "-y", "-i", src,
               "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", dst]
        r = subprocess.run(cmd, capture_output=True, timeout=FFMPEG_TIMEOUT)
        if r.returncode != 0 or not os.path.exists(dst) or os.path.getsize(dst) == 0:
            raise IOError("ffmpeg failed rc=%s: %s"
                          % (r.returncode, r.stderr.decode("utf-8", "replace")[:300]))
        return os.path.getsize(dst)

    def _relay(self, method):
        if not key_ok(self.headers.get("Authorization")):
            self.close_connection = True
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        length =int(self.headers.get("Content-Length") or 0)
        ctype = self.headers.get("Content-Type", "")
        is_stt = (method == "POST"
                  and "audio/transcriptions" in self.path
                  and ctype.startswith("multipart/form-data")
                  and "boundary=" in ctype)

        tmpdir = None
        self._events = None      # one connection can carry many requests; never carry names across
        try:
            if is_stt and length > 0:
                tmpdir = tempfile.mkdtemp(prefix="stt-", dir=TMPDIR)
                raw = os.path.join(tmpdir, "upload.bin")
                remaining = length
                with open(raw, "wb") as out:
                    while remaining > 0:
                        chunk = self.rfile.read(min(BLOCK, remaining))
                        if not chunk:
                            raise IOError("client stopped sending with %d of %d bytes to go"
                                          % (remaining, length))
                        out.write(chunk)
                        remaining -= len(chunk)
                body_path, body_ctype = self._rebuild(tmpdir, raw, ctype, length)
                with open(body_path, "rb") as bf:
                    self._forward(method, bf, os.path.getsize(body_path), body_ctype)
            else:
                self._forward(method, self.rfile, length, ctype)
        except Exception as exc:                       # noqa: BLE001
            log("  error after %d byte body: %s" % (length, exc))
            try:
                self.send_response(502)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
            except Exception:                          # noqa: BLE001
                pass
        finally:
            self._events = None
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)

    def _rebuild(self, tmpdir, raw, ctype, length):
        """Extract the audio, transcode it, and re-emit a small multipart body."""
        boundary = ctype.split("boundary=", 1)[1].split(";")[0].strip().strip('"')
        nb = uuid.uuid4().hex
        out_path = os.path.join(tmpdir, "body.bin")
        media = os.path.join(tmpdir, "media")
        wav = os.path.join(tmpdir, "audio.wav")
        seen_prompt = False
        fields = []

        with open(raw, "rb") as f:
            for headers, start, end in self._split_parts(raw, boundary.encode()):
                disp = headers.decode("utf-8", "replace")
                name = re.search(r'name="([^"]*)"', disp)
                name = name.group(1) if name else ""
                if name == "prompt":
                    seen_prompt = True
                if "filename=" in disp:
                    f.seek(start)
                    left = end - start
                    with open(media, "wb") as mf:
                        while left > 0:
                            c = f.read(min(BLOCK, left))
                            if not c:
                                break
                            mf.write(c)
                            left -= len(c)
                else:
                    f.seek(start)
                    fields.append((name, f.read(max(0, min(end - start, 65536)))))

        if not os.path.exists(media):
            raise IOError("no file part found in the upload")
        before = os.path.getsize(media)
        self._events = read_speaking_tag(media)
        log("  speaking tag: %d changes" % len(self._events))
        after = self._transcode(media, wav)
        log("  transcoded %d -> %d bytes (%.1f%% of original)"
            % (before, after, after * 100.0 / max(before, 1)))
        os.remove(media)

        # A recording with talking marks is named from them: ask for word times, no voice guessing.
        if (("response_format", b"verbose_json") in fields
                and any(flag for _, _, flag in marks(self._events))):
            fields = [f for f in fields if f[0] not in NAME_FIELDS]
            fields += [("diarize", b"false"), ("timestamp_granularities[]", b"word")]
        else:
            self._events = None

        with open(out_path, "wb") as o:
            for name, val in fields:
                o.write(b"--" + nb.encode() + b"\r\n")
                o.write(('Content-Disposition: form-data; name="%s"\r\n\r\n' % name).encode())
                o.write(val + b"\r\n")
            if PROMPT and not seen_prompt:
                o.write(b"--" + nb.encode() + b"\r\n")
                o.write(b'Content-Disposition: form-data; name="prompt"\r\n\r\n')
                o.write(PROMPT[:MAX_PROMPT].encode() + b"\r\n")
            o.write(b"--" + nb.encode() + b"\r\n")
            o.write(b'Content-Disposition: form-data; name="file"; filename="audio.wav"\r\n')
            o.write(b"Content-Type: audio/wav\r\n\r\n")
            with open(wav, "rb") as wf:
                shutil.copyfileobj(wf, o, BLOCK)
            o.write(b"\r\n--" + nb.encode() + b"--\r\n")
        os.remove(wav)
        return out_path, "multipart/form-data; boundary=%s" % nb

    def _forward(self, method, body_file, body_len, ctype):
        conn = http.client.HTTPConnection(UP_HOST, UP_PORT, timeout=UPSTREAM_TIMEOUT)
        try:
            conn.putrequest(method, self.path, skip_host=True, skip_accept_encoding=True)
            for k, v in self.headers.items():
                if k.lower() in ("content-length", "host", "connection",
                                 "transfer-encoding", "expect", "content-type"):
                    continue
                conn.putheader(k, v)
            conn.putheader("Host", "%s:%d" % (UP_HOST, UP_PORT))
            if ctype:
                conn.putheader("Content-Type", ctype)
            conn.putheader("Content-Length", str(body_len))
            conn.endheaders()
            remaining = body_len
            while remaining > 0:
                chunk = body_file.read(min(BLOCK, remaining))
                if not chunk:
                    raise IOError("body ended early with %d bytes to go" % remaining)
                conn.send(chunk)
                remaining -= len(chunk)
            resp = conn.getresponse()
            payload = resp.read(MAX_RESPONSE + 1)
            if len(payload) > MAX_RESPONSE:
                raise IOError("upstream response exceeded %d bytes" % MAX_RESPONSE)
            events = getattr(self, "_events", None)
            if events and resp.status == 200:
                try:
                    doc, names = name_the_speakers(json.loads(payload), events)
                    payload = json.dumps(doc, ensure_ascii=False).encode("utf-8")
                    log("  speaker names: %d people (%s)" % (len(names), ", ".join(names)[:200]))
                except Exception as exc:                # noqa: BLE001
                    log("  speaker names skipped: %s" % exc)
        finally:
            try:
                conn.close()
            except Exception:                          # noqa: BLE001
                pass
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() in ("transfer-encoding", "connection", "content-length"):
                continue
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        self._relay("POST")

    def do_GET(self):
        self._relay("GET")


if __name__ == "__main__":
    log("stt-prompt-proxy -> %s on :%d; prompt %s; ffmpeg=%s"
        % (UPSTREAM, LISTEN_PORT,
           ("set, %d chars" % len(PROMPT)) if PROMPT else "EMPTY",
           shutil.which(FFMPEG) or "MISSING"))
    ThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), Handler).serve_forever()
