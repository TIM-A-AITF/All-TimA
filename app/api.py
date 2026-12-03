"""HTTP API (FastAPI) untuk VPS.

    GET  /                    halaman uji (app/static/index.html): unggah, cek ekstraksi, checklist
    POST /runs                multipart: field "tor" (PDF TOR), "rab" (PDF RAB, berulang) dan/atau "files" (jenis dikenali otomatis);
                              query vlm=true|false  -> {"run_id", "status_url", "zip_url"}
    GET  /runs                daftar run terbaru
    GET  /runs/{run_id}       status + manifest bila selesai
    GET  /runs/{run_id}/zip   unduh paket ZIP
    GET  /runs/{run_id}/laporan/{nama}   satu berkas laporan (mis. ringkasan.html)
    GET  /runs/{run_id}/berkas/{path}    satu berkas di dalam run (PDF asli, hasil ekstraksi, checklist); ?unduh=true = sebagai unduhan
    GET  /health[?cek_endpoint=true]

Jalankan: uvicorn app.api:app --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

import json
import logging
import mimetypes
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse

from . import config
from . import pipeline

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
_RUN_ID_RE = re.compile(r"^[0-9]{8}_[0-9]{6}_[0-9a-f]{6}$")


def _close_orphan_runs() -> int:
    """Run yang masih "menunggu"/"berjalan" saat server mulai = ditinggal server sebelumnya (dihentikan di tengah proses) → tandai gagal,
    agar halaman uji tidak menunggu selamanya."""
    n = 0
    if config.RUNS_DIR.is_dir():
        for d in config.RUNS_DIR.iterdir():
            if d.is_dir() and _RUN_ID_RE.match(d.name) and pipeline.read_status(d).get("status") in ("menunggu", "berjalan"):
                pipeline._write_status(d, status="gagal", error="server berhenti sebelum run selesai; unggah ulang dokumennya")
                n += 1
    return n


@asynccontextmanager
async def _lifespan(_app):
    n = _close_orphan_runs()
    if n:
        logging.getLogger("api").warning("%d run tertinggal (server berhenti di tengah proses) ditandai gagal", n)
    yield


app = FastAPI(title="Checklist TOR & RAB", version="1.1", lifespan=_lifespan)
_pool = ThreadPoolExecutor(max_workers=max(1, config.PIPELINE_WORKERS))
STATIC_DIR = Path(__file__).resolve().parent / "static"
_TEXT_TYPES = {".json": "application/json", ".md": "text/plain", ".jsonl": "text/plain", ".html": "text/html"}


def _run_dir(run_id: str) -> Path:
    if not _RUN_ID_RE.match(run_id):
        raise HTTPException(400, "run_id tidak valid")
    d = config.RUNS_DIR / run_id
    if not d.is_dir():
        raise HTTPException(404, "run tidak ditemukan")
    return d


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC_DIR / "index.html", media_type="text/html; charset=utf-8")


@app.get("/health")
def health(cek_endpoint: bool = False):
    """cek_endpoint=true: ping endpoint VLM & penilai (lebih lambat; HEALTHCHECK Docker memakai versi tanpa ping)."""
    import tor_extractor as tor
    ok, why = tor.ocr_status()
    out = {"status": "ok", "ocr": ok, "ocr_info": why or "siap",
           "vlm_endpoint": config.VLM_ENDPOINT_URL, "judge_endpoint": config.JUDGE_ENDPOINT_URL}
    if cek_endpoint:
        out["vlm_hidup"], out["vlm_info"] = pipeline.ping(config.VLM_ENDPOINT_URL, config.VLM_API_KEY)
        out["judge_hidup"], out["judge_info"] = pipeline.ping(config.JUDGE_ENDPOINT_URL, config.JUDGE_API_KEY)
    return out


@app.post("/runs", status_code=202)
async def create_run(files: Optional[list[UploadFile]] = File(None), tor: Optional[list[UploadFile]] = File(None),
                     rab: Optional[list[UploadFile]] = File(None), vlm: bool = True):
    """Berkas di field "tor" / "rab" diproses sesuai field-nya; berkas di "files" dikenali otomatis (classify_pdf)."""
    uploads = [(uf, None) for uf in files or []] + [(uf, "TOR") for uf in tor or []] + [(uf, "RAB") for uf in rab or []]
    uploads = [(uf, k) for uf, k in uploads if uf is not None and uf.filename]
    if not uploads:
        raise HTTPException(400, "minimal satu berkas")
    run_dir = pipeline.create_run()
    limit = int(config.MAX_UPLOAD_MB * 1024 * 1024)
    jenis: dict[str, str] = {}
    for uf, kind in uploads:
        name = pipeline.safe_filename(uf.filename or "berkas.pdf")
        stem, suffix, n = Path(name).stem, Path(name).suffix, 2
        while (run_dir / "upload" / name).exists():          # nama sama di dua field: jangan saling menimpa
            name = f"{stem} ({n}){suffix}"; n += 1
        data = await uf.read()
        if len(data) > limit:
            raise HTTPException(413, f"{name} melebihi {config.MAX_UPLOAD_MB:g} MB")
        (run_dir / "upload" / name).write_bytes(data)
        if kind:
            jenis[name] = kind
    if jenis:
        (run_dir / "jenis.json").write_text(json.dumps(jenis, ensure_ascii=False, indent=2), encoding="utf-8")
    _pool.submit(pipeline.process_run, run_dir, vlm)
    rid = run_dir.name
    return {"run_id": rid, "status_url": f"/runs/{rid}", "zip_url": f"/runs/{rid}/zip"}


@app.get("/runs")
def list_runs(limit: int = 30):
    if not config.RUNS_DIR.is_dir():
        return []
    dirs = sorted((p for p in config.RUNS_DIR.iterdir() if p.is_dir() and _RUN_ID_RE.match(p.name)), reverse=True)[:max(1, limit)]
    out = []
    for d in dirs:
        s = pipeline.read_status(d)
        up = d / "upload"
        out.append({"run_id": d.name, "status": s.get("status"), "tahap": s.get("tahap"), "ringkasan": s.get("ringkasan"),
                    "berkas": sorted(p.name for p in up.iterdir() if p.is_file()) if up.is_dir() else []})
    return out


@app.get("/runs/{run_id}")
def get_run(run_id: str):
    d = _run_dir(run_id)
    out = pipeline.read_status(d)
    out.pop("trace", None)
    if (d / "manifest.json").exists():
        out["manifest"] = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    return out


@app.get("/runs/{run_id}/zip")
def get_zip(run_id: str):
    d = _run_dir(run_id)
    z = d / f"hasil_{run_id}.zip"
    if not z.exists():
        raise HTTPException(409, "run belum selesai")
    return FileResponse(z, media_type="application/zip", filename=z.name)


@app.get("/runs/{run_id}/laporan/{nama}")
def get_laporan(run_id: str, nama: str):
    d = _run_dir(run_id) / "laporan"
    p = (d / nama).resolve()
    if p.parent != d.resolve() or not p.is_file():
        raise HTTPException(404, "berkas tidak ditemukan")
    return FileResponse(p, filename=p.name)


@app.get("/runs/{run_id}/berkas/{path:path}")
def get_berkas(run_id: str, path: str, unduh: bool = False):
    d = _run_dir(run_id).resolve()
    p = (d / path).resolve()
    rel = p.relative_to(d).parts if d in p.parents else ()
    if not rel or not p.is_file() or "_work" in rel or p.name.startswith("."):
        raise HTTPException(404, "berkas tidak ditemukan")
    media = _TEXT_TYPES.get(p.suffix.lower()) or mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    if media.startswith("text/") or media == "application/json":
        media += "; charset=utf-8"
    return FileResponse(p, media_type=media, filename=p.name) if unduh else FileResponse(p, media_type=media)
