"""Publish the PC's stats to the public page.

Reads the history.json that `stats.py fetch` keeps (YouTube, TikTok, Instagram,
Facebook), keeps only public numbers (no tokens, no error text), writes
a data file next to index.html, and commits + pushes it if any number changed.

    pythonw publish.py "<path to fetcher\\data\\history.json>"
    pythonw publish.py "<history.json>" --out stats-NAME.json --label "Shown name"

Default file is stats.json (the Squirtle Clips channels). Anyone adding more
channels uses their own --out file and lists it in sources.json, so two PCs
never write the same file. Run by the Windows task "Squirtle stats publish"
every 10 minutes.
"""
import datetime
import json
import os
import subprocess
import sys
import urllib.parse

SITE = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
OUT = os.path.join(SITE, "stats.json")   # changed by --out
LOG = os.path.join(os.path.dirname(__file__), "publish.log")
PLATFORMS = ["youtube", "tiktok", "instagram", "facebook"]


def log(msg):
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"{stamp} {msg}\n")
    # keep the log short
    with open(LOG, encoding="utf-8") as f:
        lines = f.readlines()
    if len(lines) > 500:
        with open(LOG, "w", encoding="utf-8") as f:
            f.writelines(lines[-300:])


def iso(local_text):
    """'2026-12-18T16:40:02' (PC local time) -> UTC ISO string."""
    if not local_text:
        return None
    t = datetime.datetime.fromisoformat(local_text)
    if t.tzinfo is None:
        t = t.astimezone()
    return t.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def clean_url(url):
    """Drop tracking query strings (TikTok adds utm_* ones)."""
    p = urllib.parse.urlsplit(url or "")
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, "", ""))


def build(h, label=""):
    days = sorted(h.get("days", {}))
    status = h.get("status", {})
    out = {"label": label, "checked": iso(h.get("checked") or h.get("updated")), "platforms": {}, "days": []}

    for d in days:
        row = {"date": d}
        for p in PLATFORMS:
            x = h["days"][d].get(p)
            if x:
                row[p] = {"views": sum(v.get("views") or 0 for v in x.get("videos", [])),
                          "followers": x.get("followers") or 0}
        out["days"].append(row)

    last = days[-1] if days else None
    prev = days[-2] if len(days) > 1 else None
    for p in PLATFORMS:
        x = h["days"][last].get(p) if last else None
        if not x:
            continue
        before = {v["id"]: v.get("views") or 0
                  for v in (h["days"][prev].get(p, {}).get("videos", []) if prev else [])}
        st = status.get(p, {})
        out["platforms"][p] = {
            "account": x.get("account", ""),
            "followers": x.get("followers") or 0,
            "updated": iso(st.get("ok")),
            "failing": bool(st.get("error")),
            "videos": [{
                "title": (v.get("title") or "").split("\n")[0],
                "posted": v.get("posted"),
                "posted_at": v.get("posted_at"),
                "url": clean_url(v.get("url")),
                "views": v.get("views") or 0,
                "likes": v.get("likes") or 0,
                "comments": v.get("comments") or 0,
                "since_yesterday": (v.get("views") or 0) - before[v["id"]] if v.get("id") in before else None,
            } for v in x.get("videos", [])],
        }
    return out


def totals(h):
    """Per-platform totals right now: [views, likes, followers]."""
    days = sorted(h.get("days", {}))
    if not days:
        return {}
    out = {}
    for p in PLATFORMS:
        x = h["days"][days[-1]].get(p)
        if x:
            vids = x.get("videos", [])
            out[p] = [sum(v.get("views") or 0 for v in vids), sum(v.get("likes") or 0 for v in vids),
                      x.get("followers") or 0]
    return out


def recent(h, path):
    """Keep a log of totals at each fetch (for 'views in the past hour' and 'since last post').
    Every change from the past 48 hours is kept, then one point an hour, for up to 30 days."""
    try:
        with open(path, encoding="utf-8") as f:
            snaps = json.load(f)
    except (OSError, ValueError):
        snaps = []
    t = iso(h.get("checked") or h.get("updated"))
    now = totals(h)
    if t and now and (not snaps or (snaps[-1]["t"] < t and {k: v for k, v in snaps[-1].items() if k != "t"} != now)):
        snaps.append({"t": t, **now})
    end = datetime.datetime.now(datetime.timezone.utc)
    stamp = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")
    keep, hours = [], set()
    for s in snaps:
        if s["t"] < stamp(end - datetime.timedelta(days=30)):
            continue
        if s["t"] < stamp(end - datetime.timedelta(hours=48)):
            if s["t"][:13] in hours:
                continue
            hours.add(s["t"][:13])
        keep.append(s)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(keep, f, separators=(",", ":"))
    return keep


def git(*args):
    return subprocess.run(["git", "-C", SITE, *args], capture_output=True, text=True,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def main():
    global OUT
    args, opts = [], {}
    it = iter(sys.argv[1:])
    for a in it:
        if a in ("--out", "--label"):
            opts[a] = next(it, "")
        else:
            args.append(a)
    if not args:
        sys.exit("usage: publish.py <history.json> [--out stats-NAME.json] [--label NAME]")
    name = os.path.basename(opts.get("--out", "stats.json"))
    if not (name.startswith("stats") and name.endswith(".json")):
        sys.exit("--out must be a file name like stats-NAME.json")
    OUT = os.path.join(SITE, name)
    with open(args[0], encoding="utf-8") as f:
        hist = json.load(f)
    new = build(hist, opts.get("--label", ""))
    # the snapshot log stays on this PC, next to history.json
    new["recent"] = recent(hist, os.path.join(os.path.dirname(os.path.abspath(args[0])), "recent-" + name))

    old = {}
    if os.path.exists(OUT):
        with open(OUT, encoding="utf-8") as f:
            old = json.load(f)

    def numbers(d):
        return {k: v for k, v in d.items() if k != "checked"}

    # the cloud run also publishes the other channels' pages, which can change when these numbers don't
    if numbers(old) == numbers(new) and not os.environ.get("PUBLISH_ALSO"):
        log("no change")
        return

    with open(OUT, "w", encoding="utf-8", newline="\n") as f:
        json.dump(new, f, ensure_ascii=False, indent=1)
        f.write("\n")

    git("pull", "-q", "--rebase", "--autostash")
    also = os.environ.get("PUBLISH_ALSO", "").split()
    if also:   # the cloud run builds the pages: publish every one, so a new channel's page needs no workflow change
        also = sorted({*also, *[f for f in os.listdir(SITE) if f.endswith(".html")]})
    git("add", name, *[x for x in also if os.path.exists(os.path.join(SITE, x))])
    r = git("commit", "-q", "-m", f"Update {name}")
    if r.returncode != 0:
        log("commit: " + (r.stdout + r.stderr).strip()[:300])
        return
    r = git("push", "-q")
    if r.returncode != 0:   # the other PC pushed in between: take its commit and try once more
        git("pull", "-q", "--rebase", "--autostash")
        r = git("push", "-q")
    log("pushed" if r.returncode == 0 else "push failed: " + r.stderr.strip()[:300])


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # never pop up a window from the scheduled task
        log(f"error: {e!r}")
        raise
