import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import streamlit as st

import licensing

if os.name == "nt":
    DEFAULT_DIR = str(Path.home() / "OneDrive" / "Desktop" / "mp 3")
else:
    DEFAULT_DIR = str(Path.home() / "Music")
QUALITIES = {"Best (V0)": "0", "High (192k)": "192", "Standard (128k)": "128"}
LICENSE_FILE = Path(os.environ.get("APPDATA", str(Path.home()))) / "MusicDownloader" / "license.txt"


def _resolve_server_url() -> str:
    env = os.environ.get("LICENSE_SERVER")
    if env:
        return env.rstrip("/")
    base = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
    cfg = base / "server_url.txt"
    try:
        if cfg.exists():
            val = cfg.read_text(encoding="utf-8").strip()
            if val:
                return val.rstrip("/")
    except OSError:
        pass
    return "https://YOUR-SERVER.onrender.com"


SERVER_URL = _resolve_server_url()
ONLINE = "YOUR-SERVER" not in SERVER_URL and SERVER_URL.startswith("http")


def offline_valid(code: str) -> bool:
    return licensing.validate(code)


def _asset(name: str) -> str:
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


LOGO = _asset("logo.png")


def machine_id() -> str:
    raw = f"{os.environ.get('COMPUTERNAME', '')}|{uuid.getnode()}|{os.environ.get('USERNAME', '')}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def activate_online(code: str) -> dict:
    payload = json.dumps({"code": code, "machine_id": machine_id()}).encode("utf-8")
    req = urllib.request.Request(
        SERVER_URL + "/activate", data=payload,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read())
        except Exception:
            return {"ok": False, "reason": "http_error"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": "network", "detail": str(exc)}


ACTIVATION_DAYS = 30
FREE_LIMIT = 2
HISTORY_FILE = LICENSE_FILE.parent / "used_codes.txt"
FREE_FILE = LICENSE_FILE.parent / "free_searches.txt"


def load_free() -> int:
    try:
        return int(FREE_FILE.read_text(encoding="utf-8").strip() or "0")
    except (OSError, ValueError):
        return 0


def add_free() -> int:
    n = load_free() + 1
    try:
        FREE_FILE.parent.mkdir(parents=True, exist_ok=True)
        FREE_FILE.write_text(str(n), encoding="utf-8")
    except OSError:
        pass
    return n


def load_license() -> tuple[str, str]:
    try:
        raw = LICENSE_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return "", ""
    if "|" in raw:
        code, date = raw.split("|", 1)
        return code.strip(), date.strip()
    return raw, ""


def save_license(code: str) -> None:
    try:
        LICENSE_FILE.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).isoformat()
        LICENSE_FILE.write_text(f"{code.strip()}|{stamp}", encoding="utf-8")
    except OSError:
        pass


def license_active(code: str, date: str) -> bool:
    if not code or not date:
        return False
    try:
        activated = datetime.fromisoformat(date)
    except ValueError:
        return False
    if activated.tzinfo is None:
        activated = activated.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - activated).days < ACTIVATION_DAYS


def load_history() -> list[str]:
    try:
        return [ln.strip() for ln in HISTORY_FILE.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except OSError:
        return []


def add_history(code: str) -> None:
    try:
        HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        with HISTORY_FILE.open("a", encoding="utf-8") as fh:
            fh.write(code + "\n")
    except OSError:
        pass


def _run(cmd: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def sanitize(text: str) -> str:
    text = re.sub(r'[<>:"/\\|?*]', "", text)
    return re.sub(r"\s+", " ", text).strip()[:150]


def youtube_embed(url: str) -> str:
    m = re.search(r"(?:v=|youtu\.be/|embed/)([A-Za-z0-9_-]{11})", url)
    if not m:
        return url
    return f"https://www.youtube.com/embed/{m.group(1)}?autoplay=1"


@st.cache_data(ttl="20m", show_spinner="Searching…")
def search_music(query: str, count: int) -> list[dict]:
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--flat-playlist", "--dump-single-json", "--no-warnings",
        f"ytsearch{count}:{query}",
    ]
    result = _run(cmd)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip().splitlines()[-1] if result.stderr else "Search failed")
    data = json.loads(result.stdout)
    entries = data.get("entries") or []
    out = []
    for e in entries:
        if not e:
            continue
        dur = e.get("duration")
        out.append({
            "title": e.get("title") or "Unknown",
            "uploader": e.get("uploader") or e.get("channel") or "",
            "duration": f"{int(dur // 60)}:{int(dur % 60):02d}" if dur else "",
            "seconds": dur or 0,
            "url": e.get("url") or e.get("webpage_url") or "",
        })
    return out


def pitch_shift(path: Path, semitones: int) -> Path:
    if semitones == 0 or not path.exists():
        return path
    factor = 2 ** (semitones / 12)
    suffix = f" [key {semitones:+d}]"
    out = path.with_name(path.stem + suffix + ".mp3")
    af = (
        f"aresample=44100,asetrate=44100*{factor:.6f},"
        f"atempo={1 / factor:.6f},aresample=44100"
    )
    cmd = [
        "ffmpeg", "-y", "-i", str(path), "-af", af,
        "-c:a", "libmp3lame", "-b:a", "320k", str(out),
    ]
    result = _run(cmd, timeout=600)
    if out.exists() and out.stat().st_size > 0:
        try:
            path.unlink()
        except OSError:
            pass
        return out
    return path


def download_audio(url: str, semitones: int = 0) -> Path:
    """Download best audio via yt-dlp (no ffmpeg required). Returns the file path."""
    tmpdir = Path(tempfile.mkdtemp(prefix="magicmusic_"))
    out_tmpl = str(tmpdir / "%(title)s.%(ext)s")
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "-f", "bestaudio", "--no-playlist", "--no-warnings",
        "--quiet", "--no-progress",
        "--retries", "10", "--fragment-retries", "10", "--retry-sleep", "3",
        "-o", out_tmpl, url,
    ]
    _run(cmd, timeout=600)
    files = [f for f in tmpdir.glob("*") if f.is_file() and not f.name.endswith(".part")]
    if not files:
        return Path()
    path = max(files, key=lambda p: p.stat().st_mtime)
    if semitones != 0:
        path = pitch_shift(path, semitones)
    return path


def download_one(url: str, out_dir: str, quality: str, semitones: int = 0) -> tuple[Path, str]:
    """Download audio; return (path, mime). Persists a copy to out_dir when ffmpeg
    is available (desktop exe). On hosted/web, caller serves bytes via download_button."""
    path = download_audio(url, semitones)
    if not path or not path.exists():
        return Path(), ""
    mime = "audio/mpeg" if path.suffix.lower() == ".mp3" else "audio/webm"
    target_dir = Path(out_dir) if out_dir else None
    if FFMPEG and target_dir:
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            dest = target_dir / path.name
            if dest != path:
                if not (dest.exists() and dest.stat().st_size == path.stat().st_size):
                    shutil.copy2(path, dest)
        except OSError:
            pass
    return path, mime


FFMPEG = shutil.which("ffmpeg")


def needs_server_download() -> bool:
    """True on hosted/cloud where ffmpeg is absent and files must be served back."""
    return not FFMPEG


st.set_page_config(page_title="Magic Music", page_icon=LOGO)

st.html(
    """
    <style>
    .stApp { background:
        radial-gradient(1200px 600px at 80% -10%, rgba(0,140,255,0.18), transparent 60%),
        radial-gradient(900px 500px at 0% 110%, rgba(0,120,255,0.12), transparent 60%),
        linear-gradient(180deg, #05070E 0%, #070B16 100%); }
    h1, h2, h3 { color: #E9C766 !important;
        text-shadow: 0 0 18px rgba(0,150,255,0.25); letter-spacing: .3px; }
    .mm-title { font-size: 2.1rem; font-weight: 800;
        background: linear-gradient(90deg,#F4E08A,#D4AF37 55%,#B8860B);
        -webkit-background-clip: text; background-clip: text; color: transparent;
        text-shadow: 0 0 22px rgba(0,160,255,0.35); margin:0; line-height:1.1; }
    .mm-sub { color:#7FB4FF; font-weight:600; letter-spacing:.5px; }
    .mm-tag { color:#9AA7C7; font-style: italic; }
    .stButton button { border:1px solid rgba(0,170,255,0.5); box-shadow:0 0 14px rgba(0,150,255,0.25); }
    .stButton button[kind="primary"], button[kind="primary"] {
        background: linear-gradient(90deg,#F4E08A,#D4AF37 60%,#B8860B) !important;
        color:#1A1400 !important; border:none !important; font-weight:700 !important;
        box-shadow:0 0 18px rgba(212,175,55,0.45) !important; }
    [data-testid="stWidgetLabel"] label, .stMultiSelect label { color:#FF5A5A !important; }
    .stTextInput input, .stSelectbox div[data-baseweb="select"] > div {
        background:#0E1524 !important; border:1px solid rgba(0,170,255,0.35) !important; color:#E8E8E8 !important; }
    [data-testid="stBaseSlider"] { box-shadow:0 0 10px rgba(0,150,255,0.15); }
    .stSuccess { background:rgba(0,200,120,0.12); border:1px solid rgba(0,200,120,0.5); color:#39E58C !important; }
    .stProgress > div > div > div { background:linear-gradient(90deg,#00A0FF,#39E58C) !important; }
    section[data-testid="stSidebar"] { background:#070B16; border-right:1px solid rgba(0,170,255,0.25); }
    @media (max-width: 640px) {
      .mm-title { font-size: 1.6rem !important; }
      .stButton button { min-height: 46px !important; font-size: 15px !important; }
      .stTextInput input, .stSelectbox div[data-baseweb="select"] > div { min-height: 46px !important; }
      [data-testid="stWidgetLabel"] label { font-size: 14px !important; }
      .stMultiSelect, .stCheckbox { min-height: 44px !important; }
      [data-testid="stVerticalBlock"] { gap: 0.4rem !important; }
      .stProgress { margin: 6px 0 !important; }
      h1, h2, h3 { font-size: 1.15rem !important; }
    }
    </style>
    """
)

saved_code, saved_date = load_license()
if not st.session_state.get("activated") and saved_code:
    if ONLINE:
        res = activate_online(saved_code)
        if res.get("ok"):
            st.session_state["activated"] = True
        elif res.get("reason") == "used_other_device":
            st.session_state["blocked"] = True
        elif res.get("reason") == "expired":
            st.session_state["expired"] = True
    elif license_active(saved_code, saved_date):
        st.session_state["activated"] = True
    else:
        st.session_state["expired"] = True

if st.session_state.get("blocked"):
    st.title("Magic Music")
    st.error("This code has already been activated on another device.", icon=":material/block:")
    st.stop()

if not st.session_state.get("activated") and load_free() >= FREE_LIMIT:
    st.title("Magic Music")
    expired = st.session_state.get("expired") or (bool(saved_code) and not license_active(saved_code, saved_date))
    st.warning("Your free searches are used up. Enter an activation code to subscribe.",
               icon=":material/lock:")
    st.caption("Plans: R500 once (lifetime) · R50/month (30 days).")
    with st.form("activate_form", border=False):
        entered = st.text_input("Activation code", key="license_input",
                                placeholder="MUSIC-123456-XXXX-XXXX-XXXXX")
        go = st.form_submit_button("Activate", icon=":material/key:", type="primary", key="activate_btn")
    if go:
        code = entered.strip().upper()
        if code == saved_code:
            st.error("This code has expired. Please enter a new code.")
        elif code in load_history():
            st.error("This code has already been used. Please enter a new code.")
        else:
            if ONLINE:
                res = activate_online(code)
                if res.get("ok"):
                    save_license(code)
                    add_history(code)
                    st.session_state["activated"] = True
                    st.rerun()
                elif res.get("reason") == "used_other_device":
                    st.error("This code was already used on another device.")
                elif res.get("reason") == "expired":
                    st.error("This code's subscription has expired. Ask the seller to renew it.")
                elif res.get("reason") == "network":
                    st.error("Could not reach the subscription server. Check your internet and try again.")
                else:
                    st.error("Invalid activation code.")
            else:
                if offline_valid(code):
                    save_license(code)
                    add_history(code)
                    st.session_state["activated"] = True
                    st.rerun()
                else:
                    st.error("Invalid activation code.")
    st.stop()

if not st.session_state.get("activated"):
    left = max(0, FREE_LIMIT - load_free())
    st.info(f"Free preview: {left} of {FREE_LIMIT} searches left. Subscribe to keep going.",
            icon=":material/volunteer_activism:")

with st.container(horizontal=True, vertical_alignment="center"):
    st.image(LOGO, width=110, alt="Magic Music logo")
    with st.container():
        st.markdown('<div class="mm-title">Magic Music</div>', unsafe_allow_html=True)
        st.markdown('<span class="mm-sub">by Merqanta</span>', unsafe_allow_html=True)
        st.markdown('<span class="mm-tag">Music • Faith • Inspiration</span>', unsafe_allow_html=True)

out_dir = st.session_state.get("out_dir", DEFAULT_DIR)
max_len = st.session_state.get("max_len", 10)
quality = QUALITIES[st.session_state.get("quality", "Best (V0)")]
keychange = st.session_state.get("keychange", 0)

st.caption("Search by keyword — popular pop, 80s, 90s, greatest hits.")

with st.form("search_form", border=False):
    query = st.text_input(
        "Search", placeholder="e.g. 80s greatest hits", key="query",
        label_visibility="collapsed",
    )
    count = st.slider("Number of results", min_value=5, max_value=100, value=100, step=5)
    submitted = st.form_submit_button("Search", icon=":material/search:", type="primary", key="search_submit")

if submitted:
    if not query.strip():
        st.warning("Enter a search term first.")
    else:
        if not st.session_state.get("activated"):
            add_free()
        try:
            st.session_state["results"] = search_music(query.strip(), count)
            st.session_state["last_query"] = query.strip()
        except Exception as exc:  # noqa: BLE001
            st.error(f"Search failed: {exc}")
            st.session_state["results"] = []

raw_results = st.session_state.get("results", [])
results = [r for r in raw_results if r.get("seconds", 0) <= max_len * 60]

if raw_results and not results:
    st.info(f"All matches were longer than {max_len} min. Raise the limit in Manage app.")

if results:
    st.subheader(f"Results for “{st.session_state.get('last_query', '')}”")
    st.caption(f"Showing individual tracks up to {max_len} min. Preview any track before downloading.")

    sel_indices: list[int] = []
    for i, r in enumerate(results):
        with st.container(border=True):
            row = st.container(horizontal=True, vertical_alignment="top")
            with row:
                info = st.container()
                with info:
                    st.markdown(f"**{r['title']}**")
                    st.caption(f"{r['uploader']}  •  {r['duration']}")
                pick = st.container()
                with pick:
                    if st.checkbox("Select", key=f"sel_{i}"):
                        sel_indices.append(i)
            ex = st.expander(":material/play_circle:  Preview", on_change="rerun", key=f"prev_{i}")
            if ex.open:
                with ex:
                    embed = youtube_embed(r["url"])
                    st.iframe(embed, height=200)

    with st.container(horizontal=True, vertical_alignment="bottom"):
        dl = st.button("Download selected", icon=":material/download:", type="primary", width="stretch")
        allbtn = st.button("Download all", icon=":material/download_done:", width="stretch")

    if dl or allbtn:
        target_dir = Path(out_dir) if out_dir else None
        try:
            if target_dir is not None:
                target_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            target_dir = None
        if target_dir is None or not target_dir.exists():
            st.error("Download folder does not exist. Fix it in Manage app.")
            else:
                targets = list(range(len(results))) if allbtn else sel_indices
                if not targets:
                    st.info("Select at least one track.")
                else:
                    bar = st.progress(0.0, text="Preparing…")
                    done, failed = 0, []
                    files_to_offer = []
                    for n, idx in enumerate(targets, 1):
                        r = results[idx]
                        bar.progress(n / len(targets), text=f"Preparing {r['title']}…")
                        try:
                            path, mime = download_one(r["url"], out_dir, quality, keychange)
                            if path and path.exists():
                                files_to_offer.append((path, mime, r["title"], idx))
                                done += 1
                            else:
                                failed.append(r["title"])
                        except Exception as exc:  # noqa: BLE001
                            failed.append(f"{r['title']} ({exc})")
                    bar.empty()
                    if files_to_offer:
                        key_txt = f" in key {keychange:+d}" if keychange else ""
                        saved_txt = ""
                        if FFMPEG:
                            saved_txt = f" (also saved to {out_dir})"
                        st.success(f"Prepared {done}/{len(targets)}{key_txt}{saved_txt}")
                        for path, mime, title, idx in files_to_offer:
                            try:
                                data = path.read_bytes()
                            except Exception:
                                continue
                            st.download_button(
                                label=f"⬇ {title}",
                                data=data,
                                file_name=path.name,
                                mime=mime,
                                key=f"dl_{idx}",
                            )
                            try:
                                path.unlink(missing_ok=True)
                            except Exception:
                                pass
                    else:
                        st.error("No tracks could be prepared.")
                    if failed:
                        with st.expander(f"{len(failed)} failed"):
                            for f in failed:
                                st.write(f"- {f}")
else:
    st.info("Search for something to get started.")

with st.container(horizontal=True, horizontal_alignment="right"):
    with st.expander("Manage app", icon=":material/tune:"):
        st.text_input("Download folder", value=DEFAULT_DIR, key="out_dir")
        st.selectbox("Audio quality", list(QUALITIES), key="quality")
        st.slider("Max song length (minutes)", min_value=3, max_value=30, value=10, step=1,
                  key="max_len",
                  help="Longer videos (full albums / compilations) are hidden.")
        st.slider("Key change (semitones)", min_value=-5, max_value=5, value=0, step=1,
                  key="keychange",
                  help="Pitch-shift downloads. 0 = original key. -5 lower, +5 higher.")
        st.caption("Magic Music by Merqanta — individual tracks via yt-dlp + ffmpeg.")

