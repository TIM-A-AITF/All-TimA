#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sbm_extractor.py — Ekstraktor Lampiran Standar Biaya Masukan (SBM): PDF → JSON hierarkis
========================================================================================
Satu berkas mandiri untuk dipakai ulang pada dokumen SBM tahun-tahun berikutnya
(PMK Standar Biaya Masukan / KMK Rincian Besaran SBM). Tidak bergantung template per
tahun: struktur dibaca dari tata letak (garis tabel, posisi kolom, penomoran).

INSTALASI
    pip install pdfplumber
    pip install pytesseract opencv-python      # opsional: PDF hasil pindai (tesseract + bahasa 'ind')

PEMAKAIAN
    # satu file → JSON (nama keluaran otomatis: sbm_<tahun_anggaran>_lampiran_<id>.json)
    python sbm_extractor.py SBM_2028.pdf

    # beberapa file / satu folder sekaligus
    python sbm_extractor.py pdf/*.pdf --outdir hasil/
    python sbm_extractor.py folder_pdf/ --outdir hasil/

    # nama keluaran eksplisit (hanya untuk satu input), "-" = stdout
    python sbm_extractor.py SBM_2028.pdf -o sbm_2028.json

    # audit kualitas hasil + bandingkan dengan JSON tahun sebelumnya / referensi
    python sbm_extractor.py SBM_2028.pdf --audit --bandingkan sbm_2027.json \
           --simpan-banding banding.json         # laporan perubahan lengkap (JSON)

    # penyesuaian aturan tanpa mengubah kode
    python sbm_extractor.py SBM_2028.pdf --konfig konfig.json

    # hanya audit/bandingkan JSON yang sudah ada (tanpa ekstraksi ulang)
    python sbm_extractor.py --cek sbm_2028.json --bandingkan sbm_2027.json

    Opsi lain: --lampiran II (lampiran lain), --meta-halaman (sertakan _halaman sumber),
    --debug (_debug_rows), --tanpa-ocr, -v (log proses).
    Sebagai modul:  from sbm_extractor import extract;  data = extract("SBM.pdf")

FORMAT KELUARAN
    {"dokumen": {jenis, nomor, tahun_peraturan, tentang, ditetapkan, menteri,
                 tahun_anggaran, status_konversi},
     "lampiran": [{"id": "I", "judul", "jenis_standar": "batas_tertinggi",
                   "status": "lengkap" | "perlu_tinjau",     # perlu_tinjau bila ada _peringatan
                   "halaman": {mulai, selesai_tabel, selesai_lampiran},
                   "bagian_1": [{"no": "A", "judul",
                                 "bagian_2": [{"no": "1", "judul",
                                               "sub_bagian": [ ...rekursif... ]}]}],
                   "pengertian_istilah": {"OJ": "Orang/Jam", ...},
                   "_peringatan": [{"halaman", "pesan"}]}]}
    * Node berinduk → "judul"; daun → nama kolom label tabel ("uraian", "provinsi",
      "negara", "perwakilan", "perwakilan_ri", ...), + "satuan", "besaran".
    * "besaran": angka bila satu kolom nilai; objek bersarang mengikuti header bertingkat
      bila banyak kolom (mis. {"GOLONGAN": {"A": 659, ...}}); teks non-angka dipertahankan.
    * "mata_uang" dari catatan "(dalam US$)" atau simbol $ pada nilai.
    * Dokumen tanpa kelompok huruf (A., B., ...) → satu bagian_1 dengan "no": null.

ANOMALI FORMAT YANG DITANGANI
    * tabel ber-grid penuh maupun tanpa garis baris; batas kolom dari garis vertikal,
      fallback "sungai" spasi kosong;
    * header multiline & bertingkat, header tanpa baris indeks (1)(2)..., header berulang
      tiap halaman, judul tabel di dalam/di luar kotak tabel;
    * sel multiline: nomor di tengah vertikal, teks menggantung, satuan/nilai terbungkus
      ke baris berikut, kata terpotong di kolom sempit;
    * penomoran campuran: A., 1., 1.1 ... 1.1.1.1.1.1, a., a (tanpa titik), 1), (a), daftar
      1..n, sub-judul tanpa nomor, baris lengkap tanpa nomor;
    * judul seksi berulang antarhalaman, salah cetak nomor (dicatat di _peringatan);
    * spasi huruf ("R I A U"), superskrip (m3), angka format Indonesia/Inggris,
      stempel tanda tangan elektronik yang menumpuk teks;
    * bagian PENJELASAN dikecualikan; "Pengertian Istilah" diambil terpisah;
    * PDF hasil pindai: OCR + deteksi garis dari citra (best-effort).

CATATAN UNTUK TAHUN BERIKUTNYA (alur kerja bila ada SBM/kebijakan baru)
    1. Ekstrak + audit + bandingkan dengan hasil tahun lalu:
         python sbm_extractor.py SBM_2028.pdf --audit --bandingkan sbm_2027_lampiran_I.json \
                --simpan-banding banding_2028_vs_2027.json
       Laporan menampilkan seksi baru/hilang, jumlah baris per seksi, nilai yang berubah
       (lama → baru), baris tambah/hapus, dan kejanggalan (label/satuan/besaran kosong).
    2. Bila ada pola baru (judul kolom baru, provinsi pemekaran, penanda akhir tabel
       berbeda, jenis standar baru, singkatan judul), ubah HANYA blok KONFIGURASI di
       bagian atas berkas ini — atau tanpa mengubah kode lewat --konfig konfig.json:
         {"PROVINSI_KANONIK_TAMBAHAN": ["PAPUA TIMUR"],
          "HEADER_KEYWORDS": ["NO", "URAIAN", "SATUAN", "BESARAN", "WILAYAH"],
          "SINONIM_JUDUL": {"APARATUR SIPIL NEGARA": "ASN"}}
       Lihat konfigurasi aktif:  python sbm_extractor.py --tampilkan-konfig
    3. Status "perlu_tinjau" + daftar _peringatan menunjukkan salah cetak nomor di PDF
       sumber yang sudah ditangani otomatis tetapi sebaiknya dicek manual.
    Keterbatasan: halaman landscape yang diputar belum dinormalisasi; hasil OCR bergantung
    kualitas pindaian; --lampiran II dapat dijalankan tetapi belum tervalidasi.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import statistics
import sys
import unicodedata
from dataclasses import dataclass, field
from typing import Optional

import pdfplumber

log = logging.getLogger("sbm")

# ==================================================================================
# KONFIGURASI — satu-satunya bagian yang biasanya perlu disesuaikan bila format /
# kebijakan SBM tahun berikutnya berubah. Semua nilai juga dapat ditimpa tanpa
# mengubah kode lewat:  --konfig konfig.json   (kunci sama dengan nama di bawah,
# mis. {"PROVINSI_KANONIK_TAMBAHAN": ["PAPUA TIMUR"], "PENANDA_AKHIR_TABEL": ["PENJELASAN"]}).
# ==================================================================================
KONFIGURASI = {
    # Judul kolom yang dikenali sebagai baris header tabel (huruf besar).
    "HEADER_KEYWORDS": [
        "NO", "NO.", "NOMOR", "URAIAN", "NO/URAIAN", "SATUAN", "BESARAN", "PROVINSI",
        "NEGARA", "NO/NEGARA", "PERWAKILAN", "KOTA", "KABUPATEN", "TARIF", "GOLONGAN",
    ],
    # Judul kolom satuan & kolom nomor (regex, dicocokkan penuh pada teks header).
    "POLA_KOLOM_SATUAN": r"SATUAN(\s*\(.*\))?",
    "POLA_KOLOM_NOMOR": r"NO\.?|NOMOR|NO\.?\s*URUT",
    # Pembungkus header generik yang dibuang bila membentang semua kolom nilai.
    "HEADER_NILAI_GENERIK": ["BESARAN", "BESARAN (RP)", "BESARAN (RUPIAH)", "NILAI"],
    # Penanda awal lampiran (regex; grup 1 = nomor romawi).
    "POLA_LAMPIRAN": r"^LAMPIRAN\s+([IVXL]+)\b(?:\s|$)",
    # Baris judul standar di halaman pertama lampiran (akhir blok judul).
    "POLA_JUDUL_LAMPIRAN": r"^(STANDAR BIAYA|YANG BERSIFAT)",
    "POLA_AKHIR_JUDUL_LAMPIRAN": r"^YANG BERSIFAT",
    # Baris yang menandai berakhirnya tabel (sisa lampiran = narasi, dilewati).
    "PENANDA_AKHIR_TABEL": ["PENJELASAN"],
    # Pemetaan judul lampiran → jenis_standar (regex → nilai), dicek berurutan.
    "JENIS_STANDAR": [
        [r"BATAS TERTINGGI", "batas_tertinggi"],
        [r"DAPAT DILAMPAUI", "dapat_dilampaui"],
        [r"ESTIMASI", "estimasi"],
    ],
    # Daftar provinsi kanonik (untuk menormalkan "R I A U" → "RIAU" dan memberi nama
    # kunci "provinsi"). Tambahkan provinsi baru (pemekaran) di sini.
    "PROVINSI_KANONIK": [
        "ACEH", "SUMATRA UTARA", "SUMATERA UTARA", "RIAU", "KEPULAUAN RIAU", "JAMBI",
        "SUMATRA BARAT", "SUMATERA BARAT", "SUMATRA SELATAN", "SUMATERA SELATAN", "LAMPUNG",
        "BENGKULU", "BANGKA BELITUNG", "KEPULAUAN BANGKA BELITUNG", "BANTEN", "JAWA BARAT",
        "D.K.I. JAKARTA", "DKI JAKARTA", "JAWA TENGAH", "D.I. YOGYAKARTA", "DI YOGYAKARTA",
        "JAWA TIMUR", "BALI", "NUSA TENGGARA BARAT", "NUSA TENGGARA TIMUR",
        "KALIMANTAN BARAT", "KALIMANTAN TENGAH", "KALIMANTAN SELATAN", "KALIMANTAN TIMUR",
        "KALIMANTAN UTARA", "SULAWESI UTARA", "GORONTALO", "SULAWESI BARAT",
        "SULAWESI SELATAN", "SULAWESI TENGAH", "SULAWESI TENGGARA", "MALUKU",
        "MALUKU UTARA", "PAPUA", "PAPUA BARAT", "PAPUA BARAT DAYA", "PAPUA TENGAH",
        "PAPUA SELATAN", "PAPUA PEGUNUNGAN",
    ],
    "PROVINSI_KANONIK_TAMBAHAN": [],
    # Sinonim yang disamakan saat MEMBANDINGKAN judul seksi antartahun (--bandingkan).
    "SINONIM_JUDUL": {
        "APARATUR SIPIL NEGARA": "ASN",
        "POLRI": "POLRI", "KEPOLISIAN NEGARA REPUBLIK INDONESIA": "POLRI",
        "SUMATERA": "SUMATRA",
    },
    # Ambang kemiripan judul seksi saat membandingkan antartahun (0..1).
    "AMBANG_KEMIRIPAN_SEKSI": 0.75,
    # Parameter tata letak (satuan: poin PDF). Ubah hanya bila tata letak sangat berbeda.
    "TATA_LETAK": {
        "jarak_maks_baris_header": 28,    # jarak vertikal maks. antar-baris header
        "maks_baris_header": 10,
        "celah_frasa_judul": 9,           # kata berjarak < ini dianggap satu frasa judul
        "celah_frasa_header": 12,         # pemisah frasa header tanpa garis
        "celah_kolom_tanpa_garis": 7,     # celah minimum antar-kolom pada tabel tanpa garis
        "toleransi_garis": 3.0,           # toleransi posisi garis vertikal
    },
}


def _cfg(key):
    return KONFIGURASI[key]


def _tl(key):
    return KONFIGURASI["TATA_LETAK"][key]


def terapkan_konfigurasi(path: Optional[str] = None, override: Optional[dict] = None):
    """Muat penimpaan konfigurasi (berkas JSON dan/atau dict) lalu bangun ulang regex turunan."""
    global HEADER_KEYWORDS, LAMPIRAN_RE, PROVINSI_KANONIK, _PROV_KEY
    upd = {}
    if path:
        with open(path, encoding="utf-8") as f:
            upd.update(json.load(f))
    if override:
        upd.update(override)
    for k, v in upd.items():
        if k not in KONFIGURASI:
            raise SystemExit(f"Kunci konfigurasi tidak dikenal: {k}")
        if isinstance(KONFIGURASI[k], dict) and isinstance(v, dict):
            KONFIGURASI[k].update(v)
        else:
            KONFIGURASI[k] = v
    HEADER_KEYWORDS = set(KONFIGURASI["HEADER_KEYWORDS"])
    LAMPIRAN_RE = re.compile(KONFIGURASI["POLA_LAMPIRAN"], re.I)
    PROVINSI_KANONIK = list(dict.fromkeys(KONFIGURASI["PROVINSI_KANONIK"] + KONFIGURASI["PROVINSI_KANONIK_TAMBAHAN"]))
    _PROV_KEY = {re.sub(r"[^A-Z]", "", p): p for p in PROVINSI_KANONIK}


# ----------------------------------------------------------------------------------
# Konstanta & regex internal (format penomoran; jarang perlu diubah)
# ----------------------------------------------------------------------------------
PAGE_NO_RE = re.compile(r"^[-_~\u2013\u2014]\s*\d{1,3}\s*[-_~\u2013\u2014]$")
INDEX_TOKEN_RE = re.compile(r"^\(\d{1,2}\)$")
NUM_DOTTED_RE = re.compile(r"^(\d{1,3}(?:\.\d{1,3})*)\.?$")          # 1  1.  1.2  1.2.3.
NUM_LETTER_RE = re.compile(r"^([a-z])[\.\)]$")                       # a.  a)
NUM_PAREN_RE = re.compile(r"^\(?(\d{1,2})\)$")                       # 1)  (1)
NUM_PAREN_LETTER_RE = re.compile(r"^\(([a-z])\)$")                  # (a)
UPPER_LETTER_RE = re.compile(r"^([A-Z])\.(.*)$")                     # A.  A.SATUAN
CURRENCY_NOTE_RE = re.compile(
    r"^\(\s*dalam\s+([^)]{1,30})\)$|^dalam\s+(US\s*\$|USD|\$|Rp\.?|rupiah|ribuan\s+rupiah|dolar[^)]*)$", re.I)
CURRENCY_INLINE_RE = re.compile(r"\(\s*dalam\s+([^)]{1,30})\)", re.I)
HEADER_KEYWORDS: set = set()
LAMPIRAN_RE = None
PROVINSI_KANONIK: list = []
_PROV_KEY: dict = {}
terapkan_konfigurasi()


# ----------------------------------------------------------------------------------
# Utilitas teks & angka
# ----------------------------------------------------------------------------------
def norm_text(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "")
    s = s.replace("–", "-").replace("—", "-").replace("’", "'").replace("‘", "'")
    s = s.replace("…", "").replace(" ", " ")
    s = re.sub(r"[Ѐ-ӿ]", "", s)  # sampah glyph kiril pada beberapa PDF
    return s


def clean_spaces(s: str) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"\s+([,.;:)\]])", r"\1", s)
    s = re.sub(r"([(\[])\s+", r"\1", s)
    s = re.sub(r"\s*/\s*", "/", s)                     # "Orang/ Mahasiswa" → "Orang/Mahasiswa"
    s = re.sub(r"(\w)-\s+(?=[a-z])", r"\1", s)          # pemenggalan kata "penye- lenggara"
    return s


def collapse_letter_spacing(s: str) -> str:
    """'R I A U' → 'RIAU', 'B A N T E N' → 'BANTEN' (huruf kapital yang di-spasi)."""
    return re.sub(r"\b(?:[A-Z] ){2,}[A-Z]\b", lambda m: m.group(0).replace(" ", ""), s)


def canon_provinsi(s: str) -> str:
    key = re.sub(r"[^A-Z]", "", s.upper())
    return _PROV_KEY.get(key, s)


def join_lines(lines: list[str]) -> str:
    out = ""
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        if not out:
            out = ln
        elif out.endswith(("-", "/")) and not out.endswith(" -"):
            out += ln
        else:
            out += " " + ln
    return clean_spaces(out)


_NUM_BODY_RE = re.compile(r"^[+-]?\d[\d.,]*$")


def parse_number(s: str):
    """Angka format Indonesia/Inggris → int/float. Kembalikan None bila bukan angka."""
    s = s.strip().rstrip("-").rstrip(",").rstrip(".") if re.search(r"[,.]-$", s.strip()) else s.strip()
    if not _NUM_BODY_RE.match(s):
        return None
    neg = s.startswith("-")
    s = s.lstrip("+-")
    if "." in s and "," in s:
        dec = "," if s.rfind(",") > s.rfind(".") else "."
        th = "." if dec == "," else ","
        s2 = s.replace(th, "").replace(dec, ".")
    elif "." in s:
        s2 = s.replace(".", "") if re.fullmatch(r"\d{1,3}(\.\d{3})+", s) else s
    elif "," in s:
        s2 = s.replace(",", "") if re.fullmatch(r"\d{1,3}(,\d{3})+", s) else s.replace(",", ".")
    else:
        s2 = s
    try:
        v = float(s2)
    except ValueError:
        return None
    if neg:
        v = -v
    return int(v) if v.is_integer() and "." not in s2 else (int(v) if v.is_integer() else v)


CURRENCY_PATTERNS = [
    (re.compile(r"^(?:Rp\.?|IDR)\s*", re.I), "IDR"),
    (re.compile(r"^(?:US\s*\$|USD|\$)\s*", re.I), "USD"),
    (re.compile(r"^(?:EUR|€)\s*", re.I), "EUR"),
]


def parse_value(raw: str):
    """Kembalikan (nilai, mata_uang). Nilai: int/float, str (teks), atau None."""
    s = clean_spaces(norm_text(raw))
    if not s or s in {"-", "--", "—"}:
        return None, None
    cur = None
    for rx, code in CURRENCY_PATTERNS:
        if rx.match(s):
            cur = code
            s = rx.sub("", s, count=1).strip()
            break
    s_num = s.replace(" ", "")
    v = parse_number(s_num)
    if v is not None:
        return v, cur
    return (clean_spaces(raw) if cur is None else clean_spaces(raw)), cur


def slug(s: str) -> str:
    s = s.lower()
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    return s or "uraian"


# ----------------------------------------------------------------------------------
# Struktur geometri
# ----------------------------------------------------------------------------------
@dataclass
class Word:
    text: str
    x0: float
    x1: float
    top: float
    bottom: float

    @property
    def cx(self):
        return (self.x0 + self.x1) / 2

    @property
    def cy(self):
        return (self.top + self.bottom) / 2


@dataclass
class Line:
    words: list
    top: float
    bottom: float

    @property
    def cy(self):
        return (self.top + self.bottom) / 2

    @property
    def text(self):
        return " ".join(w.text for w in sorted(self.words, key=lambda w: w.x0))

    @property
    def x0(self):
        return min(w.x0 for w in self.words)

    @property
    def x1(self):
        return max(w.x1 for w in self.words)


class Rulings:
    """Segmen garis horizontal/vertikal (lines + rect tipis + tepi rect), digabung."""

    def __init__(self, page):
        H, V = [], []
        for l in page.lines:
            x0, x1 = sorted((l["x0"], l["x1"]))
            if abs(l["top"] - l["bottom"]) < 1.5:
                H.append([x0, x1, (l["top"] + l["bottom"]) / 2])
            elif abs(x0 - x1) < 1.5:
                V.append([(x0 + x1) / 2, l["top"], l["bottom"]])
        for r in page.rects:
            w, h = r["width"], r["height"]
            if h <= 2.5 and w > 2:
                H.append([r["x0"], r["x1"], (r["top"] + r["bottom"]) / 2])
            elif w <= 2.5 and h > 2:
                V.append([(r["x0"] + r["x1"]) / 2, r["top"], r["bottom"]])
            elif w > 2.5 and h > 2.5 and (r.get("stroke") or r.get("non_stroking_color") is None):
                # rect bergaris tepi: ambil keempat sisi
                H += [[r["x0"], r["x1"], r["top"]], [r["x0"], r["x1"], r["bottom"]]]
                V += [[r["x0"], r["top"], r["bottom"]], [r["x1"], r["top"], r["bottom"]]]
        self.H = self._merge(H, axis="h")
        self.V = self._merge(V, axis="v")

    def add(self, H, V):
        """Tambahkan segmen (mis. hasil deteksi garis dari citra pindaian)."""
        self.H = self._merge([[h[1], h[2], h[0]] for h in self.H] + H, axis="h")
        self.V = self._merge([list(v) for v in self.V] + V, axis="v")

    @staticmethod
    def _merge(segs, axis, tol=1.6, gap=2.5):
        segs = sorted(segs, key=lambda s: (round(s[2] if axis == "h" else s[0], 0), s[0] if axis == "h" else s[1]))
        out = []
        for s in segs:
            if axis == "h":
                pos, a, b = s[2], s[0], s[1]
            else:
                pos, a, b = s[0], s[1], s[2]
            merged = False
            for o in out[-8:]:
                if abs(o[0] - pos) <= tol and a <= o[2] + gap and b >= o[1] - gap:
                    o[1], o[2] = min(o[1], a), max(o[2], b)
                    merged = True
                    break
            if not merged:
                out.append([pos, a, b])
        return out  # [pos, start, end]

    @property
    def has_v(self):
        return len(self.V) >= 2

    def v_covers(self, x, y0, y1, tol=None):
        """Ada garis vertikal di x yang menutupi rentang tengah [y0, y1]?"""
        tol = _tl("toleransi_garis") if tol is None else tol
        ym = (y0 + y1) / 2
        for pos, a, b in self.V:
            if abs(pos - x) <= tol and a - 1.5 <= ym <= b + 1.5:
                return True
        return False

    def v_between(self, xa, xb, y):
        return [pos for pos, a, b in self.V if xa < pos < xb and a - 1.5 <= y <= b + 1.5]

    def walls(self, x0, x1, y):
        """Dinding sel kiri/kanan terdekat yang menutupi y."""
        left = [pos for pos, a, b in self.V if pos <= x0 + 1.0 and a - 1.5 <= y <= b + 1.5]
        right = [pos for pos, a, b in self.V if pos >= x1 - 1.0 and a - 1.5 <= y <= b + 1.5]
        return (max(left) if left else None), (min(right) if right else None)

    def h_crossing(self, x, y0, y1, min_len=8):
        return sorted(pos for pos, a, b in self.H if a - 1 <= x <= b + 1 and y0 < pos < y1 and b - a >= min_len)


# ----------------------------------------------------------------------------------
# Halaman
# ----------------------------------------------------------------------------------
def _split_word_on_rulings(wd, rulings: Rulings):
    """Pisahkan 'kata' pdfplumber yang menembus garis vertikal (kolom terlalu rapat)."""
    chars = wd.get("chars") or []
    cy = (wd["top"] + wd["bottom"]) / 2
    cuts = rulings.v_between(wd["x0"] + 1.0, wd["x1"] - 1.0, cy) if chars else []
    if not cuts:
        return [Word(norm_text(wd["text"]), wd["x0"], wd["x1"], wd["top"], wd["bottom"])]
    pieces, cur = [], []
    cuts = sorted(cuts)
    ci = 0
    for ch in chars:
        while ci < len(cuts) and (ch["x0"] + ch["x1"]) / 2 > cuts[ci]:
            if cur:
                pieces.append(cur)
            cur = []
            ci += 1
        cur.append(ch)
    if cur:
        pieces.append(cur)
    out = []
    for p in pieces:
        t = norm_text("".join(c["text"] for c in p)).strip()
        if t:
            out.append(Word(t, min(c["x0"] for c in p), max(c["x1"] for c in p),
                            min(c["top"] for c in p), max(c["bottom"] for c in p)))
    return out


def ocr_words(page, resolution=300):
    """Fallback OCR (halaman hasil pindai tanpa lapisan teks)."""
    try:
        import pytesseract
    except ImportError:
        log.warning("pytesseract tidak tersedia; halaman %s dilewati", page.page_number)
        return []
    img = page.to_image(resolution=resolution).original
    data = pytesseract.image_to_data(img, lang="ind+eng" if _has_ind() else "eng",
                                     output_type=pytesseract.Output.DICT, config="--psm 6")
    k = page.width / img.size[0]
    out = []
    for i, t in enumerate(data["text"]):
        t = (t or "").strip()
        if not t or float(data["conf"][i]) < 30:
            continue
        x, y, w, h = data["left"][i], data["top"][i], data["width"][i], data["height"][i]
        out.append(Word(norm_text(t), x * k, (x + w) * k, y * k, (y + h) * k))
    return out


def image_rulings(page, resolution=200):
    """Deteksi garis tabel dari citra halaman (untuk PDF hasil pindai) memakai OpenCV."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return [], []
    img = np.array(page.to_image(resolution=resolution).original.convert("L"))
    bw = cv2.adaptiveThreshold(~img, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY, 15, -2)
    k = page.width / img.shape[1]
    H, V = [], []
    hk = cv2.getStructuringElement(cv2.MORPH_RECT, (max(20, img.shape[1] // 40), 1))
    vk = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(20, img.shape[0] // 60)))
    for kern, out, horiz in ((hk, H, True), (vk, V, False)):
        m = cv2.morphologyEx(bw, cv2.MORPH_OPEN, kern)
        cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for c in cnts:
            x, y, w, h = cv2.boundingRect(c)
            if horiz:
                out.append([x * k, (x + w) * k, (y + h / 2) * k])
            else:
                out.append([(x + w / 2) * k, y * k, (y + h) * k])
    return H, V


def _has_ind():
    try:
        import pytesseract
        return "ind" in pytesseract.get_languages(config="")
    except Exception:
        return False


class PageModel:
    def __init__(self, page, ocr=True):
        self.page = page
        self.number = page.page_number
        self.width, self.height = page.width, page.height
        self.rulings = Rulings(page)
        raw = page.extract_words(x_tolerance=1.8, y_tolerance=2.0, keep_blank_chars=False,
                                 use_text_flow=False, return_chars=True)
        words = []
        for wd in raw:
            if not wd["text"].strip():
                continue
            words.extend(_split_word_on_rulings(wd, self.rulings))
        self.ocr = False
        if len(words) < 5 and ocr:
            words = ocr_words(page)
            self.ocr = bool(words)
            if self.ocr and not self.rulings.has_v:
                H, V = image_rulings(page)
                self.rulings.add(H, V)
        self.words = [w for w in words if w.text.strip()]
        self.lines = build_lines(self.words)


def build_lines(words: list[Word]) -> list[Line]:
    lines: list[Line] = []
    for w in sorted(words, key=lambda w: (w.cy, w.x0)):
        placed = False
        for ln in reversed(lines[-4:]):
            ov = min(ln.bottom, w.bottom) - max(ln.top, w.top)
            hmin = max(0.5, min(ln.bottom - ln.top, w.bottom - w.top))
            if ov >= 0.45 * hmin:
                ln.words.append(w)
                ln.top, ln.bottom = min(ln.top, w.top), max(ln.bottom, w.bottom)
                placed = True
                break
        if not placed:
            lines.append(Line([w], w.top, w.bottom))
    for ln in lines:
        ln.words.sort(key=lambda w: w.x0)
    lines.sort(key=lambda l: l.cy)
    return lines


# ----------------------------------------------------------------------------------
# Model tabel (kolom + header)
# ----------------------------------------------------------------------------------
@dataclass
class Column:
    idx: int
    cx: float
    x0: float = float("-inf")   # batas kiri (garis pemisah dengan kolom sebelumnya)
    x1: float = float("inf")
    header: list = field(default_factory=list)  # jalur header luar→dalam
    role: str = "value"

    @property
    def title(self):
        return " ".join(self.header).strip()


@dataclass
class TableModel:
    columns: list
    header_top: float
    header_bottom: float
    page: int
    ruled: bool
    label_field: str = "uraian"
    no_col: Optional[int] = None
    label_col: int = 0
    satuan_col: Optional[int] = None
    value_cols: list = field(default_factory=list)
    extra_cols: list = field(default_factory=list)
    value_keys: dict = field(default_factory=dict)   # col idx → tuple path (kosong = skalar)
    label_fields: list = field(default_factory=lambda: ["uraian"])
    header_text: str = ""

    def col_of(self, x):
        for c in self.columns:
            if c.x0 <= x < c.x1:
                return c.idx
        return 0 if x < self.columns[0].cx else self.columns[-1].idx

    def signature(self):
        return tuple(c.title for c in self.columns)


def _is_index_line(ln: Line):
    toks = [w.text for w in ln.words]
    hits = [t for t in toks if INDEX_TOKEN_RE.match(t)]
    if len(hits) < 2 or len(hits) < 0.8 * len(toks):
        return False
    nums = [int(t[1:-1]) for t in hits]
    return nums == list(range(nums[0], nums[0] + len(nums)))


def _header_keyword_score(ln: Line):
    toks = [w.text.upper().strip(":") for w in ln.words]
    return sum(1 for t in toks if t in HEADER_KEYWORDS or t.rstrip(".") in HEADER_KEYWORDS)


def _looks_numbered(text: str):
    t = text.split()[0] if text.split() else ""
    return bool(NUM_DOTTED_RE.match(t) or NUM_LETTER_RE.match(t) or NUM_PAREN_RE.match(t)
                or UPPER_LETTER_RE.match(t))


def _river_boundary(xa, xb, words, y0, y1):
    """Batas kolom tanpa garis: titik dengan tumpang-tindih kata paling sedikit di (xa, xb)."""
    span = [w for w in words if y0 <= w.cy <= y1]
    best, best_x = None, (xa + xb) / 2
    steps = max(4, int((xb - xa) / 2))
    for i in range(1, steps):
        x = xa + (xb - xa) * i / steps
        cov = sum(1 for w in span if w.x0 - 1 < x < w.x1 + 1)
        # utamakan posisi yang lebih dekat ke kolom kanan (teks uraian biasanya lebar)
        score = (cov, -x)
        if best is None or score < best:
            best, best_x = score, x
    return best_x


def find_tables(pm: PageModel, y_min: float, y_max: float) -> list[TableModel]:
    """Temukan semua header tabel di halaman, kembalikan model kolomnya (urut atas→bawah)."""
    lines = [l for l in pm.lines if y_min <= l.cy <= y_max]
    anchors = []  # (line_index, kind)
    for i, ln in enumerate(lines):
        if _is_index_line(ln):
            anchors.append((i, "index"))
    # header tanpa baris indeks: baris berkata-kunci ≥2 yang tidak diikuti baris indeks dekat
    for i, ln in enumerate(lines):
        if _header_keyword_score(ln) >= 2 and not _looks_numbered(ln.text):
            near_index = any(ai > i and lines[ai].top - ln.bottom < 70 and k == "index" for ai, k in anchors)
            covered = any(ai < i and ln.top - lines[ai].bottom < 5 for ai, k in anchors)
            if not near_index and not covered:
                anchors.append((i, "keyword"))
    anchors.sort()
    models = []
    used_until = -1
    for ai, kind in anchors:
        if ai <= used_until:
            continue
        m = _build_model(pm, lines, ai, kind)
        if m:
            models.append(m)
            used_until = ai
    return models


def _build_model(pm: PageModel, lines: list[Line], ai: int, kind: str) -> Optional[TableModel]:
    R = pm.rulings
    anchor = lines[ai]
    # ---- kumpulkan baris header (ke atas dari anchor) ----
    hdr_lines = []
    j = ai - 1 if kind == "index" else ai
    prev_top = anchor.top
    # garis horizontal selebar tabel: melintasinya ke atas hanya boleh bila barisnya mirip header
    full_h = []
    if R.has_v:
        vx = sorted(pos for pos, a, b in R.V if a - 1.5 <= anchor.cy <= b + 1.5)
        if len(vx) >= 2:
            tl, tr = vx[0], vx[-1]
            full_h = [pos for pos, a, b in R.H if a <= tl + 4 and b >= tr - 4]
    n_cross = 0
    while j >= 0:
        ln = lines[j]
        txt = ln.text
        crossed = any(ln.bottom - 0.5 <= pos <= prev_top + 0.5 for pos in full_h)
        if crossed:
            n_cross += 1
        if crossed and (n_cross > 1 or kind != "index"):
            letters = [ch for ch in txt if ch.isalpha()]
            upper_ok = letters and sum(ch.isupper() for ch in letters) >= 0.8 * len(letters)
            if not (upper_ok or _header_keyword_score(ln) >= 1):
                break
        # baris judul (frasa menyambung, dominan huruf kecil) bukan bagian header
        letters = [ch for ch in txt if ch.isalpha()]
        gaps = [b.x0 - a.x1 for a, b in zip(ln.words, ln.words[1:])]
        contiguous = not gaps or max(gaps) < _tl("celah_frasa_judul")
        if contiguous and len(letters) > 15 and sum(ch.islower() for ch in letters) > 0.5 * len(letters) \
                and _header_keyword_score(ln) == 0:
            break
        if PAGE_NO_RE.match(txt.strip()) or (prev_top - ln.bottom) > _tl("jarak_maks_baris_header") or len(hdr_lines) >= _tl("maks_baris_header"):
            break
        first = ln.words[0]
        if (_looks_numbered(txt) and first.x0 < anchor.x0 + 40) or CURRENCY_NOTE_RE.match(txt.strip()):
            break
        if kind == "index" and _is_index_line(ln):
            break
        hdr_lines.insert(0, ln)
        prev_top = ln.top
        j -= 1
    if kind == "keyword":
        # header multi-baris di bawah baris kata kunci
        k = ai + 1
        while k < len(lines) and lines[k].top - lines[k - 1].bottom < 6 and not _looks_numbered(lines[k].text) \
                and not any(parse_value(w.text)[1] for w in lines[k].words) and len(hdr_lines) < 8:
            if _is_index_line(lines[k]):
                break
            hdr_lines.append(lines[k])
            k += 1
    if not hdr_lines and kind == "keyword":
        return None
    header_top = min([l.top for l in hdr_lines] + [anchor.top])
    header_bottom = anchor.bottom if kind == "index" else max(l.bottom for l in hdr_lines)
    ruled = R.has_v

    # ---- pusat kolom ----
    if kind == "index":
        cxs = [w.cx for w in sorted(anchor.words, key=lambda w: w.x0) if INDEX_TOKEN_RE.match(w.text)]
        yref = anchor.cy
    else:
        kl = lines[ai]
        yref = kl.cy
        walls = sorted(pos for pos, a, b in R.V if a - 1.5 <= yref <= b + 1.5)
        if len(walls) >= 3:
            cxs = []
            for a, b in zip(walls, walls[1:]):
                if b - a > 8 and any(a < w.cx < b for l in hdr_lines for w in l.words):
                    cxs.append((a + b) / 2)
        else:  # tanpa garis: kelompokkan kata header menjadi frasa
            cxs = []
            ws = sorted(kl.words, key=lambda w: w.x0)
            grp = [ws[0]]
            for w in ws[1:]:
                if w.x0 - grp[-1].x1 > _tl("celah_frasa_header"):
                    cxs.append((grp[0].x0 + grp[-1].x1) / 2)
                    grp = [w]
                else:
                    grp.append(w)
            cxs.append((grp[0].x0 + grp[-1].x1) / 2)
    if len(cxs) < 2:
        return None
    cols = [Column(i, cx) for i, cx in enumerate(cxs)]
    body_words = [w for w in pm.words if w.top > header_bottom]
    for a, b in zip(cols, cols[1:]):
        cand = R.v_between(a.cx + 2, b.cx - 2, yref)
        if not cand:
            cand = [pos for pos, s, e in R.V if a.cx + 2 < pos < b.cx - 2 and e - s > 30 and e > header_bottom]
        if cand:
            # garis paling dekat ke kolom kanan bila ada beberapa (kolom uraian bersarang)
            x = max(cand) if len(cand) > 1 else cand[0]
        else:
            x = _river_boundary(a.cx, b.cx, body_words, header_bottom, header_bottom + 400)
        a.x1 = b.x0 = x
    # ---- teks header per sel (dengan rentang kolom) ----
    cells = {}  # span tuple → list of words
    for ln in hdr_lines:
        for w in ln.words:
            if INDEX_TOKEN_RE.match(w.text):
                continue
            span = None
            if ruled:
                lw, rw = R.walls(w.x0, w.x1, w.cy)
                if lw is not None and rw is not None:
                    span = tuple(c.idx for c in cols if lw - 1 < c.cx < rw + 1)
            if not span:
                ci = TableModel(cols, 0, 0, 0, ruled).col_of(w.cx)
                span = (ci,)
            cells.setdefault(span, []).append(w)
    # gabungkan sel yang identik → teks
    cell_text = {}
    for span, ws in cells.items():
        lns = build_lines(ws)
        cell_text[span] = clean_spaces(join_lines([" ".join(w.text for w in l.words) for l in lns]))
    for c in cols:
        spans = sorted([s for s in cell_text if c.idx in s], key=lambda s: (-len(s), min(w.top for w in cells[s])))
        c.header = [cell_text[s] for s in spans if cell_text[s]]
    m = TableModel(cols, header_top, header_bottom, pm.number, ruled)
    _assign_roles(m)
    m.header_text = " | ".join(c.title for c in cols)
    return m


def _assign_roles(m: TableModel):
    cols = m.columns
    titles = [c.title.upper() for c in cols]
    sat = next((i for i, t in enumerate(titles) if re.fullmatch(_cfg("POLA_KOLOM_SATUAN"), t)), None)
    no = next((i for i, t in enumerate(titles) if re.fullmatch(_cfg("POLA_KOLOM_NOMOR"), t)), None)
    m.satuan_col, m.no_col = sat, no
    first_label = next((i for i in range(len(cols)) if i != no), 0)
    m.label_col = first_label
    if sat is not None:
        m.extra_cols = [i for i in range(first_label + 1, sat) if i != no]
        m.value_cols = [i for i in range(sat + 1, len(cols))]
    else:
        m.extra_cols = []
        m.value_cols = [i for i in range(first_label + 1, len(cols)) if i != no]
    for c in cols:
        c.role = "value"
    if no is not None:
        cols[no].role = "no"
    cols[first_label].role = "label"
    if sat is not None:
        cols[sat].role = "satuan"
    for i in m.extra_cols:
        cols[i].role = "extra"
    lt = re.sub(r"^NO\s*[/.]?\s*", "", cols[first_label].title.upper()).strip()
    cands = [slug(p) for p in re.split(r"\s*/\s*", lt) if p.strip()] if lt else []
    cands = [c for c in cands if c not in ("no", "nomor")] or ["uraian"]
    m.label_fields = cands
    m.label_field = cands[0]
    # kunci nilai
    paths = {i: [h for h in cols[i].header] for i in m.value_cols}
    if len(m.value_cols) == 1:
        m.value_keys = {m.value_cols[0]: ()}
    else:
        # buang pembungkus generik "BESARAN" bila membentang semua kolom nilai
        while paths and all(p and p[0].upper() in _cfg("HEADER_NILAI_GENERIK")
                            for p in paths.values()) and all(len(p) > 1 for p in paths.values()):
            paths = {i: p[1:] for i, p in paths.items()}
        m.value_keys = {i: tuple(p) if p else (f"kolom_{i + 1}",) for i, p in paths.items()}


# ----------------------------------------------------------------------------------
# Baris logis
# ----------------------------------------------------------------------------------
@dataclass
class RowRec:
    page: int
    top: float
    bottom: float
    model: Optional[TableModel]
    cells: dict                      # col idx → list[Word]
    free: bool = False               # di luar tabel / membentang penuh
    no: Optional[str] = None
    label: str = ""
    extra: dict = field(default_factory=dict)
    satuan: Optional[str] = None
    values: dict = field(default_factory=dict)  # col → raw str

    @property
    def has_values(self):
        return any(v.strip() for v in self.values.values())


def _line_cells(ln: Line, m: Optional[TableModel], R: Rulings, page_ruled: bool):
    """Bagi satu baris visual menjadi sel per kolom; batas yang 'tidak aktif' digabung."""
    if m is None:
        return {0: list(ln.words)}, True
    raw = {}
    for w in ln.words:
        raw.setdefault(m.col_of(w.cx), []).append(w)
    active = {}
    for a, b in zip(m.columns, m.columns[1:]):
        x = a.x1
        if page_ruled and m.ruled:
            act = R.v_covers(x, ln.top, ln.bottom)
        else:
            left = [w for w in ln.words if w.cx < x]
            right = [w for w in ln.words if w.cx >= x]
            straddle = any(w.x0 < x - 1 < w.x1 - 1 for w in ln.words)
            gap = (min(w.x0 for w in right) - max(w.x1 for w in left)) if left and right else 99
            act = (not straddle) and gap >= _tl("celah_kolom_tanpa_garis")
        active[a.idx] = act
    # gabungkan sel melewati batas yang tidak aktif → sel paling kiri yang berisi
    merged = {}
    cur = 0
    for c in m.columns:
        if c.idx > 0 and active.get(c.idx - 1, True):
            cur = c.idx
        if c.idx in raw:
            target = cur
            # bila sel kiri gabungan kosong dan ini kolom nilai, jangan dipaksa ke label
            merged.setdefault(target, []).extend(raw[c.idx])
    all_inactive = all(not v for v in active.values())
    free = all_inactive and page_ruled and m.ruled
    if free:
        return {0: list(ln.words)}, True
    return merged, False


NUM_ANY = (NUM_DOTTED_RE, NUM_LETTER_RE, NUM_PAREN_RE, NUM_PAREN_LETTER_RE)


def _num_token(words: list[Word], m: Optional[TableModel]):
    """Cari token penomoran paling kiri pada sel label/no. Kembalikan (word, kind) / (None, None)."""
    if not words:
        return None, None
    ws = sorted(words, key=lambda w: (w.x0, w.top))
    first = ws[0]
    t = first.text
    others = [w for w in words if w is not first]
    same_line_next = sorted([w for w in others if abs(w.cy - first.cy) < 3 and w.x0 > first.x1], key=lambda w: w.x0)
    gap = (same_line_next[0].x0 - first.x1) if same_line_next else 99
    left_of_all = all(first.x1 <= w.x0 + 2 for w in others)
    if UPPER_LETTER_RE.match(t) and len(t) <= 2 + 60:
        mm = UPPER_LETTER_RE.match(t)
        if (mm.group(2) == "" and gap < 99) or mm.group(2):
            return first, "upper"
    if not left_of_all:
        return None, None
    if NUM_DOTTED_RE.match(t):
        if "." in t or gap >= 5 or not same_line_next or (m and m.no_col is not None):
            return first, "num"
        return None, None
    if NUM_LETTER_RE.match(t) or NUM_PAREN_RE.match(t) or NUM_PAREN_LETTER_RE.match(t):
        return first, "num"
    if re.fullmatch(r"[a-z]", t) and same_line_next:
        return first, "bare_letter"
    return None, None


def _line_anchor(ln: Line, cells: dict, m: Optional[TableModel], free: bool):
    if free or m is None:
        ws = cells.get(0, [])
        w, k = _num_token(ws, None)
        return k is not None
    if m.no_col is not None and cells.get(m.no_col):
        w, k = _num_token(cells[m.no_col], m)
        if k:
            return True
    w, k = _num_token(cells.get(m.label_col, []), m)
    return k is not None


def assemble_rows(pm: PageModel, lines: list[Line], m: Optional[TableModel], y0: float, y1: float) -> list[RowRec]:
    """Susun baris visual (di antara y0..y1) menjadi baris logis memakai model m."""
    R = pm.rulings
    page_ruled = R.has_v
    lines = [l for l in lines if y0 <= l.cy <= y1]
    if not lines:
        return []
    info = []
    for ln in lines:
        cells, free = _line_cells(ln, m, R, page_ruled)
        info.append(dict(line=ln, cells=cells, free=free, anchor=_line_anchor(ln, cells, m, free)))
    # ---- pita (band) dari garis horizontal ----
    bands = []
    if m is not None and m.ruled:
        test_cols = [m.satuan_col] if m.satuan_col is not None else []
        test_cols += [m.value_cols[-1]] if m.value_cols else [m.columns[-1].idx]
        seps = set()
        for ci in test_cols:
            c = m.columns[ci]
            x = c.cx
            for s in R.h_crossing(x, y0 - 2, y1 + 2):
                seps.add(round(s, 1))
        seps = sorted(seps)
        # rapatkan separator yang berdekatan
        sp = []
        for s in seps:
            if not sp or s - sp[-1] > 2.0:
                sp.append(s)
        seps = sp
    else:
        seps = []
    if len(seps) >= 2:
        cur, cur_key = [], None
        for it in info:
            ln = it["line"]
            k = sum(1 for s in seps if s < ln.cy)
            inside = 0 < k < len(seps) and not it["free"]
            key = ("band", k) if inside else ("free", id(it))
            if key != cur_key and cur:
                bands.append((cur_key[0] == "band", cur))
                cur = []
            cur_key = key
            cur.append(it)
        if cur:
            bands.append((cur_key[0] == "band", cur))
        # gabungkan pita 'free' berurutan agar logika jangkar berlaku
        merged = []
        for is_band, items in bands:
            if not is_band and merged and not merged[-1][0]:
                merged[-1][1].extend(items)
            else:
                merged.append((is_band, items))
        bands = merged
    else:
        bands = [(False, info)]

    rows: list[RowRec] = []
    for is_band, items in bands:
        if is_band:
            anchors = [it for it in items if it["anchor"]]
            if len(anchors) <= 1:
                rows.append(_make_row(pm, items, m))
                continue
        rows.extend(_anchor_group(pm, items, m))
    if m is not None and m.satuan_col is not None:
        _fix_satuan_overflow(rows, m)
    for r in rows:
        _fill_row(r)
    return rows


def _fix_satuan_overflow(rows, m):
    """Satuan yang terbungkus ke baris berikut (sejajar baris judul berikutnya) dikembalikan
    ke baris sebelumnya: baris tanpa nilai tidak semestinya punya satuan."""
    sc = m.satuan_col
    vc = set(m.value_cols)
    for q, r in zip(rows, rows[1:]):
        if r.model is None or q.model is None or r.free or q.free:
            continue
        r_has_val = any(r.cells.get(c) for c in vc)
        q_has_val = any(q.cells.get(c) for c in vc)
        sw = r.cells.get(sc) or []
        first_bottom = min((w.bottom for c in r.cells for w in r.cells[c]), default=r.bottom)
        if sw and not r_has_val and q_has_val and q.cells.get(sc):
            mv = [w for w in sw if w.top <= first_bottom + 0.5 and w.top - max(x.bottom for x in q.cells[sc]) < 6]
            if mv:
                q.cells[sc] = q.cells[sc] + mv
                r.cells[sc] = [w for w in sw if w not in mv]
        # teks nilai non-angka yang terbungkus ("Sesuai tarif" / "berlaku")
        for c in vc:
            rw, qw = r.cells.get(c) or [], q.cells.get(c) or []
            if not rw or not qw:
                continue
            qtxt = _words_text(qw)
            rtxt = _words_text([w for w in rw if w.top <= first_bottom + 0.5])
            if rtxt and isinstance(parse_value(qtxt)[0], str) and isinstance(parse_value(rtxt)[0], str) \
                    and rtxt[:1].islower() and min(w.top for w in rw) - max(x.bottom for x in qw) < 6:
                mv = [w for w in rw if w.top <= first_bottom + 0.5]
                q.cells[c] = qw + mv
                r.cells[c] = [w for w in rw if w not in mv]


def _cols_of(it, m):
    return {c for c, ws in it["cells"].items() if ws}


def _anchor_group(pm, items, m):
    """Kelompokkan baris visual tanpa pita memakai jangkar (baris bernomor) + skor."""
    if not items:
        return []
    groups = []  # list of list(items)
    anchors_idx = [i for i, it in enumerate(items) if it["anchor"]]
    if not anchors_idx:
        # tanpa nomor: baris yang berisi nilai menjadi jangkar
        anchors_idx = [i for i, it in enumerate(items)
                       if m and any(c in (m.value_cols or []) for c in _cols_of(it, m))]
        for i in anchors_idx:
            items[i]["anchor"] = True
    if not anchors_idx:
        # semuanya teks: gabungkan baris berdekatan
        cur = [items[0]]
        for it in items[1:]:
            gap = it["line"].top - cur[-1]["line"].bottom
            if gap < 0.9 * (cur[-1]["line"].bottom - cur[-1]["line"].top) and not it["free"] == (not cur[-1]["free"]):
                cur.append(it)
            else:
                groups.append(cur)
                cur = [it]
        groups.append(cur)
        return [_make_row(pm, g, m) for g in groups]
    gmap = {i: [items[i]] for i in anchors_idx}
    order = sorted(anchors_idx)
    lh = statistics.median([it["line"].bottom - it["line"].top for it in items]) or 8.0
    vcols = set(m.value_cols) if m else set()
    sat = m.satuan_col if m else None
    lab = {m.label_col, m.no_col} if m else {0}

    def row_cols(g):
        s = set()
        for it in g:
            s |= _cols_of(it, m)
        return s

    def label_empty(g):
        # label kosong = hanya ada token nomor di sel label/no
        ws = []
        for it in g:
            for c in lab:
                if c is not None:
                    ws += it["cells"].get(c, [])
        if not ws:
            return True
        tok, _ = _num_token(ws, m)
        rest = [w for w in ws if w is not tok]
        return len(rest) == 0

    def number_of(g):
        ws = []
        for it in g:
            for c in lab:
                if c is not None:
                    ws += it["cells"].get(c, [])
        tok, _ = _num_token(ws, m)
        return tok.text.rstrip(".") if tok else None

    def text_start(g):
        """x0 teks label (tanpa token nomor) pada baris jangkar grup."""
        anc = next((x for x in g if x.get("anchor")), g[0])
        ws = []
        for c in lab:
            if c is not None:
                ws += anc["cells"].get(c, [])
        tok, _ = _num_token(ws, m)
        rest = [w for w in ws if w is not tok]
        return (min(w.x0 for w in rest) if rest else None), (tok.x0 if tok else None)

    def score(it, g, nxt_g, below):
        cols_l = _cols_of(it, m)
        cols_t = row_cols(g)
        s = 0.0
        if cols_l and cols_l <= {c for c in lab if c is not None}:
            lx = min(w.x0 for c in cols_l for w in it["cells"].get(c, []))
            ts, nx = text_start(g)
            if ts is not None and abs(lx - ts) <= 3.5:
                s += 2.5          # sejajar dengan teks label target (indentasi gantung)
            elif ts is not None and lx < ts - 3.5 and below:
                s -= 3.0          # mulai di kiri teks target di bawahnya → bukan miliknya
        grouplike = False
        if nxt_g is not None:
            a, b = number_of(g), number_of(nxt_g)
            if a and b and b.startswith(a + ".") or (a and b and len(b.split(".")) > len(a.split("."))):
                grouplike = not (cols_t & vcols)
        for c in cols_l:
            if c in vcols:
                s += -6 if c in cols_t else (2 if not grouplike else -2.5)
            elif c == sat:
                s += (-1.5 if below else -0.5) if c in cols_t else (2 if not grouplike else -2.5)
            else:
                s += 3 if label_empty(g) else 0
        lines_t = [x["line"] for x in g]
        if below:  # target di bawah baris ini
            dist = min(l.top for l in lines_t) - it["line"].bottom
        else:
            dist = it["line"].top - max(l.bottom for l in lines_t)
        s -= max(0.0, dist) / lh
        return s

    labset = {c for c in lab if c is not None}
    for i, it in enumerate(items):
        if i in gmap:
            continue
        prev_a = max([a for a in order if a < i], default=None)
        next_a = min([a for a in order if a > i], default=None)
        cl = _cols_of(it, m)
        if (cl & vcols) and (cl & labset):
            # baris lengkap (label + nilai) tanpa nomor: milik jangkar hanya bila label jangkar kosong
            if prev_a is not None and label_empty(gmap[prev_a]) and not (row_cols(gmap[prev_a]) & vcols):
                gmap[prev_a].append(it)
            elif next_a is not None and label_empty(gmap[next_a]) and not (row_cols(gmap[next_a]) & vcols):
                gmap[next_a].append(it)
            else:
                gmap[i] = [it]
                it["anchor"] = True
                order = sorted(gmap.keys())
            continue
        if it["free"] and prev_a is not None and not items[prev_a]["free"] and next_a is not None:
            # baris bebas (judul di luar tabel) lebih dekat ke jangkar berikutnya
            pass
        cand = []
        if prev_a is not None:
            nxt = gmap[next_a] if next_a is not None else None
            bias = 0.6 if cl and not (cl & vcols) else 0.01
            cand.append((score(it, gmap[prev_a], nxt, below=False) + bias, prev_a))
        if next_a is not None:
            nn = min([a for a in order if a > next_a], default=None)
            cand.append((score(it, gmap[next_a], gmap[nn] if nn is not None else None, below=True), next_a))
        best = max(cand) if cand else None
        if best is None or best[0] < -5.5:
            gmap[i] = [it]
            order = sorted(gmap.keys())
        else:
            gmap[best[1]].append(it)
    out = []
    for k in sorted(gmap):
        g = sorted(gmap[k], key=lambda it: it["line"].cy)
        out.append(_make_row(pm, g, m))
    return out


def _make_row(pm, items, m) -> RowRec:
    cells = {}
    free = all(it["free"] for it in items) or m is None
    for it in items:
        cc = {0: it["line"].words} if (it["free"] and m is not None and not free) else it["cells"]
        if it["free"] and m is not None and not free:
            cc = {m.label_col: list(it["line"].words)}
        for c, ws in cc.items():
            cells.setdefault(c, []).extend(ws)
    lns = [it["line"] for it in items]
    return RowRec(pm.number, min(l.top for l in lns), max(l.bottom for l in lns), None if free else m, cells, free)


def _words_text(ws: list[Word], broken_words=False) -> str:
    if not ws:
        return ""
    lns = [" ".join(w.text for w in l.words) for l in build_lines(ws)]
    if broken_words and len(lns) > 1:
        # kolom sempit: "Orang/Maha" + "siswa" → "Orang/Mahasiswa"
        out = [lns[0]]
        for ln in lns[1:]:
            last = out[-1].split()[-1] if out[-1].split() else ""
            if ln[:1].islower() and "/" in last and last[-1:].isalpha() and len(last.split("/")[-1]) <= 6:
                out[-1] += ln
            else:
                out.append(ln)
        lns = out
    return join_lines(lns)


def _fill_row(r: RowRec):
    m = r.model
    if m is None or r.free:
        ws = [w for c in sorted(r.cells) for w in r.cells[c]]
        tok, kind = _num_token(ws, None)
        rest = [w for w in ws if w is not tok]
        no = tok.text if tok else None
        if tok and kind == "upper":
            mm = UPPER_LETTER_RE.match(tok.text)
            no = mm.group(1) + "."
            if mm.group(2):
                rest = [Word(mm.group(2), tok.x0, tok.x1, tok.top, tok.bottom)] + rest
        r.no = no
        r.label = _words_text(rest)
        r.kind = kind
        return
    no_ws = r.cells.get(m.no_col, []) if m.no_col is not None else []
    lab_ws = r.cells.get(m.label_col, [])
    tok, kind = (None, None)
    if no_ws:
        tok, kind = _num_token(no_ws, m)
        rest_no = [w for w in no_ws if w is not tok]
        lab_ws = rest_no + lab_ws
    if tok is None:
        tok, kind = _num_token(lab_ws, m)
        lab_ws = [w for w in lab_ws if w is not tok]
    no = tok.text if tok else None
    if tok is not None and kind == "upper":
        mm = UPPER_LETTER_RE.match(tok.text)
        no = mm.group(1) + "."
        if mm.group(2):
            lab_ws = [Word(mm.group(2), tok.x0, tok.x1, tok.top, tok.bottom)] + lab_ws
    r.no, r.kind = no, kind
    r.label = _words_text(lab_ws)
    for i in m.extra_cols:
        t = _words_text(r.cells.get(i, []))
        if t:
            r.extra[slug(m.columns[i].title) or f"kolom_{i + 1}"] = t
    if m.satuan_col is not None:
        t = _words_text(r.cells.get(m.satuan_col, []), broken_words=True)
        t = re.sub(r"\b(m|cm|km|m/km|km/m)\s([23])\b", r"\1\2", t)   # superskrip m³/m²
        r.satuan = t or None
    for i in m.value_cols:
        t = _words_text(r.cells.get(i, []))
        if t:
            r.values[i] = t


# ----------------------------------------------------------------------------------
# Pembangun hierarki
# ----------------------------------------------------------------------------------
class Node:
    __slots__ = ("no", "label", "kind", "path", "children", "satuan", "values", "model",
                 "label_field", "mata_uang", "catatan", "extra", "page", "parent", "is_list")

    def __init__(self, no, label, kind, page=None):
        self.no, self.label, self.kind = no, label, kind
        self.path = None
        self.children = []
        self.satuan = None
        self.values = None
        self.model = None
        self.label_field = "uraian"
        self.mata_uang = None
        self.catatan = []
        self.extra = {}
        self.page = page
        self.parent = None
        self.is_list = False

    def add(self, ch):
        ch.parent = self
        self.children.append(ch)
        return ch


def _marker_style(no: str, kind) -> Optional[str]:
    if kind == "bare_letter" and re.fullmatch(r"[a-z]", no):
        return "letter_dot"
    if re.fullmatch(r"[a-z]\.", no):
        return "letter_dot"
    if re.fullmatch(r"[a-z]\)", no):
        return "letter_paren"
    if re.fullmatch(r"\d{1,2}\)", no):
        return "num_paren"
    if re.fullmatch(r"\(\d{1,2}\)", no):
        return "paren_num"
    if re.fullmatch(r"\([a-z]\)", no):
        return "paren_letter"
    return None


def _marker_label(no: str) -> str:
    """'a.' → 'a', '1)' → '1)', '(a)' → '(a)' (kurung dipertahankan agar tingkat terbaca)."""
    if re.fullmatch(r"[a-z]\.?", no):
        return no[0]
    return no


def _currency_code(txt: str) -> str:
    txt = (txt or "").strip()
    if re.search(r"US|\$|DOLAR", txt, re.I):
        return "USD"
    if re.search(r"Rp|RUPIAH", txt, re.I):
        return "IDR"
    if re.search(r"EUR|€", txt, re.I):
        return "EUR"
    return txt


def _similar(a: str, b: str) -> bool:
    na = re.sub(r"[^A-Z0-9]", "", (a or "").upper())
    nb = re.sub(r"[^A-Z0-9]", "", (b or "").upper())
    if not na or not nb:
        return True
    return na == nb or na.startswith(nb) or nb.startswith(na) or (
        len(set(na) & set(nb)) and _ratio(na, nb) > 0.85)


def _ratio(a, b):
    import difflib
    return difflib.SequenceMatcher(None, a, b).ratio()


class Builder:
    def __init__(self, lampiran_title: str):
        self.root = Node(None, lampiran_title, "root")
        self.cur_b1 = None
        self.top = None            # node bagian_2 aktif
        self.registry = {}         # path tuple → node (dalam bagian_2 aktif)
        self.last_numeric = None   # node bernomor angka terakhir (bukan huruf/paren)
        self.last_letter = None
        self.last_node = None
        self.list_parent = None
        self.list_n = 0
        self.last_top_n = 0
        self.mstack, self.mstack_base = [], None
        self.warnings = []

    # ---- utilitas ----
    def _ensure_b1(self):
        if self.cur_b1 is None:
            self.cur_b1 = self.root.add(Node(None, self.root.label, "b1"))
        return self.cur_b1

    def warn(self, msg, row):
        self.warnings.append({"halaman": row.page, "pesan": msg})

    def _attach_values(self, node, row):
        if row.model is not None:
            node.model = row.model
            node.label_field = row.model.label_field
        if row.satuan:
            node.satuan = row.satuan
        if row.has_values:
            node.values = dict(row.values)
        if row.extra:
            node.extra.update(row.extra)

    def _new(self, parent, no, row, kind):
        n = Node(no, row.label, kind, row.page)
        self._attach_values(n, row)
        parent.add(n)
        self.last_node = n
        if getattr(self, "_row_currency", None):
            n.mata_uang = self._row_currency
        return n

    # ---- proses baris ----
    def feed(self, row: RowRec):
        label = row.label.strip()
        no = (row.no or "").strip()
        if not no and not label and not row.has_values and not row.satuan:
            return
        # catatan mata uang "(dalam US$)" — baris sendiri atau menempel pada judul
        inline_cur = None
        mi = CURRENCY_INLINE_RE.search(label)
        if mi and (no or row.label.strip() != mi.group(0)):
            inline_cur = _currency_code(mi.group(1))
            label = clean_spaces(label.replace(mi.group(0), " "))
            row.label = label
        if not no and not row.has_values and CURRENCY_NOTE_RE.match(label) and len(label) < 40:
            mm = CURRENCY_NOTE_RE.match(label)
            code = _currency_code(mm.group(1) or mm.group(2))
            tgt = self.last_numeric or self.top
            if tgt is not None:
                # berlaku untuk tabel yang mengikuti → pasang pada judul terdekat
                (tgt if tgt.values is None or tgt.parent is None else tgt.parent).mata_uang = code
            return
        self._row_currency = inline_cur
        kind = getattr(row, "kind", None)
        if no and kind == "upper" and (row.free or row.model is None or len(label) > 3) and label.isupper() is not False:
            if label and re.match(r"^[A-Z0-9 ,/().\-&]+$", label):
                return self._b1(no.rstrip("."), row)
        if no and kind == "upper":
            no, kind = "", None  # bukan penanda bagian; perlakukan sebagai teks
            label = (row.no or "") + " " + label
            row.label = label.strip()
        if not no:
            return self._unnumbered(row)
        tnorm = no.rstrip(".")
        if NUM_DOTTED_RE.match(no):
            parts = tnorm.split(".")
            if len(parts) == 1:
                return self._integer(int(parts[0]), no, row)
            return self._dotted(tuple(parts), no, row)
        style = _marker_style(no, kind)
        if style:
            return self._marker(style, no, row)
        return self._unnumbered(row)

    def _b1(self, letter, row):
        for b in self.root.children:
            if b.no == letter and _similar(b.label, row.label):
                self.cur_b1 = b
                return
        self.cur_b1 = self.root.add(Node(letter, row.label, "b1", row.page))
        self.top = None
        self.registry = {}
        self.last_numeric = self.last_letter = None
        self.list_parent, self.list_n = None, 0

    def _start_top(self, n, no, row):
        b1 = self._ensure_b1()
        # judul berulang (dicetak ulang pada halaman lanjutan)
        for sec in b1.children:
            if sec.path == (str(n),) and _similar(sec.label, row.label):
                if not sec.label and row.label:
                    sec.label = row.label
                if getattr(self, "_row_currency", None):
                    sec.mata_uang = self._row_currency
                if not row.has_values:
                    self.top = sec
                    self.registry = {k: v for k, v in self.registry.items() if k and k[0] == str(n)} or {(str(n),): sec}
                    self.last_numeric = sec if self.last_numeric is None or self.last_numeric.path is None \
                        or self.last_numeric.path[0] != str(n) else self.last_numeric
                    return
        node = self._new(b1, str(n), row, "top")
        node.path = (str(n),)
        self.last_top_n = max(self.last_top_n, n)
        self.top = node
        self.registry = {(str(n),): node}
        self.last_numeric = node
        self.last_letter = None
        self.list_parent, self.list_n = None, 0

    def _integer(self, n, no, row):
        top_n = int(self.top.path[0]) if self.top is not None and self.top.path else self.last_top_n
        exp_top = top_n + 1
        exp_list = self.list_n + 1 if self.list_parent is not None else 1
        is_top_cand = (n == exp_top) or (self.top is not None and n == top_n and _similar(self.top.label, row.label)
                                          and not row.has_values)
        is_list_cand = (n == exp_list) or (n == 1)
        heading_like = (not row.has_values) and row.label.upper() == row.label and len(row.label) > 15
        if is_top_cand and is_list_cand:
            choose_top = row.free or heading_like or (self.list_parent is None and not row.has_values and n != 1)
            if self.top is None:
                choose_top = True
        elif is_top_cand:
            choose_top = not (self.list_parent is not None and row.has_values and n == exp_list)
        elif is_list_cand:
            choose_top = self.top is None
        else:
            # di luar urutan: anggap judul bila tampak seperti judul atau lebih besar dari nomor top
            choose_top = (n > top_n and (heading_like or row.free)) or self.top is None
            if not choose_top and self.list_parent is None:
                choose_top = n > top_n
            self.warn(f"nomor '{no}' di luar urutan (top={top_n}, daftar={self.list_n})", row)
        if choose_top:
            return self._start_top(n, no, row)
        # item daftar (mis. provinsi bernomor 1..38) di bawah judul aktif terakhir
        fresh_heading = self.list_parent is not None and self.list_parent.kind == "heading" \
            and not self.list_parent.children
        if self.list_parent is None or (n == 1 and not fresh_heading):
            parent = self.last_numeric if self.last_numeric is not None else (self.top or self._ensure_b1())
            if parent.is_list:
                parent = parent.parent
            self.list_parent = parent
        node = self._new(self.list_parent, no.rstrip("."), row, "list")
        node.is_list = True
        self.list_n = n
        self.last_letter = None

    def _dotted(self, parts, no, row):
        top_no = parts[0]
        if self.top is not None and self.top.path and self.top.path != (top_no,):
            cur_top = int(self.top.path[0])
            exists = any(sec.path == (top_no,) for b1 in self.root.children for sec in b1.children)
            # salah cetak prefiks (mis. "32.1" di bawah judul "31."): nomor induk berikutnya belum
            # pernah muncul sebagai judul → anggap anak judul aktif
            if not exists and top_no.isdigit() and int(top_no) == cur_top + 1 and len(parts) >= 2:
                eff = (self.top.path[0],) + tuple(parts[1:])
                parent = self.registry.get(eff[:-1])
                if parent is not None and eff not in self.registry:
                    self.warn(f"prefiks nomor '{no}' tidak sesuai judul '{self.top.no}'; dianggap salah cetak", row)
                    node = self._new(parent, no.rstrip("."), row, "dotted")
                    node.path = eff
                    self.registry[eff] = node
                    self.last_numeric = node
                    self.last_letter = None
                    self.list_parent, self.list_n = None, 0
                    return
        if self.top is None or self.top.path != (top_no,):
            # sub-nomor sebelum/ tanpa judul induk — cari induk bagian_2 yang cocok
            found = None
            for b1 in self.root.children:
                for sec in b1.children:
                    if sec.path == (top_no,):
                        found = sec
            if found is not None and found.parent is self.cur_b1:
                self.top = found
                self.registry = {k: v for k, v in self.registry.items() if k[0] == top_no} or {(top_no,): found}
                self._reindex(found)
            else:
                # buat induk implisit
                b1 = self._ensure_b1()
                imp = Node(top_no, "", "top", row.page)
                imp.path = (top_no,)
                b1.add(imp)
                self.top = imp
                self.registry = {(top_no,): imp}
                self.warn(f"induk '{top_no}' tidak ditemukan untuk '{no}', dibuat implisit", row)
        key = tuple(parts)
        if key in self.registry:
            ex = self.registry[key]
            if _similar(ex.label, row.label) and not (row.has_values and ex.values):
                # baris judul berulang → perbarui bila kosong
                if not ex.label:
                    ex.label = row.label
                if getattr(self, "_row_currency", None):
                    ex.mata_uang = self._row_currency
                if row.has_values and not ex.values:
                    self._attach_values(ex, row)
                self.last_numeric = ex
                self.last_letter = None
                self.list_parent, self.list_n = None, 0
                return
            self.warn(f"nomor ganda '{no}'", row)
        parent = self.registry.get(key[:-1])
        # salah cetak yang menunjuk ke saudara sebelumnya (mis. "18.1.1" di bawah "18.2")
        exp = self.last_numeric
        while exp is not None and exp.path is not None and len(exp.path) > len(key) - 1:
            exp = exp.parent
        if parent is not None and exp is not None and exp.path is not None and len(exp.path) == len(key) - 1 \
                and exp is not parent and parent.parent is exp.parent and parent.values is not None \
                and exp.values is None and exp.path[:-1] == parent.path[:-1]:
            self.warn(f"nomor '{no}' tampak salah cetak; ditempatkan di bawah '{exp.no}' sesuai posisi", row)
            parent = exp
        if parent is None:
            # salah cetak nomor: tempel ke node terakhir di kedalaman induk
            depth = len(key) - 1
            cand = self.last_numeric
            while cand is not None and (cand.path is None or len(cand.path) > depth):
                cand = cand.parent
            parent = cand if cand is not None and cand.path is not None else self.top
            self.warn(f"induk '{'.'.join(key[:-1])}' tidak ada untuk '{no}'; ditempel ke '{parent.no}'", row)
        node = self._new(parent, ".".join(parts), row, "dotted")
        node.path = key
        self.registry[key] = node
        self.last_numeric = node
        self.last_letter = None
        self.list_parent, self.list_n = None, 0

    def _reindex(self, sec):
        def rec(n):
            if n.path:
                self.registry[n.path] = n
            for c in n.children:
                rec(c)
        rec(sec)

    def _marker(self, style, no, row):
        """Penanda non-desimal (a. / a) / 1) / (a) / (1)) — tingkat ditentukan urutan kemunculan
        gaya di bawah node bernomor desimal terakhir (algoritma outline bertumpuk)."""
        base = self.last_numeric or self.top or self._ensure_b1()
        if base.is_list:
            base = base.parent
        if self.mstack_base is not base:
            self.mstack, self.mstack_base = [], base
        idx = next((i for i, (st, _) in enumerate(self.mstack) if st == style), None)
        if idx is not None:
            parent = self.mstack[idx - 1][1] if idx > 0 else base
            self.mstack = self.mstack[:idx]
        else:
            parent = self.mstack[-1][1] if self.mstack else base
        clean = _marker_label(no)
        # judul huruf yang dicetak ulang di halaman lanjutan
        for ch in parent.children:
            if ch.kind == "marker" and ch.no == clean and _similar(ch.label, row.label) and not row.has_values \
                    and ch.values is None:
                self.mstack.append((style, ch))
                self.last_letter = ch
                return
        node = self._new(parent, clean, row, "marker")
        self.mstack.append((style, node))
        self.last_letter = node

    def _unnumbered(self, row):
        label = row.label
        if not row.has_values and not row.satuan:
            if not label:
                return
            ln = self.last_node
            # catatan/keterangan
            if re.match(r"^(\*+\)?|catatan|keterangan|ket\.)", label, re.I):
                (ln or self.top or self._ensure_b1()).catatan.append(label)
                return
            # lanjutan judul (teks terpotong ke baris berikut di luar tabel)
            if ln is not None and not ln.children and ln.values is None and row.free and \
                    (ln.label == "" or not re.search(r"[.:;]$", ln.label)) and ln.page == row.page:
                ln.label = join_lines([ln.label, label])
                return
            # sub-judul tanpa nomor di dalam tabel daftar (mis. kawasan "AMERIKA UTARA")
            in_list = self.list_parent is not None
            if row.model is not None and not row.free and (in_list or label.isupper()):
                base = self.list_parent if in_list else (self.last_numeric or self.top or self._ensure_b1())
                if base.kind == "heading":
                    base = base.parent
                node = self._new(base, None, row, "heading")
                self.list_parent = node
                if not in_list:
                    self.list_n = 0
                return
            parent = self.last_numeric or self.top or self._ensure_b1()
            self._new(parent, None, row, "none")
            return
        # baris bernilai tanpa nomor
        ln = self.last_node
        if ln is not None and ln.values is None and not ln.children and row.has_values and \
                (not label or not ln.label) and ln.page == row.page:
            if label and not ln.label:
                ln.label = label
            self._attach_values(ln, row)
            return
        ln = self.last_node
        if ln is not None and ln.kind not in ("b1",) and ln.values is None and not ln.is_list:
            parent = ln                                   # judul tanpa nilai → anak
        elif ln is not None and ln.parent is not None and ln.kind in ("none", "marker", "dotted", "list"):
            parent = ln.parent                            # saudara baris bernilai sebelumnya
        else:
            parent = self.last_numeric or self.top or self._ensure_b1()
        if parent.kind == "root":
            parent = self._ensure_b1()
        self._new(parent, None, row, "none")


# ----------------------------------------------------------------------------------
# Konversi node → dict keluaran
# ----------------------------------------------------------------------------------
def _norm_label(node: Node, field_name: str) -> str:
    s = collapse_letter_spacing(node.label or "")
    if field_name == "provinsi":
        s = canon_provinsi(s)
    return s


def _set_path(d, path, v):
    for k in path[:-1]:
        d = d.setdefault(k, {})
        if not isinstance(d, dict):
            return
    d[path[-1]] = v


def _leaf_field(node: Node) -> str:
    m = node.model
    cands = m.label_fields if m is not None else [node.label_field]
    if len(cands) > 1:
        lab = collapse_letter_spacing(node.label or "")
        if "provinsi" in cands and canon_provinsi(lab) in PROVINSI_KANONIK:
            return "provinsi"
        cands = [c for c in cands if c != "provinsi"] or cands
    f = cands[0] if cands else "uraian"
    if f == "provinsi" and canon_provinsi(collapse_letter_spacing(node.label or "")) not in PROVINSI_KANONIK:
        return "uraian"
    return f


def node_to_dict(node: Node, meta_page=False, child_key="sub_bagian", parent_currency=None):
    out = {"no": node.no}
    has_children = bool(node.children)
    field_name = _leaf_field(node) if (node.values is not None or node.satuan) and not has_children else "judul"
    if not has_children and node.values is None and not node.satuan:
        field_name = _leaf_field(node)
        if node.kind in ("top", "b1"):
            field_name = "judul"
    out[field_name] = _norm_label(node, field_name)
    for k, v in node.extra.items():
        out[k] = v
    cur_seen = set()
    if node.values is not None or node.satuan:
        out["satuan"] = node.satuan
        m = node.model
        if node.values is not None:
            if m is not None and len(m.value_cols) > 1:
                bes = {}
                for ci in m.value_cols:
                    raw = node.values.get(ci)
                    val, cur = parse_value(raw) if raw else (None, None)
                    if cur:
                        cur_seen.add(cur)
                    _set_path(bes, list(m.value_keys.get(ci, (f"kolom_{ci + 1}",))), val)
                out["besaran"] = bes
            else:
                raw = next(iter(node.values.values()), "")
                val, cur = parse_value(raw)
                if cur:
                    cur_seen.add(cur)
                out["besaran"] = val
        else:
            out["besaran"] = None
    mu = node.mata_uang
    if not mu and cur_seen - {"IDR"}:
        c = sorted(cur_seen - {"IDR"})[0]
        if c != parent_currency:
            mu = c
    if mu:
        out["mata_uang"] = mu
    if node.catatan:
        out["catatan"] = node.catatan
    if meta_page and node.page:
        out["_halaman"] = node.page
    if has_children:
        out[child_key] = [node_to_dict(c, meta_page, "sub_bagian", mu or parent_currency) for c in node.children]
    return out


# ----------------------------------------------------------------------------------
# Metadata dokumen
# ----------------------------------------------------------------------------------
BULAN = {"januari": 1, "februari": 2, "maret": 3, "april": 4, "mei": 5, "juni": 6, "juli": 7,
         "agustus": 8, "september": 9, "oktober": 10, "november": 11, "desember": 12}


def extract_metadata(pdf, first_lampiran_page: int, ocr=True):
    texts = []
    for p in pdf.pages[:max(1, first_lampiran_page - 1)]:
        # susun ulang teks dari kata ber-ukuran normal (stempel tanda tangan elektronik kecil
        # sering bertumpuk dan merusak urutan karakter)
        ws = p.extract_words(x_tolerance=1.8, y_tolerance=2, extra_attrs=["size"])
        if not ws:
            ow = ocr_words(p) if ocr else []
            if ow:
                texts.append("\n".join(l.text for l in build_lines(ow)))
            continue
        med = statistics.median(w["size"] for w in ws)
        keep = [Word(norm_text(w["text"]), w["x0"], w["x1"], w["top"], w["bottom"]) for w in ws if w["size"] >= 0.85 * med]
        texts.append("\n".join(l.text for l in build_lines(keep)))
    full = "\n".join(texts)
    meta = {"jenis": None, "nomor": None, "tahun_peraturan": None, "tentang": None,
            "ditetapkan": None, "menteri": None, "tahun_anggaran": None, "status_konversi": None}
    m = re.search(r"(PERATURAN|KEPUTUSAN)\s+MENTERI\s+KEUANGAN", full, re.I)
    if m:
        meta["jenis"] = f"{m.group(1).title()} Menteri Keuangan"
    m = re.search(r"NOMOR\s+([\w./-]+)\s+TAHUN\s+(\d{4})", full, re.I)
    if m:
        meta["nomor"], meta["tahun_peraturan"] = m.group(1), int(m.group(2))
    m = re.search(r"TENTANG\s*\n(.+?)\n\s*(?:DENGAN RAHMAT|MENTERI KEUANGAN REPUBLIK INDONESIA,)", full, re.S)
    if m:
        t = clean_spaces(m.group(1).replace("\n", " "))
        t = re.sub(r"^KEPUTUSAN MENTERI KEUANGAN TENTANG\s+", "", t, flags=re.I)
        meta["tentang"] = t.title() if t.isupper() else t
        meta["tentang"] = re.sub(r"\bDan\b", "dan", meta["tentang"])
    m = re.search(r"Ditetapkan di \w+\s*\n?\s*pada tanggal\s+(\d{1,2})\s+(\w+)\s+(\d{4})", full, re.I)
    if m and m.group(2).lower() in BULAN:
        meta["ditetapkan"] = f"{m.group(3)}-{BULAN[m.group(2).lower()]:02d}-{int(m.group(1)):02d}"
    # penanda tangan: baris huruf kapital pertama setelah "MENTERI KEUANGAN REPUBLIK INDONESIA," terakhir
    lines = [l.strip() for l in full.splitlines()]
    idxs = [i for i, l in enumerate(lines) if re.match(r"^MENTERI KEUANGAN REPUBLIK INDONESIA,$", l)]
    for i in reversed(idxs):
        for l in lines[i + 1:i + 10]:
            if not l or re.match(r"^(ttd\.?|Ditandatangani|TTD)", l, re.I):
                continue
            l2 = re.sub(r"\s+", " ", l)
            if re.fullmatch(r"[A-Z][A-Z .,'\-]{3,}", l2) and len(l2.split()) >= 2:
                meta["menteri"] = l2.title()
            break
        if meta["menteri"]:
            break
    ta = re.findall(r"TAHUN ANGGARAN\s+(\d{4})", full, re.I)
    if ta:
        from collections import Counter
        meta["tahun_anggaran"] = int(Counter(ta).most_common(1)[0][0])
    return meta


# ----------------------------------------------------------------------------------
# Lokasi lampiran
# ----------------------------------------------------------------------------------
def _top_lines_text(page, n=8, ocr=True):
    words = page.extract_words(x_tolerance=1.8, y_tolerance=2)
    ws = [Word(norm_text(w["text"]), w["x0"], w["x1"], w["top"], w["bottom"]) for w in words]
    if len(ws) < 5 and ocr:
        ws = ocr_words(page)
    lns = build_lines(ws)
    return [l.text.strip() for l in lns[:n]], lns


def locate_lampiran(pdf, roman="I", ocr=True):
    start = end = None
    for i, p in enumerate(pdf.pages):
        tops, _ = _top_lines_text(p, ocr=ocr)
        for t in tops:
            m = LAMPIRAN_RE.match(t)
            if m:
                r = m.group(1).upper()
                if r == roman and start is None:
                    start = i
                elif start is not None and r != roman and end is None:
                    end = i
                break
        if end is not None:
            break
    if start is None:
        raise SystemExit(f"Lampiran {roman} tidak ditemukan")
    return start, (end if end is not None else len(pdf.pages))


# ----------------------------------------------------------------------------------
# Ekstraksi utama
# ----------------------------------------------------------------------------------
def extract(pdf_path: str, roman="I", meta_page=False, ocr=True, debug=False):
    pdf = pdfplumber.open(pdf_path)
    p0, p1 = locate_lampiran(pdf, roman, ocr)
    log.info("Lampiran %s: halaman %d–%d", roman, p0 + 1, p1)
    meta = extract_metadata(pdf, p0 + 1, ocr)

    lamp_title, jenis = None, None
    builder = None
    penjelasan_lines = []
    in_penjelasan = False
    prev_model = None
    all_rows = []
    last_table_page = None
    for pi in range(p0, p1):
        pm = PageModel(pdf.pages[pi], ocr=ocr)
        lines = [l for l in pm.lines if not PAGE_NO_RE.match(l.text.strip())]
        y_start, y_end = 0, pm.height
        if pi == p0:
            # lewati blok judul lampiran sampai "YANG BERSIFAT ..." / judul standar
            txts = [l.text.strip() for l in lines]
            idx = next((k for k, t in enumerate(txts) if re.match(_cfg("POLA_AKHIR_JUDUL_LAMPIRAN"), t, re.I)), None)
            if idx is None:
                idx = next((k for k, t in enumerate(txts) if re.match(r"^TENTANG$", t, re.I)), -1) + 1
            title_parts = []
            k = idx
            while k >= 0 and k > idx - 3 and re.match(_cfg("POLA_JUDUL_LAMPIRAN"), txts[k], re.I):
                if txts[k] in title_parts or (k > 0 and re.match(r"^TENTANG$", txts[k - 1], re.I)):
                    break
                title_parts.insert(0, txts[k])
                k -= 1
            lamp_title = clean_spaces(" ".join(title_parts)) or None
            if lamp_title:
                jenis = next((v for pat, v in _cfg("JENIS_STANDAR") if re.search(pat, lamp_title, re.I)), None)
            y_start = lines[idx].bottom + 0.5 if 0 <= idx < len(lines) else 0
            builder = Builder(lamp_title or f"LAMPIRAN {roman}")
        # batas akhir tabel: "PENJELASAN"
        if in_penjelasan:
            penjelasan_lines += [l.text for l in lines]
            continue
        pj = next((l for l in lines if l.top >= y_start and any(re.fullmatch(re.escape(pj_), l.text.strip(), re.I) for pj_ in _cfg("PENANDA_AKHIR_TABEL"))), None)
        if pj is not None:
            y_end = pj.top - 0.5
            in_penjelasan = True
            penjelasan_lines += [l.text for l in lines if l.top >= pj.top]
        models = find_tables(pm, y_start, y_end)
        # segmen: [y_start → header1.top) pakai model1/prev, [header_i.bottom → header_{i+1}.top) pakai model_i
        segments = []
        if models:
            first = models[0]
            pre_model = first if prev_model is None or prev_model.signature() != first.signature() else first
            segments.append((y_start, first.header_top - 0.1, pre_model))
            for a, b in zip(models, models[1:] + [None]):
                segments.append((a.header_bottom + 0.1, (b.header_top - 0.1) if b else y_end, a))
            prev_model = models[-1]
        else:
            segments.append((y_start, y_end, prev_model))
        for (ya, yb, m) in segments:
            if yb <= ya:
                continue
            rows = assemble_rows(pm, lines, m, ya, yb)
            if rows:
                last_table_page = pm.number
            all_rows.extend(rows)
            for r in rows:
                builder.feed(r)
    if builder is None:
        raise SystemExit("Gagal membaca lampiran")

    istilah = parse_istilah(penjelasan_lines)
    b1_list = []
    top_currency = None
    for b in builder.root.children:
        d = {"no": b.no, "judul": collapse_letter_spacing(b.label)}
        if meta_page and b.page:
            d["_halaman"] = b.page
        d["bagian_2"] = [node_to_dict(c, meta_page, "sub_bagian", top_currency) for c in b.children]
        b1_list.append(d)
    lamp = {"id": roman, "judul": lamp_title, "jenis_standar": jenis,
            "status": "lengkap" if not builder.warnings else "perlu_tinjau",
            "halaman": {"mulai": p0 + 1, "selesai_tabel": last_table_page, "selesai_lampiran": p1}}
    lamp["bagian_1"] = b1_list
    if istilah:
        lamp["pengertian_istilah"] = istilah
    if builder.warnings:
        lamp["_peringatan"] = builder.warnings
    meta["status_konversi"] = "otomatis"
    result = {"dokumen": meta, "lampiran": [lamp]}
    if debug:
        result["_debug_rows"] = [dict(hal=r.page, y=round(r.top, 1), no=r.no, label=r.label, satuan=r.satuan,
                                      values=r.values, free=r.free,
                                      table=r.model.header_text if r.model else None) for r in all_rows]
    return result


def parse_istilah(lines):
    out = {}
    on = False
    for t in lines:
        t = t.strip()
        if re.match(r"^Pengertian Istilah", t, re.I):
            on = True
            continue
        if on:
            m = re.match(r"^[a-z]{1,2}\.\s*([A-Za-z]{1,6})\s*:\s*(.+)$", t)
            if m:
                out[m.group(1)] = clean_spaces(m.group(2))
            elif out and not t:
                continue
            elif out:
                break
    return out


# ----------------------------------------------------------------------------------
# Audit kualitas & perbandingan antartahun / dengan referensi
# ----------------------------------------------------------------------------------
_LABEL_KEYS = ("judul", "uraian", "provinsi", "negara", "perwakilan", "perwakilan_ri")
_SKIP_KEYS = {"no", "satuan", "besaran", "mata_uang", "catatan", "sub_bagian", "bagian_2",
              "rincian", "bagian", "_halaman", "kode"}


def _node_label(n: dict) -> str:
    for k in _LABEL_KEYS:
        if isinstance(n.get(k), str):
            return n[k]
    for k, v in n.items():
        if k not in _SKIP_KEYS and isinstance(v, str):
            return v
    return ""


def _nums(v):
    if isinstance(v, dict):
        return [y for x in v.values() for y in _nums(x)]
    if isinstance(v, list):
        return [y for x in v for y in _nums(x)]
    return [v] if isinstance(v, (int, float)) and not isinstance(v, bool) else []


def _iter_nodes(data: dict):
    """(path, node) untuk semua node lampiran; mendukung skema bagian_1/bagian_2/sub_bagian
    maupun skema lama bagian/sub_bagian/rincian."""
    def rec(n, path):
        no = n.get("no") if n.get("no") is not None else n.get("kode")
        p = path + (str(no),)
        yield p, n
        for ck in ("bagian_2", "sub_bagian", "rincian", "bagian"):
            if isinstance(n.get(ck), list):
                for c in n[ck]:
                    yield from rec(c, p)
    for lamp in data.get("lampiran", []):
        for ck in ("bagian_1", "bagian"):
            for n in lamp.get(ck, []) or []:
                yield from rec(n, ())


def audit(data: dict) -> dict:
    """Ringkasan & kejanggalan hasil ekstraksi."""
    from collections import Counter
    issues, n_leaf, n_group = [], 0, 0
    sections = []
    for path, n in _iter_nodes(data):
        lab = _node_label(n)
        where = "/".join(x for x in path if x != "None") or "-"
        if len(path) == 2:
            sections.append((n.get("no"), lab))
        if "besaran" in n:
            n_leaf += 1
            if not lab:
                issues.append(("label kosong", where, ""))
            if not n.get("satuan"):
                issues.append(("satuan kosong", where, lab[:60]))
            b = n["besaran"]
            if b is None or (isinstance(b, dict) and None in _flat_vals(b)):
                issues.append(("besaran kosong", where, lab[:60]))
            elif isinstance(b, str) or (isinstance(b, dict) and any(isinstance(x, str) for x in _flat_vals(b))):
                issues.append(("besaran teks", where, f"{lab[:40]} → {str(b)[:40]}"))
        elif any(n.get(k) for k in ("sub_bagian", "bagian_2", "rincian")):
            n_group += 1
            if not lab and len(path) > 1:
                issues.append(("judul kosong", where, ""))
        elif len(path) > 1:
            issues.append(("node tanpa nilai & tanpa anak", where, lab[:60]))
    warns = [w for lamp in data.get("lampiran", []) for w in lamp.get("_peringatan", [])]
    return {"jumlah_daun": n_leaf, "jumlah_kelompok": n_group, "jumlah_seksi": len(sections),
            "seksi": sections, "kejanggalan": issues,
            "rekap_kejanggalan": dict(Counter(i[0] for i in issues)), "peringatan": warns}


def _flat_vals(d):
    if isinstance(d, dict):
        return [y for x in d.values() for y in _flat_vals(x)]
    return [d]


def _norm_key(s: str) -> str:
    s = (s or "").upper()
    for a, b in _cfg("SINONIM_JUDUL").items():
        s = s.replace(a.upper(), b.upper())
    return re.sub(r"[^A-Z0-9]", "", s)


def compare(new: dict, old: dict) -> dict:
    """Bandingkan dua JSON SBM (mis. tahun ini vs tahun lalu, atau hasil vs referensi).
    Seksi dicocokkan berdasarkan judul; baris daun berdasarkan urutan label (difflib)."""
    import difflib

    def sections(d):
        out = {}
        for path, n in _iter_nodes(d):
            if len(path) == 2:
                leaves = [(_norm_key(_node_label(x))[:30], tuple(sorted(_nums(x.get("besaran")))),
                           _node_label(x), x.get("besaran"), x.get("no"))
                          for p, x in _iter_nodes_sub(n) if "besaran" in x]
                out[_norm_key(_node_label(n))[:60]] = (n.get("no"), _node_label(n), leaves)
        return out
    A, B = sections(new), sections(old)
    keys_a, keys_b = list(A), list(B)
    match = {}
    for ka in keys_a:
        best = difflib.get_close_matches(ka, [k for k in keys_b if k not in match.values()], n=1,
                                         cutoff=_cfg("AMBANG_KEMIRIPAN_SEKSI"))
        if best:
            match[ka] = best[0]
    rep = {"seksi_baru": [A[k][1] for k in keys_a if k not in match],
           "seksi_hilang": [B[k][1] for k in keys_b if k not in match.values()],
           "per_seksi": []}
    tot_same_label = tot_same_val = tot = 0
    for ka, kb in match.items():
        la, lb = A[ka][2], B[kb][2]
        sm = difflib.SequenceMatcher(None, [x[0] for x in la], [x[0] for x in lb], autojunk=False)
        same_lab = same_val = 0
        changed = []
        for blk in sm.get_matching_blocks():
            for k in range(blk.size):
                same_lab += 1
                xa, xb = la[blk.a + k], lb[blk.b + k]
                if xa[1] == xb[1]:
                    same_val += 1
                else:
                    changed.append({"no": xa[4], "uraian": xa[2], "lama": xb[3], "baru": xa[3]})
        matched_a = {blk.a + k for blk in sm.get_matching_blocks() for k in range(blk.size)}
        matched_b = {blk.b + k for blk in sm.get_matching_blocks() for k in range(blk.size)}
        added = [{"no": x[4], "uraian": x[2], "besaran": x[3]} for i, x in enumerate(la) if i not in matched_a]
        removed = [{"no": x[4], "uraian": x[2], "besaran": x[3]} for i, x in enumerate(lb) if i not in matched_b]
        tot += len(la)
        tot_same_label += same_lab
        tot_same_val += same_val
        rep["per_seksi"].append({"no": A[ka][0], "judul": A[ka][1][:70], "baris_baru": len(la),
                                 "baris_lama": len(lb), "label_cocok": same_lab, "nilai_sama": same_val,
                                 "nilai_berubah": changed, "baris_ditambah": added, "baris_dihapus": removed})
    rep["ringkasan"] = {"daun_baru": tot, "label_cocok": tot_same_label, "nilai_sama": tot_same_val}
    return rep


def _iter_nodes_sub(n):
    yield (), n
    for ck in ("sub_bagian", "rincian", "bagian_2"):
        if isinstance(n.get(ck), list):
            for c in n[ck]:
                yield from _iter_nodes_sub(c)


def print_audit(rep: dict, name: str, out=sys.stderr):
    p = lambda *a: print(*a, file=out)
    p(f"\n=== AUDIT: {name}")
    p(f"  seksi: {rep['jumlah_seksi']} | kelompok: {rep['jumlah_kelompok']} | baris bernilai: {rep['jumlah_daun']}")
    p(f"  kejanggalan: {rep['rekap_kejanggalan'] or 'tidak ada'}")
    for k, w, t in rep["kejanggalan"][:25]:
        p(f"    - [{k}] {w} {t}")
    if len(rep["kejanggalan"]) > 25:
        p(f"    ... (+{len(rep['kejanggalan']) - 25})")
    for w in rep["peringatan"]:
        p(f"  ! hal. {w['halaman']}: {w['pesan']}")


def print_compare(rep: dict, out=sys.stderr, detail=3):
    p = lambda *a: print(*a, file=out)
    r = rep["ringkasan"]
    p("\n=== PERBANDINGAN")
    p(f"  baris bernilai: {r['daun_baru']} | label cocok: {r['label_cocok']} | nilai tidak berubah: {r['nilai_sama']}")
    for t in rep["seksi_baru"]:
        p(f"  + seksi baru   : {t[:90]}")
    for t in rep["seksi_hilang"]:
        p(f"  - seksi hilang : {t[:90]}")
    for s_ in rep["per_seksi"]:
        flag = "" if s_["baris_baru"] == s_["baris_lama"] else "  <-- jumlah baris berubah"
        p(f"  [{s_['no']}] {s_['judul'][:60]:60s} baru={s_['baris_baru']:4d} lama={s_['baris_lama']:4d} "
          f"nilai_sama={s_['nilai_sama']:4d} berubah={len(s_['nilai_berubah']):3d} "
          f"+{len(s_['baris_ditambah'])}/-{len(s_['baris_dihapus'])}{flag}")
        for c in s_["baris_ditambah"][:detail]:
            p(f"        + {str(c['no'] or '')[:10]:10s} {c['uraian'][:45]:45s} {_short(c['besaran'])}")
        for c in s_["baris_dihapus"][:detail]:
            p(f"        - {str(c['no'] or '')[:10]:10s} {c['uraian'][:45]:45s} {_short(c['besaran'])}")
        for c in s_["nilai_berubah"][:detail]:
            p(f"        ~ {str(c['no'] or '')[:10]:10s} {c['uraian'][:45]:45s} {_short(c['lama'])} → {_short(c['baru'])}")
        if len(s_["nilai_berubah"]) > detail:
            p(f"        ... (+{len(s_['nilai_berubah']) - detail} perubahan; lihat --simpan-banding)")


def _short(v, n=40):
    t = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
    return t if len(t) <= n else t[:n - 3] + "..."


# ----------------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------------
def _collect_inputs(paths):
    import glob
    import os
    out = []
    for p in paths:
        if os.path.isdir(p):
            out += sorted(glob.glob(os.path.join(p, "*.pdf")) + glob.glob(os.path.join(p, "*.PDF")))
        else:
            out += sorted(glob.glob(p)) or [p]
    return out


def _auto_name(res: dict, pdf_path: str, roman: str) -> str:
    import os
    ta = res.get("dokumen", {}).get("tahun_anggaran")
    base = f"sbm_{ta}" if ta else os.path.splitext(os.path.basename(pdf_path))[0]
    return f"{base}_lampiran_{roman}.json"


def main(argv=None):
    import os
    ap = argparse.ArgumentParser(
        description="Ekstraktor Lampiran SBM (PDF) → JSON hierarkis (satu berkas, multi-tahun)",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("pdf", nargs="*", help="berkas PDF, pola glob, atau folder")
    ap.add_argument("-o", "--output", help="berkas JSON keluaran (hanya untuk 1 input; '-' = stdout)")
    ap.add_argument("--outdir", default=".", help="folder keluaran untuk nama otomatis (default: .)")
    ap.add_argument("--lampiran", default="I", help="nomor romawi lampiran (default: I)")
    ap.add_argument("--meta-halaman", action="store_true", help="sertakan nomor halaman sumber (_halaman)")
    ap.add_argument("--tanpa-ocr", action="store_true", help="matikan fallback OCR")
    ap.add_argument("--debug", action="store_true", help="sertakan baris mentah (_debug_rows)")
    ap.add_argument("--audit", action="store_true", help="cetak laporan kualitas hasil")
    ap.add_argument("--bandingkan", metavar="JSON", help="bandingkan hasil dengan JSON lain (tahun lalu/referensi)")
    ap.add_argument("--cek", metavar="JSON", help="audit JSON yang sudah ada tanpa ekstraksi")
    ap.add_argument("--simpan-banding", metavar="JSON",
                    help="simpan laporan perbandingan lengkap (semua nilai berubah/baris tambah/hapus)")
    ap.add_argument("--konfig", metavar="JSON", help="timpa KONFIGURASI dari berkas JSON (tanpa mengubah kode)")
    ap.add_argument("--tampilkan-konfig", action="store_true", help="cetak KONFIGURASI aktif lalu keluar")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO if a.verbose else logging.WARNING, format="%(levelname)s %(message)s")
    terapkan_konfigurasi(a.konfig)
    if a.tampilkan_konfig:
        print(json.dumps(KONFIGURASI, ensure_ascii=False, indent=2))
        return 0
    roman = a.lampiran.upper()
    old = json.load(open(a.bandingkan, encoding="utf-8")) if a.bandingkan else None

    def _do_compare(new_data, out):
        rep_c = compare(new_data, old)
        print_compare(rep_c, out=out)
        if a.simpan_banding:
            with open(a.simpan_banding, "w", encoding="utf-8") as f:
                json.dump(rep_c, f, ensure_ascii=False, indent=2)
            print(f"laporan perbandingan → {a.simpan_banding}", file=out)

    if a.cek:
        data = json.load(open(a.cek, encoding="utf-8"))
        print_audit(audit(data), a.cek, out=sys.stdout)
        if old is not None:
            _do_compare(data, sys.stdout)
        return 0
    inputs = _collect_inputs(a.pdf)
    if not inputs:
        ap.error("berikan minimal satu PDF (atau --cek JSON)")
    if a.output and len(inputs) > 1:
        ap.error("-o hanya untuk satu input; gunakan --outdir untuk banyak berkas")
    os.makedirs(a.outdir, exist_ok=True)
    rc = 0
    for pdf_path in inputs:
        try:
            res = extract(pdf_path, roman, a.meta_halaman, not a.tanpa_ocr, a.debug)
        except SystemExit as e:
            print(f"GAGAL {pdf_path}: {e}", file=sys.stderr)
            rc = 1
            continue
        except Exception as e:  # lanjutkan ke berkas berikutnya pada mode batch
            log.exception("gagal memproses %s", pdf_path)
            print(f"GAGAL {pdf_path}: {e}", file=sys.stderr)
            rc = 1
            continue
        js = json.dumps(res, ensure_ascii=False, indent=2)
        if a.output == "-":
            print(js)
            dest = "stdout"
        else:
            dest = a.output or os.path.join(a.outdir, _auto_name(res, pdf_path, roman))
            with open(dest, "w", encoding="utf-8") as f:
                f.write(js)
        rep = audit(res)
        L = res["lampiran"][0]
        print(f"OK  {pdf_path} → {dest} | TA {res['dokumen'].get('tahun_anggaran')} | "
              f"{rep['jumlah_seksi']} seksi, {rep['jumlah_daun']} baris bernilai | status: {L['status']}",
              file=sys.stderr)
        if a.audit:
            print_audit(rep, pdf_path)
        if old is not None:
            _do_compare(res, sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(main())
