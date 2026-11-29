"""Laporan run dan paket ZIP.

Keluaran per kelompok (TOR + RAB-nya) ditulis `tor_rab_checklist.write_bundle` (format notebook):
    checklist_tor.json/.md · checklist_rab.json/.md · checklist_rab_engine.json · llm_tor.json · hasil_gabungan.json · ringkasan.html
Folder `laporan/` setiap run:
    satu kelompok      -> salinan berkas keluaran kelompok itu (sama persis dengan keluaran notebook)
    beberapa kelompok  -> ringkasan.html (checklist semua kelompok) + kelompok.json (daftar kelompok, ringkasan, lokasi berkas)
"""
from __future__ import annotations

import html
import json
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import tor_rab_checklist as trc


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_json(path: Path, obj) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def write_laporan(out: Path, bundles: list[dict]) -> list[Path]:
    """bundles: [{"folder", "dir", "tor_res", "rab_res"}] (satu per kelompok). Return berkas yang ditulis."""
    out.mkdir(parents=True, exist_ok=True)
    if len(bundles) == 1:
        written = []
        for p in sorted(bundles[0]["dir"].iterdir()):
            if p.is_file():
                shutil.copy2(p, out / p.name)
                written.append(out / p.name)
        return written
    page = ['<!doctype html><meta charset="utf-8"><title>Hasil pemeriksaan TOR & RAB</title>',
            '<style>:root{color-scheme:light dark}body{margin:16px;font-family:system-ui,sans-serif}</style>']
    index = []
    for b in bundles:
        page.append(f'<h2 style="font-size:16px;margin:24px 0 4px">{html.escape(b["folder"])}</h2>')
        t = b["tor_res"]
        if t is not None:
            page.append(trc.checklist_html(f"Checklist TOR — {t['source_file']}", t))
        for r in b["rab_res"]:
            page.append(trc.checklist_html(f"Checklist RAB — {r['nama']}", r))
        index.append({"folder": b["folder"], "lokasi": f"hasil/{b['folder']}/",
                      "tor": None if t is None else {"source_file": t["source_file"], "ringkasan": t["ringkasan"]},
                      "rab": [{"nama": r["nama"], "ringkasan": r["ringkasan"]} for r in b["rab_res"]]})
    (out / "ringkasan.html").write_text("\n".join(page), encoding="utf-8")
    return [out / "ringkasan.html", _write_json(out / "kelompok.json", {"generated_at": _now(), "kelompok": index})]


EXCLUDE_FROM_ZIP = {"_work", "status.json"}


def build_run_zip(run_dir: Path, zip_path: Path, extra: dict | None = None) -> Path:
    """Kemas seluruh hasil run (tanpa folder _work) dalam satu ZIP."""
    run_dir, zip_path = Path(run_dir).resolve(), Path(zip_path).resolve()
    keep = lambda p: (p.is_file() and p != zip_path and p.suffix != ".zip"
                      and not EXCLUDE_FROM_ZIP & set(p.relative_to(run_dir).parts))
    manifest = {"generated_at": _now(), "berkas": sorted(str(p.relative_to(run_dir)) for p in run_dir.rglob("*") if keep(p))}
    if extra:
        manifest.update(extra)
    _write_json(run_dir / "manifest_paket.json", manifest)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(run_dir.rglob("*")):
            if keep(p):
                z.write(p, p.relative_to(run_dir).as_posix())
    return zip_path
