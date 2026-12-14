#!/usr/bin/env python3
"""pluto-resolver: your own Pluto TV playlist, guide and self-healing stream links.

No account, no third-party services, no dependencies (Python 3.8+ standard library only).

    python pluto_resolver.py build   -> channels.json, pluto_us.m3u, pluto_us.xml.gz
    python pluto_resolver.py serve   -> local redirector: /plu-<channelId>.m3u8 -> a fresh Pluto stream link
    python pluto_resolver.py check   -> test every channel's stream and write status.json

Why a local redirector? Pluto stream links carry a short-lived session token, so a static playlist of
finished links goes stale within hours. The playlist therefore points at this helper
(http://127.0.0.1:7878/plu-<id>.m3u8). When Jellyfin tunes a channel the helper makes sure it has a
valid Pluto session, checks that the channel's stream answers, repairs itself if it doesn't
(new session, re-read channel list) and then answers with a redirect to the real stream.
Video never passes through the helper.
"""
import argparse
import base64
import gzip
import http.server
import json
import logging
import logging.handlers
import os
import queue
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape

BOOT_URL = "https://boot.pluto.tv/v4/start"
APP_NAME = "web"
APP_VERSION = "9.0.0"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
DEFAULT_PORT = 7878
LOG = logging.getLogger("pluto")


# --------------------------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------------------------
def http_get(url, headers=None, timeout=20, retries=2):
    """GET with a couple of retries. Returns (status, body_bytes). Never raises for HTTP errors."""
    hdr = {"User-Agent": USER_AGENT}
    if headers:
        hdr.update(headers)
    last = (0, b"")
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=hdr)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            last = (e.code, e.read()[:500])
            if e.code in (400, 401, 403, 404):  # retrying will not help
                return last
        except Exception as e:  # network trouble
            last = (0, str(e).encode())
        time.sleep(0.6 * (attempt + 1))
    return last


def jwt_claims(token):
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part))
    except Exception:
        return {}


def now_utc():
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------------------------
# Pluto session (anonymous). Cached, refreshed before it expires, replaced when it stops working.
# --------------------------------------------------------------------------------------------
class PlutoSession:
    def __init__(self, state_dir):
        self.state_dir = state_dir
        os.makedirs(state_dir, exist_ok=True)
        self.lock = threading.Lock()
        self.client_id = self._load_client_id()
        self.token = None
        self.servers = {}
        self.stitcher_params = ""
        self.refresh_at = 0
        self.booted_at = 0
        self.boot_count = 0
        self._boot_lock = threading.RLock()
        self._last_forced = 0.0

    def _load_client_id(self):
        path = os.path.join(self.state_dir, "state.json")
        try:
            with open(path, "r", encoding="utf-8") as f:
                cid = json.load(f).get("clientID")
                if cid:
                    return cid
        except Exception:
            pass
        cid = str(uuid.uuid4())
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"clientID": cid}, f)
        return cid

    def boot(self):
        """Ask Pluto for a fresh anonymous session. Raises RuntimeError on failure."""
        params = {
            "appName": APP_NAME, "appVersion": APP_VERSION,
            "deviceVersion": "1.0.0", "deviceModel": "web", "deviceMake": "chrome",
            "deviceType": "web", "clientID": self.client_id, "clientModelNumber": "1.0.0",
            "serverSideAds": "false", "drmCapabilities": "widevine:L3",
        }
        status, body = http_get(BOOT_URL + "?" + urllib.parse.urlencode(params))
        if status != 200:
            raise RuntimeError("boot.pluto.tv answered %s: %s" % (status, body[:120]))
        data = json.loads(body)
        token = data.get("sessionToken")
        if not token:
            raise RuntimeError("boot.pluto.tv gave no sessionToken")
        claims = jwt_claims(token)
        exp = claims.get("exp", time.time() + 6 * 3600)
        refresh = data.get("refreshInSec", 28800)
        with self.lock:
            self.token = token
            self.servers = data.get("servers", {})
            self.stitcher_params = data.get("stitcherParams", "")
            self.booted_at = time.time()
            self.refresh_at = min(self.booted_at + refresh, exp - 3600)
            self.boot_count += 1
        LOG.info("Pluto session refreshed (#%d, region %s, valid for %.1f h)",
                 self.boot_count, claims.get("activeRegion", "?"), (self.refresh_at - time.time()) / 3600)

    def ensure(self, force=False):
        with self._boot_lock:
            # many parallel requests can fail at once when Pluto throttles a burst; one new session is
            # enough, so a forced refresh is skipped if a new session was started in the last 5 minutes
            if force and self.token and time.time() - self._last_forced < 300:
                LOG.debug("Skipping forced session refresh (one was done %.0f s ago)", time.time() - self._last_forced)
                force = False
            if force:
                self._last_forced = time.time()
            self._ensure_locked(force)
        return self

    def _ensure_locked(self, force):
        if force or not self.token or time.time() >= self.refresh_at:
            if force:
                LOG.warning("Forcing a new Pluto session")
            # a forced refresh also gets a new device id so a "burned" id cannot keep failing
            if force and self.boot_count > 0:
                self.client_id = str(uuid.uuid4())
                with open(os.path.join(self.state_dir, "state.json"), "w", encoding="utf-8") as f:
                    json.dump({"clientID": self.client_id}, f)
            self.boot()

    def api_get(self, url_path, base_key="channels"):
        self.ensure()
        base = self.servers.get(base_key) or "https://service-channels.clusters.pluto.tv"
        status, body = http_get(base + url_path, {"Authorization": "Bearer " + self.token})
        if status in (401, 403):
            self.ensure(force=True)
            status, body = http_get(base + url_path, {"Authorization": "Bearer " + self.token})
        if status != 200:
            raise RuntimeError("Pluto API %s answered %s" % (url_path.split("?")[0], status))
        return json.loads(body)

    # ---- channel catalogue ------------------------------------------------------------------
    def fetch_channels(self):
        data = self.api_get("/v2/guide/channels?limit=1000&sort=number%3Aasc")
        channels = data["data"] if isinstance(data, dict) else data
        try:
            cats = self.api_get("/v2/guide/categories")
            cats = cats["data"] if isinstance(cats, dict) else cats
            cat_names = {c.get("_id") or c.get("id"): c.get("name") for c in cats}
        except Exception as e:
            LOG.warning("Could not read categories: %s", e)
            cat_names = {}
        out = []
        for c in channels:
            paths = (c.get("stitched") or {}).get("paths") or []
            hls = next((p["path"] for p in paths if p.get("type") == "hls"), None)
            logo = None
            for img in c.get("images") or []:
                if img.get("type") == "colorLogoPNG":
                    logo = img.get("url")
            names = [cat_names.get(i) for i in c.get("categoryIDs") or [] if cat_names.get(i)]
            out.append({
                "id": c["id"], "name": c.get("name", ""), "number": c.get("number"),
                "slug": c.get("slug"), "group": names[0] if names else "Pluto TV",
                "logo": logo or "https://images.pluto.tv/channels/%s/colorLogoPNG.png" % c["id"],
                "summary": c.get("summary", ""), "hls_path": hls,
            })
        return out

    def stream_url(self, channel):
        """The real, current Pluto stream link for a channel (needs a valid session)."""
        self.ensure()
        path = channel.get("hls_path") or "/stitch/hls/channel/%s/master.m3u8" % channel["id"]
        base = self.servers.get("stitcher") or "https://cfd-v4-service-channel-stitcher-use1-1.prd.pluto.tv"
        if not path.startswith("/v2/"):
            path = "/v2" + path
        sep = "&" if self.stitcher_params else ""
        return "%s%s?%s%sjwt=%s&masterJWTPassthrough=true&includeExtendedEvents=true" % (
            base, path, self.stitcher_params, sep, self.token)


def probe_stream(url, timeout=12, tries=3):
    """Does the stream answer with a real playlist that has a playable variant? -> (ok, why)
    Pluto sometimes answers too quickly-repeated requests with an empty playlist, so a failed
    look is retried a couple of times (with a pause) before the stream is called broken."""
    why = "no answer"
    for attempt in range(tries):
        if attempt:
            time.sleep(1.5 * attempt)
        status, body = http_get(url, timeout=timeout, retries=0)
        if status != 200:
            why = "master playlist answered %s" % status
            if status in (401, 403, 404):
                return False, why
            continue
        text = body.decode("utf-8", "replace")
        if not text.startswith("#EXTM3U"):
            why = "master playlist is not an HLS playlist"
            continue
        base = url.split("?")[0].rsplit("/", 1)[0] + "/"
        variants = [l.strip() for l in text.splitlines() if l.strip() and not l.startswith("#")]
        if not variants:
            why = "master playlist has no variants"
            continue
        v = variants[0]
        vurl = v if v.startswith("http") else urllib.parse.urljoin(base, v)
        status, body = http_get(vurl, timeout=timeout, retries=0)
        if status == 200 and b"#EXTINF" in body:
            return True, "ok"
        why = "variant playlist answered %s without segments" % status
    return False, why


# --------------------------------------------------------------------------------------------
# build: channels.json + m3u + XMLTV guide
# --------------------------------------------------------------------------------------------
def build_m3u(channels, base_url):
    lines = ["#EXTM3U"]
    for c in channels:
        name = c["name"].replace('"', "'")
        lines.append('#EXTINF:-1 channel-id="%s" tvg-id="%s" tvg-name="%s" tvg-chno="%s" tvg-logo="%s" group-title="%s",%s' % (
            c["id"], c["id"], name, c["number"], c["logo"], c["group"].replace('"', "'"), c["name"]))
        lines.append("%s/plu-%s.m3u8" % (base_url.rstrip("/"), c["id"]))
    return "\n".join(lines) + "\n"


def xmltv_time(iso):
    d = datetime.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    return d.strftime("%Y%m%d%H%M%S +0000")


def build_xmltv(session, channels, hours):
    start = now_utc().replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    parts = ['<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="pluto-resolver">']
    for c in channels:
        parts.append('<channel id="%s"><display-name>%s</display-name><icon src="%s" /><lcn>%s</lcn></channel>' % (
            escape(c["id"]), escape(c["name"]), escape(c["logo"]), c["number"]))
    ids = [c["id"] for c in channels]
    window = 12  # hours per request
    batches = [ids[i:i + 40] for i in range(0, len(ids), 40)]
    jobs = []
    for b in batches:
        for off in range(0, hours, window):
            jobs.append((b, start + timedelta(hours=off)))

    def fetch(job):
        batch, t0 = job
        q = "/v2/guide/timelines?start=%s&channelIds=%s&duration=%d" % (
            t0.strftime("%Y-%m-%dT%H:%M:%S.000Z"), ",".join(batch), window * 60)
        try:
            return session.api_get(q)["data"]
        except Exception as e:
            LOG.warning("Guide request failed: %s", e)
            return []

    seen = set()
    count = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        for result in pool.map(fetch, jobs):
            for chan in result:
                cid = chan.get("channelId")
                for t in chan.get("timelines", []):
                    key = (cid, t.get("start"))
                    if key in seen:
                        continue
                    seen.add(key)
                    ep = t.get("episode") or {}
                    title = t.get("title") or ep.get("name") or "Pluto TV"
                    p = ['<programme channel="%s" start="%s" stop="%s"><title>%s</title>' % (
                        escape(cid), xmltv_time(t["start"]), xmltv_time(t["stop"]), escape(title))]
                    if ep.get("name") and ep.get("name") != title:
                        p.append("<sub-title>%s</sub-title>" % escape(ep["name"]))
                    if ep.get("description"):
                        p.append("<desc>%s</desc>" % escape(ep["description"]))
                    if ep.get("genre"):
                        p.append("<category>%s</category>" % escape(ep["genre"]))
                    img = (ep.get("series") or {}).get("tile", {}).get("path") if isinstance(ep.get("series"), dict) else None
                    if img:
                        p.append('<icon src="%s" />' % escape(img))
                    if ep.get("season") and ep.get("number"):
                        p.append('<episode-num system="onscreen">S%02dE%02d</episode-num>' % (ep["season"], ep["number"]))
                    p.append("</programme>")
                    parts.append("".join(p))
                    count += 1
    parts.append("</tv>\n")
    LOG.info("Guide: %d programmes for %d channels", count, len(channels))
    return "\n".join(parts), count


def cmd_build(args):
    session = PlutoSession(args.state_dir).ensure()
    channels = session.fetch_channels()
    if args.only_us_numbers:
        channels = [c for c in channels if c["number"] is not None]
    LOG.info("Pluto lists %d channels", len(channels))
    if len(channels) < 50:
        LOG.error("Only %d channels came back - refusing to overwrite the output", len(channels))
        return 2
    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "channels.json"), "w", encoding="utf-8") as f:
        json.dump({"built_at": now_utc().isoformat(), "channels": channels}, f, indent=1)
    with open(os.path.join(args.out, "pluto_us.m3u"), "w", encoding="utf-8", newline="\n") as f:
        f.write(build_m3u(channels, args.base_url))
    if not args.no_guide:
        xml, n = build_xmltv(session, channels, args.hours)
        if n < 500:
            LOG.error("Guide has only %d programmes - not overwriting the old guide", n)
            return 2
        with gzip.open(os.path.join(args.out, "pluto_us.xml.gz"), "wb") as f:
            f.write(xml.encode("utf-8"))
    LOG.info("Wrote files to %s", args.out)
    return 0


# --------------------------------------------------------------------------------------------
# check: test every channel
# --------------------------------------------------------------------------------------------
def cmd_check(args):
    session = PlutoSession(args.state_dir).ensure()
    channels = session.fetch_channels()
    if args.limit:
        channels = channels[:args.limit]

    def one(c):
        ok, why = probe_stream(session.stream_url(c))
        return c, ok, why

    results = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for c, ok, why in pool.map(one, channels):
            results.append({"id": c["id"], "name": c["name"], "number": c["number"], "ok": ok, "why": why})
    # Pluto briefly throttles rapid-fire requests, so a burst of "failures" is often not real.
    # Re-test every failure one at a time, slowly, and only keep the ones that fail again.
    retest = [r for r in results if not r["ok"]]
    if retest:
        LOG.info("%d channels did not answer in the fast pass; re-testing them slowly...", len(retest))
        by_id = {c["id"]: c for c in channels}
        for r in retest:
            time.sleep(1.0)
            ok, why = probe_stream(session.stream_url(by_id[r["id"]]), tries=3)
            r["ok"], r["why"] = ok, why
    failed = [r for r in results if not r["ok"]]
    status = {"checked_at": now_utc().isoformat(), "total": len(results),
              "working": len(results) - len(failed), "failed": failed}
    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "status.json"), "w", encoding="utf-8") as f:
        json.dump(status, f, indent=1)
    LOG.info("Checked %d channels: %d working, %d not", len(results), status["working"], len(failed))
    for r in failed[:30]:
        LOG.info("  not working: %s (%s) - %s", r["name"], r["id"], r["why"])
    return 0


# --------------------------------------------------------------------------------------------
# serve: the local redirector
# --------------------------------------------------------------------------------------------
class Resolver:
    def __init__(self, state_dir):
        self.session = PlutoSession(state_dir)
        self.state_dir = state_dir
        self.channels = {}
        self.channels_loaded = 0
        self.last_unknown_reload = 0
        self.verified = {}          # id -> time of last good check
        self.failures = {}          # id -> {"count", "last", "why"}
        self.lock = threading.Lock()
        self.probe_slots = threading.BoundedSemaphore(3)   # never hammer Pluto with more than 3 checks at once
        self.pending = set()                                # channels waiting for a background check
        self.queue = queue.Queue()
        threading.Thread(target=self._background_checker, daemon=True).start()

    def load_channels(self, force=False):
        with self.lock:
            if not force and self.channels and time.time() - self.channels_loaded < 6 * 3600:
                return
        try:
            chans = self.session.fetch_channels()
        except Exception as e:
            LOG.error("Could not read the channel list: %s", e)
            return
        if len(chans) < 50:
            LOG.error("Channel list looks too short (%d) - keeping the old one", len(chans))
            return
        with self.lock:
            self.channels = {c["id"]: c for c in chans}
            self.channels_loaded = time.time()
        LOG.info("Channel list loaded: %d channels", len(chans))

    def resolve(self, cid):
        """-> (status_code, redirect_url_or_message)"""
        self.load_channels()
        ch = self.channels.get(cid)
        if ch is None and time.time() - self.last_unknown_reload > 300:
            self.last_unknown_reload = time.time()
            self.load_channels(force=True)           # self-heal: maybe it is new
            ch = self.channels.get(cid)
        if ch is None:
            self._fail(cid, "not in Pluto's channel list any more")
            return 404, "Channel %s is not in Pluto's channel list" % cid
        # Fast path: answer at once (players and checkers give up after ~10 s), and verify the channel
        # in the background. Only a channel that recently failed gets the slow check-and-heal path.
        recently_bad = cid in self.failures and time.time() - self._ts(self.failures[cid]) < 600
        if not recently_bad:
            if time.time() - self.verified.get(cid, 0) > 600 and cid not in self.pending:
                self.pending.add(cid)
                self.queue.put(cid)
            return 302, self.session.stream_url(ch)
        ok, why = False, ""
        for attempt in range(3):
            if attempt == 1:
                self.session.ensure(force=True)       # self-heal: brand new session
            if attempt == 2:
                self.load_channels(force=True)        # self-heal: re-read channel paths
                ch = self.channels.get(cid, ch)
            try:
                url = self.session.stream_url(ch)
                with self.probe_slots:
                    ok, why = probe_stream(url)
            except Exception as e:
                ok, why = False, str(e)
            if ok:
                break
            time.sleep(2 * (attempt + 1))        # Pluto throttles bursts: wait a bit before trying again
            LOG.warning("%s (%s): %s - attempt %d", ch["name"], cid, why, attempt + 1)
        if not ok:
            self._fail(cid, why)
            return 503, "Pluto stream for %s is not answering: %s" % (ch["name"], why)
        self.verified[cid] = time.time()
        if cid in self.failures:
            LOG.info("%s (%s): working again", ch["name"], cid)
            self.failures.pop(cid, None)
        return 302, url

    @staticmethod
    def _ts(f):
        try:
            return datetime.fromisoformat(f["last"]).timestamp()
        except Exception:
            return 0

    def _background_checker(self):
        """Quietly test channels that were handed out, one at a time, so the status page stays honest."""
        while True:
            cid = self.queue.get()
            try:
                ch = self.channels.get(cid)
                if ch is None:
                    continue
                ok, why = False, ""
                for attempt in range(3):
                    try:
                        ok, why = probe_stream(self.session.stream_url(ch), tries=1)
                    except Exception as e:
                        ok, why = False, str(e)
                    if ok:
                        break
                    time.sleep(3)
                if ok:
                    self.verified[cid] = time.time()
                    if cid in self.failures:
                        LOG.info("%s (%s): working again", ch["name"], cid)
                        self.failures.pop(cid, None)
                else:
                    LOG.warning("%s (%s): %s (background check)", ch["name"], cid, why)
                    self._fail(cid, why)
            except Exception as e:
                LOG.debug("background check error: %s", e)
            finally:
                self.pending.discard(cid)
                time.sleep(0.7)        # gentle on Pluto: about one check a second

    def _fail(self, cid, why):
        f = self.failures.setdefault(cid, {"count": 0})
        f["count"] += 1
        f["last"] = now_utc().isoformat()
        f["why"] = why
        try:
            with open(os.path.join(self.state_dir, "dead-channels.json"), "w", encoding="utf-8") as fh:
                json.dump(self.failures, fh, indent=1)
        except Exception:
            pass

    def status(self):
        s = self.session
        return {"channels_known": len(self.channels), "session_boots": s.boot_count,
                "session_age_min": round((time.time() - s.booted_at) / 60, 1) if s.booted_at else None,
                "channels_with_problems": self.failures}


def make_handler(resolver):
    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = "pluto-resolver"

        def log_message(self, fmt, *a):  # use our logger, not stderr
            LOG.debug("%s - %s", self.address_string(), fmt % a)

        def _send(self, code, body, ctype="text/plain; charset=utf-8", extra=None):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if path == "/health":
                return self._send(200, "ok")
            if path == "/status":
                return self._send(200, json.dumps(resolver.status(), indent=1), "application/json")
            name = path.rsplit("/", 1)[-1]
            if name.endswith(".m3u8"):
                cid = name[:-5]
                if cid.startswith("plu-"):
                    cid = cid[4:]
                try:
                    code, val = resolver.resolve(cid)
                except Exception as e:
                    LOG.exception("resolve failed")
                    code, val = 500, "internal error: %s" % e
                if code == 302:
                    return self._send(302, "", extra={"Location": val, "Cache-Control": "no-store"})
                return self._send(code, val)
            return self._send(404, "unknown path")

    return Handler


class ThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 1024      # Python's default is 5; a checker opening hundreds of links at once overflowed it on Windows


def cmd_serve(args):
    resolver = Resolver(args.state_dir)
    try:
        resolver.session.ensure()
        resolver.load_channels(force=True)
    except Exception as e:
        LOG.error("Pluto is not reachable yet (%s); will keep trying when a channel is requested", e)
    srv = ThreadingServer((args.host, args.port), make_handler(resolver))
    LOG.info("pluto-resolver listening on http://%s:%d  (try /health and /status)", args.host, args.port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


# --------------------------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description="Your own Pluto TV playlist, guide and self-healing stream links.")
    ap.add_argument("--state-dir", default=os.environ.get("PLUTO_STATE_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "state")))
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="write channels.json, pluto_us.m3u and pluto_us.xml.gz")
    b.add_argument("--out", default="out")
    b.add_argument("--base-url", default="http://127.0.0.1:%d" % DEFAULT_PORT,
                   help="where the helper listens; becomes the stream address in the m3u")
    b.add_argument("--hours", type=int, default=36, help="hours of guide data")
    b.add_argument("--no-guide", action="store_true")
    b.add_argument("--only-us-numbers", action="store_true")
    b.set_defaults(fn=cmd_build)

    c = sub.add_parser("check", help="test every channel's stream")
    c.add_argument("--out", default="out")
    c.add_argument("--workers", type=int, default=3)
    c.add_argument("--limit", type=int, default=0)
    c.set_defaults(fn=cmd_check)

    s = sub.add_parser("serve", help="run the local redirector")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=DEFAULT_PORT)
    s.set_defaults(fn=cmd_serve)

    args = ap.parse_args(argv)
    os.makedirs(args.state_dir, exist_ok=True)
    handlers = [logging.StreamHandler(sys.stdout),
                logging.handlers.RotatingFileHandler(os.path.join(args.state_dir, "resolver.log"),
                                                     maxBytes=1_000_000, backupCount=3, encoding="utf-8")]
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S", handlers=handlers)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
