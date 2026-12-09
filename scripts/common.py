"""Shared helpers: data paths, JSON load/save, 番號 parsing."""
import json
import os
import re
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(ROOT, "data")
VIDEOS_PATH = os.path.join(DATA_DIR, "videos.json")
STATE_PATH = os.path.join(DATA_DIR, "state.json")

TZ = timezone(timedelta(hours=8))

SHARE_URL = os.environ.get(
    "PIKPAK_SHARE_URL",
    "https://mypikpak.com/s/VP4eNUApbmDIbTPZKQ9IyU0xo2/AAAAAXWS5d3gkVt3ZIvGDlwUo2_VP4",
)

VIDEO_EXT = {".mp4", ".mkv", ".avi", ".wmv", ".mov", ".ts", ".m4v", ".flv", ".rmvb", ".webm", ".iso"}


def now_iso():
    return datetime.now(TZ).isoformat(timespec="seconds")


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


# FC2-PPV-1234567 / FC2PPV 1234567
_FC2 = re.compile(r"FC2[-_ ]?(?:PPV[-_ ]?)?(\d{5,8})", re.I)
# HEYZO-1234
_HEYZO = re.compile(r"HEYZO[-_ ]?(\d{3,5})", re.I)
# Numeric-only uncensored codes like 010120-001 / 010120_001
_NUMERIC = re.compile(r"^(\d{6})[-_](\d{2,3})(?!\d)")
# Standard: optional digit prefix + letters + optional dash + digits, e.g. 390JAC-056, IPX-535, HODV-20383
_STD = re.compile(r"^(\d{0,4}[A-Za-z]{2,10})[-_ ]?(\d{2,6})(?![0-9])")


def parse_code(filename):
    """Extract 番號 from a filename; returns '' when not recognisable."""
    base = os.path.splitext(os.path.basename(filename))[0].strip()
    base = re.sub(r"^\[[^\]]*\]\s*", "", base)  # strip leading [tag]
    base = re.sub(r"^[\w.-]+\.[a-z]{2,6}@", "", base, flags=re.I)  # strip "www.site.la@" prefixes
    m = _FC2.search(base)
    if m:
        return f"FC2-PPV-{m.group(1)}"
    m = _HEYZO.search(base)
    if m:
        return f"HEYZO-{m.group(1)}"
    m = _NUMERIC.match(base)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    m = _STD.match(base)
    if m:
        return f"{m.group(1).upper()}-{m.group(2)}"
    return ""
