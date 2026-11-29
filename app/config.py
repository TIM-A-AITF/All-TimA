"""Konfigurasi terpusat. Semua nilai dibaca dari environment (lihat .env.example).

Bawaan path relatif terhadap root repo (folder induk `app/`), sehingga perintah yang
sama jalan di laptop maupun di container (/app). Tidak ada path absolut lokal.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path


def _path(name: str, default: Path) -> Path:
    v = os.environ.get(name)
    return Path(v).expanduser().resolve() if v else default.resolve()


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


# ---------- Struktur repo ----------
BASE_DIR = _path("APP_BASE_DIR", Path(__file__).resolve().parent.parent)
EXTRACTOR_DIR = _path("EXTRACTOR_DIR", BASE_DIR / "Ekstraktor-TOR-RAB")
CHECKLIST_DIR = _path("CHECKLIST_DIR", BASE_DIR / "Checklist-Rule-TOR-RAB")

# Diteruskan ke checklist_common (dibaca saat modul checklist di-import)
os.environ.setdefault("CHECKLIST_RULES_DIR", str(CHECKLIST_DIR / "rules"))
os.environ.setdefault("CHECKLIST_KATALOG_DIR", str(CHECKLIST_DIR / "katalog_sbm"))
os.environ.setdefault("CHECKLIST_WILAYAH_CSV", str(CHECKLIST_DIR / "wilayah_indonesia.csv"))

# ---------- Data run ----------
WORKSPACE = _path("TOR_RAB_WORKSPACE", BASE_DIR / "workspace")
RUNS_DIR = WORKSPACE / "runs"
os.environ.setdefault("CHECKLIST_CACHE_DIR", str(WORKSPACE / "cache"))

# ---------- Ekstraksi ----------
TESSERACT_CMD = os.environ.get("TESSERACT_CMD") or None      # None = cari di PATH (di Docker: /usr/bin/tesseract)
PAIR_MIN_SCORE = float(os.environ.get("PAIR_MIN_SCORE", "0.35"))
MAX_UPLOAD_MB = float(os.environ.get("MAX_UPLOAD_MB", "50"))
KEEP_WORK_DIR = _bool("KEEP_WORK_DIR", False)

def _base_url(v: str | None) -> str | None:
    """URL dasar endpoint: 'https://host/v1/chat/completions' / 'https://host/v1' / 'https://host/' -> 'https://host'."""
    v = (v or "").strip()
    for suffix in ("/v1/chat/completions", "/chat/completions", "/v1"):
        if v.rstrip("/").endswith(suffix):
            v = v.rstrip("/")[: -len(suffix)]
    return v.rstrip("/") or None


# ---------- VLM deskripsi gambar TOR (Qwen3-VL-2B, server terpisah) — tor_extractor.FigureVLMEndpoint ----------
VLM_ENDPOINT_URL = _base_url(os.environ.get("VLM_ENDPOINT_URL"))   # URL dasar, mis. https://host-vlm ; kosong = deskripsi gambar dilewati
VLM_DOCS_URL = _base_url(os.environ.get("VLM_DOCS_URL"))           # host Swagger (/openapi.json) bila beda dengan VLM_ENDPOINT_URL
VLM_MODE = os.environ.get("VLM_MODE", "auto")                      # auto (baca openapi.json) | openai (vLLM/SGLang) | custom (multipart)
VLM_MODEL = os.environ.get("VLM_MODEL") or None                    # kosong = id model dibaca dari {url}/v1/models
VLM_API_KEY = os.environ.get("VLM_API_KEY") or None
VLM_TIMEOUT_SEC = int(float(os.environ.get("VLM_TIMEOUT_SEC", "180")))
VLM_MAX_NEW_TOKENS = int(os.environ.get("VLM_MAX_NEW_TOKENS", "400"))
VLM_MIN_AREA = float(os.environ.get("VLM_MIN_AREA", "2500"))

# ---------- Penilai TOR I.M–I.R (qwen3-4b-aitf-tim-a, server terpisah) — tor_rab_checklist.TorJudgeEndpoint ----------
JUDGE_ENDPOINT_URL = _base_url(os.environ.get("JUDGE_ENDPOINT_URL"))   # kosong = butir model berstatus "Perlu Dicek"
JUDGE_DOCS_URL = _base_url(os.environ.get("JUDGE_DOCS_URL"))
JUDGE_MODE = os.environ.get("JUDGE_MODE", "auto")                       # auto | openai | custom
JUDGE_MODEL = os.environ.get("JUDGE_MODEL") or None                     # kosong = dibaca dari {url}/v1/models
JUDGE_API_KEY = os.environ.get("JUDGE_API_KEY") or None
JUDGE_MAX_NEW_TOKENS = int(os.environ.get("JUDGE_MAX_NEW_TOKENS", "1024"))
JUDGE_WORKERS = int(os.environ.get("JUDGE_WORKERS", "6"))               # 6 unit per TOR dikirim paralel
JUDGE_TIMEOUT_SEC = int(float(os.environ.get("JUDGE_TIMEOUT_SEC", "300")))
# System prompt penilai: sysprompts_kelompok.json di repo HF model (harus sama dengan saat training). Kosong = prompt bawaan modul.
SYSPROMPT_HF_REPO = os.environ.get("SYSPROMPT_HF_REPO", "dwiiittt/qwen3-4b-aitf-tim-a").strip() or None
ENDPOINT_PING_SEC = float(os.environ.get("ENDPOINT_PING_SEC", "15"))    # batas waktu cek hidup endpoint di awal run

# ---------- API ----------
PIPELINE_WORKERS = int(os.environ.get("PIPELINE_WORKERS", "1"))   # >1 tidak disarankan: CFG ekstraktor bersifat global


_ready = False


def setup() -> None:
    """Tambahkan folder ekstraktor & checklist ke sys.path dan terapkan CFG ekstraktor. Aman dipanggil berulang."""
    global _ready
    if _ready:
        return
    for p in (EXTRACTOR_DIR, CHECKLIST_DIR):
        if str(p) not in sys.path:
            sys.path.insert(0, str(p))
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    Path(os.environ["CHECKLIST_CACHE_DIR"]).mkdir(parents=True, exist_ok=True)
    import tor_extractor as tor
    tor.CFG["tesseract_cmd"] = TESSERACT_CMD
    tor.CFG["debug"] = False
    _ready = True
