import base64, os, random, subprocess, sys, tempfile
from pathlib import Path
import requests
from instagrapi import Client

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".state"
FONT = Path(__file__).resolve().parent / ".f.ttf"


def _read_state():
    if not STATE.is_file():
        return set(), None
    pks = set()
    last_media_pk = None
    for line in STATE.read_text(encoding="utf-8", errors="ignore").splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        pks.add(parts[0])
        if len(parts) >= 2 and parts[1].isdigit():
            last_media_pk = parts[1]
    return pks, last_media_pk


def _mark(src_pk: str, media_pk: str, code: str) -> None:
    with STATE.open("a", encoding="utf-8") as f:
        f.write(f"{src_pk} {media_pk} {code}\n")


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'").replace("%", "\\%")


def _proc(src: Path, dst: Path, user: str) -> Path:
    fopt = f"fontfile='{_esc(str(FONT))}':" if FONT.is_file() else ""
    vf = (
        "eq=contrast=1.03:saturation=1.04:brightness=0.01,"
        f"drawtext={fopt}text='{_esc('@' + user)}':"
        "x=28:y=round(h*0.06):fontsize=round(h/46):"
        "fontcolor=white@0.65:shadowcolor=black@0.65:shadowx=2:shadowy=2"
    )
    r = subprocess.run([
        "ffmpeg", "-y", "-i", str(src),
        "-map", "0:v:0", "-map", "0:a?",
        "-vf", vf, "-af", "aresample=48000,volume=1.01",
        "-map_metadata", "-1",
        "-c:v", "libx264", "-preset", "fast", "-crf", "22", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(dst),
    ], capture_output=True)
    if r.returncode != 0 or not dst.is_file():
        sys.exit(1)
    return dst


def _pfp(cl: Client) -> str | None:
    try:
        info = cl.account_info()
        url = getattr(info, "profile_pic_url", None)
        return str(url) if url else None
    except Exception:
        return None


def _hook(webhook: str, user: str, pfp: str | None, embed: dict) -> None:
    if not webhook:
        return
    payload = {"username": f"@{user}", "embeds": [embed]}
    if pfp:
        payload["avatar_url"] = pfp
    try:
        requests.post(webhook, json=payload, timeout=15)
    except Exception:
        pass


def _send_prev_stats(cl: Client, webhook: str, user: str, pfp: str | None, last_media_pk: str | None) -> None:
    if not webhook:
        return
    try:
        prev = None
        if last_media_pk:
            prev = cl.media_info(int(last_media_pk))
        elif getattr(cl, "user_id", None):
            items = cl.user_medias(cl.user_id, amount=1)
            prev = items[0] if items else None
        if not prev:
            return
        views = getattr(prev, "play_count", None) or getattr(prev, "view_count", None) or 0
        likes = getattr(prev, "like_count", None) or 0
        comments = getattr(prev, "comment_count", None) or 0
        code = getattr(prev, "code", "")
        url = f"https://www.instagram.com/reel/{code}/" if code else ""
        embed = {
            "title": "Previous Reel Stats",
            "url": url or None,
            "color": 0x5865F2,
            "fields": [
                {"name": "Views", "value": f"{int(views):,}", "inline": True},
                {"name": "Likes", "value": f"{int(likes):,}", "inline": True},
                {"name": "Comments", "value": f"{int(comments):,}", "inline": True},
            ],
            "footer": {"text": f"@{user}"},
        }
        if url:
            embed["description"] = f"[View Reel]({url})"
        _hook(webhook, user, pfp, {k: v for k, v in embed.items() if v is not None})
    except Exception:
        pass


def main() -> None:
    dry = "--dry" in sys.argv
    is_sched = os.environ.get("EVENT_NAME", "") == "schedule"
    u = os.environ.get("IG_USERNAME", "").strip()
    sb64 = os.environ.get("IG_SESSION_JSON", "").strip()
    webhook = os.environ.get("DISCORD_WEBHOOK", "").strip()
    if not u or not sb64:
        sys.exit(1)

    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        sp = tdp / "s.json"
        sp.write_bytes(base64.b64decode(sb64))

        cl = Client()
        cl.delay_range = [1, 3]
        try:
            cl.load_settings(str(sp))
            cl.get_timeline_feed()
        except Exception:
            print("session invalid; stopped")
            sys.exit(1)

        done_pks, last_media_pk = _read_state()
        pfp = None if dry else _pfp(cl)

        if not dry and is_sched:
            _send_prev_stats(cl, webhook, u, pfp, last_media_pk)

        col = next((c for c in cl.collections() if (c.name or "").strip().lower() == "upload"), None)
        if not col:
            sys.exit(1)

        vids = [m for m in cl.collection_medias(col.id, amount=50) if getattr(m, "media_type", None) == 2]
        avail = [m for m in vids if str(m.pk) not in done_pks]
        if not avail:
            print("empty")
            return

        pick = random.choice(avail)
        if dry:
            print(f"ok ({len(avail)}/{len(vids)})")
            return

        raw = Path(cl.video_download(int(pick.pk), folder=tdp))
        out = _proc(raw, tdp / "o.mp4", u)
        th = tdp / "t.jpg"
        subprocess.run(
            ["ffmpeg", "-y", "-ss", "1.0", "-i", str(out), "-frames:v", "1", "-q:v", "2", str(th)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        cap = getattr(pick, "caption_text", None) or ""
        media = cl.clip_upload(path=out, caption=cap, thumbnail=th if th.is_file() else None)
        _mark(str(pick.pk), str(media.pk), str(media.code))

        reel_url = f"https://www.instagram.com/reel/{media.code}/"
        orig_author = getattr(getattr(pick, "user", None), "username", "unknown")
        cap_preview = (cap.replace("\n", " ").strip()[:180] + "...") if len(cap.strip()) > 180 else cap.replace("\n", " ").strip()
        embed = {
            "title": "New Reel Uploaded",
            "url": reel_url,
            "description": f"**[Watch Reel]({reel_url})**",
            "color": 0x57F287,
            "fields": [
                {"name": "Account", "value": f"@{u}", "inline": True},
                {"name": "Media ID", "value": f"`{media.pk}`", "inline": True},
                {"name": "Queue Left", "value": f"{len(avail) - 1}/{len(vids)}", "inline": True},
                {"name": "Source", "value": f"@{orig_author}", "inline": True},
            ],
            "footer": {"text": "Scheduled run" if is_sched else "Manual run"},
        }
        if cap_preview:
            embed["fields"].append({"name": "Caption", "value": cap_preview, "inline": False})
        _hook(webhook, u, pfp, embed)
        print("done")


if __name__ == "__main__":
    main()
