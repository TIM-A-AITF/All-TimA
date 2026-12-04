# -*- coding: utf-8 -*-
"""Checklist TOR (aturan + model penilai lewat endpoint) dan checklist RAB, dengan keluaran format notebook.

Isi modul ini disalin APA ADANYA dari notebook `tor_rab_checklist_integrated_v23_6_using_endpoint.ipynb`:
  - bagian 24   : penilaian TOR — 6 unit model (prompt persis data latih), `TorJudgeEndpoint` (24.2b), urai jawaban, gabungan 25 butir
                  dengan aturan (`merge_results`), banding total biaya TOR vs RAB (`pick_rab`, `total_tor`, `cek_biaya_rab`), `infer_document`
  - bagian 26   : pengenalan TOR/RAB (`classify_pdf`), ekstraksi RAB (`extract_rab`), baris checklist RAB berformat TOR (`rab_rows`,
                  `check_rab_doc`), keluaran `write_bundle` (checklist_tor/rab .json/.md, checklist_rab_engine.json, llm_tor.json,
                  hasil_gabungan.json, ringkasan.html)
Yang diubah hanya wiring: impor dari `tor_extractor` (fungsi notebook bagian 1–23), `TorJudge` lokal (GPU) tidak disertakan,
`system_prompts_from_hf` bisa mengunduh tanpa `huggingface_hub`, dan `check_rab_doc` memakai `checklist_rab.evaluate_document`
(engine RAB repo, v3.1.0) bila modul tidak punya `check_rab` (notebook, v3.0.0).

    import tor_extractor as tx, checklist_rab as crab, tor_rab_checklist as trc
    judge = trc.TorJudgeEndpoint("https://host-penilai")
    res = trc.infer_document(doc, judge, trc.system_prompts_from_hf(trc.HF_REPO), rab_json=[(nama, json_ringkas_rab)])
"""
import json, re, time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests

from tor_extractor import (EXTRACTOR_VERSION, checklist_fields, sft_material, _COST_RP_RE, _COST_WORD_RE, _COST_KEY_RE, _cost_value,
                           _openapi, _resp_text)

HF_REPO = "dwiiittt/qwen3-4b-aitf-tim-a"           # model penilai; sysprompts_kelompok.json diambil dari repo ini

# ----------------------------------------------------------------------------------------------------------------------
# ## 24. Inference: checklist aturan + model Qwen3-4B (LoRA) → hasil per butir
# Alur per TOR: JSON detail (bagian 1–22) → `sft_material` (isi bagian I.M.1–I.R, status label, letak, identitas) → **6 unit** model
# (M = Latar Belakang + Dasar Hukum + Gambaran Umum, O = Strategi + Metode + Tahapan, I.N.1, I.P, I.Q, I.R; format sama dengan data latih
# "format chat") → jawaban `{kode: {logis, alasan, saran}}` → **gabungan 25 butir** dengan checklist aturan.
# Aturan gabungan (keputusan Fikar):
# - Butir aturan (I.A–I.L, I.S.1, I.S.2, I.T): **Memenuhi** bila present, value terisi, dan label eksplisit ditemukan (`label_found`).
#   I.T juga wajib NIP 18 digit (sama dengan III.L di RAB); NIP tersamar ("Masked") langsung lolos tanpa cek panjang.
# - Butir model (I.M.2, I.M.3, I.N.1, I.O.2, I.O.3, I.P, I.Q, I.R): label tidak terdeteksi → Belum (tidak dikirim ke model); judul ada isi
#   kosong → Belum; selain itu keputusan model (`logis`).
# - Induk I.M.1 / I.O.1: judul induk wajib terdeteksi, model menilai induk `logis`, semua sub-butir Memenuhi, dan sub-butir berada DI DALAM
#   induk (sub-butir di luar induk tetap dinilai model untuk isinya, tetapi induknya Belum).
# - Jawaban model yang tidak bisa diurai → status "Perlu Dicek" (bukan ditebak).
# Keluaran: `reasoning` = alasan bila Belum, "-" bila Memenuhi; `saran` sama.

import json, re, gc, time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

UNIT_NAMES = {"I.M.1": "Latar Belakang", "I.M.2": "Dasar Hukum", "I.M.3": "Gambaran Umum", "I.N.1": "Penerima Manfaat",
              "I.O.1": "Strategi Pencapaian Keluaran", "I.O.2": "Metode Pelaksanaan", "I.O.3": "Tahapan dan Waktu Pelaksanaan",
              "I.P": "Kurun Waktu Pencapaian Keluaran", "I.Q": "Biaya yang Diperlukan", "I.R": "Manajemen Risiko"}
UNITS = [("M", ["I.M.2", "I.M.3", "I.M.1"]), ("O", ["I.O.2", "I.O.3", "I.O.1"]),
         ("I.N.1", ["I.N.1"]), ("I.P", ["I.P"]), ("I.Q", ["I.Q"]), ("I.R", ["I.R"])]
PARENT_OF = {"I.M.2": "I.M.1", "I.M.3": "I.M.1", "I.O.2": "I.O.1", "I.O.3": "I.O.1"}

# System prompt PERSIS seperti data latih final (kelompok_out_15k_801010_iq3, kriteria I.Q 3: total TOR + total RAB + sama; rujukan RAB tidak wajib).
# Jangan diubah: model hanya andal bila prompt identik dengan saat training.
SYSTEM_PROMPTS = {
    'M': 'Anda penilai TOR/KAK (Kerangka Acuan Kerja) Kementerian Komunikasi dan Digital berdasarkan checklist reviu PMK 41/2026. Nilai bagian Latar Belakang pada TOR berikut.\nIstilah: RO = Rincian Output, yaitu barang/jasa yang dihasilkan kegiatan (lihat identitas); volume = jumlah dan satuan RO.\nKriteria:\n- I.M.2 Dasar Hukum: ada dasar hukum tugas fungsi unit dan/atau ketentuan yang terkait langsung dengan RO. LOGIS bila menyebut minimal satu peraturan (UU, PP, Perpres, Permen, Kepmen, dsb.) yang relevan. TIDAK LOGIS bila tidak ada peraturan, atau semuanya milik kegiatan lain.\n- I.M.3 Gambaran Umum: ada gambaran RO dan volumenya. LOGIS bila menjelaskan apa yang dihasilkan RO dan menyebut volumenya (angka + satuan), atau volumenya sama dengan identitas. TIDAK LOGIS bila hanya latar umum, membahas kegiatan lain, atau tanpa volume.\n- I.M.1 Latar Belakang: LOGIS hanya bila I.M.2 dan I.M.3 keduanya LOGIS.\nKetentuan:\n- Nilai isi terhadap kriteria saja, bukan gaya bahasa, ejaan, atau panjang. [MASKED ...] dihitung sebagai isi. Tabel sama sahnya dengan paragraf.\n- Tabel rusak sehingga kriteria tak bisa dinilai: logis false, alasan "Tabel tidak terbaca.", saran "Perbaiki struktur tabel."\n- Bila RO "(tidak ditemukan)", nilai keterkaitan dari nama kegiatan dan sebut hal ini di alasan.\n- Alasan 1-3 kalimat dengan kutipan bukti 5-10 kata persis dari isi bagian dalam petik tunggal \'...\'. Saran: satu kalimat perbaikan bila tidak logis, "" bila logis. Bahasa Indonesia baku.\nJawab HANYA satu objek JSON berkunci kode butir sesuai urutan "Butir dinilai": {"<kode>": {"logis": true/false, "alasan": "...", "saran": "..."}}.',
    'O': 'Anda penilai TOR/KAK (Kerangka Acuan Kerja) Kementerian Komunikasi dan Digital berdasarkan checklist reviu PMK 41/2026. Nilai bagian Strategi Pencapaian Keluaran pada TOR berikut.\nIstilah: RO = Rincian Output, yaitu barang/jasa yang dihasilkan kegiatan (lihat identitas); volume = jumlah dan satuan RO.\nKriteria:\n- I.O.2 Metode Pelaksanaan: ada cara pelaksanaan berupa kontraktual atau swakelola. Kontraktual = dikerjakan penyedia/pihak ketiga melalui pengadaan (termasuk jasa konsultan atau EO). Swakelola = dikerjakan sendiri oleh unit/tim internal atau bersama instansi lain. LOGIS bila menyebut salah satu atau keduanya. TIDAK LOGIS bila tidak menyebut keduanya, walaupun langkah kerja dijelaskan.\n- I.O.3 Tahapan dan Waktu Pelaksanaan: ada tahapan dan waktu pelaksanaan untuk mencapai RO. LOGIS bila ada urutan tahapan DAN keterangan waktu (bulan, triwulan, periode, jadwal) yang mengarah ke RO. TIDAK LOGIS bila tahapan tanpa waktu, waktu tanpa tahapan, atau tahapannya untuk kegiatan lain.\n- I.O.1 Strategi Pencapaian Keluaran: LOGIS hanya bila I.O.2 dan I.O.3 keduanya LOGIS.\nKetentuan:\n- Nilai isi terhadap kriteria saja, bukan gaya bahasa, ejaan, atau panjang. [MASKED ...] dihitung sebagai isi. Tabel sama sahnya dengan paragraf.\n- Tabel rusak sehingga kriteria tak bisa dinilai: logis false, alasan "Tabel tidak terbaca.", saran "Perbaiki struktur tabel."\n- Bila RO "(tidak ditemukan)", nilai keterkaitan dari nama kegiatan dan sebut hal ini di alasan.\n- Alasan 1-3 kalimat dengan kutipan bukti 5-10 kata persis dari isi bagian dalam petik tunggal \'...\'. Saran: satu kalimat perbaikan bila tidak logis, "" bila logis. Bahasa Indonesia baku.\nJawab HANYA satu objek JSON berkunci kode butir sesuai urutan "Butir dinilai": {"<kode>": {"logis": true/false, "alasan": "...", "saran": "..."}}.',
    'I.N.1': 'Anda penilai TOR/KAK (Kerangka Acuan Kerja) Kementerian Komunikasi dan Digital berdasarkan checklist reviu PMK 41/2026. Nilai bagian Penerima Manfaat pada TOR berikut.\nIstilah: RO = Rincian Output, yaitu barang/jasa yang dihasilkan kegiatan (lihat identitas); volume = jumlah dan satuan RO. K/L = Kementerian/Lembaga, di sini Kementerian Komunikasi dan Digital. Internal K/L = unit kerja, pegawai, atau satker di lingkungan kementerian; eksternal K/L = pihak di luar kementerian, misalnya K/L lain, pemerintah daerah, masyarakat, pelaku usaha, atau lembaga pendidikan.\nKriteria:\n- I.N.1 Penerima Manfaat: ada penerima manfaat internal dan/atau eksternal K/L. LOGIS bila menyebut siapa penerimanya. TIDAK LOGIS bila hanya menyebut manfaat kegiatan tanpa penerimanya, atau isinya bukan tentang penerima manfaat.\nKetentuan:\n- Nilai isi terhadap kriteria saja, bukan gaya bahasa, ejaan, atau panjang. [MASKED ...] dihitung sebagai isi. Tabel sama sahnya dengan paragraf.\n- Tabel rusak sehingga kriteria tak bisa dinilai: logis false, alasan "Tabel tidak terbaca.", saran "Perbaiki struktur tabel."\n- Bila RO "(tidak ditemukan)", nilai keterkaitan dari nama kegiatan dan sebut hal ini di alasan.\n- Alasan 1-3 kalimat dengan kutipan bukti 5-10 kata persis dari isi bagian dalam petik tunggal \'...\'. Saran: satu kalimat perbaikan bila tidak logis, "" bila logis. Bahasa Indonesia baku.\nJawab HANYA satu objek JSON berkunci kode butir sesuai urutan "Butir dinilai": {"<kode>": {"logis": true/false, "alasan": "...", "saran": "..."}}.',
    'I.P': 'Anda penilai TOR/KAK (Kerangka Acuan Kerja) Kementerian Komunikasi dan Digital berdasarkan checklist reviu PMK 41/2026. Nilai bagian Kurun Waktu Pencapaian Keluaran pada TOR berikut.\nIstilah: RO = Rincian Output, yaitu barang/jasa yang dihasilkan kegiatan (lihat identitas); volume = jumlah dan satuan RO.\nKriteria:\n- I.P Kurun Waktu Pencapaian Keluaran: ada kurun waktu untuk mencapai keluaran. LOGIS bila menyebut rentang atau lama waktu (mis. \'Januari-Desember 2026\', \'12 bulan\', \'Tahun Anggaran 2026\'). TIDAK LOGIS bila tidak ada keterangan waktu atau isinya bukan tentang waktu.\nKetentuan:\n- Nilai isi terhadap kriteria saja, bukan gaya bahasa, ejaan, atau panjang. [MASKED ...] dihitung sebagai isi. Tabel sama sahnya dengan paragraf.\n- Tabel rusak sehingga kriteria tak bisa dinilai: logis false, alasan "Tabel tidak terbaca.", saran "Perbaiki struktur tabel."\n- Bila RO "(tidak ditemukan)", nilai keterkaitan dari nama kegiatan dan sebut hal ini di alasan.\n- Alasan 1-3 kalimat dengan kutipan bukti 5-10 kata persis dari isi bagian dalam petik tunggal \'...\'. Saran: satu kalimat perbaikan bila tidak logis, "" bila logis. Bahasa Indonesia baku.\nJawab HANYA satu objek JSON berkunci kode butir sesuai urutan "Butir dinilai": {"<kode>": {"logis": true/false, "alasan": "...", "saran": "..."}}.',
    'I.Q': 'Anda penilai TOR/KAK (Kerangka Acuan Kerja) Kementerian Komunikasi dan Digital berdasarkan checklist reviu PMK 41/2026. Nilai bagian Biaya yang Diperlukan pada TOR berikut.\nIstilah: RAB = Rencana Anggaran Biaya; RO = Rincian Output, yaitu barang/jasa yang dihasilkan kegiatan (lihat identitas); volume = jumlah dan satuan RO.\nKriteria:\n- I.Q Biaya yang Diperlukan: LOGIS bila semua syarat terpenuhi: (1) bagian Biaya menyebut nilai TOTAL biaya/anggaran dalam rupiah (rincian per komponen tanpa nilai total belum memenuhi); (2) Total Biaya RAB tersedia pada Data Pembanding RAB; (3) nilai total biaya di TOR sama dengan Total Biaya RAB. TIDAK LOGIS bila salah satu syarat tidak terpenuhi, termasuk bila Total Biaya RAB "tidak tersedia". Pernyataan \'RAB terlampir\' atau rujukan lain ke RAB tidak wajib dan tidak memengaruhi penilaian.\n- Data Pembanding RAB berasal dari ekstraksi RAB, bukan isi TOR: jangan dikutip sebagai bukti isi TOR; boleh disebut nilainya.\nKetentuan:\n- Nilai isi terhadap kriteria saja, bukan gaya bahasa, ejaan, atau panjang. [MASKED ...] dihitung sebagai isi. Tabel sama sahnya dengan paragraf.\n- Tabel rusak sehingga kriteria tak bisa dinilai: logis false, alasan "Tabel tidak terbaca.", saran "Perbaiki struktur tabel."\n- Bila RO "(tidak ditemukan)", nilai keterkaitan dari nama kegiatan dan sebut hal ini di alasan.\n- Alasan 1-3 kalimat dengan kutipan bukti 5-10 kata persis dari isi bagian dalam petik tunggal \'...\'. Saran: satu kalimat perbaikan bila tidak logis, "" bila logis. Bahasa Indonesia baku.\nJawab HANYA satu objek JSON berkunci kode butir sesuai urutan "Butir dinilai": {"<kode>": {"logis": true/false, "alasan": "...", "saran": "..."}}.',
    'I.R': 'Anda penilai TOR/KAK (Kerangka Acuan Kerja) Kementerian Komunikasi dan Digital berdasarkan checklist reviu PMK 41/2026. Nilai bagian Manajemen Risiko pada TOR berikut.\nIstilah: RO = Rincian Output, yaitu barang/jasa yang dihasilkan kegiatan (lihat identitas); volume = jumlah dan satuan RO.\nKriteria:\n- I.R Manajemen Risiko: ada informasi manajemen risiko. LOGIS bila menyebut minimal satu risiko, yaitu kejadian atau kondisi yang dapat menghambat pencapaian RO; mitigasi tidak wajib. TIDAK LOGIS bila tidak menyebut risiko apa pun, atau isinya bukan manajemen risiko (salah tempat atau hanya templat/judul kolom).\nKetentuan:\n- Nilai isi terhadap kriteria saja, bukan gaya bahasa, ejaan, atau panjang. [MASKED ...] dihitung sebagai isi. Tabel sama sahnya dengan paragraf.\n- Tabel rusak sehingga kriteria tak bisa dinilai: logis false, alasan "Tabel tidak terbaca.", saran "Perbaiki struktur tabel."\n- Bila RO "(tidak ditemukan)", nilai keterkaitan dari nama kegiatan dan sebut hal ini di alasan.\n- Alasan 1-3 kalimat dengan kutipan bukti 5-10 kata persis dari isi bagian dalam petik tunggal \'...\'. Saran: satu kalimat perbaikan bila tidak logis, "" bila logis. Bahasa Indonesia baku.\nJawab HANYA satu objek JSON berkunci kode butir sesuai urutan "Butir dinilai": {"<kode>": {"logis": true/false, "alasan": "...", "saran": "..."}}.',
}


def system_prompts_from_hf(repo: str) -> Dict[str, str]:
    """sysprompts_kelompok.json di repo HF (kunci = nama kelompok) -> kunci unit. Gagal -> {} (dipakai prompt bawaan di atas)."""
    try:
        try:
            from huggingface_hub import hf_hub_download
            d = json.load(open(hf_hub_download(repo, "sysprompts_kelompok.json"), encoding="utf-8"))
        except ImportError:                                  # tanpa huggingface_hub: unduh langsung (repo publik; HF_TOKEN bila private)
            import os
            tok = os.environ.get("HF_TOKEN")
            r = requests.get(f"https://huggingface.co/{repo}/resolve/main/sysprompts_kelompok.json", timeout=30,
                             headers={"Authorization": f"Bearer {tok}"} if tok else {})
            r.raise_for_status(); d = r.json()
    except Exception as e:
        print("sysprompts dari HF tidak terbaca:", repr(e)[:120]); return {}
    by_name = {UNIT_NAMES[codes[-1]]: unit for unit, codes in UNITS}
    return {by_name[k]: v for k, v in d.items() if k in by_name}


def system_prompts_from_train(path) -> Dict[str, str]:
    """Ambil prompt system PERSIS dari berkas latih (.jsonl format TRL): unit ditentukan dari kode pertama di "Butir dinilai"."""
    out: Dict[str, str] = {}
    first_code = {codes[0]: unit for unit, codes in UNITS}; first_code.update({"I.M.3": "M", "I.M.1": "M", "I.O.3": "O", "I.O.1": "O"})
    for line in open(path, encoding="utf-8"):
        if not line.strip(): continue
        try:
            s = json.loads(line); sys_, user = s["prompt"][0]["content"], s["prompt"][1]["content"]
            m = re.search(r"^Butir dinilai: (\S+)", user, re.M)
            unit = first_code.get(m.group(1)) if m else None
            if unit and unit not in out: out[unit] = sys_
        except Exception:
            continue
    return out

# ----------------------------------------------------------------------------------------------------------------------
# ### 24.1 Susun unit model dari JSON detail
# `build_units(doc)` → daftar unit `{unit, codes, messages}` + `recs` (bahan per butir). Isi pesan user persis seperti data latih:
# identitas (Kegiatan, Rincian Output, Volume) → "Butir dinilai" → "Bagian" → isi bagian.

import collections

def _ident(v: str) -> str:
    v = " ".join((v or "").split())
    return v if v else "(tidak ditemukan)"


def _judged(r: Optional[dict]) -> bool:
    return bool(r and r.get("label_found") and r.get("present") and (r.get("context") or "").strip())


USE_RAB_PROMPT = True    # model final dilatih dengan blok "Data Pembanding RAB" di SETIAP prompt I.Q (selalu True untuk model ini)
_RO_CODE_RE = re.compile(r"\b(\d{4})\.([A-Z]{3})\.(\d{3})\b")


def _ro_code(s) -> Optional[str]:
    m = _RO_CODE_RE.search(str(s or ""))
    return ".".join(m.groups()) if m else None


def doc_ro_code(doc: dict) -> Optional[str]:
    """Kode RO lengkap (dddd.XXX.ddd) yang paling sering muncul di ISI TOR (teks & sel tabel), bukan nama berkas.
    Sejak ekstraktor v23.4 nilai identitas 'Rincian Output' diambil dari halaman identitas (nama RO, mis. "001 - PM ..."),
    bukan dari tabel sampul TOR 2027 yang hanya berisi kode, sehingga kode RO dicari di seluruh dokumen."""
    cnt, first = collections.Counter(), {}
    for b in doc.get("blocks") or [b for pg in doc.get("pages", []) for b in pg.get("blocks", [])]:
        txt = " ".join([b.get("text") or ""] + [c.get("text") or "" for c in b.get("cells") or []])
        for m in _RO_CODE_RE.finditer(txt):
            k = ".".join(m.groups()); cnt[k] += 1; first.setdefault(k, len(first))
    return min(cnt, key=lambda k: (-cnt[k], first[k])) if cnt else None


def pick_rab(identitas: dict, rab_json, doc_ro: Optional[str] = None) -> Tuple[Optional[int], str, bool]:
    """RAB pembanding untuk TOR ini dari [(nama, JSON ringkas RAB)] → (alokasi_dana, catatan, cocok_RO).
    Dicocokkan dari kode RO di ISI dokumen (bukan nama berkas): TOR 'Rincian Output' (atau `doc_ro` = doc_ro_code(doc)) vs RAB metadata.ro_tabel/ro."""
    if not rab_json: return None, "RAB tidak dilampirkan", False
    tor_ro = _ro_code(identitas.get("rincian_output")) or doc_ro
    cand = [(n, cj.get("metadata") or {}) for n, cj in rab_json]
    cand = [(n, m, _ro_code(m.get("ro_tabel")) or _ro_code(m.get("ro"))) for n, m in cand]
    same = [c for c in cand if tor_ro and c[2] == tor_ro]
    if len(same) == 1:
        return same[0][1].get("alokasi_dana"), f"RAB {same[0][0]} (RO {tor_ro})", True
    if len(same) > 1:
        return None, f"lebih dari satu RAB untuk RO {tor_ro}", False
    if len(cand) == 1:                       # satu RAB diunggah tapi RO berbeda/tidak terbaca -> tetap dipakai, diberi peringatan
        n, m, ro = cand[0]
        return m.get("alokasi_dana"), f"RAB {n}: RO RAB {ro or '?'} tidak sama dengan RO TOR {tor_ro or '?'}", False
    return None, f"tidak ada RAB untuk RO {tor_ro or '?'} di antara {len(cand)} RAB", False


# --- sama persis dengan koreksi_iq.py (data latih) ---
_STRONG_RE = re.compile(r"(?:\btotal|\bjumlah|keseluruhan|seluruhnya|\bbiaya\s*:|\banggaran\s*:|\bpagu)\W{0,6}(?:\S+\W+){0,9}$", re.I)
_BREAKDOWN_RE = re.compile(r"^\W{0,8}(?:\([^)]{0,90}\)\W{0,4})?[^.;\n]{0,60}?(?:(?:terdiri\s+(?:atas|dari)|yang\s+terdiri|meliputi)\b|"
                           r"(?:dengan\s+rincian|digunakan\s+untuk|dialokasikan\s+untuk|sebagai\s+berikut|rinciannya)\W{0,3}"
                           r"(?:[^.\n]{0,25}?:|\s*(?:1|a)[.)]))", re.I)


def _strong(ctx):
    """Angka didahului kata total/jumlah/pagu/'Biaya:' yang BUKAN judul kolom tabel (tidak melewati baris pemisah '---')."""
    m = _STRONG_RE.search(ctx)
    return bool(m) and "---" not in m.group(0)


def _cost_cands(text):
    t = re.sub(r"\s+", " ", (text or "").replace("\\|", " "))
    out = []
    for rx in (_COST_RP_RE, _COST_WORD_RE):
        for m in rx.finditer(t):
            v = _cost_value(m.group(1), m.group(2))
            if v:
                out.append((m.start(), v, t[max(0, m.start() - 110):m.start()], t[m.end():m.end() + 160]))
    return sorted(out)


def total_tor(text) -> Optional[int]:
    """Nilai biaya TOTAL di bagian Biaya, atau None bila tidak ada total yang bisa dipastikan.
    Urutan: (a) angka setelah total/jumlah/keseluruhan/'Biaya:'/'Anggaran:'/pagu (terbesar);
    (b) angka yang sama dengan jumlah angka lain di bagian ini (selisih <= 0,5%);
    (c) angka yang langsung diikuti rincian ('dengan rincian', 'terdiri dari', 'digunakan untuk: 1. ...');
    (d) satu-satunya angka berkata kunci biaya; (e) satu-satunya angka rupiah.
    Beberapa angka komponen tanpa total -> None."""
    cands = _cost_cands(text)
    if not cands:
        return None
    strong = [v for _p, v, c, _a in cands if _strong(c)]
    if strong:
        return max(strong)
    vals = sorted({v for _p, v, _c, _a in cands}, reverse=True)
    if len(vals) >= 3:
        top, rest = vals[0], sum(vals[1:])
        if abs(top - rest) <= 0.005 * top:
            return top
    brk = [v for _p, v, _c, a in cands if _BREAKDOWN_RE.search(a)]
    if len(set(brk)) == 1:
        return brk[0]
    keyed = {v for _p, v, c, _a in cands if _COST_KEY_RE.search(c)}
    if len(keyed) == 1:
        return keyed.pop()
    if not keyed and len(vals) == 1:
        return vals[0]
    return None


def _rp(v) -> str:
    return "Rp" + f"{int(v):,}".replace(",", ".")


def rab_block(alokasi: Optional[int]) -> str:
    val = _rp(alokasi) if alokasi else "tidak tersedia (RAB tidak dilampirkan)"   # teks HARUS sama dengan data latih (koreksi_iq.py)
    return f"\n\nData Pembanding RAB (hasil ekstraksi RAB, bukan isi TOR):\nTotal Biaya RAB: {val}"


def unit_user_message(unit: str, codes: List[str], recs: Dict[str, dict], rab_alokasi=None) -> str:
    i = next(iter(recs.values()))["identitas"] if recs else {}
    vol = " ".join(x for x in ((i.get("volume") or "").strip(), (i.get("satuan") or "").strip()) if x)
    head = (f"Kegiatan: {_ident(i.get('kegiatan'))}\nRincian Output: {_ident(i.get('rincian_output'))}\nVolume Rincian Output: {_ident(vol)}\n\n"
            f"Butir dinilai: {', '.join(f'{c} {UNIT_NAMES[c]}' for c in codes)}\n\n")
    if unit in ("M", "O"):
        # Data latih SELALU: "Bagian: <induk>" + isi induk apa adanya (sub-bagian ada di dalamnya dengan judul aslinya).
        # Sub-bagian yang ditemukan di luar induk / induk tanpa judul: isinya ditempel dengan judul polos (tanpa penanda khusus)
        # supaya bentuk prompt tetap sama dengan data latih; keputusan "di luar induk" / "judul tidak ditemukan" dibuat aturan (merge_results).
        parent = "I.M.1" if unit == "M" else "I.O.1"
        pname = UNIT_NAMES[parent]
        subs = [c for c in codes if c in PARENT_OF]
        pr = recs.get(parent) or {}
        induk_ada = _judged(pr)
        parts = [pr["context"].strip()] if induk_ada else []
        for c in subs:
            r = recs.get(c) or {}
            if _judged(r) and (not induk_ada or r.get("di_dalam_induk") is False):
                parts.append(f"{UNIT_NAMES[c]}\n" + r["context"].strip())
        return head + f"Bagian: {pname}\n" + "\n\n".join(parts)
    c = codes[0]
    msg = head + f"Bagian: {UNIT_NAMES[c]}\n" + recs[c]["context"].strip()
    if c == "I.Q" and USE_RAB_PROMPT:
        msg += rab_block(rab_alokasi)
    return msg


def build_units(doc: dict, system_prompts: Optional[Dict[str, str]] = None, rab_alokasi=None) -> Tuple[List[dict], Dict[str, dict]]:
    sp = dict(SYSTEM_PROMPTS); sp.update(system_prompts or {})
    recs = {r["kode"]: r for r in sft_material(doc)}
    units = []
    for unit, order in UNITS:
        if not any(_judged(recs.get(c)) for c in order): continue
        codes = list(order)        # data latih selalu menilai SEMUA butir kelompok (I.M.2, I.M.3, I.M.1 / I.O.2, I.O.3, I.O.1);
                                   # butir yang tidak ditemukan tetap diputus aturan di merge_results
        units.append({"unit": unit, "codes": codes,
                      "messages": [{"role": "system", "content": sp[unit]}, {"role": "user", "content": unit_user_message(unit, codes, recs, rab_alokasi)}]})
    return units, recs

# ----------------------------------------------------------------------------------------------------------------------
# ### 24.2b Penilai lewat endpoint (`TorJudgeEndpoint`)
# Pengganti `TorJudge` lokal: 6 unit per TOR dikirim **paralel** ke server model (VPS terpisah), urutan jawaban dipertahankan.
# `messages` (system prompt kelompok dari `sysprompts_kelompok.json` + user prompt seperti data latih) dikirim apa adanya; chat template
# diterapkan di server. Greedy (`temperature=0`), `max_tokens = MAX_NEW_TOKENS`. Deteksi format sama dengan bagian 23.3
# (OpenAI `/v1/chat/completions`, atau POST JSON berisi `messages` / `system`+`user`). Permintaan gagal setelah 3x → jawaban kosong →
# butir unit itu "Perlu Dicek" (tidak menghentikan dokumen).

# 24.2b Penilai TOR lewat endpoint (pengganti TorJudge lokal; tanpa GPU di Colab)
# infer_document() hanya butuh .generate(list_msgs) -> List[str] dan .model_id, jadi kelas ini bisa langsung dipakai:
#     judge = TorJudgeEndpoint(JUDGE_URL)          # lalu infer_document(doc, judge, SYS_PROMPTS, rab_json=...) seperti biasa
# Mode (sama dengan FigureVLMEndpoint, bagian 23.3):
#   "openai" — vLLM / SGLang / TGI-messages: POST {base}/v1/chat/completions {"model", "messages", "temperature": 0, "max_tokens"}.
#   "custom" — FastAPI buatan sendiri: POST {base}{path} JSON berisi "messages" (atau "system" + "user"), teks dari kunci JSON jawaban.
#   "auto"   — baca {docs_base}/openapi.json lalu pilih salah satu di atas.
# messages dikirim APA ADANYA (system prompt kelompok + user prompt seperti data latih); chat template diterapkan di server.
from concurrent.futures import ThreadPoolExecutor


class TorJudgeEndpoint:
    def __init__(self, base_url: str, mode: str = "auto", docs_base: Optional[str] = None, model: Optional[str] = None,
                 path: Optional[str] = None, api_key: Optional[str] = None, max_new_tokens: int = 1024,
                 workers: int = 6, timeout: int = 300, retries: int = 3):
        if not base_url: raise ValueError("JUDGE_URL kosong — isi URL endpoint model penilai di sel 27.1.")
        self.base, self.mode, self.model, self.path = base_url.rstrip("/"), mode, model, path
        self.max_new_tokens, self.workers, self.timeout, self.retries = max_new_tokens, workers, timeout, retries
        self.body_style, self.last = "messages", []
        self.s = requests.Session()
        if api_key: self.s.headers["Authorization"] = f"Bearer {api_key}"
        if self.mode == "auto": self._detect(docs_base or self.base)
        if self.mode == "openai" and not self.model:
            try: self.model = self.s.get(self.base + "/v1/models", timeout=20).json()["data"][0]["id"]
            except Exception: self.model = "dwiiittt/qwen3-4b-aitf-tim-a"
        self.model_id = f"{self.model or 'judge'} @ {self.base}"
        print(f"Judge endpoint: mode={self.mode} model={self.model} path={self.path or '/v1/chat/completions'} body={self.body_style}")

    def _detect(self, docs_base: str):
        spec = _openapi(docs_base) or _openapi(self.base)
        paths = (spec or {}).get("paths", {})
        if spec is None or any(p.rstrip("/").endswith("/chat/completions") for p in paths):
            self.mode = "openai"; return
        comps = spec.get("components", {}).get("schemas", {})
        for p, ops in paths.items():
            op = ops.get("post")
            if not op: continue
            c = (op.get("requestBody") or {}).get("content", {}).get("application/json")
            if not c: continue
            sch = c.get("schema", {}); ref = sch.get("$ref", "")
            if ref: sch = comps.get(ref.split("/")[-1], {})
            props = sch.get("properties") or {}
            if "messages" in props: self.mode, self.path, self.body_style = "custom", self.path or p, "messages"; return
            if "user" in props or "user_prompt" in props:
                self.mode, self.path = "custom", self.path or p
                self.body_style = "system_user" if "user" in props else "system_prompt_user_prompt"; return
        raise RuntimeError("Tidak menemukan endpoint chat di Swagger — jalankan probe_vlm_endpoint() lalu isi mode/path manual.")

    def _one(self, msgs: List[dict]) -> str:
        err, t0 = None, time.time()
        for attempt in range(self.retries):
            try:
                if self.mode == "openai":
                    body = {"model": self.model, "messages": msgs, "temperature": 0, "max_tokens": self.max_new_tokens}
                    r = self.s.post(self.base + "/v1/chat/completions", json=body, timeout=self.timeout)
                else:
                    sys_ = next((m["content"] for m in msgs if m["role"] == "system"), "")
                    usr = next((m["content"] for m in reversed(msgs) if m["role"] == "user"), "")
                    body = ({"messages": msgs} if self.body_style == "messages" else
                            {"system": sys_, "user": usr} if self.body_style == "system_user" else
                            {"system_prompt": sys_, "user_prompt": usr})
                    body["max_new_tokens"] = self.max_new_tokens
                    r = self.s.post(self.base + self.path, json=body, timeout=self.timeout)
                if r.status_code in (429, 500, 502, 503, 504): raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
                if r.status_code == 422 and self.mode == "custom" and "max_new_tokens" in r.text:   # server tak kenal kolom ini
                    body.pop("max_new_tokens"); r = self.s.post(self.base + self.path, json=body, timeout=self.timeout)
                r.raise_for_status()
                js = r.json() if "json" in r.headers.get("content-type", "") else r.text
                out = _resp_text(js)
                usage = js.get("usage", {}) if isinstance(js, dict) else {}
                self.last.append({"tokens": usage.get("completion_tokens"), "in_tokens": usage.get("prompt_tokens"),
                                  "sec": round(time.time() - t0, 2)})
                return out or ""
            except Exception as e:
                err = e; time.sleep(2 * (attempt + 1))
        print(f"judge gagal setelah {self.retries}x: {err}")
        return ""                                      # jawaban kosong -> butir unit ini "Perlu Dicek" (sama seperti JSON rusak)

    def generate(self, list_msgs: List[List[dict]]) -> List[str]:
        self.last = []
        with ThreadPoolExecutor(max_workers=max(1, self.workers)) as ex:   # 6 unit per TOR dikirim paralel, urutan dipertahankan
            return list(ex.map(self._one, list_msgs))

    def close(self): self.s.close()

# ----------------------------------------------------------------------------------------------------------------------
# ### 24.3 Urai jawaban model
# Jawaban = satu objek JSON berkunci kode butir. Pagar ```json, teks di luar JSON, dan blok `<think>` dibuang; `logis` "true"/"false" (string)
# diterima. Butir yang hilang / bentuknya salah → tidak dinilai (status "Perlu Dicek" di gabungan).

def _json_objects(t: str) -> List[dict]:
    """Semua objek JSON tingkat atas di teks, berurutan (objek bersarang tidak dihitung terpisah)."""
    out, i = [], t.find("{")
    while i != -1:
        depth, j, in_s, esc = 0, i, False, False
        while j < len(t):
            ch = t[j]
            if in_s:
                if esc: esc = False
                elif ch == "\\": esc = True
                elif ch == '"': in_s = False
            elif ch == '"': in_s = True
            elif ch == "{": depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0: break
            j += 1
        try:
            obj = json.loads(t[i:j + 1])
            if isinstance(obj, dict): out.append(obj); i = t.find("{", j + 1); continue
        except Exception:
            pass
        i = t.find("{", i + 1)
    return out


def _first_json(t: str) -> Optional[dict]:
    objs = _json_objects(t)
    return objs[0] if objs else None


def parse_unit_answer(raw: str, codes: List[str]) -> Dict[str, dict]:
    """→ {kode: {"logis": bool, "alasan": str, "saran": str}} untuk butir yang jawabannya sah."""
    t = (raw or "").split("</think>")[-1]
    objs = _json_objects(t); obj = objs[0] if objs else {}
    flat = lambda o: "logis" in {str(k).strip().lower() for k in o}
    if obj and flat(obj):                                                                    # jawaban tanpa kunci kode
        fl = [o for o in objs if flat(o)]
        if len(codes) > 1 and len(fl) == len(codes): obj = dict(zip(codes, fl))            # satu objek per butir, berurutan
        else: obj = {c: obj for c in codes}                                                  # satu penilaian untuk seluruh bagian unit
    out = {}
    for c in codes:
        v = obj.get(c)
        if not isinstance(v, dict): continue
        v = {str(k).strip().lower(): x for k, x in v.items()}
        lg = v.get("logis")
        if isinstance(lg, str): lg = {"true": True, "false": False, "logis": True, "tidak logis": False}.get(lg.strip().lower())
        if isinstance(lg, bool):
            out[c] = {"logis": lg, "alasan": " ".join(str(v.get("alasan") or "").split()), "saran": " ".join(str(v.get("saran") or "").split())}
    return out

# ----------------------------------------------------------------------------------------------------------------------
# ### 24.4 Gabungkan checklist aturan + model (25 butir)
# `merge_results(fields, answers, recs)` → daftar `{kode, butir, status, memenuhi, penilai, reasoning, saran}` (+ `biaya` untuk I.Q).
# status ∈ "Memenuhi" | "Belum Memenuhi" | "Perlu Dicek". `reasoning`/`saran` = "-" bila Memenuhi.

STATUS_OK, STATUS_NO, STATUS_CHECK = "Memenuhi", "Belum Memenuhi", "Perlu Dicek"


def _rule_reason(f: dict) -> Tuple[str, str]:
    lab = f["label"]
    if not f["present"] and not f["label_found"]: return f"Informasi {lab} tidak ditemukan di TOR.", f"Tambahkan informasi {lab} pada TOR."
    if not f["present"] or not (f.get("value") or "").strip(): return f"Label {lab} ditemukan, tetapi isinya kosong atau \"-\".", f"Lengkapi isi {lab}."
    return (f"Isi {lab} ditemukan, tetapi label/judulnya tidak terdeteksi secara eksplisit.",
            f"Cantumkan label/judul {lab} secara eksplisit.")


def _rule_ok_reason(f: dict, n: int = 160) -> str:
    """Reasoning butir aturan yang memenuhi (sejak 2026-11-23 butir lolos juga diberi reasoning): label + cuplikan isinya."""
    v = " ".join((f.get("value") or "").split())
    v = v if len(v) <= n else v[:n].rsplit(" ", 1)[0] + " …"
    if f["label"] == "Tanda Tangan": return f"Tanda tangan penanggung jawab terdeteksi ({v})."
    if f["label"] == "NIP":
        jenis = "tersamar" if v == "Masked" else ("18 digit" if "Masked" not in v else "18 digit / tersamar")
        return f'Label "NIP" ditemukan secara eksplisit dengan isi: "{v}" ({jenis}).'
    return f'Label "{f["label"]}" ditemukan secara eksplisit dengan isi: "{v}".'


ALASAN_LOLOS = True        # False = perilaku lama: reasoning & saran butir Memenuhi ditulis "-"


def _nip_invalid(value: str) -> List[str]:
    """I.T: NIP angka yang panjangnya bukan 18 digit (sama dengan pemeriksa RAB, `nip_valid`). "Masked" (NIP tersamar) selalu lolos
    karena isinya tidak bisa diperiksa. value = gabungan NIP dari `checklist_fields` ("; " bila beberapa penanda tangan)."""
    out = []
    for v in (x.strip() for x in (value or "").split(";")):
        if not v or v == "Masked" or re.search(r"mask", v, re.I): continue
        d = re.sub(r"\D", "", v)
        if len(d) != 18: out.append(f"{v} ({len(d)} digit)")
    return out


def merge_results(fields: Dict[str, dict], answers: Dict[str, dict], recs: Dict[str, dict]) -> List[dict]:
    rows: Dict[str, dict] = {}
    def put(code, ok, penilai, reason="", saran="", status=None):
        st = status or (STATUS_OK if ok else STATUS_NO)
        keep = st != STATUS_OK or ALASAN_LOLOS
        rows[code] = {"kode": code, "butir": fields[code]["label"], "status": st, "memenuhi": st == STATUS_OK, "penilai": penilai,
                      "reasoning": (reason or "-") if keep else "-", "saran": "-" if st == STATUS_OK else (saran or "-")}
    for code, f in fields.items():
        if code in UNIT_NAMES and code not in ("I.M.1", "I.O.1"):                          # butir model
            r = recs.get(code) or {}
            if not f["label_found"] and f["present"]:                                       # integrasi: isi tersirat tanpa label
                put(code, False, "aturan", f"Informasi terkait {f['label']} ditemukan di TOR, tetapi label/judul {f['label']} tidak ada, "
                                           f"sehingga butir ini tidak dinilai model.", f"Cantumkan bagian {f['label']} dengan judul yang jelas.")
            elif not f["label_found"]:
                put(code, False, "aturan", f"Label atau bagian {f['label']} tidak terdeteksi di TOR.", f"Tambahkan bagian {f['label']} dengan judul yang jelas.")
            elif not _judged(dict(r, label_found=f["label_found"], present=f["present"], context=f["value"])):
                put(code, False, "aturan", *(_rule_reason(f)))
            elif code in answers:
                a = answers[code]; put(code, a["logis"], "model", a["alasan"], a["saran"])
            else:
                put(code, False, "model", "Jawaban model tidak dapat dibaca untuk butir ini.", "Periksa butir ini secara manual.", STATUS_CHECK)
        elif code not in ("I.M.1", "I.O.1"):                                              # butir aturan: label eksplisit wajib
            ok = bool(f["present"] and (f.get("value") or "").strip() and f["label_found"])
            bad_nip = _nip_invalid(f["value"]) if ok and code == "I.T" else []
            if bad_nip:                                                                       # integrasi: NIP wajib 18 digit (tersamar lolos)
                put(code, False, "aturan", f"Label NIP ditemukan, tetapi NIP tidak standar: {'; '.join(bad_nip)}. NIP harus 18 digit.",
                    "Periksa dan perbaiki NIP penanggung jawab agar berjumlah 18 digit.")
                continue
            put(code, ok, "aturan", *(_rule_reason(f) if not ok else (_rule_ok_reason(f), "")))
    for parent, subs in (("I.M.1", ["I.M.2", "I.M.3"]), ("I.O.1", ["I.O.2", "I.O.3"])):
        f = fields.get(parent)
        if f is None: continue
        pn = f["label"]
        if not f["label_found"] or not f["present"]:
            put(parent, False, "aturan", f"Label atau bagian {pn} tidak terdeteksi di TOR.", f"Tambahkan bagian {pn} dengan judul yang jelas.")
            continue
        reasons, sarans, check = [], [], False
        a = answers.get(parent)
        if a is None: check = True; reasons.append("Jawaban model untuk butir induk tidak dapat dibaca.")
        elif not a["logis"]:
            reasons.append(a["alasan"]); sarans.append(a["saran"])
        bad = [rows[s]["butir"] for s in subs if s in rows and rows[s]["status"] == STATUS_NO]
        pend = [rows[s]["butir"] for s in subs if s in rows and rows[s]["status"] == STATUS_CHECK]
        if bad: reasons.append(f"Sub-bagian yang belum memenuhi: {', '.join(bad)}."); sarans.append(f"Perbaiki {', '.join(bad)}.")
        if pend: check = True; reasons.append(f"Sub-bagian yang perlu dicek: {', '.join(pend)}."); sarans.append(f"Periksa {', '.join(pend)} secara manual.")
        out = [fields[s]["label"] for s in subs if fields[s]["label_found"] and (recs.get(s) or {}).get("di_dalam_induk") is False]
        if out: reasons.append(f"{' dan '.join(out)} ditemukan di luar {pn}."); sarans.append(f"Pindahkan {' dan '.join(out)} ke dalam {pn}.")
        ok = not reasons
        if ok:                                                                               # reasoning induk yang memenuhi
            sub = " serta ".join(fields[s]["label"] for s in subs)
            reasons = [x for x in ((a or {}).get("alasan", ""), f"Sub-bagian {sub} memenuhi dan berada di dalam {pn}.") if x]
        put(parent, ok, "model+aturan", " ".join(x for x in reasons if x), " ".join(x for x in sarans if x) if not ok else "",
            STATUS_CHECK if (check and not bad and not out and not (a is not None and not a["logis"])) else None)
    ordered = [rows[c] for c in fields if c in rows]
    q = next((r for r in ordered if r["kode"] == "I.Q"), None)
    if q is not None: q["biaya"] = fields["I.Q"].get("cost")
    return ordered

# ----------------------------------------------------------------------------------------------------------------------
# ### 24.5 Satu dokumen ujung-ke-ujung & keluaran
# `infer_document(doc, judge)` → `{source_file, extractor_version, model, ringkasan, checklist, model_raw}`; `write_infer_outputs` menulis
# `hasil/<nama>.json`, `hasil/<nama>.md` (tabel), dan baris rekap.

def cek_biaya_rab(rows: List[dict], alokasi: Optional[int], catatan: str, cocok_ro: bool) -> Optional[dict]:
    """Aturan pasti I.Q (kriteria 3): total TOR vs total RAB. Beda nominal, atau RAB tidak tersedia -> Belum Memenuhi (menimpa model)."""
    q = next((r for r in rows if r["kode"] == "I.Q"), None)
    info = {"total_rab": alokasi, "biaya_tor": (q or {}).get("biaya"), "catatan": catatan, "ro_cocok": cocok_ro, "status": "tidak dibandingkan"}
    if q is None: return info
    q["biaya_rab"], q["catatan_rab"] = alokasi, catatan
    tor = q.get("biaya")
    if alokasi and tor:
        if int(tor) == int(alokasi):
            info["status"] = "sama"
        else:
            info["status"] = "berbeda"
            note = f"Biaya di TOR {_rp(tor)} berbeda dengan total RAB {_rp(alokasi)}."
            q.update(status=STATUS_NO, memenuhi=False, penilai=q["penilai"] + "+aturan",
                     reasoning=(q["reasoning"] if q["reasoning"] not in ("", "-") else "") + (" " if q["reasoning"] not in ("", "-") else "") + note,
                     saran=f"Samakan nilai biaya di TOR dengan total RAB ({_rp(alokasi)}) atau perbarui RAB.")
    elif alokasi and not tor:
        info["status"] = "total biaya TOR tidak terbaca/ambigu (penilaian model dipakai)"
    elif not alokasi:                                   # kriteria I.Q 3: Total Biaya RAB wajib ada
        info["status"] = "RAB tidak tersedia"
        if q.get("memenuhi") is not False:
            note = "Total Biaya RAB tidak tersedia (RAB tidak dilampirkan atau RO tidak cocok), sehingga total biaya TOR tidak dapat dicocokkan."
            q.update(status=STATUS_NO, memenuhi=False, penilai=q["penilai"] + "+aturan",
                     reasoning=(q["reasoning"] + " " if q["reasoning"] not in ("", "-") else "") + note,
                     saran="Lampirkan RAB dengan Rincian Output yang sama agar total biayanya dapat dicocokkan dengan TOR.")
    if not cocok_ro and alokasi:
        info["peringatan"] = catatan
    return info


def infer_document(doc: dict, judge, system_prompts: Optional[Dict[str, str]] = None, rab_json=None) -> dict:
    fields = checklist_fields(doc)["fields"]
    ident = next(iter({r["kode"]: r for r in sft_material(doc)}.values()), {}).get("identitas", {})
    alokasi, catatan, cocok_ro = pick_rab(ident, rab_json, doc_ro_code(doc))
    units, recs = build_units(doc, system_prompts, alokasi)
    raws = judge.generate([u["messages"] for u in units]) if units else []
    answers, raw_log = {}, []
    for u, raw in zip(units, raws):
        got = parse_unit_answer(raw, u["codes"]); answers.update(got)
        raw_log.append({"unit": u["unit"], "codes": u["codes"], "raw": raw, "terbaca": sorted(got)})
    rows = merge_results(fields, answers, recs)
    q = next((r for r in rows if r["kode"] == "I.Q"), None)
    if q is not None and "I.Q" in recs:                     # total, bukan angka komponen pertama
        q["biaya"] = total_tor(recs["I.Q"].get("context", ""))
    banding = cek_biaya_rab(rows, alokasi, catatan, cocok_ro)
    cnt = {s: sum(r["status"] == s for r in rows) for s in (STATUS_OK, STATUS_NO, STATUS_CHECK)}
    src = doc.get("source") or {}
    return {"source_file": src.get("file"), "extractor_version": EXTRACTOR_VERSION, "model": getattr(judge, "model_id", None),
            "ringkasan": cnt, "checklist": rows, "banding_rab": banding, "model_raw": raw_log}


def infer_markdown(res: dict) -> str:
    esc = lambda s: str(s).replace("|", "\\|").replace("\n", " ")
    lines = [f"# Hasil pemeriksaan TOR — {res['source_file']}", "",
             f"Memenuhi {res['ringkasan'][STATUS_OK]} · Belum Memenuhi {res['ringkasan'][STATUS_NO]} · Perlu Dicek {res['ringkasan'][STATUS_CHECK]}", "",
             "| Kode | Butir | Status | Reasoning | Saran |", "| --- | --- | --- | --- | --- |"]
    for r in res["checklist"]:
        extra = f" (biaya: Rp{r['biaya']:,})".replace(",", ".") if r.get("biaya") else ""
        lines.append(f"| {r['kode']} | {esc(r['butir'])}{extra} | {r['status']} | {esc(r['reasoning'])} | {esc(r['saran'])} |")
    return "\n".join(lines) + "\n"


def write_infer_outputs(res: dict, out_dir, stem: str) -> Path:
    d = Path(out_dir); d.mkdir(parents=True, exist_ok=True)
    (d / f"{stem}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    (d / f"{stem}.md").write_text(infer_markdown(res), encoding="utf-8")
    return d / f"{stem}.json"


def infer_html(res: dict) -> str:
    """Tabel hasil untuk ditampilkan di notebook (demo): status berwarna, reasoning & saran; terbaca di tema terang maupun gelap."""
    import html as _h
    col = {STATUS_OK: ("#1b7f3b", "rgba(27,127,59,.12)"), STATUS_NO: ("#b42318", "rgba(180,35,24,.10)"), STATUS_CHECK: ("#9a6700", "rgba(154,103,0,.12)")}
    r = res["ringkasan"]
    head = (f'<div style="font-family:system-ui,sans-serif;font-size:14px;margin:6px 0 10px">'
            f'<b>{_h.escape(str(res["source_file"]))}</b> — '
            f'<span style="color:{col[STATUS_OK][0]}">Memenuhi {r[STATUS_OK]}</span> · '
            f'<span style="color:{col[STATUS_NO][0]}">Belum Memenuhi {r[STATUS_NO]}</span> · '
            f'<span style="color:{col[STATUS_CHECK][0]}">Perlu Dicek {r[STATUS_CHECK]}</span></div>')
    rows = []
    for x in res["checklist"]:
        fg, bg = col[x["status"]]
        extra = f'<div style="opacity:.7;font-size:12px">biaya: Rp{x["biaya"]:,}</div>'.replace(",", ".") if x.get("biaya") else ""
        rows.append(f'<tr><td style="padding:6px 8px;white-space:nowrap"><code>{x["kode"]}</code></td>'
                    f'<td style="padding:6px 8px">{_h.escape(x["butir"])}{extra}</td>'
                    f'<td style="padding:6px 8px"><span style="color:{fg};background:{bg};border-radius:10px;padding:2px 8px;white-space:nowrap">'
                    f'{x["status"]}</span></td>'
                    f'<td style="padding:6px 8px">{_h.escape(x["reasoning"])}</td><td style="padding:6px 8px">{_h.escape(x["saran"])}</td></tr>')
    return (head + '<table style="border-collapse:collapse;font-family:system-ui,sans-serif;font-size:13px;width:100%">'
            '<thead><tr style="text-align:left;border-bottom:1px solid rgba(127,127,127,.5)"><th style="padding:6px 8px">Kode</th>'
            '<th style="padding:6px 8px">Butir</th><th style="padding:6px 8px">Status</th><th style="padding:6px 8px">Reasoning</th>'
            '<th style="padding:6px 8px">Saran</th></tr></thead><tbody>' + "".join(rows) + "</tbody></table>")

# ----------------------------------------------------------------------------------------------------------------------
# ## 26. Pipeline TOR + RAB
# Fungsi penghubung: pengenalan jenis PDF (TOR/RAB), ekstraksi RAB (modul `rab_extractor`, bagian 25), checklist RAB (modul
# `rab_checklist_lib`, logika rekan apa adanya) yang dipetakan ke status yang sama dengan TOR, lalu keluaran gabungan:
# checklist TOR, checklist RAB, dan JSON LLM TOR (format `llm_sections`, untuk tim B).

import html as _html_mod
import re as _re_g

STATUS_RAB = {"LOLOS": STATUS_OK, "TIDAK": STATUS_NO, "MANUAL": STATUS_CHECK}
RAB_BUTIR = {
    "III.A": "Kementerian/Lembaga", "III.B": "Unit Eselon II/Satuan Kerja", "III.C": "Kegiatan", "III.D": "Sasaran Kegiatan",
    "III.E": "Indikator Kinerja Kegiatan", "III.F": "Klasifikasi Rincian Output", "III.G": "Rincian Output", "III.H": "Volume",
    "III.I": "Satuan Ukur", "III.J": "Alokasi Dana", "III.K": "Penanggung Jawab dan Tanda Tangan", "III.L": "NIP",
    "IV.B": "Kodefikasi akun sesuai BAS (KEP-331/PB/2021)", "IV.C": "Harga satuan tidak melebihi SBM",
    "IV.D": "Komponen pendukung maksimal 30% dari total RAB",
}
# kunci metadata JSON ringkas RAB yang menjadi bukti butir III (untuk reasoning butir yang lolos)
_RAB_META_KEY = {"III.A": "kementerian", "III.B": "unit_eselon2_satker", "III.C": "kegiatan", "III.D": "sasaran_kegiatan",
                 "III.E": "indikator_kinerja_kegiatan", "III.F": "kro", "III.G": "ro", "III.H": "volume", "III.I": "satuan_ukur",
                 "III.J": "alokasi_dana"}
_RAB_TITLE_RE = _re_g.compile(r"RINCIAN\s+(?:ANGGARAN|BELANJA)|RIN\s+ARAN", _re_g.I)
_TOR_TITLE_RE = _re_g.compile(r"KERANGKA\s+ACUAN|TERM\s+OF\s+REFERENCE|\bTOR\b|\bKAK\b|LATAR\s+BELAKANG", _re_g.I)


def classify_pdf(path) -> str:
    """'RAB' atau 'TOR'. Urutan: nama berkas (rab / tor|kak), lalu teks halaman 1 (judul RINCIAN ANGGARAN/BELANJA di bagian atas = RAB,
    KERANGKA ACUAN / LATAR BELAKANG = TOR). Bawaan TOR."""
    name = Path(path).stem.lower()
    if _re_g.search(r"(^|[^a-z])rab([^a-z]|$)", name): return "RAB"
    if _re_g.search(r"(^|[^a-z])(tor|kak)([^a-z]|$)", name): return "TOR"
    try:
        import pdfplumber
        with pdfplumber.open(str(path)) as pdf:
            top = (pdf.pages[0].extract_text() or "")[:700] if pdf.pages else ""
    except Exception:
        top = ""
    if _RAB_TITLE_RE.search(top) and not _TOR_TITLE_RE.search(top): return "RAB"
    if _RAB_TITLE_RE.search(top) and re.search(r"Alokasi\s+Dana", top, re.I): return "RAB"
    return "TOR"


def extract_rab(pdf_path, rx) -> List[Tuple[str, dict]]:
    """PDF RAB → [(nama, JSON ringkas)] memakai ExtractorRAB (`rx` = modul rab_extractor). Dokumen gabungan (beberapa RAB dalam
    satu PDF) dipecah satu JSON per RAB (skema sama dengan RAB tunggal)."""
    res = rx.parse_rab(pdf_path)
    stem = Path(pdf_path).stem
    if not res.get("multi_rab"):
        return [(stem, rx.compact_result(res))]
    out = []
    for r in res["rab"]:
        one = rx.to_single_schema(r, res["source_file"], res["jumlah_rab"])
        out.append((f"{stem}_rab{r['no_rab']:02d}", rx.compact_rab(one)))
    return out


def _fmt_val(v, n: int = 160) -> str:
    if isinstance(v, list): v = "; ".join(str(x) for x in v)
    if isinstance(v, (int, float)) and not isinstance(v, bool): return f"{v:,}".replace(",", ".")
    v = " ".join(str(v or "").split())
    return v if len(v) <= n else v[:n].rsplit(" ", 1)[0] + " …"


def _rab_ok_reason(kode: str, meta: dict, engine_alasan: str) -> str:
    """Reasoning butir RAB yang LOLOS: nilai yang ditemukan (engine rekan hanya menulis "Key dan nilai ditemukan")."""
    if kode in _RAB_META_KEY and meta.get(_RAB_META_KEY[kode]) not in (None, "", []):
        v = _fmt_val(meta[_RAB_META_KEY[kode]])
        if kode == "III.J": v = "Rp" + v
        return f'{RAB_BUTIR[kode]} tercantum: "{v}".'
    pj = meta.get("penanggung_jawab") or {}
    if kode == "III.K":
        ttd = "tanda tangan terdeteksi" if pj.get("tanda_tangan") else "pernyataan tanda tangan elektronik ditemukan"
        return f'Penanggung jawab tercantum ("{_fmt_val(pj.get("nama"))}", {_fmt_val(pj.get("jabatan"))}) dan {ttd}.'
    if kode == "III.L":
        return "Label NIP penanggung jawab ditemukan " + ("(nilainya tersamar)." if "nip" in (meta.get("field_tersamar") or []) else "dengan nilai 18 digit.")
    return engine_alasan


def _rab_nip_fail(meta: dict) -> Optional[Tuple[str, str]]:
    """III.L gagal padahal label NIP ADA (engine rekan hanya menulis "Key wajib tidak ditemukan atau nilainya kosong" dan saran
    "Tambahkan informasi NIP"): NIP bukan 18 digit / nomornya kosong → alasan & saran yang sesuai, sama dengan I.T di TOR. None = biarkan."""
    pj = meta.get("penanggung_jawab") or {}
    if not pj.get("nip_ada"): return None
    nip = " ".join(str(pj.get("nip") or "").split())
    d = re.sub(r"\D", "", nip)
    if pj.get("nip_valid") is False and d:
        return (f"Label NIP ditemukan, tetapi NIP tidak standar: {nip} ({len(d)} digit). NIP harus 18 digit.",
                "Periksa dan perbaiki NIP penanggung jawab agar berjumlah 18 digit.")
    if not d:
        return "Label NIP ditemukan, tetapi nomornya kosong atau tidak terbaca.", "Lengkapi NIP penanggung jawab (18 digit)."
    return None


def rab_rows(engine_rows: List[dict], compact: dict) -> List[dict]:
    """Baris engine rekan (LOLOS/TIDAK/MANUAL) → baris checklist berformat sama dengan TOR. Status asli & detail IV tetap disimpan."""
    meta = compact.get("metadata") or {}
    out = []
    for r in engine_rows:
        kode = str(r.get("kriteria_kode") or "").rsplit(".", 1)[0]            # 'III.A.1' → 'III.A'
        st = STATUS_RAB.get(r["status"], STATUS_CHECK)
        alasan = (r.get("alasan") or "").strip()
        reasoning = _rab_ok_reason(kode, meta, alasan) if st == STATUS_OK and kode.startswith("III.") else alasan
        saran = (r.get("feedback") or "").strip()
        if kode == "III.L" and st == STATUS_NO and (fix := _rab_nip_fail(meta)): reasoning, saran = fix   # integrasi: NIP ada tapi tidak standar
        row = {"kode": kode, "butir": RAB_BUTIR.get(kode, r.get("pertanyaan", "")), "status": st, "memenuhi": st == STATUS_OK,
               "penilai": "aturan RAB", "reasoning": reasoning or "-", "saran": saran or "-",
               "status_engine": r["status"], "alasan_engine": alasan}
        if r.get("detail_rows"): row["detail"] = {"headers": r.get("detail_headers") or [], "rows": r["detail_rows"]}
        if r.get("summary_rows"): row["ringkasan_detail"] = {"headers": r.get("summary_headers") or [], "rows": r["summary_rows"]}
        out.append(row)
    return out


def check_rab_doc(name: str, compact: dict, rk) -> dict:
    """Satu RAB (JSON ringkas) → {nama, metadata, ringkasan, checklist, engine}. `rk` = modul rab_checklist_lib."""
    eng = rk.check_rab(compact, f"{name}.json") if hasattr(rk, "check_rab") else rk.evaluate_document(compact, f"{name}.json")
    rows = rab_rows(eng, compact)
    cnt = {s: sum(r["status"] == s for r in rows) for s in (STATUS_OK, STATUS_NO, STATUS_CHECK)}
    return {"nama": name, "parser_version": compact.get("parser_version"), "engine_version": getattr(rk, "PIPELINE_VERSION", None),
            "metadata": compact.get("metadata"), "ringkasan": cnt, "checklist": rows, "peringatan_ekstraksi": compact.get("peringatan", []),
            "engine": eng}


def checklist_markdown(title: str, res: dict) -> str:
    esc = lambda s: str(s).replace("|", "\\|").replace("\n", " ")
    r = res["ringkasan"]
    lines = [f"# {title}", "", f"Memenuhi {r[STATUS_OK]} · Belum Memenuhi {r[STATUS_NO]} · Perlu Dicek {r[STATUS_CHECK]}", "",
             "| Kode | Butir | Status | Reasoning | Saran |", "| --- | --- | --- | --- | --- |"]
    for x in res["checklist"]:
        extra = f" (biaya: Rp{x['biaya']:,})".replace(",", ".") if x.get("biaya") else ""
        lines.append(f"| {x['kode']} | {esc(x['butir'])}{extra} | {x['status']} | {esc(x['reasoning'])} | {esc(x['saran'])} |")
    for x in res["checklist"]:
        d = x.get("detail")
        if d and d.get("rows"):
            lines += ["", f"## Detail {x['kode']} — {esc(x['butir'])}", "", "| " + " | ".join(esc(h) for h in d["headers"]) + " |",
                      "|" + " --- |" * len(d["headers"])]
            lines += ["| " + " | ".join(esc(c) for c in row) + " |" for row in d["rows"]]
    return "\n".join(lines) + "\n"


_COL = {STATUS_OK: ("#1b7f3b", "rgba(27,127,59,.12)"), STATUS_NO: ("#b42318", "rgba(180,35,24,.10)"), STATUS_CHECK: ("#9a6700", "rgba(154,103,0,.12)")}


def checklist_html(title: str, res: dict, detail: bool = True) -> str:
    """Tabel HTML berwarna (tema terang/gelap) untuk satu checklist (TOR atau RAB); detail IV dapat dibuka."""
    E = _html_mod.escape
    r = res["ringkasan"]
    td = 'style="padding:6px 8px;vertical-align:top"'
    head = (f'<div style="font-family:system-ui,sans-serif;font-size:14px;margin:14px 0 8px"><b>{E(title)}</b> — '
            + " · ".join(f'<span style="color:{_COL[s][0]}">{s} {r[s]}</span>' for s in (STATUS_OK, STATUS_NO, STATUS_CHECK)) + "</div>")
    rows = []
    for x in res["checklist"]:
        fg, bg = _COL[x["status"]]
        extra = f'<div style="opacity:.7;font-size:12px">biaya: Rp{x["biaya"]:,}</div>'.replace(",", ".") if x.get("biaya") else ""
        det = ""
        if detail and x.get("detail") and x["detail"].get("rows"):
            d = x["detail"]
            det = ('<details style="margin-top:4px"><summary style="cursor:pointer;opacity:.8">detail ' + str(len(d["rows"])) + ' baris</summary>'
                   '<div style="width:min(900px,62vw);overflow-x:auto"><table style="border-collapse:collapse;font-size:12px;margin-top:4px"><tr>' + "".join(f'<th style="text-align:left;padding:2px 6px">{E(str(h))}</th>' for h in d["headers"]) + "</tr>"
                   + "".join("<tr>" + "".join(f'<td style="padding:2px 6px;border-top:1px solid rgba(127,127,127,.3)">{E(str(c))}</td>' for c in row) + "</tr>" for row in d["rows"])
                   + "</table></div></details>")
        rows.append(f'<tr style="border-top:1px solid rgba(127,127,127,.3)"><td {td}><code>{E(x["kode"])}</code></td><td {td}>{E(x["butir"])}{extra}</td>'
                    f'<td {td}><span style="color:{fg};background:{bg};border-radius:10px;padding:2px 8px;white-space:nowrap">{x["status"]}</span></td>'
                    f'<td {td}>{E(x["reasoning"])}{det}</td><td {td}>{E(x["saran"])}</td></tr>')
    return (head + '<table style="border-collapse:collapse;font-family:system-ui,sans-serif;font-size:13px;width:100%">'
            '<thead><tr style="text-align:left;border-bottom:1px solid rgba(127,127,127,.5)">'
            + "".join(f'<th style="padding:6px 8px">{h}</th>' for h in ("Kode", "Butir", "Status", "Reasoning", "Saran"))
            + "</tr></thead><tbody>" + "".join(rows) + "</tbody></table>")


def write_bundle(out_dir, tor_res: Optional[dict], rab_res: List[dict], llm_tor: Optional[list], tor_stem: str = "tor") -> Dict[str, str]:
    """Tulis keluaran gabungan ke out_dir:
      checklist_tor.json/.md · checklist_rab.json/.md (semua RAB) · llm_tor.json (untuk tim B) · hasil_gabungan.json · ringkasan.html."""
    out = Path(out_dir); out.mkdir(parents=True, exist_ok=True); paths = {}
    def wj(name, obj):
        p = out / name; p.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8"); paths[name] = str(p)
    def wt(name, txt):
        p = out / name; p.write_text(txt, encoding="utf-8"); paths[name] = str(p)
    if tor_res is not None:
        wj("checklist_tor.json", tor_res); wt("checklist_tor.md", checklist_markdown(f"Checklist TOR — {tor_res['source_file']}", tor_res))
    if rab_res:
        wj("checklist_rab.json", [{k: v for k, v in r.items() if k != "engine"} for r in rab_res])
        wj("checklist_rab_engine.json", [{"nama": r["nama"], "hasil": r["engine"]} for r in rab_res])     # format laporan rekan, lengkap
        wt("checklist_rab.md", "\n".join(checklist_markdown(f"Checklist RAB — {r['nama']}", r) for r in rab_res))
    if llm_tor is not None: wj("llm_tor.json", llm_tor)
    wj("hasil_gabungan.json", {"tor": None if tor_res is None else {k: tor_res[k] for k in ("source_file", "extractor_version", "model", "ringkasan", "checklist")},
                               "rab": [{k: r[k] for k in ("nama", "parser_version", "engine_version", "ringkasan", "checklist")} for r in rab_res],
                               "llm_tor": llm_tor})
    page = ['<!doctype html><meta charset="utf-8"><title>Hasil pemeriksaan TOR & RAB</title>',
            '<style>:root{color-scheme:light dark}body{margin:16px;font-family:system-ui,sans-serif}</style>']
    if tor_res is not None: page.append(checklist_html(f"Checklist TOR — {tor_res['source_file']}", tor_res))
    for r in rab_res: page.append(checklist_html(f"Checklist RAB — {r['nama']}", r))
    wt("ringkasan.html", "\n".join(page))
    return paths
