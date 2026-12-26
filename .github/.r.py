import base64, json, os, random, re, subprocess, sys, tempfile
from pathlib import Path
import requests
from instagrapi import Client

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".state"
FONT = Path(__file__).resolve().parent / ".f.ttf"

GRADES = {
    "vivid": "eq=contrast=1.10:saturation=1.28:brightness=0.02,unsharp=3:3:0.6:3:3:0.0",
    "boosted": "eq=contrast=1.12:saturation=1.22:brightness=0.02:gamma=0.97,colorbalance=rs=0.03:gs=0.01:bs=-0.02,unsharp=3:3:0.5:3:3:0.0",
    "ocean": "eq=contrast=1.09:saturation=1.20:brightness=0.01,colorbalance=rs=-0.04:gs=0.02:bs=0.07:rm=-0.02:bm=0.04,unsharp=3:3:0.5:3:3:0.0",
}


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


def _probe(src: Path) -> tuple[int, int, float, bool]:
    try:
        out = subprocess.check_output([
            "ffprobe", "-v", "error", "-show_entries",
            "format=duration:stream=codec_type,width,height", "-of", "json", str(src),
        ], text=True)
        d = json.loads(out)
        dur = float(d.get("format", {}).get("duration") or 0.0)
        w, h, has_a = 720, 1280, False
        for s in d.get("streams", []):
            if s.get("codec_type") == "video" and s.get("width") and s.get("height"):
                w, h = int(s["width"]), int(s["height"])
            elif s.get("codec_type") == "audio":
                has_a = True
        w = max(2, w - (w % 2))
        h = max(2, h - (h % 2))
        return w, h, dur, has_a
    except Exception:
        return 720, 1280, 0.0, True


def _analyze_and_rewrite(src: Path, dur: float, orig_cap: str, td: Path) -> tuple[bool, str]:
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    groq_key = os.environ.get("GROQ_API_KEY", "").strip()
    has_text = True  # safe default: never mirror if uncertain
    new_cap = orig_cap

    if gemini_key:
        frames = []
        base_dur = dur if dur > 2 else 10.0
        for i, frac in enumerate((0.2, 0.5, 0.8), 1):
            jp = td / f"f{i}.jpg"
            r = subprocess.run([
                "ffmpeg", "-y", "-ss", f"{base_dur * frac:.2f}",
                "-i", str(src), "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "4", str(jp),
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if r.returncode == 0 and jp.is_file():
                frames.append(base64.b64encode(jp.read_bytes()).decode("ascii"))
        if frames:
            prompt = (
                "Inspect these 3 frames from a short vertical video.\n"
                "1) Set has_text to true if ANY readable overlaid text, captions, subtitles, or word logos appear on screen; false if no readable text.\n"
                "2) Rewrite the caption below into a short, fresh, catchy Instagram Reel caption (1-2 lines + 3-5 relevant hashtags). Do NOT copy phrasing verbatim.\n"
                f"Original caption: {orig_cap[:500]}\n"
                'Reply ONLY valid JSON: {"has_text": true, "caption": "..."}'
            )
            parts = [{"text": prompt}] + [{"inlineData": {"mimeType": "image/jpeg", "data": b}} for b in frames]
            for model in ("gemini-2.5-flash-lite", "gemini-2.0-flash", "gemini-flash-lite-latest"):
                try:
                    resp = requests.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini_key}",
                        json={"contents": [{"parts": parts}], "generationConfig": {"temperature": 0.7}},
                        timeout=25,
                    )
                    if not resp.ok:
                        continue
                    txt = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                    txt = re.sub(r"```(?:json)?", "", txt).strip()
                    a, b = txt.find("{"), txt.rfind("}")
                    if a >= 0 and b > a:
                        obj = json.loads(txt[a:b + 1])
                        if isinstance(obj.get("has_text"), bool):
                            has_text = obj["has_text"]
                        cand_cap = str(obj.get("caption") or "").strip()
                        if cand_cap:
                            new_cap = cand_cap
                        return has_text, new_cap
                except Exception:
                    continue

    # Fallback: rewrite caption with Groq (keeps has_text=True safely)
    if groq_key and orig_cap.strip() and new_cap == orig_cap:
        try:
            resp = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {groq_key}"},
                json={
                    "model": "llama-3.1-8b-instant",
                    "messages": [
                        {"role": "system", "content": "Rewrite the Instagram caption into a short, fresh 1-2 line hook + 3-5 relevant hashtags. Return only the caption."},
                        {"role": "user", "content": orig_cap[:500]},
                    ],
                    "temperature": 0.7,
                },
                timeout=20,
            )
            if resp.ok:
                cand_cap = resp.json()["choices"][0]["message"]["content"].strip()
                if cand_cap:
                    new_cap = cand_cap
        except Exception:
            pass

    return has_text, new_cap


def _proc(src: Path, dst: Path, user: str, do_flip: bool, grade_name: str, w: int, h: int, dur: float, has_a: bool) -> Path:
    speed = 1.04
    cw = max(2, int(w * 0.96) // 2 * 2)
    ch = max(2, int(h * 0.96) // 2 * 2)
    fopt = f"fontfile='{_esc(str(FONT))}':" if FONT.is_file() else ""
    vf_parts = []
    if do_flip:
        vf_parts.append("hflip")
    vf_parts.append(f"crop={cw}:{ch},scale={w}:{h}:flags=lanczos")
    vf_parts.append(GRADES[grade_name])
    vf_parts.append("noise=alls=2:allf=t")
    vf_parts.append(f"setpts=PTS/{speed}")
    vf_parts.append(
        f"drawtext={fopt}text='{_esc('@' + user)}':"
        "x=28:y=round(h*0.06):fontsize=round(h/46):"
        "fontcolor=white@0.65:shadowcolor=black@0.65:shadowx=2:shadowy=2"
    )
    vf = ",".join(vf_parts)

    cmd = ["ffmpeg", "-y"]
    if dur > 5.0:
        cmd.extend(["-ss", "0.4", "-t", f"{dur - 0.8:.2f}"])
    cmd.extend([
        "-i", str(src),
        "-map", "0:v:0", "-map", "0:a?",
        "-vf", vf,
    ])
    if has_a:
        cmd.extend(["-af", f"atempo={speed},highpass=f=60,aresample=48000,volume=1.02"])
    cmd.extend([
        "-map_metadata", "-1",
        "-c:v", "libx264", "-preset", "fast", "-crf", "22", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(dst),
    ])
    r = subprocess.run(cmd, capture_output=True)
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
        w, h, dur, has_a = _probe(raw)
        orig_cap = getattr(pick, "caption_text", None) or ""
        has_text, cap = _analyze_and_rewrite(raw, dur, orig_cap, tdp)
        do_flip = not has_text
        grade_name = random.choice(list(GRADES))
        out = _proc(raw, tdp / "o.mp4", u, do_flip, grade_name, w, h, dur, has_a)
        th = tdp / "t.jpg"
        subprocess.run(
            ["ffmpeg", "-y", "-ss", "1.0", "-i", str(out), "-frames:v", "1", "-q:v", "2", str(th)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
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
                {"name": "Filter", "value": grade_name, "inline": True},
                {"name": "Flipped", "value": "yes" if do_flip else "no (text)", "inline": True},
            ],
            "footer": {"text": "Scheduled run" if is_sched else "Manual run"},
        }
        if cap_preview:
            embed["fields"].append({"name": "Caption", "value": cap_preview, "inline": False})
        _hook(webhook, u, pfp, embed)
        print("done")


if __name__ == "__main__":
    main()
