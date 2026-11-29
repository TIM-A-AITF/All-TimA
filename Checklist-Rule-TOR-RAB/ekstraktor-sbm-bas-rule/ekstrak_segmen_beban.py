#!/usr/bin/env python3
"""
Ekstraktor "PENJELASAN URAIAN SEGMEN AKUN BEBAN" dari PDF
KEP-331/PB/2021 (Kodefikasi Segmen Akun pada Bagan Akun Standar).

Output JSON mengikuti format contoh (regulation / scope / segments[].rows[]):
    kode_akun, uraian_akun, penjelasan, [wrapped_lines], level,
    parent_kode, source_line, printed_page, physical_page

Pemakaian:
    python3 ekstrak_segmen_beban.py KODE_AKUN.pdf -o segmen_beban.json
    python3 ekstrak_segmen_beban.py KODE_AKUN.pdf -o out.json --report laporan.json
    python3 ekstrak_segmen_beban.py KODE_AKUN.pdf --fix-ocr      # koreksi OCR ringan
    python3 ekstrak_segmen_beban.py KODE_AKUN.pdf --section BELANJA   # segmen lain

Kebutuhan: poppler-utils (perintah `pdftotext`). Tanpa dependensi Python lain.

Catatan:
- `source_line` = nomor baris (1-based) pada keluaran `pdftotext -layout` seluruh
  dokumen. Opsi --dump-text menyimpan teks itu supaya nomor baris bisa dicek.
- `physical_page` = nomor halaman PDF; `printed_page` = nomor halaman tercetak
  (mis. "-127-" di atas halaman), dibaca per halaman lalu diseragamkan dengan
  selisih (offset) yang paling sering muncul, sehingga nomor yang salah OCR
  tidak merusak hasil (selisihnya dicatat di laporan --report).
- Baris dikaitkan ke halaman tempat kode akunnya muncul; penjelasan yang
  menyeberang halaman tetap ikut baris awalnya.
"""
from __future__ import annotations

import argparse
import collections
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

REGULATION = {
    "number": "KEP-331/PB/2021",
    "title": "Kodefikasi Segmen Akun pada Bagan Akun Standar",
}

# --- pola baris ---------------------------------------------------------------
RE_SECTION = re.compile(r"^\s*PENJELASAN\s+URAIAN\s+SEGMEN\s*AKUN\s+(.+?)\s*$")
RE_LAMPIRAN = re.compile(r"^\s{10,}LAMPIRAN\s+([IVX]+)\s*$")
# baris kode: kode 1-6 digit di kolom kiri (indentasi <= 3), opsional diikuti uraian
RE_CODE = re.compile(r"^(?P<ind>\s{0,3})(?P<kode>\d{1,6})(?:\s+(?P<ur>\S.*?))?\s*$")
# nomor halaman tercetak: "-127-", "129-", "- 130 -" (baris tengah, sangat menjorok)
RE_FOOTER = re.compile(r"^\s{15,}-?\s*(\d{1,3})\s*-?\s*$")
# header tabel yang berulang tiap halaman: "AKUN   PENJELASAN" (termasuk salah OCR)
RE_HEADER = re.compile(r"^\s*akun(\s+pen\S*)?\s*$", re.I)
RE_HEADER2 = re.compile(r"^\s*PEN[JI]\S{0,2}LAS\S{0,3}\s*$", re.I)   # "PENJELASAN" sendirian
# blok tanda tangan di akhir lampiran -> segmen selesai
RE_SIGNATURE = re.compile(r"DIRE\S*\s*\S*ENDERAL|DIREKTUR\s+JENDERAL", re.I)
# baris diawali sampah OCR di kolom kode (kode akun kemungkinan hilang): "^    PO Rate ..."
RE_JUNK_CODE = re.compile(r"^\s{0,12}[\^~`'|*]+\s{2,}(?=\S)")
# uraian yang berakhir dengan kata sambung / koma -> pasti berlanjut ke baris berikut
RE_DANGLING = re.compile(r"(,|\b(dan|atau|untuk|pada|dalam|kepada|yang|di|dari|ke|bagi|serta|"
                         r"atas|dengan|Usia|-|/|&))\s*$", re.I)
# kata pembuka penjelasan (termasuk varian salah OCR "Di^nakan", "Digun^an", ...)
RE_PJ_START = re.compile(
    r"^(?:Di\S{0,4}n\S{0,2}kan\b|Digun\S*|Merupakan\b|Transaksi\b|Pengeluaran|Alokasi\b|"
    r"Penggunaan\b|Mencatat\b|Untuk\s+mencatat|Akun\s+(?:ini|Set|beban)\b|Revenue\s+pada\b|"
    r"\S+\s+untuk\s+mencatat\b)",          # mis. "SoduSr^ untuk mencatat" (kata pertama rusak OCR)
    re.I,
)
# sampah OCR di ujung baris: "BLU            '" / "BLU     ^"
RE_TRAIL_JUNK = re.compile(r"\s{3,}[\'\^`~|]+\s*$")

LONG_LINE = 66        # baris uraian sepanjang ini dianggap "penuh" -> mungkin berlanjut
MAX_UR_CONT = 3       # maksimum baris lanjutan uraian
NOISE_INDENT = 25     # baris dengan indentasi sebesar ini (tanda tangan, cap) diabaikan

# koreksi OCR ringan (hanya jika --fix-ocr)
OCR_FIXES = [
    (r"\bDi\S{0,2}\^\S{0,2}nakan\b|\bDigun\^an\b|\bDigunakgin\b", "Digunakan"),
    (r"\bKeija", "Kerja"), (r"\bkeija", "kerja"), (r"\bKaiya\b", "Kerja"),
    (r"\bdipekeijakan\b", "dipekerjakan"), (r"\bDipekeijakan\b", "Dipekerjakan"),
    (r"\bSaijana\b", "Sarjana"), (r"\bPeijalanan\b", "Perjalanan"),
    (r"\bpeijalanan\b", "perjalanan"), (r"\bTuniangan\b", "Tunjangan"),
    (r"\bPoIri\b", "Polri"), (r"\bPOLRl\b", "POLRI"), (r"\bsekoIah\b", "sekolah"),
    (r"\bPEGAWAl\b", "PEGAWAI"), (r"\bmencatatpengakuan\b", "mencatat pengakuan"),
]


def norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def join_lines(lines: list[str]) -> str:
    """Gabung baris; rapatkan spasi rata-kanan-kiri; tanda hubung di akhir baris
    (mis. 'Pulau-' + 'Pulau') disambung tanpa spasi."""
    out = ""
    for ln in lines:
        ln = norm_ws(ln)
        if not ln:
            continue
        if not out:
            out = ln
        elif out.endswith("-") and not out.endswith(" -"):
            out += ln
        else:
            out += " " + ln
    return out


def fix_ocr(s: str) -> str:
    for pat, rep in OCR_FIXES:
        s = re.sub(pat, rep, s)
    return s


def pdf_to_text(pdf: Path) -> str:
    if not shutil.which("pdftotext"):
        sys.exit("pdftotext tidak ditemukan. Pasang poppler-utils (apt install poppler-utils).")
    res = subprocess.run(["pdftotext", "-layout", str(pdf), "-"],
                         capture_output=True, check=True)
    return res.stdout.decode("utf-8", errors="replace")


def locate_section(lines: list[str], key: str):
    """Kembalikan (idx_judul, idx_akhir_eksklusif, judul, lampiran)."""
    start = title = None
    lampiran = None
    for i, ln in enumerate(lines):
        clean = ln.replace("\f", "")
        m_l = RE_LAMPIRAN.match(clean)
        if m_l and start is None:
            lampiran = m_l.group(1)
        m = RE_SECTION.match(clean)
        if not m:
            continue
        if start is None and norm_ws(m.group(1)).upper() == key.upper():
            start, title = i, norm_ws(clean)
        elif start is not None:
            return start, i, title, lampiran
        if start is not None and m_l:
            return start, i, title, lampiran
    if start is None:
        sys.exit(f"Segmen 'PENJELASAN URAIAN SEGMEN AKUN {key}' tidak ditemukan.")
    # akhir = LAMPIRAN berikutnya atau akhir dokumen
    for j in range(start + 1, len(lines)):
        if RE_LAMPIRAN.match(lines[j].replace("\f", "")):
            return start, j, title, lampiran
    return start, len(lines), title, lampiran


def page_maps(lines: list[str]):
    """line_idx -> physical_page; physical_page -> nomor tercetak (dari kaki halaman)."""
    line_page, printed, pno = [], {}, 1
    for ln in lines:
        pno += ln.count("\f")
        line_page.append(pno)
        m = RE_FOOTER.match(ln.replace("\f", ""))
        if m:
            printed[pno] = int(m.group(1))   # yang terakhir di halaman dipakai
    return line_page, printed


def split_block(head: str | None, head_len: int, body: list[tuple[int, str]], level: int):
    """Pisahkan baris lanjutan menjadi (uraian_tambahan, penjelasan).

    head     : uraian pada baris kode (None jika baris kode hanya berisi kode)
    head_len : panjang baris kode (layout) -> indikator uraian 'penuh' / terbungkus
    body     : [(idx, teks_raw)] baris-baris menjorok sesudah baris kode
    level    : panjang kode; akun induk (level < 6) praktis tidak berpenjelasan
    """
    ur, i = [], 0
    if head is None and body and indent_of(body[0][1]) < NOISE_INDENT:
        ur.append(body[0][1].strip()); head_len = len(body[0][1]); i = 1   # kode sendirian
    prev_txt = head or (ur[0] if ur else "")
    prev_len = head_len
    while i < len(body) and len(ur) < MAX_UR_CONT + (head is None):
        raw = body[i][1]; txt = raw.strip()
        if RE_PJ_START.match(txt) or txt.endswith(".") or indent_of(raw) >= NOISE_INDENT:
            break
        dangling = bool(RE_DANGLING.search(prev_txt))
        if prev_len < LONG_LINE and not dangling:
            break
        nxt = [b[1].strip() for b in body[i + 1:i + 1 + MAX_UR_CONT]]
        starter_ahead = any(RE_PJ_START.match(t) for t in nxt)
        if level >= 6 and len(raw) >= 72 and not starter_ahead and not dangling:
            break                                   # baris selebar paragraf -> awal penjelasan
        ur.append(txt); prev_txt = txt; prev_len = len(raw); i += 1
    return ur, [b[1].strip() for b in body[i:]]


def indent_of(raw: str) -> int:
    return len(raw) - len(raw.lstrip())


def looks_like_text(txt: str) -> bool:
    words = re.findall(r"[A-Za-z]{2,}", txt)
    letters = sum(c.isalpha() for c in txt)
    return len(words) >= 2 and letters >= 0.6 * len(txt.replace(" ", ""))


def extract(text: str, key: str, do_fix: bool):
    lines = text.split("\n")   # \f tetap menempel di awal baris pertama halaman
    line_page, printed_raw = page_maps(lines)
    s, e, title, lampiran = locate_section(lines, key)

    # offset printed = physical - offset; pakai modus agar footer salah-OCR tidak merusak
    pages = sorted({line_page[i] for i in range(s, e)})
    offs = collections.Counter(p - printed_raw[p] for p in pages if p in printed_raw)
    offset = offs.most_common(1)[0][0] if offs else None
    printed = {}
    report = {"ignored_lines": [], "stray_left_lines": [], "duplicates": [],
              "orphans": [], "footer_mismatch": [], "uraian_wrapped": [],
              "possible_missing_code": [], "far_indented_attached": [],
              "centered_code_fixed": [], "empty_uraian": []}
    for p in pages:
        exp = p - offset if offset is not None else None
        got = printed_raw.get(p)
        if got is not None and exp is not None and got != exp:
            report["footer_mismatch"].append({"physical_page": p, "footer": got, "used": exp})
        printed[p] = exp if exp is not None else got

    # 1) kumpulkan blok: baris kode + baris-baris menjorok sesudahnya
    blocks, cur, gap = [], None, False
    for i in range(s + 1, e):
        raw = RE_TRAIL_JUNK.sub("", lines[i].replace("\f", "")).rstrip()
        if not raw.strip():
            gap = True
            continue
        if RE_FOOTER.match(raw) or RE_HEADER.match(raw) or RE_HEADER2.match(raw):
            continue
        if RE_SIGNATURE.search(raw):
            report["ignored_lines"] += [{"source_line": j + 1, "text": lines[j].strip()}
                                        for j in range(i, e) if lines[j].strip()]
            break
        if RE_JUNK_CODE.match(raw):
            report["possible_missing_code"].append({"source_line": i + 1, "text": raw.strip(),
                                                    "attached_to": cur["kode"] if cur else None})
            raw = RE_JUNK_CODE.sub(" " * 9, raw)
        m = RE_CODE.match(raw)
        if m:
            cur = {"idx": i, "kode": m.group("kode"), "head": m.group("ur"),
                   "head_len": len(raw), "body": [], "gaps": set()}
            blocks.append(cur)
            gap = False
            continue
        indent, txt = indent_of(raw), raw.strip()
        alnum = sum(c.isalnum() for c in txt)
        junk = (alnum < 2 or ("^" in txt and not looks_like_text(txt))
                or (indent >= NOISE_INDENT and not looks_like_text(txt)))
        if cur is None or junk:
            report["ignored_lines"].append({"source_line": i + 1, "text": txt})
            continue
        if indent >= NOISE_INDENT:
            report["far_indented_attached"].append({"source_line": i + 1, "text": txt,
                                                    "attached_to": cur["kode"]})
        elif indent < 5:
            report["stray_left_lines"].append({"source_line": i + 1, "text": txt,
                                               "attached_to": cur["kode"]})
        if gap:
            cur["gaps"].add(len(cur["body"]))   # ada baris kosong sebelum baris ini
        gap = False
        cur["body"].append((i, raw))

    # kode yang tercetak di tengah sel (uraian di atas & di bawah baris kode), mis. 6541:
    # baris uraian bagian atas ikut terbaca sebagai ekor blok sebelumnya -> pindahkan
    for prev, bl in zip(blocks, blocks[1:]):
        if not (bl["head"] is None and bl["body"] and prev["body"] and prev["head"]
                and indent_of(bl["body"][0][1]) < NOISE_INDENT):
            continue
        cut = max(prev["gaps"]) if prev["gaps"] else None
        if len(prev["kode"]) < 6:
            ur_more, pj = split_block(prev["head"], prev["head_len"], prev["body"], len(prev["kode"]))
            cut = len(ur_more) if pj else None
        if cut is None or cut == 0 and len(prev["kode"]) >= 6:
            continue
        moved = prev["body"][cut:]
        before = prev["body"][cut - 1][1].strip() if cut > 0 else prev["head"]
        ok = (0 < len(moved) <= 2 and not RE_PJ_START.match(moved[0][1].strip())
              and not moved[-1][1].strip().endswith(".")
              and (len(prev["kode"]) < 6 or before.endswith(".")))
        if ok:
            prev["body"] = prev["body"][:cut]
            bl["head"] = " ".join(x[1].strip() for x in moved)
            bl["head_len"] = max(len(x[1]) for x in moved)
            report["centered_code_fixed"].append({"kode_akun": bl["kode"],
                                                  "source_line": bl["idx"] + 1,
                                                  "moved_from": prev["kode"]})

    # 2) ubah blok menjadi baris JSON
    rows, seen = [], {}
    for bl in blocks:
        kode, i = bl["kode"], bl["idx"]
        ur_more, pj_lines = split_block(bl["head"], bl["head_len"], bl["body"], len(kode))
        ur_lines = ([bl["head"]] if bl["head"] else []) + ur_more
        ur, pj = join_lines(ur_lines), join_lines(pj_lines)
        if do_fix:
            ur, pj = fix_ocr(ur), fix_ocr(pj)
        parent = next((kode[:k] for k in range(len(kode) - 1, 0, -1) if kode[:k] in seen), None)
        if parent is None and len(kode) > 1:
            report["orphans"].append({"kode_akun": kode, "source_line": i + 1})
        if kode in seen:
            report["duplicates"].append({"kode_akun": kode, "source_line": i + 1,
                                         "first_source_line": seen[kode]})
        seen.setdefault(kode, i + 1)
        wrapped = max(len(ur_lines) - 1, 0) + max(len(pj_lines) - 1, 0)
        row = {"kode_akun": kode, "uraian_akun": ur, "penjelasan": pj}
        if wrapped:
            row["wrapped_lines"] = wrapped
        pg = line_page[i]
        row.update({"level": len(kode), "parent_kode": parent, "source_line": i + 1,
                    "printed_page": printed.get(pg), "physical_page": pg})
        if len(ur_lines) > 1:
            report["uraian_wrapped"].append({"kode_akun": kode, "uraian_akun": ur,
                                             "source_line": i + 1})
        if not ur:
            report["empty_uraian"].append({"kode_akun": kode, "source_line": i + 1})
        rows.append(row)

    used = sorted({r["physical_page"] for r in rows}) or pages
    pages = used
    scope = {
        "lampiran": lampiran,
        "lampiran_title": title.title() if title else None,
        "segment": title,
        "page_basis": (f"PDF page numbers; printed page read from the printed page number "
                       f"(physical = printed + {offset})" if offset is not None
                       else "PDF page numbers"),
        "printed_pages": f"{printed[pages[0]]}-{printed[pages[-1]]}",
        "physical_pages_equivalent": f"{pages[0]}-{pages[-1]}",
        "source_lines": [s + 1, e],
        "source_text": "pdftotext -layout (poppler), whole document",
        "ocr_fixes_applied": do_fix,
        "note": ("Rows are assigned by the source line where their account code starts; "
                 "an explanation that spills across a page boundary stays with its "
                 "starting page."),
    }
    doc = {"regulation": REGULATION, "scope": scope,
           "segments": [{"title": title, "row_count": len(rows), "rows": rows}]}
    report["summary"] = {
        "rows": len(rows),
        "with_penjelasan": sum(1 for r in rows if r["penjelasan"]),
        "by_level": dict(sorted(collections.Counter(r["level"] for r in rows).items())),
        "duplicates": len(report["duplicates"]), "orphans": len(report["orphans"]),
    }
    return doc, report


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pdf", type=Path)
    ap.add_argument("-o", "--output", type=Path, default=Path("segmen_akun_beban.json"))
    ap.add_argument("--section", default="BEBAN",
                    help="nama segmen setelah 'PENJELASAN URAIAN SEGMEN AKUN' (default: BEBAN)")
    ap.add_argument("--fix-ocr", action="store_true", help="terapkan koreksi OCR ringan")
    ap.add_argument("--report", type=Path, help="simpan laporan diagnostik (JSON)")
    ap.add_argument("--dump-text", type=Path, help="simpan teks pdftotext (rujukan source_line)")
    a = ap.parse_args()

    text = pdf_to_text(a.pdf)
    if a.dump_text:
        a.dump_text.write_text(text, encoding="utf-8")
    doc, rep = extract(text, a.section, a.fix_ocr)
    a.output.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    if a.report:
        a.report.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    sm = rep["summary"]
    print(f"[OK] {doc['segments'][0]['title']}: {sm['rows']} baris "
          f"({sm['with_penjelasan']} berpenjelasan), level {sm['by_level']}")
    print(f"     halaman fisik {doc['scope']['physical_pages_equivalent']}, "
          f"tercetak {doc['scope']['printed_pages']} -> {a.output}")
    if sm["duplicates"] or sm["orphans"]:
        print(f"     perhatian: {sm['duplicates']} kode ganda, {sm['orphans']} tanpa induk"
              + (" (lihat --report)" if not a.report else f" (lihat {a.report})"))


if __name__ == "__main__":
    main()
