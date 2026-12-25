import base64, json, os, random, shutil, subprocess, sys, tempfile
from pathlib import Path
from instagrapi import Client

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".state"
FONT = Path(__file__).resolve().parent / ".f.ttf"


def _done() -> set[str]:
    if not STATE.is_file():
        return set()
    return {x.strip().split()[0] for x in STATE.read_text().splitlines() if x.strip()}


def _mark(pk: str) -> None:
    with STATE.open("a", encoding="utf-8") as f:
        f.write(f"{pk}\n")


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


def main() -> None:
    dry = "--dry" in sys.argv
    u = os.environ.get("IG_USERNAME", "").strip()
    sb64 = os.environ.get("IG_SESSION_JSON", "").strip()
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

        col = next((c for c in cl.collections() if (c.name or "").strip().lower() == "upload"), None)
        if not col:
            sys.exit(1)

        vids = [m for m in cl.collection_medias(col.id, amount=50) if getattr(m, "media_type", None) == 2]
        avail = [m for m in vids if str(m.pk) not in _done()]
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
        subprocess.run(["ffmpeg", "-y", "-ss", "1.0", "-i", str(out), "-frames:v", "1", "-q:v", "2", str(th)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cl.clip_upload(path=out, caption=getattr(pick, "caption_text", None) or "", thumbnail=th if th.is_file() else None)
        _mark(str(pick.pk))
        print("done")


if __name__ == "__main__":
    main()
