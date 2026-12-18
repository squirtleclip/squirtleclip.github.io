"""Fetch public YouTube stats for the channel and write stats.json for the page.

Needs the YT_API_KEY environment variable (a GitHub Actions secret; never
written to any file). Leaves stats.json alone if no number changed.
"""
import datetime
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

HANDLE = "squirtleclips"
OUT = os.path.join(os.path.dirname(__file__), "..", "stats.json")
API = "https://www.googleapis.com/youtube/v3/"
MAX_HISTORY = 3000


def api(path, **params):
    params["key"] = os.environ["YT_API_KEY"]
    url = API + path + "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.load(r)


def fetch():
    res = api("channels", part="snippet,contentDetails,statistics", forHandle=HANDLE)
    if not res.get("items"):
        sys.exit(f"Channel @{HANDLE} not found")
    ch = res["items"][0]
    st, sn = ch["statistics"], ch["snippet"]
    uploads = ch["contentDetails"]["relatedPlaylists"]["uploads"]

    ids = []
    try:
        pl = api("playlistItems", part="contentDetails", playlistId=uploads, maxResults=50)
        ids = [i["contentDetails"]["videoId"] for i in pl.get("items", [])]
    except urllib.error.HTTPError as e:
        if e.code != 404:  # 404 = no uploads yet
            raise

    videos = []
    if ids:
        for v in api("videos", part="snippet,statistics", id=",".join(ids))["items"]:
            s, vs = v["snippet"], v["statistics"]
            thumbs = s.get("thumbnails", {})
            thumb = (thumbs.get("high") or thumbs.get("medium") or thumbs.get("default") or {}).get("url", "")
            videos.append({
                "id": v["id"], "title": s["title"], "published": s["publishedAt"],
                "thumb": thumb,
                "views": int(vs.get("viewCount", 0)),
                "likes": int(vs.get("likeCount", 0)),
                "comments": int(vs.get("commentCount", 0)),
            })
    videos.sort(key=lambda v: v["published"], reverse=True)
    thumbs = sn.get("thumbnails", {})
    return {
        "channel": {
            "title": sn.get("title", ""), "handle": HANDLE,
            "avatar": (thumbs.get("medium") or thumbs.get("default") or {}).get("url", ""),
            "subs": int(st.get("subscriberCount", 0)),
            "views": int(st.get("viewCount", 0)),
            "videos": int(st.get("videoCount", 0)),
        },
        "videos": videos,
    }


def main():
    if not os.environ.get("YT_API_KEY"):
        print("YT_API_KEY secret not set yet; skipping")
        return
    old = {}
    if os.path.exists(OUT):
        with open(OUT, encoding="utf-8") as f:
            old = json.load(f)

    new = fetch()
    if old.get("channel") == new["channel"] and old.get("videos") == new["videos"]:
        print("No change in numbers")
        return

    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    history = old.get("history", [])
    history.append({"t": now, "subs": new["channel"]["subs"], "views": new["channel"]["views"]})
    new["checked"] = now
    new["history"] = history[-MAX_HISTORY:]
    with open(OUT, "w", encoding="utf-8", newline="\n") as f:
        json.dump(new, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print("stats.json updated")


if __name__ == "__main__":
    main()
