"""Squirtle Clips stats: views from YouTube, TikTok, Instagram and the Facebook page in one page.

Python 3.10+, standard library only.

  python stats.py setup youtube|meta|tiktok   save an app's id and secret (asks for them)
  python stats.py setup youtube FILE.json     or read them from Google's downloaded client file
  python stats.py login youtube|meta|tiktok   sign in once in the browser; keeps the token
  python stats.py login KEY-tiktok|KEY-meta   sign in to an extra channel's accounts, KEY = iris or rue (YouTube needs none)
  python stats.py fetch                       read today's numbers from every platform that is due
  python stats.py fetch --all                 ignore the per-platform intervals and read every platform now
  python stats.py build                       write out/dashboard.html from the saved history
  python stats.py open                        build, then open it in the browser
  python stats.py demo                        fill the history with sample data (to try the page)
  python stats.py status                      what's connected

Secrets and tokens live in ~/.squirtle-dashboard/ (never in this folder, so it can be shared).
Numbers are saved per day in data/history.json, so the page can draw views over time.
A scheduled task runs fetch every 5 minutes (each platform has its own minimum interval, see INTERVALS);
when a platform fails, its last good numbers stay on the page, marked with when they're from.
"""
import base64, datetime as dt, hashlib, html, http.server, json, os, pathlib, random, re, secrets
import sys, threading, time, urllib.error, urllib.parse, urllib.request, webbrowser


def utc_stamp(value):
    """API post time (ISO text like 2026-12-18T20:34:00+0000 / ...Z, or a unix number) -> '...Z' UTC text."""
    try:
        if isinstance(value, (int, float)):
            t = dt.datetime.fromtimestamp(value, dt.timezone.utc)
        else:
            text = str(value).strip().replace("Z", "+00:00")
            if len(text) > 5 and text[-5] in "+-" and text[-3] != ":":
                text = text[:-2] + ":" + text[-2:]
            t = dt.datetime.fromisoformat(text)
            if t.tzinfo is None:
                t = t.replace(tzinfo=dt.timezone.utc)
        return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OSError):
        return None

HERE = pathlib.Path(__file__).resolve().parent
PRIVATE = pathlib.Path.home() / ".squirtle-dashboard"
CONFIG = PRIVATE / "config.json"      # app ids and secrets you created
TOKENS = PRIVATE / "tokens.json"      # sign-in tokens
HISTORY = HERE / "data" / "history.json"
OUT = HERE / "out" / "dashboard.html"
PORT = 8765
GRAPH = "https://graph.facebook.com/v23.0"
PLATFORMS = ("youtube", "tiktok", "instagram", "facebook")
LOCK = HERE / "data" / "fetch.lock"
LOG = HERE / "data" / "fetch.log"
# minimum minutes between fetches of each platform (override with "intervals" in config.json).
INTERVALS = {"youtube": 5, "tiktok": 5, "instagram": 5, "facebook": 5}
# Instagram and Facebook make about one call per video per fetch and share Meta's rate budget. Meta says in each
# answer how much of it is used (%); past these levels they slow down by themselves: {percent: minutes}.
META_SLOWDOWN = {25: 15, 50: 60}
USAGE = {}               # highest usage % Meta reported in this run, per header


# ---------- small helpers ----------
def load(p, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_atomic(p, text):
    """Write to a temp file, then swap it in, so a crash or a page reloading mid-write never sees half a file."""
    p = pathlib.Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    for i in range(5):
        try:
            os.replace(tmp, p)
            return
        except PermissionError:   # Windows: a browser or antivirus may hold the file for a moment
            time.sleep(0.5 * (i + 1))
    os.replace(tmp, p)


def save(p, data):
    write_atomic(p, json.dumps(data, indent=2))


def note_usage(headers):
    """Meta reports how much of its rate budget the app has used (percent, rolling hour) in these headers."""
    for h in ("x-app-usage", "x-business-use-case-usage", "x-ad-account-usage"):
        raw = headers.get(h) if headers else None
        if not raw:
            continue
        try:
            j = json.loads(raw)
        except json.JSONDecodeError:
            continue
        items = [j] if h == "x-app-usage" else [x for v in j.values() for x in (v if isinstance(v, list) else [v])]
        pct = max([v for it in items for k, v in it.items() if isinstance(v, (int, float))
                   and k in ("call_count", "total_cputime", "total_time", "acc_id_util_pct")] or [0])
        USAGE[h] = max(USAGE.get(h, 0), pct)


def call(method, url, params=None, data=None, headers=None, as_json=None):
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    body = None
    headers = dict(headers or {})
    if as_json is not None:
        body = json.dumps(as_json).encode()
        headers["Content-Type"] = "application/json"
    elif data is not None:
        body = urllib.parse.urlencode(data).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            note_usage(r.headers)
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        note_usage(e.headers)
        text = e.read().decode(errors="replace")
        raise RuntimeError(f"{method} {url.split('?')[0]} -> {e.code}: {text[:400]}") from None


def wait_for_code(auth_url, host="127.0.0.1"):
    """Opens the sign-in page and waits for the platform to send the browser back here with ?code=..."""
    got = {}

    class H(http.server.BaseHTTPRequestHandler):
        timeout = 5   # Chrome opens spare empty connections; don't wait on them forever

        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "code" in q or "error" in q:
                got.update({k: v[0] for k, v in q.items()})
                msg = "Signed in. You can close this tab." if "code" in q else f"Sign-in failed: {q}"
            else:
                msg = "Waiting for sign-in..."
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(f"<h2 style='font-family:sans-serif'>{html.escape(msg)}</h2>".encode())

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer((host, PORT), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print("Opening the sign-in page. If it doesn't open, paste this into the browser:\n" + auth_url, flush=True)
    (PRIVATE / "last_login_url.txt").write_text(auth_url, encoding="utf-8")
    if not os.environ.get("NO_BROWSER"):
        webbrowser.open(auth_url)
    t0 = time.time()
    while not got and time.time() - t0 < 300:
        time.sleep(0.3)
    srv.shutdown()
    if "code" not in got:
        raise SystemExit(f"No sign-in code came back ({got or 'timed out after 5 minutes'}).")
    return got


def need(cfg, name, *keys):
    c = cfg.get(name) or {}
    if not all(c.get(k) for k in keys):
        raise SystemExit(f"{name} isn't set up yet: run  python stats.py setup {name}")
    return c


# ---------- YouTube (Data API v3) ----------
YT_SCOPE = "https://www.googleapis.com/auth/youtube.readonly"
YT_REDIRECT = f"http://127.0.0.1:{PORT}/"


def yt_login(cfg, tok):
    c = need(cfg, "youtube", "client_id", "client_secret")
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": c["client_id"], "redirect_uri": YT_REDIRECT, "response_type": "code", "scope": YT_SCOPE,
        "access_type": "offline", "prompt": "consent", "code_challenge": challenge, "code_challenge_method": "S256"})
    code = wait_for_code(url)["code"]
    t = call("POST", "https://oauth2.googleapis.com/token", data={
        "client_id": c["client_id"], "client_secret": c["client_secret"], "code": code, "code_verifier": verifier,
        "grant_type": "authorization_code", "redirect_uri": YT_REDIRECT})
    tok["youtube"] = {"refresh_token": t["refresh_token"]}


def yt_fetch(cfg, tok, channel=None):
    """The signed-in channel, or any other channel by its id (its public numbers need no sign-in of their own)."""
    c = need(cfg, "youtube", "client_id", "client_secret")
    y = tok["youtube"]
    if not y.get("access_token") or time.time() > y.get("expires_at", 0):
        # access tokens last 1 h; the refresh token keeps working as long as the Google app is "In production"
        t = call("POST", "https://oauth2.googleapis.com/token", data={
            "client_id": c["client_id"], "client_secret": c["client_secret"],
            "refresh_token": y["refresh_token"], "grant_type": "refresh_token"})
        y.update(access_token=t["access_token"], expires_at=time.time() + int(t.get("expires_in", 3600)) - 300)
        if t.get("refresh_token"):
            y["refresh_token"] = t["refresh_token"]
    h = {"Authorization": "Bearer " + y["access_token"]}
    api = "https://www.googleapis.com/youtube/v3/"
    ch = call("GET", api + "channels", {"part": "snippet,statistics,contentDetails", **({"id": channel} if channel else {"mine": "true"})},
              headers=h)["items"][0]
    uploads = ch["contentDetails"]["relatedPlaylists"]["uploads"]
    ids, page, st = [], None, ch["statistics"]
    while True:
        p = {"part": "contentDetails", "playlistId": uploads, "maxResults": 50}
        if page:
            p["pageToken"] = page
        try:
            r = call("GET", api + "playlistItems", p, headers=h)
        except RuntimeError as e:   # a channel with no videos yet has no uploads list
            if "404" in str(e) and st.get("videoCount", "0") == "0":
                break
            raise
        ids += [i["contentDetails"]["videoId"] for i in r.get("items", [])]
        page = r.get("nextPageToken")
        if not page:
            break
    videos = []
    for k in range(0, len(ids), 50):
        r = call("GET", api + "videos", {"part": "snippet,statistics", "id": ",".join(ids[k:k + 50])}, headers=h)
        for v in r.get("items", []):
            s = v["statistics"]
            th = v["snippet"].get("thumbnails", {})
            videos.append({"id": v["id"], "title": v["snippet"]["title"], "posted": v["snippet"]["publishedAt"][:10],
                           "posted_at": utc_stamp(v["snippet"]["publishedAt"]),
                           "url": f"https://youtube.com/shorts/{v['id']}", "views": int(s.get("viewCount", 0)),
                           "likes": int(s.get("likeCount", 0)), "comments": int(s.get("commentCount", 0)),
                           "_img": (th.get("high") or th.get("medium") or th.get("default") or {}).get("url")})
    av = ch["snippet"].get("thumbnails", {})
    return {"account": ch["snippet"]["title"], "followers": int(st.get("subscriberCount", 0)), "videos": videos,
            "_avatar": (av.get("medium") or av.get("default") or {}).get("url")}


# ---------- Instagram + Facebook page (Meta Graph API) ----------
META_SCOPES = "pages_show_list,pages_read_engagement,read_insights,instagram_basic,instagram_manage_insights"
META_REDIRECT = f"http://localhost:{PORT}/"


def meta_login(cfg, tok):
    c = need(cfg, "meta", "app_id", "app_secret")
    state = secrets.token_urlsafe(16)
    url = "https://www.facebook.com/v23.0/dialog/oauth?" + urllib.parse.urlencode({
        "client_id": c["app_id"], "redirect_uri": META_REDIRECT, "scope": META_SCOPES,
        "response_type": "code", "state": state})
    got = wait_for_code(url, host="localhost")
    if got.get("state") != state:
        raise SystemExit("Sign-in answer didn't match (state); try again.")
    short = call("GET", GRAPH + "/oauth/access_token", {
        "client_id": c["app_id"], "client_secret": c["app_secret"], "redirect_uri": META_REDIRECT, "code": got["code"]})
    long = call("GET", GRAPH + "/oauth/access_token", {
        "grant_type": "fb_exchange_token", "client_id": c["app_id"], "client_secret": c["app_secret"],
        "fb_exchange_token": short["access_token"]})
    user_token = long["access_token"]
    save(PRIVATE / "meta_user_token.json", {"token": user_token})   # kept private; lets fetch re-find the page
    fields = "id,name,access_token,instagram_business_account{id,username}"
    pages = call("GET", GRAPH + "/me/accounts", {"fields": fields, "access_token": user_token}).get("data", [])
    if not pages:
        # Facebook Login for Business can grant a page without listing it in /me/accounts:
        # read the granted page ids from the token itself and ask for each page directly.
        dbg = call("GET", GRAPH + "/debug_token", {"input_token": user_token,
                   "access_token": f"{c['app_id']}|{c['app_secret']}"}).get("data", {})
        ids = {i for s in dbg.get("granular_scopes", []) if s.get("scope", "").startswith("pages_")
               for i in s.get("target_ids", [])}
        print("granted:", ", ".join(s.get("scope", "") for s in dbg.get("granular_scopes", [])) or dbg.get("scopes"))
        if cfg["meta"].get("page_id"):
            ids.add(cfg["meta"]["page_id"])
        print("me:", call("GET", GRAPH + "/me", {"fields": "id,name", "access_token": user_token}))
        for pid in ids:
            try:
                pages.append(call("GET", f"{GRAPH}/{pid}", {"fields": fields, "access_token": user_token}))
            except RuntimeError as e:
                print(f"page {pid}: {e}")
    print("pages found:", [p.get("name", p.get("id")) for p in pages])
    want = (cfg["meta"].get("page_name") or "Squirtle Clips").lower()
    page = next((p for p in pages if p["name"].lower() == want), pages[0] if pages else None)
    if not page:
        raise SystemExit("No Facebook page came back: tick the Squirtle Clips page when Facebook asks which pages.")
    ig = page.get("instagram_business_account") or {}
    tok["meta"] = {"page_id": page["id"], "page_name": page["name"], "page_token": page["access_token"],
                   "ig_id": ig.get("id"), "ig_username": ig.get("username")}
    print(f"Connected page {page['name']}" + (f" and Instagram @{ig['username']}" if ig else
          " (no Instagram linked to it: see SETUP.md, Instagram must be a Creator account linked to the page)"))


def first_value(r):
    for m in r.get("data", []):
        vals = m.get("values") or [{}]
        v = vals[-1].get("value", m.get("total_value", {}).get("value"))
        if isinstance(v, (int, float)):
            return int(v)
    return None


def try_metric(path, token, metrics):
    for m in metrics:
        try:
            v = first_value(call("GET", f"{GRAPH}/{path}", {"metric": m, "access_token": token}))
            if v is not None:
                return v
        except RuntimeError:
            pass
    return 0


def ig_views(media_id, token):
    try:
        r = call("GET", f"{GRAPH}/{media_id}/insights", {"metric": "views,reach", "access_token": token})
        vals = [first_value({"data": [m]}) for m in r.get("data", [])]
        vals = [v for v in vals if v is not None]
        if vals:
            return max(vals)
    except RuntimeError:
        pass
    return max(try_metric(f"{media_id}/insights", token, ["views"]), try_metric(f"{media_id}/insights", token, ["reach"]))


def ig_fetch(cfg, tok):
    m = tok["meta"]
    if not m.get("ig_id"):
        raise RuntimeError("no Instagram account is linked to the Facebook page")
    t = m["page_token"]
    acct = call("GET", f"{GRAPH}/{m['ig_id']}", {"fields": "username,followers_count,profile_picture_url", "access_token": t})
    r = call("GET", f"{GRAPH}/{m['ig_id']}/media", {"access_token": t, "limit": 50,
             "fields": "id,caption,permalink,timestamp,like_count,comments_count,media_product_type,thumbnail_url,media_type,media_url"})
    videos = []
    for x in r.get("data", []):
        videos.append({"id": x["id"], "title": (x.get("caption") or "").split("#")[0].strip()[:90],
                       "posted": x.get("timestamp", "")[:10], "url": x.get("permalink"),
                       "posted_at": utc_stamp(x.get("timestamp")),
                       # Instagram's "views" can sit at 0 for a while (e.g. right after switching to a Creator
                       # account) even when the reel has reach; show the larger of the two so it isn't blank
                       "views": ig_views(x["id"], t),
                       "likes": x.get("like_count", 0), "comments": x.get("comments_count", 0),
                       "_img": x.get("thumbnail_url") or (x.get("media_url") if x.get("media_type") == "IMAGE" else None)})
    if any(not v["views"] for v in videos):
        # Instagram gives no insights for reels posted before the account became Creator/Business;
        # its public lookup (Business Discovery) has their view counts, and it works on the account itself too
        try:
            pub = call("GET", f"{GRAPH}/{m['ig_id']}", {"access_token": t, "fields":
                       f"business_discovery.username({acct['username']}){{media.limit(50){{id,view_count}}}}"})
            seen = {x["id"]: x.get("view_count") or 0 for x in pub["business_discovery"].get("media", {}).get("data", [])}
            for v in videos:
                v["views"] = v["views"] or seen.get(v["id"], 0)
        except (RuntimeError, KeyError):
            print("instagram: no public view counts this time")
    return {"account": "@" + acct.get("username", ""), "followers": acct.get("followers_count", 0), "videos": videos,
            "_avatar": acct.get("profile_picture_url")}


def fb_fetch(cfg, tok):
    m = tok["meta"]
    t = m["page_token"]
    page = call("GET", f"{GRAPH}/{m['page_id']}", {"fields": "name,followers_count,picture.type(large){url}", "access_token": t})
    r = call("GET", f"{GRAPH}/{m['page_id']}/video_reels",
             {"fields": "id,description,created_time,permalink_url,picture,likes.limit(0).summary(true),"
                        "comments.limit(0).summary(true)", "access_token": t, "limit": 50})
    videos = []
    for x in r.get("data", []):
        url = x.get("permalink_url") or ""
        if url.startswith("/"):
            url = "https://www.facebook.com" + url
        stats = x if "likes" in x and "comments" in x else call(
            "GET", f"{GRAPH}/{x['id']}", {"fields": "likes.summary(true),comments.summary(true)", "access_token": t})
        videos.append({"id": x["id"], "title": (x.get("description") or "").split("#")[0].strip()[:90],
                       "posted": x.get("created_time", "")[:10], "url": url,
                       "posted_at": utc_stamp(x.get("created_time")),
                       "views": try_metric(f"{x['id']}/video_insights", t,
                                           ["blue_reels_play_count", "fb_reels_total_plays", "total_video_views"]),
                       "likes": stats.get("likes", {}).get("summary", {}).get("total_count", 0),
                       "comments": stats.get("comments", {}).get("summary", {}).get("total_count", 0),
                       "_img": x.get("picture")})
    return {"account": page.get("name"), "followers": page.get("followers_count", 0), "videos": videos,
            "_avatar": (page.get("picture") or {}).get("data", {}).get("url")}


# ---------- TikTok (Login Kit for desktop + Display API) ----------
TT_REDIRECT = f"http://localhost:{PORT}/callback/"
TT_SCOPES = "user.info.basic,user.info.stats,video.list"


def tt_login(cfg, tok):
    c = need(cfg, "tiktok", "client_key", "client_secret")
    verifier = secrets.token_urlsafe(48)
    challenge = hashlib.sha256(verifier.encode()).hexdigest()   # TikTok desktop apps use the hex digest
    state = secrets.token_urlsafe(16)
    url = "https://www.tiktok.com/v2/auth/authorize/?" + urllib.parse.urlencode({
        "client_key": c["client_key"], "scope": TT_SCOPES, "response_type": "code", "redirect_uri": TT_REDIRECT,
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256"})
    got = wait_for_code(url, host="localhost")
    t = call("POST", "https://open.tiktokapis.com/v2/oauth/token/", data={
        "client_key": c["client_key"], "client_secret": c["client_secret"], "code": got["code"],
        "grant_type": "authorization_code", "redirect_uri": TT_REDIRECT, "code_verifier": verifier})
    if "refresh_token" not in t:
        raise SystemExit(f"TikTok didn't give a token: {t}")
    tok["tiktok"] = {"refresh_token": t["refresh_token"], "access_token": t["access_token"],
                     "expires_at": time.time() + int(t.get("expires_in", 86400)) - 300}


def tt_fetch(cfg, tok):
    c = need(cfg, "tiktok", "client_key", "client_secret")
    tt = tok["tiktok"]
    if not tt.get("access_token") or time.time() > tt.get("expires_at", 0):
        # access tokens last 24 h; only refresh once it has run out
        t = call("POST", "https://open.tiktokapis.com/v2/oauth/token/", data={
            "client_key": c["client_key"], "client_secret": c["client_secret"], "grant_type": "refresh_token",
            "refresh_token": tt["refresh_token"]})
        if "access_token" not in t:
            raise RuntimeError("TikTok sign-in has run out: run  python stats.py login tiktok  "
                               f"({t.get('error_description') or t.get('error') or t})")
        tt.update(refresh_token=t.get("refresh_token", tt["refresh_token"]), access_token=t["access_token"],
                  expires_at=time.time() + int(t.get("expires_in", 86400)) - 300)
    h = {"Authorization": "Bearer " + tt["access_token"]}
    u = call("GET", "https://open.tiktokapis.com/v2/user/info/",
             {"fields": "display_name,follower_count,avatar_url"}, headers=h)["data"]["user"]
    videos, cursor = [], None
    fields = "id,title,video_description,create_time,share_url,view_count,like_count,comment_count,cover_image_url"
    while True:
        body = {"max_count": 20}
        if cursor:
            body["cursor"] = cursor
        r = call("POST", "https://open.tiktokapis.com/v2/video/list/", {"fields": fields}, headers=h, as_json=body)["data"]
        for v in r.get("videos", []):
            videos.append({"id": v["id"], "title": (v.get("title") or v.get("video_description") or "").split("#")[0].strip()[:90],
                           "posted": dt.datetime.fromtimestamp(v.get("create_time", 0)).date().isoformat(),
                           "posted_at": utc_stamp(v.get("create_time")),
                           "url": v.get("share_url"), "views": v.get("view_count", 0),
                           "likes": v.get("like_count", 0), "comments": v.get("comment_count", 0),
                           "_img": v.get("cover_image_url")})
        if not r.get("has_more"):
            break
        cursor = r.get("cursor")
    return {"account": u.get("display_name", ""), "followers": u.get("follower_count", 0),
            "videos": videos, "_avatar": u.get("avatar_url")}


# ---------- commands ----------
# Extra channels that use this computer's own apps. Their sign-ins are kept as KEY_meta / KEY_tiktok beside the main ones.
# page_id is public: Facebook doesn't list these pages, so they are asked for by id.
EXTRAS = {
    "iris": {"name": "Iris Explains It", "page": "iris.html", "handle": "irisexplainsit", "avatar": "iavatar",
             "youtube": "UCgtXcZ37GGWDH1LqNpggWfw", "page_id": "1518060128058154"},
    "rue": {"name": "Cozy Rue", "page": "rue.html", "handle": "itscozyrue", "tiktok_name": "Rue", "avatar": "ravatar",
            "youtube": "UCPPsrKM6GCwz_p2H-sPL-jQ", "page_id": "1438504232690191"},
    "nyh": {"name": "Now You Have", "page": "nyh.html", "handle": "nowyouhave.shorts", "tiktok_name": "NowYouHave", "avatar": "navatar",
            "youtube": "UC3KA224w6UwKArs34Ce1kDQ", "page_id": "1575545015640754"},   # Fact Shorts' channel, made 2026-12-23
}
EXTRA_LOGIN = {f"{k}-{p}": (k, p) for k in EXTRAS for p in ("tiktok", "meta")}
SETUP_FIELDS = {"youtube": ["client_id", "client_secret"], "meta": ["app_id", "app_secret"],
                "tiktok": ["client_key", "client_secret"]}
LOGIN = {"youtube": yt_login, "meta": meta_login, "tiktok": tt_login}
FETCH = {"youtube": (yt_fetch, "youtube"), "tiktok": (tt_fetch, "tiktok"),
         "instagram": (ig_fetch, "meta"), "facebook": (fb_fetch, "meta")}


def cmd_setup(name, json_file=None):
    import getpass
    cfg = load(CONFIG, {})
    entry = cfg.get(name, {})
    if json_file:  # Google's "Download JSON" for a Desktop OAuth client
        j = json.loads(pathlib.Path(json_file).read_text(encoding="utf-8"))
        j = j.get("installed") or j.get("web") or j
        entry.update(client_id=j["client_id"], client_secret=j["client_secret"])
        cfg[name] = entry
        save(CONFIG, cfg)
        print(f"Saved to {CONFIG}. You can delete {json_file} now. Next: python stats.py login {name}")
        return
    for f in SETUP_FIELDS[name]:
        ask = getpass.getpass if "secret" in f else input
        v = ask(f"{name} {f}{' (hidden while you type)' if 'secret' in f else ''}: ").strip()
        if v:
            entry[f] = v
    cfg[name] = entry
    save(CONFIG, cfg)
    print(f"Saved to {CONFIG}. Next: python stats.py login {name}")


def extra_login(name):
    """Sign in to an extra channel's account with the same apps. Its token is kept beside the main one, never over it."""
    cfg, tok, one = load(CONFIG, {}), load(TOKENS, {}), {}
    who, key = EXTRA_LOGIN[name]
    x = EXTRAS[who]
    if key == "meta":
        cfg["meta"] = {**cfg.get("meta", {}), "page_name": x["name"], "page_id": x["page_id"]}
    LOGIN[key](cfg, one)
    if key == "meta" and one["meta"]["page_id"] != x["page_id"]:
        raise SystemExit(f"That sign-in didn't include the {x['name']} page; nothing was saved.")
    if key == "tiktok":      # a browser already signed in to TikTok can approve the wrong account by itself
        got = tt_fetch(cfg, one)
        urls = [v["url"] or "" for v in got["videos"]]
        same = {re.sub(r"\W", "", n).lower() for n in (x["name"], x["handle"], x.get("tiktok_name", x["name"]))}
        ok = all(f"/@{x['handle']}/" in u for u in urls) if urls else re.sub(r"\W", "", got["account"]).lower() in same
        if not ok:
            raise SystemExit(f"That was the TikTok account {got['account']!r}, not @{x['handle']}; nothing was saved.")
        print(f"TikTok account: {got['account']}, {len(urls)} videos")
    tok[f"{who}_{key}"] = one[key]
    save(TOKENS, tok)
    print(f"{name}: signed in")


def cmd_login(name):
    if name in EXTRA_LOGIN:
        return extra_login(name)
    cfg, tok = load(CONFIG, {}), load(TOKENS, {})
    LOGIN[name](cfg, tok)
    save(TOKENS, tok)
    print(f"{name}: signed in. Run  python stats.py fetch")


IMG = HERE / "data" / "img"
LIVE = HERE / "data" / "live.json"


def extra_files(who):
    return HERE / "data" / f"{who}-history.json", HERE / "data" / f"{who}-live.json"


def grab_picture(url, dest, tall=False):
    """Download a picture once and keep a small JPEG (CDN links from TikTok and Meta expire within days)."""
    if not url:
        return
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 squirtle-stats"})
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read()
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        from PIL import Image
        import io
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        if tall and im.width > im.height * 0.6:      # landscape thumbnail of a vertical Short: keep the middle
            w = int(im.height * 9 / 16)
            im = im.crop(((im.width - w) // 2, 0, (im.width - w) // 2 + w, im.height))
        im.thumbnail((180, 320) if tall else (160, 160))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=80, optimize=True)
        raw = buf.getvalue()
    except Exception:
        pass   # no Pillow, or an odd format: keep the original bytes
    tmp = dest.with_suffix(".tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, dest)


def keep_pictures(plat, res, avatar="avatar"):
    """Pull the temporary picture links out of a fetch result and save the pictures under data/img."""
    jobs = []
    av = res.pop("_avatar", None)
    a = IMG / f"{avatar}_{plat}.jpg"
    if av and (not a.exists() or time.time() - a.stat().st_mtime > 86400):
        jobs.append((av, a, False))
    for v in res.get("videos", []):
        u = v.pop("_img", None)
        f = IMG / f"{plat}_{v['id']}.jpg"
        if u and not f.exists():
            jobs.append((u, f, True))
    for u, f, tall in jobs:
        try:
            grab_picture(u, f, tall)
        except Exception as e:
            print(f"{plat}: picture {f.name} not saved ({str(e)[:80]})")


def add_live_point(day, stamp, path=LIVE):
    """One point per fetch: views and followers per platform. Every point for 2 days, then one per hour, 60 days."""
    live = load(path, [])
    live.append({"t": stamp, **{p: [sum(v["views"] for v in d.get("videos", [])), d.get("followers", 0)]
                                for p, d in day.items()}})
    now = dt.datetime.now()
    kept, hours = [], set()
    for pt in live:
        t = dt.datetime.fromisoformat(pt["t"])
        age = now - t
        if age > dt.timedelta(days=60):
            continue
        if age > dt.timedelta(days=2):
            h = t.strftime("%Y%m%d%H")
            if h in hours:
                continue
            hours.add(h)
        kept.append(pt)
    save(path, kept)


STOP = set("the a an to of in on at and or your you is it its this that for with from can be my i we they so just "
           "are was will if when how what why do does not no".split())


def words(t):
    import re
    return {w for w in re.sub(r"[^a-z0-9 ]", " ", re.sub(r"['’]", "", (t or "").lower())).split() if w not in STOP}


def minutes_apart(v1, v2):
    """Minutes between two posts, or None when a post time isn't known (Lantern Legends only sends dates)."""
    try:
        a, b = (dt.datetime.fromisoformat(v["posted_at"].replace("Z", "+00:00")) for v in (v1, v2))
        return abs((a - b).total_seconds()) / 60
    except (KeyError, AttributeError, ValueError):
        return None


def match_shorts(latest, cfg, chan_of=None):
    """Group the same Short across the four platforms by title words and posting time. Titles differ per platform, so
    posts minutes apart count as the same Short even with other words, and posts hours apart need nearly the same title.
    Two channels are never mixed (chan_of: "platform:id" -> channel).
    Wrong or missing matches can be fixed in config.json: "same_short": [["youtube:ID", "tiktok:ID", ...], ...]"""
    items = [(p, v) for p, d in latest.items() for v in d.get("videos", [])]
    group = {f"{p}:{v['id']}": i for i, (p, v) in enumerate(items)}
    members = {i: {f"{p}:{v['id']}"} for i, (p, v) in enumerate(items)}

    def plats(g):
        return {k.split(":")[0] for k in members[g]}

    def merge(a, b):
        ga, gb = group[a], group[b]
        if ga == gb or plats(ga) & plats(gb):
            return
        for k in members.pop(gb):
            group[k] = ga
            members[ga].add(k)

    for fixed in cfg.get("same_short", []):
        known = [k for k in fixed if k in group]
        for k in known[1:]:
            merge(known[0], k)
    pairs = []
    for i, (p1, v1) in enumerate(items):
        w1 = words(v1["title"])
        for p2, v2 in items[i + 1:]:
            if p1 == p2:
                continue
            k1, k2 = f"{p1}:{v1['id']}", f"{p2}:{v2['id']}"
            if chan_of and chan_of.get(k1) != chan_of.get(k2):
                continue
            w2 = words(v2["title"])
            score = len(w1 & w2) / min(len(w1), len(w2)) if w1 and w2 else 0
            mins = minutes_apart(v1, v2)
            if mins is None:     # only dates known
                try:
                    gap = abs((dt.date.fromisoformat(v1["posted"]) - dt.date.fromisoformat(v2["posted"])).days)
                except ValueError:
                    gap = 0
                ok = score * (0.5 if gap > 3 else 1) >= 0.5
            else:
                ok = mins <= 10 or (mins <= 90 and score >= 0.25) or (mins <= 3 * 1440 and score >= 0.7) or score >= 0.95
                score += 1 / (1 + mins / 10)     # best title first; closer posts win ties
            if ok:
                pairs.append((score, k1, k2))
    for _, a, b in sorted(pairs, reverse=True):
        merge(a, b)
    by_key = {f"{p}:{v['id']}": (p, v) for p, v in items}
    order = ("youtube", "tiktok", "instagram", "facebook")
    shorts = []
    for g in members.values():
        vids = sorted((by_key[k] for k in g), key=lambda pv: order.index(pv[0]))
        name = next((v["title"] for p, v in vids if p == "youtube" and v["title"]), None) or \
            min((v["title"].split(".")[0] for p, v in vids if v["title"]), key=len, default="(no title)")
        pic = next((f"{p}_{v['id']}" for pref in ("instagram", "tiktok", "facebook", "youtube") for p, v in vids
                    if p == pref and (IMG / f"{p}_{v['id']}.jpg").exists()), None)
        shorts.append({"title": name, "posted": min(v["posted"] for _, v in vids if v["posted"]),
                       "pic": pic, "on": {p: v["id"] for p, v in vids}})
    return sorted(shorts, key=lambda s: s["posted"], reverse=True)


def take_lock():
    """Only one fetch at a time (the 5-minute task and the Downloads .bat could overlap and both refresh tokens)."""
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    try:
        if time.time() - LOCK.stat().st_mtime > 600:   # left behind by a run that was killed
            LOCK.unlink()
    except FileNotFoundError:
        pass
    try:
        fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    os.write(fd, str(os.getpid()).encode())
    os.close(fd)
    return True


def steady(res, *earlier):
    """TikTok now and then answers with 0 views for every video, and is right again 10 minutes later. Views never go
    back to 0, so keep the last known numbers for such a video. earlier: older results, newest first."""
    for v in res.get("videos", []):
        if v.get("views"):
            continue
        for old in earlier:
            o = next((o for o in (old or {}).get("videos", []) if o["id"] == v["id"] and o.get("views")), None)
            if o:
                v.update({k: o.get(k) or 0 for k in ("views", "likes", "comments")})
                break
    return res


def local_day(v):
    """The day a video went up in our time zone; the apps give UTC, where late evening is already tomorrow."""
    try:
        return dt.datetime.fromisoformat(v["posted_at"].replace("Z", "+00:00")).astimezone().date().isoformat()
    except (KeyError, AttributeError, ValueError):
        return v.get("posted")


def tidy(hist):
    """The history as the pages should show it: no false zeros, and posting days in our time zone. The saved file is
    not changed. repairs.json holds last good numbers for days that ended on a false zero."""
    fixes, days, last = load(HERE / "repairs.json", {}), {}, {}
    for d in sorted(hist["days"]):
        days[d] = {}
        for p, x in hist["days"][d].items():
            x = {**x, "videos": [{**v, "posted": local_day(v)} for v in x.get("videos", [])]}
            for v in x["videos"]:
                fix = fixes.get(d, {}).get(p, {}).get(v["id"])
                if fix and not v.get("views"):
                    v.update(zip(("views", "likes", "comments"), fix))
            days[d][p] = last[p] = steady(x, last.get(p))
    return {**hist, "days": days}


def tidy_live(live):
    """Take dips out of the points when the views come back afterwards; a lasting drop (deleted video) stays."""
    out = [dict(pt) for pt in live]
    for p in PLATFORMS:
        pts = [pt for pt in out if p in pt]
        ahead, best = [0] * len(pts), 0
        for i in range(len(pts) - 1, -1, -1):
            ahead[i] = best
            best = max(best, pts[i][p][0])
        for i in range(1, len(pts)):
            prev = pts[i - 1][p][0]
            if pts[i][p][0] < prev * 0.97 and ahead[i] >= prev * 0.97:
                pts[i][p] = [prev, pts[i][p][1]]
    return out


def last_good(hist, plat, before):
    for d in sorted(hist["days"], reverse=True):
        if d < before and plat in hist["days"][d]:
            return d, hist["days"][d][plat]
    return None, None


def cmd_fetch(force=False):
    if not take_lock():
        print("another fetch is running; skipped")
        return False
    try:
        _fetch(force)
        for who in EXTRAS:
            try:
                extra_fetch(who)
            except Exception as e:   # an extra channel must never stop the others
                print(f"{who}: FAILED, {e}")
    finally:
        LOCK.unlink(missing_ok=True)
    return True


def _fetch(force):
    cfg, tok = load(CONFIG, {}), load(TOKENS, {})
    hist = load(HISTORY, None)
    if hist is None or "days" not in hist:
        if HISTORY.exists():   # unreadable: keep it aside rather than start over on top of it
            HISTORY.replace(HISTORY.with_name(f"history.broken-{int(time.time())}.json"))
        hist = {"days": {}}
    now = time.time()
    stamp = dt.datetime.now().isoformat(timespec="seconds")
    today = dt.date.today().isoformat()
    day = hist["days"].get(today, {})
    status = hist.setdefault("status", {})
    every = {**INTERVALS, **cfg.get("intervals", {})}
    pct = (hist.get("meta_usage") or {}).get("pct", 0)
    for plat in ("instagram", "facebook"):
        every[plat] = max([every[plat]] + [m for lvl, m in META_SLOWDOWN.items() if pct >= lvl])
    for plat, (fn, key) in FETCH.items():
        st = status.setdefault(plat, {})
        if key not in tok:
            print(f"{plat}: not connected (skipped)")
            continue
        due = force or plat not in day or day[plat].get("stale_from") or \
            now - st.get("ok_ts", 0) >= every[plat] * 60 - 45
        if not due:
            continue
        st["tried"] = stamp
        try:
            res = steady(fn(cfg, tok), day.get(plat), last_good(hist, plat, today)[1])
            keep_pictures(plat, res)
            day[plat] = res
            st.update(ok=stamp, ok_ts=now, error=None)
            n = day[plat]
            print(f"{plat}: {n['account']}, {len(n['videos'])} videos, {sum(v['views'] for v in n['videos'])} views")
        except Exception as e:  # one platform failing shouldn't stop the rest
            st["error"] = str(e)[:300]
            print(f"{plat}: FAILED, {e}")
            if plat not in day:   # first fetch of a new day failed: keep showing the last good numbers
                d, good = last_good(hist, plat, today)
                if good:
                    day[plat] = {**good, "stale_from": good.get("stale_from") or d}
        finally:
            save(TOKENS, tok)   # a refreshed token is kept even if a later step fails
    if USAGE:
        top = max(USAGE.values())
        print("meta usage (% of hourly budget): " + ", ".join(f"{k} {v}" for k, v in USAGE.items()))
        hist["meta_usage"] = {"at": stamp, "pct": top}
        slow = max([0] + [m for lvl, m in META_SLOWDOWN.items() if top >= lvl])
        if slow:
            print(f"meta usage is {top}%: Instagram and Facebook now update every {slow} minutes")
    hist["days"][today] = day
    hist["updated"] = dt.datetime.now().isoformat(timespec="minutes")
    hist["checked"] = stamp
    save(HISTORY, hist)
    add_live_point(day, stamp)


def cmd_demo():
    hist = {"days": {}, "demo": True}
    titles = ["You Don't Get Your XP Back When You Die", "The Rarest Block in Minecraft", "In This World, Your Height..."]
    start = dt.date.today() - dt.timedelta(days=13)
    rnd = random.Random(7)
    base = {p: [rnd.randint(50, 400) for _ in titles] for p in PLATFORMS}
    for d in range(14):
        day = {}
        for p in PLATFORMS:
            vids = []
            for i, t in enumerate(titles):
                if d < i * 4:
                    continue
                grow = base[p][i] * (1 + (d - i * 4)) ** 1.6
                vids.append({"id": f"{p}{i}", "title": t, "posted": (start + dt.timedelta(days=i * 4)).isoformat(),
                             "url": "#", "views": int(grow), "likes": int(grow * 0.06), "comments": int(grow * 0.004)})
            day[p] = {"account": {"youtube": "squirtleclips", "tiktok": "@squirtle.clip",
                                  "instagram": "@squirtleclip", "facebook": "Squirtle Clips"}[p],
                      "followers": 3 + d * rnd.randint(1, 9), "videos": vids}
        hist["days"][(start + dt.timedelta(days=d)).isoformat()] = day
    hist["updated"] = dt.datetime.now().isoformat(timespec="minutes")
    save(HISTORY, hist)
    print("Sample data written (marked as demo). Run  python stats.py fetch  to replace today's with real numbers,")
    print("or delete data/history.json to start clean.")


def cmd_build():
    hist = load(HISTORY, {"days": {}})
    cfg = load(CONFIG, {})
    days = sorted(hist["days"])
    latest = {}
    for d in days:                    # newest numbers of each platform
        latest.update(hist["days"][d])
    hist["shorts"] = match_shorts(latest, cfg)
    hist["live"] = load(LIVE, [])
    pics = {}
    for f in sorted(IMG.glob("*.jpg")) if IMG.exists() else []:
        pics[f.stem] = "data:image/jpeg;base64," + base64.b64encode(f.read_bytes()).decode()
    hist["pics"] = pics
    tpl = (HERE / "template.html").read_text(encoding="utf-8")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(OUT, tpl.replace("/*DATA*/null", json.dumps(hist).replace("</", "<\\/")))
    print(f"wrote {OUT}")
    # also keep an up-to-date copy wherever the owner asked (config "copy_to"), so it opens from there any time
    dest = load(PRIVATE / "config.json", {}).get("copy_to")
    if dest:
        write_atomic(dest, OUT.read_text(encoding="utf-8"))
        print(f"copied to {dest}")


CHANNELS = [  # the page tabs: (file, name)
    ("index.html", "Squirtle Clips"),
    ("lantern.html", "Lantern Legends"),
    *[(x["page"], x["name"]) for x in EXTRAS.values()],
    ("all.html", "All channels"),
]


def follower_gains(hist):
    """New followers per day and platform, only where the day before is known: {day: {platform: gained}}."""
    out, last = {}, {}
    for d in sorted(hist["days"]):
        for p, x in hist["days"][d].items():
            n = x.get("followers") or 0
            if p in last and n > last[p]:
                out.setdefault(d, {})[p] = n - last[p]
            last[p] = n
    return out


def recent_moves(latest, page, fol):
    """Views and likes each video gained since the previous update (about 10 minutes), and new followers per platform.
    fol: {"platform" or "platform:channel": followers}; a channel seen for the first time is not counted as new followers.
    The last result is kept until the numbers change again, so a page built twice in a row still shows it."""
    f = HERE / "data" / f"moves-{page}.json"
    old = load(f, {})
    cur = {f"{p}:{v['id']}": [v.get("views") or 0, v.get("likes") or 0]
           for p, d in latest.items() for v in d.get("videos", [])}
    if old.get("cur") == cur and old.get("fol") == fol:
        return old.get("moves")
    now = int(time.time())
    moves = None
    if "cur" in old:
        v = {k: [n[0] - old["cur"][k][0], n[1] - old["cur"][k][1]] for k, n in cur.items() if k in old["cur"]}
        moves = {"from": old.get("t"), "to": now, "v": {k: d for k, d in v.items() if d[0] > 0 or d[1] > 0}, "f": {}}
        for k, n in fol.items():
            up = n - (old.get("fol") or {}).get(k, n)
            if up > 0:
                moves["f"][k.split(":")[0]] = moves["f"].get(k.split(":")[0], 0) + up
    write_atomic(f, json.dumps({"cur": cur, "fol": fol, "t": now, "moves": moves}))
    return moves


def write_page(site, hist, live, page, name, avatars=None, channels=None, chan_of=None, chans=None):
    """One channel's page from template.html; pictures sit next to it as files (img/NAME.jpg) instead of inside it,
    so each 10-minute update only changes the page's numbers."""
    import shutil
    cfg = load(CONFIG, {})
    latest = {}
    for d in sorted(hist["days"]):
        latest.update(hist["days"][d])
    hist = dict(hist)
    hist["shorts"] = match_shorts(latest, cfg, chan_of)
    if chan_of:   # all channels page: say which channel each Short is from
        for sh in hist["shorts"]:
            sh["ch"] = next((chan_of[f"{p}:{i}"] for p, i in sh["on"].items() if f"{p}:{i}" in chan_of), None)
    if channels:
        hist["channels"] = channels
        hist["money"] = load(HERE / "money.json", None)   # costs and payouts, shown on All channels only
    hist["live"] = live
    hist["status"] = {p: {**st, "error": "failed" if st.get("error") else None}   # never show API error details
                      for p, st in hist.get("status", {}).items()}
    hist.pop("meta_usage", None)
    if chans:   # all channels: add up each channel's own new followers, so adding a channel isn't counted as a jump
        fol, gains = {}, {}
        for n, h in chans:
            for p in PLATFORMS:
                x = next((h["days"][d][p] for d in sorted(h["days"], reverse=True) if p in h["days"][d]), None)
                if x:
                    fol[f"{p}:{n}"] = x.get("followers") or 0
            for d, g in follower_gains(h).items():
                for p, up in g.items():
                    gains.setdefault(d, {})[p] = gains.get(d, {}).get(p, 0) + up
    else:
        fol, gains = {p: x.get("followers") or 0 for p, x in latest.items()}, follower_gains(hist)
    hist["fgain"] = gains
    hist["moves"] = recent_moves(latest, page, fol)
    hist["channel"] = name
    hist["page"] = page
    empty = {x["page"] for k, x in EXTRAS.items() if not load(extra_files(k)[0], {}).get("days")}
    hist["tabs"] = [c for c in CHANNELS if c[0] not in empty]
    hist["built"] = int(time.time())
    out_img = site / "img"
    out_img.mkdir(parents=True, exist_ok=True)
    # avatars: {key the page asks for: picture file name}; default = this channel's own avatar_<platform>
    if avatars is None:
        avatars = {f"avatar_{p}": f"avatar_{p}" for p in latest}
    wanted = {f"{p}_{v['id']}": f"{p}_{v['id']}" for p, d in latest.items() for v in d.get("videos", [])} | avatars
    pics = {}
    for key, stem in wanted.items():
        f = IMG / f"{stem}.jpg"
        if not f.exists():
            continue
        dest = out_img / f.name
        if not dest.exists() or dest.read_bytes() != f.read_bytes():
            shutil.copyfile(f, dest)
        pics[key] = f"img/{f.name}?v={int(f.stat().st_mtime)}" if key in avatars else f"img/{f.name}"
    hist["pics"] = pics
    tpl = (HERE / "template.html").read_text(encoding="utf-8")
    write_atomic(site / page, tpl.replace("/*DATA*/null", json.dumps(hist).replace("</", "<\\/")))
    print(f"wrote {site / page} ({len(pics)} pictures)")


def lantern_id(v):
    """Lantern Legends' published numbers have no video ids: use the YouTube id, else a hash of the link."""
    import re
    m = re.search(r"(?:shorts/|v=|youtu\.be/)([\w-]{11})", v.get("url") or "")
    return "L" + (m.group(1) if m else hashlib.sha1((v.get("url") or v.get("title") or "").encode()).hexdigest()[:12])


def lantern_avatar(day):
    """Lantern Legends' profile picture: from its YouTube channel, refreshed once a day."""
    f = IMG / "lavatar_youtube.jpg"
    if f.exists() and time.time() - f.stat().st_mtime < 86400:
        return
    y = load(TOKENS, {}).get("youtube", {})
    ids = [v["id"][1:] for v in day.get("youtube", {}).get("videos", []) if len(v["id"]) == 12]
    if not ids or not y.get("access_token") or time.time() > y.get("expires_at", 0):
        return
    try:
        h = {"Authorization": "Bearer " + y["access_token"]}
        api = "https://www.googleapis.com/youtube/v3/"
        cid = call("GET", api + "videos", {"part": "snippet", "id": ids[0]}, headers=h)["items"][0]["snippet"]["channelId"]
        th = call("GET", api + "channels", {"part": "snippet", "id": cid}, headers=h)["items"][0]["snippet"]["thumbnails"]
        grab_picture((th.get("high") or th.get("medium") or th.get("default"))["url"], f)
    except Exception as e:
        print(f"lantern: profile picture not saved ({str(e)[:80]})")


def lantern_ig_views(videos):
    """Instagram gives Lantern Legends no views for reels posted before its account was professional; its public
    lookup has them, and any professional account may ask."""
    m = load(TOKENS, {}).get("meta") or {}
    if not m.get("ig_id") or all(v.get("views") for v in videos):
        return
    code = lambda url: (url or "").rstrip("/").split("/")[-1]
    try:
        r = call("GET", f"{GRAPH}/{m['ig_id']}", {"access_token": m["page_token"], "fields":
                 "business_discovery.username(thelanternlegends){media.limit(50){permalink,view_count}}"})
        seen = {code(x.get("permalink")): x.get("view_count") or 0
                for x in r["business_discovery"].get("media", {}).get("data", [])}
        for v in videos:
            v["views"] = v.get("views") or seen.get(code(v.get("url")), 0)
    except Exception:
        print("lantern: no public Instagram view counts this time")


def lantern_history(site):
    """Lantern Legends publishes only its latest numbers (stats-lantern.json, from the friend's PC).
    Keep them day by day here (data/lantern-history.json), so its page can show days, calendar and Top 5 too."""
    src = load(pathlib.Path(site) / "stats-lantern.json", None)
    if not src or not src.get("platforms"):
        return None, []
    H = HERE / "data" / "lantern-history.json"
    hist = load(H, {"days": {}})
    plats = src["platforms"]
    last = src["days"][-1]["date"] if src.get("days") else dt.date.today().isoformat()
    keep = ("title", "posted", "posted_at", "url", "views", "likes", "comments")
    day, status = {}, {}
    for p, x in plats.items():
        day[p] = {"account": x.get("account", ""), "followers": x.get("followers", 0),
                  "videos": [{"id": lantern_id(v), **{k: v.get(k) for k in keep}} for v in x.get("videos", [])]}
        status[p] = {"ok": x.get("updated"), "error": "failed" if x.get("failing") else None}
    if "instagram" in day:
        lantern_ig_views(day["instagram"]["videos"])
    if not any(d < last for d in hist["days"]):   # first time: rebuild the day before from "since yesterday"
        prev = (dt.date.fromisoformat(last) - dt.timedelta(days=1)).isoformat()
        pday = {}
        for p, x in plats.items():
            vids = [{"id": lantern_id(v), **{k: v.get(k) for k in keep}, "views": v["views"] - v["since_yesterday"]}
                    for v in x.get("videos", []) if v.get("since_yesterday") is not None]
            if vids:
                pday[p] = {"account": x.get("account", ""), "followers": x.get("followers", 0), "videos": vids}
        if pday:
            hist["days"][prev] = pday
    hist["days"][last] = day
    hist["status"] = status
    hist["updated"] = hist["checked"] = src.get("checked")
    save(H, hist)
    for p, d in day.items():   # YouTube thumbnails are public: keep one per Short
        for v in d["videos"]:
            f = IMG / f"{p}_{v['id']}.jpg"
            if p == "youtube" and not f.exists() and len(v["id"]) == 12:
                try:
                    grab_picture(f"https://i.ytimg.com/vi/{v['id'][1:]}/hqdefault.jpg", f, True)
                except Exception as e:
                    print(f"lantern: picture {f.name} not saved ({str(e)[:80]})")
    lantern_avatar(day)
    live = []
    for pt in src.get("recent", []):   # {t (UTC), platform: [views, likes, followers]} -> page's live points
        try:
            t = dt.datetime.fromisoformat(pt["t"].replace("Z", "+00:00")).astimezone().replace(tzinfo=None)
        except (KeyError, ValueError):
            continue
        live.append({"t": t.isoformat(timespec="seconds"),
                     **{p: [x[0], x[2]] for p, x in pt.items() if p != "t" and isinstance(x, list) and len(x) >= 3}})
    # views found by the public lookup are missing from the friend's points: add them on the days that have them
    none = {lantern_id(v) for v in plats.get("instagram", {}).get("videos", []) if not v.get("views")}
    for pt in live:
        if "instagram" in pt:
            pt["instagram"][0] += sum(v.get("views") or 0 for v in hist["days"].get(pt["t"][:10], {}).get("instagram", {})
                                      .get("videos", []) if v["id"] in none)
    return hist, live


def extra_fetch(who):
    """An extra channel. YouTube's numbers are public, so the main YouTube sign-in can read them.
    TikTok, Instagram and Facebook join in once they are signed in (python stats.py login KEY-tiktok / KEY-meta)."""
    x, (history, live) = EXTRAS[who], extra_files(who)
    cfg, tok = load(CONFIG, {}), load(TOKENS, {})
    jobs = {"youtube": lambda: yt_fetch(cfg, tok, x["youtube"])} if "youtube" in tok else {}
    if f"{who}_tiktok" in tok:
        jobs["tiktok"] = lambda: tt_fetch(cfg, {"tiktok": tok[f"{who}_tiktok"]})
    if f"{who}_meta" in tok:
        m = tok[f"{who}_meta"]
        jobs["facebook"] = lambda: fb_fetch(cfg, {"meta": m})
        if not m.get("ig_id"):   # Instagram was linked to the page after the sign-in
            try:
                ig = call("GET", f"{GRAPH}/{m['page_id']}", {"fields": "instagram_business_account{id,username}",
                                                             "access_token": m["page_token"]}).get("instagram_business_account")
                if ig and ig.get("username") == x["handle"]:
                    m.update(ig_id=ig["id"], ig_username=ig["username"])
                    save(TOKENS, tok)
            except Exception:
                print(f"{who}: could not look for a linked Instagram")
        if m.get("ig_id"):
            jobs["instagram"] = lambda: ig_fetch(cfg, {"meta": m})
    hist = load(history, {"days": {}})
    today, stamp = dt.date.today().isoformat(), dt.datetime.now().isoformat(timespec="seconds")
    for d, plats in load(HERE / "seeds.json", {}).get(who, {}).items():   # numbers counted by hand before a site was connected
        for plat, snapshot in plats.items():
            if d < today and plat not in hist["days"].get(d, {}):
                hist["days"].setdefault(d, {})[plat] = snapshot
    day, status = hist["days"].get(today, {}), hist.setdefault("status", {})
    for plat, fn in jobs.items():
        st = status.setdefault(plat, {})
        try:
            res = steady(fn(), day.get(plat), last_good(hist, plat, today)[1])
            keep_pictures(plat, res, x["avatar"])
            day[plat] = res
            st.update(ok=stamp, error=None)
            print(f"{who} {plat}: {len(res['videos'])} videos, {sum(v['views'] for v in res['videos'])} views")
        except Exception as e:
            st["error"] = str(e)[:300]
            print(f"{who} {plat}: FAILED, {e}")
            if plat not in day:
                d, good = last_good(hist, plat, today)
                if good:
                    day[plat] = {**good, "stale_from": good.get("stale_from") or d}
        finally:
            save(TOKENS, tok)   # TikTok swaps its token on every refresh
    if day:
        hist["days"][today] = day
        hist["updated"] = hist["checked"] = stamp
        save(history, hist)
        add_live_point(day, stamp, live)


def snap(hist, day):
    """A channel's numbers as they stood on a day: its last snapshot on or before it."""
    ds = [d for d in hist["days"] if d <= day]
    return hist["days"][max(ds)] if ds else None


def channel_card(name, page, hist, avatar):
    today = dt.date.today().isoformat()
    now, before = snap(hist, today) or {}, snap(hist, (dt.date.today() - dt.timedelta(days=1)).isoformat())
    vids = [v for x in now.values() for v in x.get("videos", [])]
    views = sum(v.get("views") or 0 for v in vids)
    return {"name": name, "page": page, "avatar": avatar, "views": views,
            "likes": sum(v.get("likes") or 0 for v in vids), "comments": sum(v.get("comments") or 0 for v in vids),
            "followers": sum(x.get("followers") or 0 for x in now.values()), "platforms": len(now),
            "shorts": len(match_shorts(now, load(CONFIG, {}) if page == "index.html" else {})),
            "today": views - sum(v.get("views") or 0 for x in before.values() for v in x.get("videos", [])) if before else None}


def merge_channels(chans):
    """All channels added up: for every day, each channel's numbers as they stood that day."""
    days = sorted(set().union(*[h["days"] for _, h in chans]))
    out = {"days": {}, "status": chans[0][1].get("status", {}), "updated": chans[0][1].get("updated"),
           "checked": chans[0][1].get("checked")}
    chan_of = {}
    for name, h in chans:
        for x in h["days"].values():
            for p, d in x.items():
                for v in d.get("videos", []):
                    chan_of[f"{p}:{v['id']}"] = name
    for day in days:
        merged = {}
        for name, h in chans:
            for p, x in (snap(h, day) or {}).items():
                t = merged.setdefault(p, {"account": 0, "followers": 0, "videos": []})
                t["account"] += 1
                t["followers"] += x.get("followers") or 0
                t["videos"] = t["videos"] + x.get("videos", [])
        for t in merged.values():
            t["account"] = f"{t['account']} channel{'s' if t['account'] != 1 else ''}"
        out["days"][day] = merged
    return out, chan_of


def merge_live(main, other):
    """Add the other channel's latest point (at or before each time) to each of the main channel's points."""
    other = sorted(other, key=lambda x: x["t"])
    out, j, last = [], 0, None
    for pt in sorted(main, key=lambda x: x["t"]):
        while j < len(other) and other[j]["t"] <= pt["t"]:
            last, j = other[j], j + 1
        o = {k: list(v) for k, v in pt.items() if k != "t"}
        for p, v in (last or {}).items():
            if p != "t" and p in o:
                o[p] = [o[p][0] + v[0], o[p][1] + v[1]]
        out.append({"t": pt["t"], **o})
    return out


def cmd_build_site(site):
    site = pathlib.Path(site)
    main, mlive = tidy(load(HISTORY, {"days": {}})), tidy_live(load(LIVE, []))
    write_page(site, main, mlive, "index.html", "Squirtle Clips")
    chans, cards = [("Squirtle Clips", main)], [channel_card("Squirtle Clips", "index.html", main, "avatar_youtube")]
    lh, ll = lantern_history(site)
    if lh:
        lh, ll = tidy(lh), tidy_live(ll)
        write_page(site, lh, ll, "lantern.html", "Lantern Legends",
                   avatars={f"avatar_{p}": "lavatar_youtube" for p in ("youtube", "instagram", "tiktok", "facebook")})
        chans.append(("Lantern Legends", lh))
        cards.append(channel_card("Lantern Legends", "lantern.html", lh, "lavatar_youtube"))
    live = merge_live(mlive, ll if lh else [])
    for who, x in EXTRAS.items():
        xh, xl = (load(f, d) for f, d in zip(extra_files(who), ({"days": {}}, [])))
        if xh["days"]:
            xh, xl = tidy(xh), tidy_live(xl)
            pic = next((f"{x['avatar']}_{p}" for p in ("youtube", "instagram", "facebook", "tiktok")
                        if (IMG / f"{x['avatar']}_{p}.jpg").exists()), f"{x['avatar']}_youtube")
            write_page(site, xh, xl, x["page"], x["name"], avatars={f"avatar_{p}": pic for p in PLATFORMS})
            chans.append((x["name"], xh))
            cards.append(channel_card(x["name"], x["page"], xh, pic))
            live = merge_live(live, xl)
    allh, chan_of = merge_channels(chans)
    write_page(site, allh, live, "all.html", "All channels",
               avatars={c["avatar"]: c["avatar"] for c in cards if c["avatar"]}, channels=cards, chan_of=chan_of, chans=chans)


def cmd_status():
    cfg, tok = load(CONFIG, {}), load(TOKENS, {})
    for name in ("youtube", "meta", "tiktok"):
        print(f"{name:8} app saved: {'yes' if name in cfg else 'no ':3}  signed in: {'yes' if name in tok else 'no'}"
              + (f"  ({tok['meta'].get('page_name')}, IG {tok['meta'].get('ig_username')})" if name == "meta" and name in tok else ""))
    h = load(HISTORY, {"days": {}})
    print(f"history: {len(h['days'])} days" + (" (sample data)" if h.get("demo") else ""))


def main():
    if sys.stdout is None:   # started by pythonw (the hidden scheduled task): print into data/fetch.log
        LOG.parent.mkdir(parents=True, exist_ok=True)
        if LOG.exists() and LOG.stat().st_size > 1_000_000:
            LOG.replace(LOG.with_suffix(".old.log"))
        sys.stdout = sys.stderr = open(LOG, "a", encoding="utf-8", buffering=1)
        print(f"--- {dt.datetime.now().isoformat(timespec='seconds')} {' '.join(sys.argv[1:])}")
    a = sys.argv[1:]
    if not a or a[0] in ("-h", "--help"):
        print(__doc__)
    elif a[0] == "setup" and len(a) == 3 and a[1] == "youtube":
        cmd_setup("youtube", a[2])
    elif a[0] in ("setup", "login") and len(a) == 2 and a[1] in (SETUP_FIELDS if a[0] == "setup" else {**SETUP_FIELDS, **EXTRA_LOGIN}):
        (cmd_setup if a[0] == "setup" else cmd_login)(a[1])
    elif a[0] == "fetch":
        if cmd_fetch(force="--all" in a):
            cmd_build()
    elif a[0] == "build":
        cmd_build()
    elif a[0] == "open":
        cmd_build(); webbrowser.open(OUT.as_uri())
    elif a[0] == "demo":
        cmd_demo(); cmd_build()
    elif a[0] == "status":
        cmd_status()
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
