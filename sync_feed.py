#!/usr/bin/env python3
"""
sync_feed.py - keep the FlowStateLab.si "Frontier Signal" feed current.

Builds posts.json (same schema as the site's assets/feed/posts.json) from:
  * /workspace/ai-news/round12-log.json + round11-log.json (routine LinkedIn posts)
  * extra-posts.json  (posts on Jeremy's LinkedIn that the logs don't track:
                       late-night posts, manual posts, the Dec 22 Elon Davos post)
  * the posts already in the feed / bundled with the site (kept while < 7 days old)
Keeps posts from the last 7 days, newest first, writes optimized .webp thumbnails to
thumbnails/, mirrors the result into the site's bundled fallback (assets/feed/),
and commits + pushes the repo when a git remote named "origin" is configured.

Usage:
  python3 /workspace/flowstatelab-feed/sync_feed.py              # normal daily run
  python3 /workspace/flowstatelab-feed/sync_feed.py --no-push    # build only
  python3 /workspace/flowstatelab-feed/sync_feed.py --now 2026-12-24T08:00:00-06:00
"""
import argparse, hashlib, json, os, re, shutil, subprocess, sys
from datetime import datetime, timedelta, timezone

REPO = os.path.dirname(os.path.abspath(__file__))
LOGS = ["/workspace/ai-news/round12-log.json", "/workspace/ai-news/round11-log.json"]
SITE_FEED = "/workspace/flowstatelab-support-preview/site/assets/feed"
THUMBS = os.path.join(REPO, "thumbnails")
CT = timezone(timedelta(hours=-6))  # America/Chicago in winter (CST)
DAYS = 7
VALID_TAGS = {"AI", "Superintelligence", "Quantum", "Frontier Labs"}
LI_RE = re.compile(r"^https://(www\.)?linkedin\.com/(feed/update/urn:li:(activity|share|ugcPost):\d+|posts/[^\s]+)/?$")
BAD_STATUS = re.compile(r"not posted|failed|skip|draft|pending|queued|error|deleted", re.I)

def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return default

def ids_in(url):
    return re.findall(r"(\d{16,20})", url or "")

def parse_time(e):
    for k in ("posted_at", "published_at", "post_time", "postTime", "publishedAt"):
        v = e.get(k)
        if not v:
            continue
        v = str(v).strip()
        m = re.match(r"^(\d{4}-\d{2}-\d{2})\s*~?\s*(\d{1,2}:\d{2})", v)
        if m and "T" not in v:
            return datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}:00").replace(tzinfo=CT)
        v2 = re.sub(r"\s*\(approx\)\s*$", "", v)
        try:
            dt = datetime.fromisoformat(v2)
            return dt if dt.tzinfo else dt.replace(tzinfo=CT)
        except ValueError:
            pass
    slot = str(e.get("slot") or "")
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[ T](\d{1,2}:\d{2})", slot)
    if m:
        return datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}:00").replace(tzinfo=CT)
    if e.get("date") and re.match(r"^\d{1,2}:\d{2}$", slot):
        return datetime.fromisoformat(f"{e['date']}T{slot}:00").replace(tzinfo=CT)
    if e.get("date") and e.get("time_ct"):
        return datetime.fromisoformat(f"{e['date']}T{e['time_ct']}:00").replace(tzinfo=CT)
    return None

def permalink_of(e):
    # Prefer a real activity URL when the log recorded one separately, then the usual keys.
    # NOTE: activity_url is deliberately NOT trusted (the Dec 22 Figure entry records the Elon post's ID there).
    for k in ("permalink", "linkedin_url", "post_link", "url", "share_url"):
        v = e.get(k)
        if isinstance(v, str) and LI_RE.match(v.strip()):
            return v.strip()
    return None

def text_of(e):
    if e.get("text"):
        return e["text"]
    df = e.get("draft_file") or e.get("text_file")
    if df:
        p = df if df.startswith("/") else os.path.join("/workspace/ai-news", df)
        if os.path.exists(p):
            return open(p, encoding="utf-8").read()
    return ""

FRONTIER = ["openai", "anthropic", "claude", "google", "gemini", "deepmind", "xai", "grok",
            "meta", "microsoft", "nvidia", "spacex", "tesla"]

def tag_for(e, text):
    if e.get("tag") in VALID_TAGS:
        return e["tag"]
    raw = (e.get("topic") or "").lower()
    slot_label = raw.startswith("fresh ai topic")
    topic = re.sub(r"\(.*?\)", "", raw).strip()
    first = " ".join([l for l in text.split("\n") if l.strip()][:1]).lower()
    hay = " ".join([topic, (e.get("title") or "").lower(), first])
    if "quantum" in topic or re.search(r"\bqubits?\b|\bquantum\b", hay):
        return "Quantum"
    if (not slot_label and "superintelligence" in topic) or "superintelligence" in hay:
        return "Superintelligence"
    if any(f in " ".join([topic, first]) for f in FRONTIER):
        return "Frontier Labs"
    return "AI"

def clean(s):
    return re.sub(r"\s+", " ", s or "").strip()

def headline_excerpt(e, text):
    lines = [clean(l) for l in text.split("\n")]
    lines = [l for l in lines if l and not l.startswith("http") and not l.startswith("#")]
    head = lines[0] if lines else clean(e.get("title") or e.get("summary") or "")
    if len(head) > 120:
        m = re.match(r"^(.+?[.!?])\s+[A-Z]", head)
        if m and len(m.group(1)) >= 40:
            head = m.group(1)
    rest = []
    for l in lines[1:]:
        if l.lower().startswith(("the key details", "here is why", "here's why")):
            break
        if l.startswith(("•", ">", "-", "*")):
            continue
        rest.append(l)
        if len(" ".join(rest)) > 160:
            break
    ex = clean(" ".join(rest))
    if len(ex) > 190:
        ex = ex[:190].rsplit(" ", 1)[0].rstrip(",;:—-") + "…"
    return head, ex

def render_card(path, tag, topic, headline, date_label):
    """Branded quote card used when a post has no saved image."""
    from PIL import Image, ImageDraw, ImageFont
    W = H = 1200
    img = Image.new("RGB", (W, H), "#070B1E")
    d = ImageDraw.Draw(img)
    for x in range(0, W, 60):
        d.line([(x, 0), (x, H)], fill="#0E1430", width=2)
    for y in range(0, H, 60):
        d.line([(0, y), (W, y)], fill="#0E1430", width=2)
    exo = "/usr/share/fonts/truetype/sand-box/google/Exo 2/Exo2-VariableFont_wght.ttf"
    def font(sz, weight="Bold"):
        try:
            f = ImageFont.truetype(exo, sz)
            f.set_variation_by_name(weight)
            return f
        except Exception:
            return ImageFont.load_default()
    d.rectangle([90, 118, 240, 134], fill="#2BB8F0")
    label = clean(topic).upper().replace("FRESH AI TOPIC: ", "")
    label = re.sub(r"\s*\(.*?\)\s*", "", label)[:40] or tag.upper()
    d.text((90, 160), label, font=font(34, "SemiBold"), fill="#3FB6EA")
    size = 84
    while True:
        f = font(size, "Bold")
        words, lines, cur = headline.split(), [], ""
        for w in words:
            t = (cur + " " + w).strip()
            if d.textlength(t, font=f) <= W - 180:
                cur = t
            else:
                lines.append(cur); cur = w
        if cur: lines.append(cur)
        if len(lines) <= 5 or size <= 52:
            break
        size -= 6
    y = 280
    for l in lines[:6]:
        d.text((90, y), l, font=f, fill="#F4F6FC")
        y += int(size * 1.22)
    d.line([(90, 1010), (W - 90, 1010)], fill="#1C2547", width=2)
    d.text((90, 1060), date_label, font=font(32, "Medium"), fill="#7C86B0")
    brand = "flowstatelab.si"
    fb = font(36, "Bold")
    d.text((W - 90 - d.textlength(brand, font=fb), 1056), brand, font=fb, fill="#3FA9E8")
    img.save(path, optimize=True)

def save_thumb(src_path, dest, fit_square=True):
    """Optimize to <=720px webp. Non-square post images are letterboxed onto a square
    so the site's square (object-fit: cover) thumbnail frame doesn't crop them."""
    from PIL import Image
    im = Image.open(src_path).convert("RGB")
    if fit_square and abs(im.width / im.height - 1) > 0.05:
        im.thumbnail((720, 720))
        bg = im.getpixel((2, 2))
        canvas = Image.new("RGB", (720, 720), bg)
        canvas.paste(im, ((720 - im.width) // 2, (720 - im.height) // 2))
        im = canvas
    else:
        im.thumbnail((720, 720))
    tmp = dest + ".tmp"
    im.save(tmp, "WEBP", quality=84, method=6)
    os.replace(tmp, dest)

def sha(path):
    return hashlib.sha1(open(path, "rb").read()).hexdigest() if os.path.exists(path) else None

def git(*args, check=False):
    return subprocess.run(["git", "-C", REPO, *args], capture_output=True, text=True, check=check)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--now")
    ap.add_argument("--days", type=float, default=DAYS)
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--no-site", action="store_true", help="don't refresh the site's bundled fallback")
    a = ap.parse_args()
    now = datetime.fromisoformat(a.now) if a.now else datetime.now(CT)
    if now.tzinfo is None:
        now = now.replace(tzinfo=CT)
    cutoff = now - timedelta(days=a.days)
    os.makedirs(THUMBS, exist_ok=True)

    overrides = {k: v for k, v in (load_json(os.path.join(REPO, "id-overrides.json"), {}) or {}).items() if k.isdigit()}
    def canon(pid):
        return overrides.get(pid, pid)

    # ---- gather candidates: key = canonical activity id -------------------------------
    cands = {}   # id -> dict(publishedAt, entry/text, image, prev)
    def add(pid, t, **kw):
        pid = canon(pid)
        c = cands.setdefault(pid, {"id": pid, "aliases": set()})
        c["aliases"].add(pid)
        for k, v in kw.items():
            if v is not None and c.get(k) is None:
                c[k] = v
        if t is not None and c.get("t") is None:
            c["t"] = t

    # 1) posts already published in the feed (repo copy, then site fallback)
    for src_json, thumb_dir in ((os.path.join(REPO, "posts.json"), THUMBS),
                                (os.path.join(SITE_FEED, "posts.json"), SITE_FEED)):
        data = load_json(src_json, {}) or {}
        for p in data.get("posts", []):
            pid = str(p.get("id") or (ids_in(p.get("permalink")) or [""])[0])
            if not pid:
                continue
            try:
                t = datetime.fromisoformat(p["publishedAt"])
            except Exception:
                continue
            thumb = os.path.join(thumb_dir, os.path.basename(p.get("thumbnail") or ""))
            add(pid, t, prev=p, prev_thumb=thumb if os.path.exists(thumb) else None)
            for x in ids_in(p.get("permalink")):
                cands[canon(pid)]["aliases"].add(x)

    # 2) routine logs
    skipped = []
    for log in LOGS:
        for e in load_json(log, []) or []:
            st = e.get("status")
            if st is not None and (st != "posted" or BAD_STATUS.search(str(st))):
                continue
            url = permalink_of(e)
            if not url:
                continue
            t = parse_time(e)
            found = ids_in(url)
            if not found:
                continue
            pid = found[-1] if "/posts/" in url else found[0]
            if t is None:
                skipped.append((url, "no timestamp")); continue
            img = e.get("card") or e.get("image_path")
            add(pid, t, log=e, image=img if img and os.path.exists(img) else None, permalink=url)
            c = cands[canon(pid)]
            for k in ("permalink", "share_url", "url", "linkedin_url"):
                for x in ids_in(e.get(k) if isinstance(e.get(k), str) else ""):
                    c["aliases"].add(x)

    # 3) extra posts not tracked in the logs
    for e in (load_json(os.path.join(REPO, "extra-posts.json"), {}) or {}).get("posts", []):
        pid = str(e["id"])
        t = datetime.fromisoformat(e["publishedAt"])
        img = e.get("image")
        add(pid, t, extra=e, image=img if img and os.path.exists(img) else None, permalink=e.get("permalink"))
        for x in e.get("aliases", []):
            cands[canon(pid)]["aliases"].add(str(x))

    # ---- filter to the 7-day window and build entries --------------------------------
    posts = []
    for pid, c in cands.items():
        t = c.get("t")
        if t is None or not (cutoff <= t <= now + timedelta(hours=1)):
            continue
        prev = c.get("prev")
        src = c.get("extra") or c.get("log") or {}
        text = src.get("text") if c.get("extra") else text_of(src)
        if prev and not c.get("extra"):
            head, ex = prev["headline"], prev.get("excerpt", "")
            tag = prev.get("tag") if prev.get("tag") in VALID_TAGS else tag_for(src, text or "")
            topic = prev.get("topic", "")
        else:
            head, ex = headline_excerpt(src, text or "")
            tag = tag_for(src, text or "")
            topic = clean(src.get("topic") or "")
        if tag not in VALID_TAGS:
            tag = "AI"
        link = (c.get("extra") or {}).get("permalink") or (prev or {}).get("permalink") or c.get("permalink")
        if c.get("extra") or pid in overrides.values():
            link = f"https://www.linkedin.com/feed/update/urn:li:activity:{pid}/"
        if not link or not re.match(r"^https://(www\.)?linkedin\.com/", link):
            skipped.append((pid, "no linkedin permalink")); continue

        name = f"{t.astimezone(CT).strftime('%Y-%m-%d')}-{pid}.webp"
        dest = os.path.join(THUMBS, name)
        tsrc = None
        if c.get("prev_thumb") and os.path.exists(c["prev_thumb"]):
            if os.path.abspath(c["prev_thumb"]) != os.path.abspath(dest):
                shutil.copyfile(c["prev_thumb"], dest)
            tsrc = (prev or {}).get("thumbnailSource", "existing thumbnail")
        elif not os.path.exists(dest):
            if c.get("image"):
                save_thumb(c["image"], dest)
                tsrc = (c.get("extra") or {}).get("imageSource") or "original post image"
            else:
                tmp = dest + ".card.png"
                render_card(tmp, tag, topic or tag, head, t.astimezone(CT).strftime("%b %-d, %Y").upper())
                save_thumb(tmp, dest, fit_square=False)
                os.remove(tmp)
                tsrc = "generated quote-style card"
        posts.append({
            "id": pid,
            "publishedAt": t.astimezone(CT).replace(microsecond=0).isoformat(),
            "tag": tag,
            "topic": topic,
            "headline": head,
            "excerpt": ex,
            "thumbnail": "thumbnails/" + name,
            "thumbnailSource": tsrc or "existing thumbnail",
            "permalink": link,
        })
    posts.sort(key=lambda p: p["publishedAt"], reverse=True)

    # drop thumbnails no longer referenced
    keep = {os.path.basename(p["thumbnail"]) for p in posts}
    for f in os.listdir(THUMBS):
        if f.endswith(".webp") and f not in keep:
            os.remove(os.path.join(THUMBS, f))

    out_path = os.path.join(REPO, "posts.json")
    old = load_json(out_path, {}) or {}
    changed_posts = old.get("posts") != posts
    out = {
        "generatedAt": now.astimezone(CT).replace(microsecond=0).isoformat() if changed_posts else old.get("generatedAt"),
        "maxAgeDays": int(a.days),
        "count": len(posts),
        "posts": posts,
    }
    if changed_posts or not os.path.exists(out_path):
        with open(out_path, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
            fh.write("\n")

    # ---- mirror into the site's bundled fallback (relative assets/feed/ paths) --------
    if not a.no_site and os.path.isdir(SITE_FEED):
        local = dict(out)
        local["posts"] = [dict(p, thumbnail="assets/feed/" + os.path.basename(p["thumbnail"])) for p in posts]
        for p in posts:
            s, d = os.path.join(THUMBS, os.path.basename(p["thumbnail"])), os.path.join(SITE_FEED, os.path.basename(p["thumbnail"]))
            if sha(s) != sha(d):
                shutil.copyfile(s, d)
        for f in os.listdir(SITE_FEED):
            if f.endswith(".webp") and f not in keep:
                os.remove(os.path.join(SITE_FEED, f))
        lp = os.path.join(SITE_FEED, "posts.json")
        if (load_json(lp, {}) or {}).get("posts") != local["posts"]:
            with open(lp, "w", encoding="utf-8") as fh:
                json.dump(local, fh, ensure_ascii=False, indent=2)

    # ---- commit + push ---------------------------------------------------------------
    push_note = "push skipped (--no-push)" if a.no_push else ""
    if git("rev-parse", "--git-dir").returncode == 0 and not a.no_push:
        git("add", "-A")
        if git("diff", "--cached", "--quiet").returncode != 0:
            git("commit", "-q", "-m", f"feed sync {now.astimezone(CT).strftime('%Y-%m-%d %H:%M')} CT ({len(posts)} posts)")
        remotes = git("remote").stdout.split()
        if "origin" in remotes:
            r = git("push", "-q", "origin", "HEAD:main")
            push_note = "pushed to origin" if r.returncode == 0 else "PUSH FAILED: " + (r.stderr.strip() or r.stdout.strip())
        else:
            push_note = "committed locally; no 'origin' remote configured, nothing pushed"

    print(f"{len(posts)} posts in feed (window {cutoff.isoformat(timespec='minutes')} -> {now.isoformat(timespec='minutes')}); "
          f"{'posts.json updated' if changed_posts else 'posts.json unchanged'}; {push_note}")
    for p in posts:
        print(" ", p["publishedAt"], p["tag"].ljust(17), p["id"], p["thumbnailSource"][:24].ljust(24), p["headline"][:64])
    for s in skipped:
        print("  skipped:", s)

if __name__ == "__main__":
    main()
