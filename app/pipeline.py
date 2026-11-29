#!/usr/bin/env python3
"""Orkestrator TOR + RAB — alur notebook `tor_rab_checklist_integrated_v23_6_using_endpoint` (bagian 27):

    upload -> klasifikasi (classify_pdf)
           -> ekstraksi TOR (tor_extractor) + deskripsi gambar lewat endpoint VLM (FigureVLMEndpoint)
           -> ekstraksi RAB (ExtractorRAB) + checklist RAB (engine RAB)
           -> pemasangan TOR-RAB
           -> checklist TOR: aturan + model penilai lewat endpoint (TorJudgeEndpoint); I.Q dibandingkan dengan total RAB
           -> JSON LLM TOR (llm_sections) -> write_bundle -> ZIP

Logika ekstraksi, penilaian, dan keluaran = notebook (lihat Checklist-Rule-TOR-RAB/tor_rab_checklist.py). Yang ditambahkan hanya
pembungkus layanan: beberapa berkas per run (beberapa TOR dipasangkan dengan RAB-nya lewat kode RO, lalu kemiripan kata
kegiatan/RO), status run untuk API, dan cek endpoint di awal run (endpoint mati tidak membuat setiap gambar/unit menunggu timeout).

Struktur satu run (di TOR_RAB_WORKSPACE/runs/<run_id>/):
    upload/                       PDF asli
    hasil/<kelompok>/             satu folder per TOR (kelompok_XX) + tanpa_tor/ untuk RAB yang tidak punya TOR:
        ekstraksi_tor/            JSON detail TOR (+ aset, html, llm/, llm2/, checklist_rule_based/)
        ekstraksi_rab/            JSON ringkas per RAB
        checklist_tor.json/.md · checklist_rab.json/.md · checklist_rab_engine.json · llm_tor.json · hasil_gabungan.json · ringkasan.html
    laporan/                      satu kelompok: salinan keluaran kelompok itu (sama dengan notebook);
                                  beberapa kelompok: ringkasan.html (semua kelompok) + kelompok.json
    manifest.json, status.json, hasil_<run_id>.zip

CLI:
    python -m app.pipeline TOR.pdf RAB1.pdf RAB2.pdf
"""
from __future__ import annotations

import datetime
import json
import logging
import os
import re
import shutil
import sys
import threading
import traceback
import uuid
from pathlib import Path
from typing import Optional

from . import config

config.setup()

import requests                       # noqa: E402

import ExtractorRAB as rab            # noqa: E402
import tor_extractor as tor           # noqa: E402
import checklist_rab as crab          # noqa: E402
import tor_rab_checklist as trc       # noqa: E402

from . import report                  # noqa: E402

log = logging.getLogger("pipeline")

STOP = {"dan", "yang", "untuk", "dengan", "pada", "dari", "dalam", "kegiatan", "output", "rincian", "program", "tahun"}
ALLOWED_EXT = {".pdf"}

_RUN_LOCK = threading.Lock()          # CFG ekstraktor & cache checklist bersifat global: satu run pada satu waktu
_SYS_PROMPTS: Optional[tuple[dict, str]] = None


# ---------- util ----------
def safe_filename(name: str) -> str:
    """Nama berkas upload yang aman (tanpa path, tanpa karakter terlarang)."""
    base = Path(str(name).replace("\\", "/")).name
    base = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", base).strip(" .")
    return base[:180] or f"berkas_{uuid.uuid4().hex[:6]}.pdf"


def read_status(run_dir: Path) -> dict:
    p = run_dir / "status.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def _write_status(run_dir: Path, **kw) -> None:
    """Tulis atomik (tmp + replace) agar API tidak pernah membaca berkas setengah jadi."""
    cur = read_status(run_dir)
    cur.update(kw, diperbarui=datetime.datetime.now().isoformat(timespec="seconds"))
    tmp = run_dir / f".status.{uuid.uuid4().hex[:6]}.tmp"
    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, run_dir / "status.json")


def tokens(s: str) -> set[str]:
    return set(re.findall(r"[a-z]{3,}", (s or "").lower())) - STOP


def jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


# ---------- 0. Endpoint model ----------
def ping(url: Optional[str], api_key: Optional[str] = None) -> tuple[bool, str]:
    """Cek cepat endpoint hidup (GET /v1/models, /openapi.json, /health). -> (hidup, keterangan)."""
    if not url:
        return False, "URL belum diisi"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    err = "tidak ada jawaban"
    for path in ("/v1/models", "/openapi.json", "/health"):
        try:
            r = requests.get(url + path, headers=headers, timeout=config.ENDPOINT_PING_SEC)
        except requests.RequestException as e:
            err = type(e).__name__
            continue
        if r.ok:
            return True, f"hidup ({path})"
        if r.status_code in (401, 403):
            return False, f"ditolak HTTP {r.status_code} — periksa API key"
        err = f"HTTP {r.status_code}"
    return False, f"tidak dapat dihubungi ({err})"


class _VLMGuard:
    """Pembungkus VLM endpoint: setelah `limit` kegagalan berturut-turut endpoint dianggap mati dan gambar berikutnya langsung
    dilewati (tidak menunggu retry + timeout per gambar). Antarmuka sama: .describe(img), .model_id."""

    def __init__(self, inner, limit: int = 2):
        self.inner, self.limit, self.fails, self.down = inner, limit, 0, None
        self.model_id = getattr(inner, "model_id", None)

    def describe(self, img, max_new_tokens=None):
        if self.down:
            raise RuntimeError(self.down)
        try:
            out = self.inner.describe(img, max_new_tokens)
        except Exception as e:
            self.fails += 1
            if self.fails >= self.limit:
                self.down = f"endpoint VLM dianggap mati setelah {self.fails} kegagalan berturut-turut: {e}"[:300]
            raise
        self.fails = 0
        return out


class _NoJudge:
    """Penilai pengganti bila endpoint tidak tersedia: jawaban kosong -> butir model berstatus "Perlu Dicek"."""
    model_id = None

    def generate(self, list_msgs):
        return [""] * len(list_msgs)


def system_prompts() -> tuple[dict, str]:
    """System prompt penilai dari repo HF model (sekali per proses); gagal -> prompt bawaan modul (= data latih)."""
    global _SYS_PROMPTS
    if _SYS_PROMPTS is None:
        sp = trc.system_prompts_from_hf(config.SYSPROMPT_HF_REPO) if config.SYSPROMPT_HF_REPO else {}
        _SYS_PROMPTS = (sp, f"HF {config.SYSPROMPT_HF_REPO}" if sp else "bawaan modul (sama dengan data latih)")
    return _SYS_PROMPTS


def make_endpoints(use_vlm: Optional[bool]) -> tuple[Optional[_VLMGuard], object, dict]:
    """-> (vlm atau None, judge (TorJudgeEndpoint atau _NoJudge), info untuk manifest)."""
    info: dict = {}
    vlm = None
    if use_vlm is False:
        info["vlm"] = {"status": "dimatikan", "alasan": "vlm=false pada permintaan"}
    else:
        ok, why = ping(config.VLM_ENDPOINT_URL, config.VLM_API_KEY)
        info["vlm"] = {"status": "tidak tersedia", "url": config.VLM_ENDPOINT_URL, "alasan": why}
        if ok:
            try:
                v = tor.FigureVLMEndpoint(config.VLM_ENDPOINT_URL, mode=config.VLM_MODE, docs_base=config.VLM_DOCS_URL,
                                          model=config.VLM_MODEL, api_key=config.VLM_API_KEY,
                                          max_new_tokens=config.VLM_MAX_NEW_TOKENS, timeout=config.VLM_TIMEOUT_SEC)
                vlm = _VLMGuard(v)
                info["vlm"] = {"status": "siap", "url": config.VLM_ENDPOINT_URL, "mode": v.mode, "model": v.model}
            except Exception as e:
                info["vlm"].update(status="gagal", alasan=repr(e)[:300])
    judge: object = _NoJudge()
    ok, why = ping(config.JUDGE_ENDPOINT_URL, config.JUDGE_API_KEY)
    info["penilai"] = {"status": "tidak tersedia", "url": config.JUDGE_ENDPOINT_URL, "alasan": why}
    if ok:
        try:
            j = trc.TorJudgeEndpoint(config.JUDGE_ENDPOINT_URL, mode=config.JUDGE_MODE, docs_base=config.JUDGE_DOCS_URL,
                                     model=config.JUDGE_MODEL, api_key=config.JUDGE_API_KEY,
                                     max_new_tokens=config.JUDGE_MAX_NEW_TOKENS, workers=config.JUDGE_WORKERS,
                                     timeout=config.JUDGE_TIMEOUT_SEC)
            judge = j
            info["penilai"] = {"status": "siap", "url": config.JUDGE_ENDPOINT_URL, "mode": j.mode, "model": j.model}
        except Exception as e:
            info["penilai"].update(status="gagal", alasan=repr(e)[:300])
    info["system_prompt"] = system_prompts()[1]
    return vlm, judge, info


# ---------- 1. Ekstraksi ----------
def process_tor(pdf: Path, work: Path, vlm) -> dict:
    """Notebook 27.3: JSON detail TOR + deskripsi gambar (bila VLM tersedia). Keluaran turunan ekstraktor ikut ditulis."""
    out = work / pdf.stem
    out.mkdir(parents=True, exist_ok=True)
    doc = tor.extract_pdf(pdf, str(out), write=True)
    n_fig = len(tor.figures_to_describe(doc, config.VLM_MIN_AREA))
    vlm_info = {"status": "dilewati", "alasan": "tidak ada gambar" if not n_fig else "VLM tidak tersedia", "gambar": n_fig}
    if vlm is not None and n_fig:
        doc = tor.describe_figures(doc, str(pdf), vlm, min_area=config.VLM_MIN_AREA)
        (out / f"{pdf.stem}.json").write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        v = doc.get("vlm", {})
        vlm_info = {"status": "ok" if not v.get("failed") else "sebagian_gagal", "gambar": n_fig,
                    "dideskripsikan": v.get("figures_described", 0), "gagal": len(v.get("failed", []))}
    info = tor.write_outputs(doc, out, pdf.stem)
    ident = next(iter({r["kode"]: r for r in tor.sft_material(doc)}.values()), {}).get("identitas", {})
    f = tor.checklist_fields(doc)["fields"]
    return {"kind": "TOR", "stem": pdf.stem, "pdf": pdf.name, "doc": doc, "dir": out,
            "ro": trc._ro_code(ident.get("rincian_output")) or trc.doc_ro_code(doc),
            "key": tokens(f"{f.get('I.F', {}).get('value', '')} {f.get('I.J', {}).get('value', '')}"),
            "vlm": vlm_info, "errors": {k: v for k, v in info.items() if k.endswith("_error")}}


def process_rab(pdf: Path, work: Path) -> list[dict]:
    """Notebook 27.4 + 27.6: JSON ringkas per RAB (PDF gabungan dipecah) + checklist RAB."""
    out = work / pdf.stem
    out.mkdir(parents=True, exist_ok=True)
    items = []
    for name, cj in trc.extract_rab(pdf, rab):
        js = out / f"{name}.json"
        js.write_text(json.dumps(cj, ensure_ascii=False, indent=1), encoding="utf-8")
        m = cj.get("metadata") or {}
        it = {"kind": "RAB", "name": name, "pdf": pdf.name, "compact": cj, "json": js, "res": None, "errors": {},
              "ro": trc._ro_code(m.get("ro_tabel")) or trc._ro_code(m.get("ro")),
              "key": tokens(f"{m.get('kegiatan') or ''} {m.get('kro') or ''} {m.get('unit_eselon2_satker') or ''}"),
              "alokasi_dana": m.get("alokasi_dana")}
        try:
            it["res"] = trc.check_rab_doc(name, cj, crab)
        except Exception as e:
            it["errors"]["checklist_error"] = repr(e)[:300]
            log.exception("checklist RAB gagal: %s", name)
        items.append(it)
    return items


# ---------- 2. Pemasangan ----------
def pair(tors: list[dict], rabs: list[dict]) -> tuple[list[list[tuple[dict, float]]], list[dict]]:
    """-> (RAB per TOR [(rab, skor)], RAB tanpa TOR). Satu TOR: semua RAB miliknya (seperti notebook; RAB pembanding I.Q
    dipilih pick_rab lewat kode RO). Beberapa TOR: kode RO sama dengan tepat satu TOR -> pasangan; selain itu kemiripan
    kata kegiatan/RO tertinggi bila >= PAIR_MIN_SCORE."""
    groups: list[list[tuple[dict, float]]] = [[] for _ in tors]
    left: list[dict] = []
    for r in rabs:
        if len(tors) == 1:
            groups[0].append((r, 1.0 if r["ro"] and r["ro"] == tors[0]["ro"] else round(jaccard(tors[0]["key"], r["key"]), 2)))
            continue
        same = [i for i, t in enumerate(tors) if r["ro"] and t["ro"] == r["ro"]]
        if len(same) == 1:
            groups[same[0]].append((r, 1.0))
            continue
        cand = same or list(range(len(tors)))
        best = max(cand, key=lambda i: jaccard(tors[i]["key"], r["key"]), default=None)
        s = jaccard(tors[best]["key"], r["key"]) if best is not None else 0.0
        if best is not None and s >= config.PAIR_MIN_SCORE:
            groups[best].append((r, round(s, 2)))
        else:
            left.append(r)
    return groups, left


# ---------- 3. Checklist TOR ----------
def _mark_no_judge(tor_res: dict, why: str) -> None:
    """Butir model yang "Perlu Dicek" karena endpoint penilai tidak tersedia: alasan diganti agar jelas penyebabnya."""
    for r in tor_res.get("checklist", []):
        if r["status"] == trc.STATUS_CHECK and r["penilai"].startswith("model"):
            r["reasoning"] = f"Model penilai tidak tersedia ({why}); butir ini belum dinilai."
            r["saran"] = "Jalankan ulang setelah endpoint penilai aktif, atau periksa secara manual."


def check_tor(t: dict, rs: list[dict], judge, sys_prompts: dict, judge_why: Optional[str]) -> Optional[dict]:
    """Notebook 27.5: 25 butir (aturan + model); I.Q dibandingkan dengan total RAB kelompok ini."""
    res = trc.infer_document(t["doc"], judge, sys_prompts, rab_json=[(r["name"], r["compact"]) for r in rs])
    if isinstance(judge, _NoJudge):
        _mark_no_judge(res, judge_why or "endpoint tidak tersedia")
    return res


# ---------- 4. Run ----------
def create_run(root: Optional[Path] = None) -> Path:
    run_id = datetime.datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    run_dir = (root or config.RUNS_DIR) / run_id
    (run_dir / "upload").mkdir(parents=True, exist_ok=True)
    _write_status(run_dir, run_id=run_id, status="menunggu")
    return run_dir


def process_run(run_dir: Path, use_vlm: Optional[bool] = None) -> dict:
    """Proses semua PDF di run_dir/upload. Return manifest (juga ditulis ke manifest.json)."""
    with _RUN_LOCK:
        try:
            return _process_run(run_dir, use_vlm)
        except Exception as e:
            _write_status(run_dir, status="gagal", error=repr(e)[:500], trace=traceback.format_exc()[-2000:])
            raise


def _process_run(run_dir: Path, use_vlm: Optional[bool]) -> dict:
    run_id = run_dir.name
    upload, work, hasil, laporan = run_dir / "upload", run_dir / "_work", run_dir / "hasil", run_dir / "laporan"
    for d in (work / "tor", work / "rab", hasil, laporan):
        d.mkdir(parents=True, exist_ok=True)

    _write_status(run_dir, status="berjalan", tahap="cek endpoint model")
    vlm, judge, ep = make_endpoints(use_vlm)
    sys_prompts = system_prompts()[0]
    manifest = {"run_id": run_id, "dibuat": datetime.datetime.now().isoformat(timespec="seconds"),
                "versi": {"tor_extractor": tor.EXTRACTOR_VERSION, "rab_parser": rab.PARSER_VERSION,
                          "checklist_rab": crab.PIPELINE_VERSION, "penilai": getattr(judge, "model_id", None),
                          "vlm": vlm.model_id if vlm else None},
                "endpoint": ep, "berkas": [], "kelompok": [], "tidak_diproses": []}

    # 1) klasifikasi + ekstraksi (TOR dengan deskripsi gambar; RAB dengan checklist RAB)
    tors, rabs = [], []
    jp = run_dir / "jenis.json"                         # jenis yang dipilih pengguna (field "tor"/"rab" di API) mengalahkan tebakan
    forced = json.loads(jp.read_text(encoding="utf-8")) if jp.exists() else {}
    files = sorted(p for p in upload.iterdir() if p.is_file())
    for k, f in enumerate(files, 1):
        entry: dict = {"berkas": f.name}
        if f.suffix.lower() not in ALLOWED_EXT:
            entry.update(jenis=None, alasan="bukan PDF")
            manifest["tidak_diproses"].append(f.name); manifest["berkas"].append(entry)
            continue
        kind = forced.get(f.name) or trc.classify_pdf(f)
        entry.update(jenis=kind, jenis_dari="pengguna" if f.name in forced else "otomatis")
        _write_status(run_dir, tahap=f"ekstraksi {k}/{len(files)}: {f.name} ({kind})")
        try:
            if kind == "TOR":
                t = process_tor(f, work / "tor", vlm)
                tors.append(t)
                entry.update(status=t["doc"]["status"], halaman=t["doc"]["source"]["pages"], ro=t["ro"], vlm=t["vlm"], **t["errors"])
            else:
                cs = process_rab(f, work / "rab")
                rabs += cs
                entry["rab"] = [{"nama": c["name"], "ro": c["ro"], "alokasi_dana": c["alokasi_dana"], **c["errors"]} for c in cs]
        except Exception as e:                         # satu berkas gagal tidak menghentikan run
            entry["error"] = repr(e)[:300]
            manifest["tidak_diproses"].append(f.name)
            log.exception("gagal memproses %s", f.name)
        manifest["berkas"].append(entry)

    # 2) pemasangan: satu kelompok per TOR (+ RAB-nya); RAB tanpa TOR dikumpulkan di tanpa_tor/
    _write_status(run_dir, tahap="pemasangan TOR-RAB")
    groups, left = pair(tors, rabs)
    plan = [(f"kelompok_{i + 1:02d}", t, groups[i]) for i, t in enumerate(tors)]
    if left:
        plan.append(("tanpa_tor", None, [(r, 0.0) for r in left]))

    # 3) checklist TOR (butuh RAB untuk I.Q) + keluaran per kelompok
    bundles = []
    for k, (folder, t, rs_scored) in enumerate(plan, 1):
        gdir = hasil / folder
        gdir.mkdir(parents=True, exist_ok=True)
        rs = [r for r, _s in rs_scored]
        g = {"folder": folder, "TOR": t["pdf"] if t else None, "RAB": [{"nama": r["name"], "pdf": r["pdf"], "skor": s} for r, s in rs_scored]}
        tor_res = llm_tor = None
        if t is not None:
            _write_status(run_dir, tahap=f"checklist TOR {k}/{len(plan)}: {t['pdf']}")
            shutil.move(str(t["dir"]), str(gdir / "ekstraksi_tor"))      # path di dalam JSON detail relatif, aman dipindah
            try:
                tor_res = check_tor(t, rs, judge, sys_prompts, ep["penilai"].get("alasan"))
                g.update(ringkasan_tor=tor_res["ringkasan"], banding_rab=tor_res.get("banding_rab"))
            except Exception as e:
                g["checklist_tor_error"] = repr(e)[:300]
                log.exception("checklist TOR gagal: %s", t["pdf"])
            llm_tor = tor.llm_sections(t["doc"])
        if rs:
            (gdir / "ekstraksi_rab").mkdir(exist_ok=True)
            for r in rs:
                shutil.copy2(r["json"], gdir / "ekstraksi_rab" / r["json"].name)
        rab_res = [r["res"] for r in rs if r["res"] is not None]
        g["ringkasan_rab"] = {r["nama"]: r["ringkasan"] for r in rab_res}
        paths = trc.write_bundle(gdir, tor_res, rab_res, llm_tor, t["stem"] if t else "rab")
        rel = lambda p: Path(p).resolve().relative_to(run_dir.resolve()).as_posix()
        eks = gdir / "ekstraksi_tor"
        g["lokasi"] = {                                  # path relatif terhadap folder run (API: /runs/<id>/berkas/<path>)
            "tor": None if t is None else {
                "pdf": f"upload/{t['pdf']}",
                "json": rel(eks / f"{t['stem']}.json") if (eks / f"{t['stem']}.json").exists() else None,
                "html": rel(eks / f"{t['stem']}.html") if (eks / f"{t['stem']}.html").exists() else None},
            "rab": [{"nama": r["name"], "pdf": f"upload/{r['pdf']}", "json": rel(gdir / "ekstraksi_rab" / r["json"].name)} for r in rs],
            "keluaran": {k: rel(v) for k, v in paths.items()},   # checklist_tor.json, checklist_rab.json, llm_tor.json, ringkasan.html, ...
        }
        bundles.append({"folder": folder, "dir": gdir, "tor_res": tor_res, "rab_res": rab_res})
        manifest["kelompok"].append(g)

    _write_status(run_dir, tahap="laporan")
    report.write_laporan(laporan, bundles)
    (run_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    if not config.KEEP_WORK_DIR:
        shutil.rmtree(work, ignore_errors=True)
    zip_path = report.build_run_zip(run_dir, run_dir / f"hasil_{run_id}.zip", extra={"run_id": run_id})
    _write_status(run_dir, status="selesai", tahap="selesai", zip=zip_path.name,
                  ringkasan={"TOR": len(tors), "RAB": len(rabs), "kelompok": len(plan),
                             "tidak_diproses": len(manifest["tidak_diproses"]),
                             "vlm": ep["vlm"]["status"], "penilai": ep["penilai"]["status"]})
    return manifest


def run(files: list[Path], root: Optional[Path] = None, use_vlm: Optional[bool] = None) -> Path:
    """Satu langkah untuk CLI/skrip: salin berkas -> proses -> return run_dir."""
    run_dir = create_run(root)
    for f in files:
        shutil.copy2(f, run_dir / "upload" / safe_filename(f.name))
    process_run(run_dir, use_vlm)
    return run_dir


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if len(sys.argv) < 2:
        print("pemakaian: python -m app.pipeline TOR.pdf RAB1.pdf [RAB2.pdf ...]")
        sys.exit(2)
    print(run([Path(p) for p in sys.argv[1:]]))
