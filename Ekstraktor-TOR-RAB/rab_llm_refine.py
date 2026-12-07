#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
rab_llm_refine.py — Fallback LLM untuk MENYEMPURNAKAN JSON hasil rab_parser.py (tahap sesudah parser).

Prinsip (sejalan dengan parser): angka dokumen TIDAK PERNAH diubah oleh LLM.
  1. Deteksi deterministik: hanya node/item yang mencurigakan yang dikirim ke LLM (hemat token,
     dokumen bersih tidak menyentuh LLM sama sekali).
  2. LLM hanya boleh mengembalikan PATCH untuk field teks:
       item : uraian, rincian_perhitungan, satuan
       node : uraian
  3. Setiap patch divalidasi; yang gagal DITOLAK (dicatat), bukan dipakai:
       - field angka (volume, harga_satuan, jumlah, jumlah_tercantum, kode) tidak boleh disentuh
       - konservasi token item: token uraian+rincian sesudah == sebelum (boleh dipindah, boleh tambah 'x'),
         jadi LLM tidak bisa mengarang kata/angka baru
       - hasil kali faktor rincian baru harus = volume; satuan harus token yang memang ada di baris itu
       - uraian node hanya boleh MEMBUANG kata (label kolom 'VOLUME SBU'), tidak menambah
  4. Jejak audit: setiap patch yang diterima/ditolak masuk ke 'koreksi_llm' di JSON keluaran.

Penyedia LLM: endpoint kompatibel OpenAI (/v1/chat/completions). Default = server vLLM Komdigi
  https://nugs3belas.aitalent.web.id/v1, model qwen3-8b (konteks 16384). Bisa diganti lewat
  LLM_BASE_URL, LLM_MODEL, LLM_API_KEY (opsional).
  Untuk Qwen3-4B: thinking dimatikan, keluaran dikunci JSON Schema (structured outputs vLLM),
  kandidat dikirim per 8 agar muat di konteks.

Pemakaian:
  python rab_llm_refine.py rab.json -o rab_refined.json
  python rab_llm_refine.py rab.json --dry-run          # lihat kandidat + prompt, tanpa memanggil LLM
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from collections import Counter
from typing import Any, Optional

ITEM_TEXT_FIELDS = {"uraian", "rincian_perhitungan", "satuan"}
NODE_TEXT_FIELDS = {"uraian"}
HDR_WORDS = {"VOLUME", "VOL", "VOL.", "SBU", "SBM", "SBK", "HARGA", "SATUAN", "JUMLAH", "TOTAL"}

_PAIR_TAIL_RE = re.compile(r"(?:(?:\s[xX×])?\s\d+(?:[.,]\d+)?\s[A-Za-z]{1,10}\.?){1,4}(?:\s[xX×])?$")
_ADJ_PAIRS_RE = re.compile(r"\d+(?:[.,]\d+)?\s+[A-Za-z]+\.?\s+\d")          # '1 ORG 5 BLN' tanpa 'x'
_FACTOR_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:x\s*)?([A-Za-z][A-Za-z0-9²]*)\.?", re.I)


def _num(s: str) -> Optional[float]:
    s = s.strip()
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", s):
        s = s.replace(".", "")
    s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _product(rinc: Optional[str]) -> Optional[float]:
    fac = _FACTOR_RE.findall(rinc or "")
    if not fac:
        return None
    p = 1.0
    for a, _ in fac:
        v = _num(a)
        if v is None:
            return None
        p *= v
    return p


def _toks(*texts) -> Counter:
    out = Counter()
    for t in texts:
        for w in (t or "").split():
            if w.lower() not in ("x", "×", "="):
                out[w.upper()] += 1
    return out


# --------------------------------------------------------------------------------------
# 1. Deteksi kandidat
# --------------------------------------------------------------------------------------

def _walk(nodes: list, base: str):
    for i, n in enumerate(nodes or []):
        p = f"{base}/{i}"
        yield p, n
        yield from _walk(n.get("children"), p + "/children")


def find_suspects(doc: dict) -> list[dict]:
    """Daftar kandidat {path, jenis, data, alasan}. Murni aturan, tanpa LLM."""
    out = []
    for p, n in _walk(doc.get("struktur"), "struktur"):
        u = n.get("uraian") or ""
        last = u.split()[-1].upper() if u.split() else ""
        if last in HDR_WORDS:
            out.append({"path": p, "jenis": "node", "alasan": "uraian node diakhiri label kolom",
                        "data": {k: n.get(k) for k in ("tipe", "kode", "uraian", "jumlah_tercantum")}})
        for j, it in enumerate(n.get("items") or []):
            reasons = []
            ur, rc = it.get("uraian") or "", it.get("rincian_perhitungan") or ""
            vol, h, jml = it.get("volume"), it.get("harga_satuan"), it.get("jumlah")
            if _PAIR_TAIL_RE.search(" " + ur) and re.search(r"[A-Za-z]", ur):
                reasons.append("uraian diakhiri pasangan angka-satuan (kemungkinan faktor rincian)")
            if _ADJ_PAIRS_RE.search(rc):
                reasons.append("rincian berisi faktor tanpa pemisah 'x'")
            pr = _product(rc)
            if vol is not None and pr is not None and abs(pr - float(vol)) > 1e-9:
                reasons.append("hasil kali rincian != volume")
            if vol is not None and h is not None and jml is not None and abs(float(vol) * float(h) - float(jml)) > 1:
                reasons.append("volume x harga != jumlah (hanya dicatat; angka tidak boleh diubah)")
            if reasons:
                out.append({"path": f"{p}/items/{j}", "jenis": "item", "alasan": "; ".join(reasons),
                            "data": {k: it.get(k) for k in ("uraian", "rincian_perhitungan", "volume",
                                                            "satuan", "harga_satuan", "jumlah")}})
    return out


# --------------------------------------------------------------------------------------
# 2. Prompt & panggilan LLM
# --------------------------------------------------------------------------------------

SYSTEM = """Anda merapikan hasil ekstraksi Rincian Anggaran Biaya (RAB) pemerintah Indonesia.
Setiap kandidat berasal dari satu baris tabel PDF yang kolomnya tercampur saat ekstraksi.
Pola umum:
- Faktor rincian ikut masuk ke uraian: 'Tenaga Ahli X 1 ORG 5 BLN' dengan rincian '5 OB' ->
  uraian 'Tenaga Ahli X', rincian '1 ORG x 5 BLN', satuan 'OB' (5 OB = kolom volume total).
- Rincian berisi faktor + volume total: '1 PKT 1 PKT' -> rincian '1 PKT'.
- Judul akun/komponen membawa label kolom: 'Belanja Jasa Konsultan VOLUME SBU' -> 'Belanja Jasa Konsultan'.
ATURAN KERAS:
- Jangan pernah mengubah angka nominal, volume, kode, atau menambah kata yang tidak ada di data.
- Hanya pindahkan/hapus token yang sudah ada; boleh menambah 'x' di antara faktor rincian.
- Field yang boleh diubah: item -> uraian, rincian_perhitungan, satuan; node -> uraian.
- Bila ragu atau data sudah benar, jangan kirim patch untuk kandidat itu.
Jawab HANYA JSON: {"patches":[{"path":"...","field":"...","value":"...","alasan":"..."}]}"""


def build_messages(suspects: list[dict]) -> list[dict]:
    payload = [{"path": s["path"], "jenis": s["jenis"], "alasan_deteksi": s["alasan"], "data": s["data"]}
               for s in suspects]
    # JSON tanpa indentasi: konteks model hanya 8192 token
    return [{"role": "system", "content": SYSTEM},
            {"role": "user", "content": json.dumps({"kandidat": payload}, ensure_ascii=False,
                                                   separators=(",", ":"))}]


# Default: server vLLM Komdigi (OpenAI-compatible, model Qwen3-4B, konteks 8192, tanpa auth terlihat di Swagger)
DEFAULT_BASE_URL = "https://nugs3belas.aitalent.web.id/v1"
DEFAULT_MODEL = "qwen3-8b"
MAX_PER_CALL = 8            # kandidat per permintaan, agar prompt + jawaban muat di 8192 token


def patch_schema(suspects: list[dict]) -> dict:
    """JSON Schema untuk decoding terbatas vLLM: path hanya boleh salah satu kandidat, field hanya field teks.
    Model 4B jadi tidak bisa mengeluarkan format lain / path karangan."""
    return {
        "type": "object",
        "properties": {"patches": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "enum": [s["path"] for s in suspects]},
                "field": {"type": "string", "enum": sorted(ITEM_TEXT_FIELDS | NODE_TEXT_FIELDS)},
                "value": {"type": "string", "maxLength": 300},
                "alasan": {"type": "string", "maxLength": 200},
            },
            "required": ["path", "field", "value"],
            "additionalProperties": False}}},
        "required": ["patches"],
        "additionalProperties": False,
    }


def _post(url: str, body: dict, key: Optional[str], timeout: int) -> dict:
    # UA bawaan 'Python-urllib/3.x' sering diblokir WAF/Cloudflare dengan 403 -> kirim UA eksplisit
    headers = {"Content-Type": "application/json", "Accept": "application/json",
               "User-Agent": os.environ.get("LLM_USER_AGENT", "rab-llm-refine/1.0 (+python)")}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", "replace")
        except Exception:
            detail = ""
        detail = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", detail)).strip()[:300]   # halaman HTML WAF -> teks
        e.msg = f"{e.msg} | server: {e.headers.get('Server', '?')} | {detail}"
        raise


def _parse_content(content: str) -> dict:
    content = re.sub(r"<think>.*?</think>", "", content or "", flags=re.S)   # sisa mode thinking Qwen3
    m = re.search(r"\{.*\}", content, re.S)                                    # toleran ```json ... ```
    return json.loads(m.group(0) if m else content)


def call_llm(messages: list[dict], suspects: Optional[list[dict]], timeout: int = 120,
             schema: Optional[dict] = None) -> dict:
    base = os.environ.get("LLM_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    model = os.environ.get("LLM_MODEL", DEFAULT_MODEL)
    key = os.environ.get("LLM_API_KEY")                  # opsional
    body = {
        "model": model, "messages": messages,
        "temperature": 0, "max_tokens": 1500,
        "chat_template_kwargs": {"enable_thinking": False},   # Qwen3: matikan <think>, hemat token
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": "rab_patches", "schema": schema or patch_schema(suspects),
                                            "strict": True}},
    }
    try:
        resp = _post(f"{base}/chat/completions", body, key, timeout)
    except urllib.error.HTTPError as e:
        if e.code != 400:
            raise
        body["response_format"] = {"type": "json_object"}        # server menolak json_schema -> longgar
        resp = _post(f"{base}/chat/completions", body, key, timeout)
    return _parse_content(resp["choices"][0]["message"].get("content") or "")


# --------------------------------------------------------------------------------------
# 3. Validasi & penerapan patch
# --------------------------------------------------------------------------------------

def _get(doc: dict, path: str):
    cur: Any = doc
    for part in path.split("/"):
        cur = cur[int(part)] if isinstance(cur, list) else cur[part]
    return cur


def validate_and_apply(doc: dict, suspects: list[dict], patches: list[dict]) -> list[dict]:
    """Terapkan patch yang lolos validasi; kembalikan log audit semua patch."""
    allowed = {s["path"]: s["jenis"] for s in suspects}
    log, by_path = [], {}
    for p in patches or []:
        by_path.setdefault(p.get("path"), []).append(p)

    for path, plist in by_path.items():
        def reject(msg):
            for p in plist:
                log.append({**p, "status": "ditolak", "sebab": msg})

        if path not in allowed:
            reject("path bukan kandidat")
            continue
        try:
            obj = _get(doc, path)
        except (KeyError, IndexError, ValueError, TypeError):
            reject("path tidak ditemukan")
            continue
        jenis = allowed[path]
        fields = ITEM_TEXT_FIELDS if jenis == "item" else NODE_TEXT_FIELDS
        if any(p.get("field") not in fields or not isinstance(p.get("value"), str) for p in plist):
            reject("field tidak diizinkan / nilai bukan teks")
            continue
        new = dict(obj)
        for p in plist:
            new[p["field"]] = re.sub(r"\s+", " ", p["value"]).strip() or None

        if jenis == "node":
            old_t, new_t = _toks(obj.get("uraian")), _toks(new.get("uraian"))
            if not new.get("uraian") or new_t - old_t:
                reject("uraian node menambah kata baru / kosong")
                continue
        else:
            before = _toks(obj.get("uraian"), obj.get("rincian_perhitungan"))
            after = _toks(new.get("uraian"), new.get("rincian_perhitungan"))
            if before != after:
                # satu-satunya pengecualian: membuang duplikat volume total ('1 PKT 1 PKT' -> '1 PKT')
                extra = before - after
                vol, sat = obj.get("volume"), (new.get("satuan") or "").upper()
                ok_dup = (not (after - before) and vol is not None and sat
                          and extra == Counter({sat: 1, _fmt_num(vol): 1}))
                lost = before - after
                ok_dupfac = (not (after - before) and lost
                             and not (lost - _toks(new.get("rincian_perhitungan")))
                             and not (lost - _toks(obj.get("uraian"))))
                if not (ok_dup or ok_dupfac):
                    reject(f"token tidak konservatif (hilang {dict(before - after)}, baru {dict(after - before)})")
                    continue
            if not new.get("uraian") or not re.search(r"[A-Za-z]", new["uraian"]):
                reject("uraian kosong")
                continue
            vol = obj.get("volume")
            pr = _product(new.get("rincian_perhitungan"))
            if vol is not None and pr is not None and abs(pr - float(vol)) > 1e-9:
                reject(f"hasil kali rincian {pr:g} != volume {vol}")
                continue
            line_toks = _toks(obj.get("uraian"), obj.get("rincian_perhitungan"), obj.get("satuan"))
            if new.get("satuan") and new["satuan"].upper() not in line_toks:
                reject("satuan tidak ada di baris asal")
                continue

        if all(new.get(k) == obj.get(k) for k in fields):
            for p in plist:
                log.append({**p, "status": "tanpa_perubahan"})
            continue
        for k in fields:                                 # hanya field teks yang ditulis balik
            if k in new:
                obj[k] = new[k]
        for p in plist:
            log.append({**p, "status": "diterima"})
    return log


# --------------------------------------------------------------------------------------
# 4. Mode pilihan ganda: kode membuat semua tafsiran yang aritmetikanya sah, LLM hanya memilih nomor
# --------------------------------------------------------------------------------------

_UNIT_RE = re.compile(r"[A-Za-z][A-Za-z²]{0,9}\.?")


def _as_pairs(toks: list[str]) -> Optional[list[tuple[str, str]]]:
    if not toks or len(toks) % 2:
        return None
    out = []
    for a, u in zip(toks[0::2], toks[1::2]):
        if _num(a) is None or not _UNIT_RE.fullmatch(u) or u.lower() == "x":
            return None
        out.append((a, u))
    return out


def _prod_pairs(pairs) -> float:
    p = 1.0
    for a, _ in pairs:
        p *= _num(a)
    return p


def item_options(it: dict) -> list[dict]:
    """Tafsiran sah sebuah item: m pasangan angka-satuan di ujung uraian dipindah ke rincian, lalu
      A) seluruh faktor = rincian (hasil kali = volume), atau
      B) faktor terakhir = kolom volume total (hasil kali faktor lain = angka itu = volume) -> dibuang dari
         rincian, satuannya menjadi satuan item.
    Hanya opsi yang BERBEDA dari kondisi sekarang yang dikembalikan."""
    U = (it.get("uraian") or "").split()
    R = (it.get("rincian_perhitungan") or "").replace(" x ", " ").replace(" X ", " ").split()
    vol = it.get("volume")
    rp = _as_pairs(R)
    if vol is None or rp is None:
        return []
    cur = {"uraian": it.get("uraian"), "rincian_perhitungan": it.get("rincian_perhitungan"), "satuan": it.get("satuan")}
    # Telusuri ekor uraian dari belakang: pasangan angka-satuan, boleh diselingi/diakhiri token 'x'.
    isx = lambda t: t.lower() in ("x", "×")
    i, tail, bounds = len(U), [], [len(U)]          # bounds[m] = jumlah token kepala bila m pasangan dipindah
    while i > 0 and isx(U[i - 1]):
        i -= 1
    while len(tail) < 4 and i >= 2 and _num(U[i - 2]) is not None and _UNIT_RE.fullmatch(U[i - 1]) and not isx(U[i - 1]):
        tail.insert(0, (U[i - 2], U[i - 1]))
        i -= 2
        while i > 0 and isx(U[i - 1]):
            i -= 1
        bounds.append(i)
    opts, seen = [], set()
    for m in range(0, len(tail) + 1):
        k = bounds[m] if m else len(U)
        # m=0: uraian utuh; m>0: m pasangan TERAKHIR dipindah (bounds dihitung dari belakang)
        if m:
            k = bounds[m]
            moved = tail[len(tail) - m:]
        else:
            moved = []
        head = U[:k]
        if k < 1 or not re.search(r"[A-Za-z]", " ".join(head)):
            break
        F = moved + rp
        cands = []
        if abs(_prod_pairs(F) - float(vol)) < 1e-9:
            cands.append((F, it.get("satuan") or F[-1][1]))
        if len(F) >= 2 and abs(_prod_pairs(F[:-1]) - _num(F[-1][0])) < 1e-9 and abs(_num(F[-1][0]) - float(vol)) < 1e-9:
            cands.append((F[:-1], F[-1][1]))
        for fac, sat in cands:
            o = {"uraian": " ".join(head), "rincian_perhitungan": " x ".join(f"{a} {u}" for a, u in fac),
                 "satuan": sat}
            key = tuple(o.values())
            if o != cur and key not in seen:
                seen.add(key)
                opts.append(o)
    return opts


_HDR_TAIL_RE = re.compile(r"(?:\s+(?:VOLUME|VOL\.?|SBU|SBM|SBK|HARGA\s+SATUAN|JUMLAH|TOTAL|SATUAN))+$")


def node_options(n: dict) -> list[dict]:
    u = n.get("uraian") or ""
    v = _HDR_TAIL_RE.sub("", u).strip()
    return [{"uraian": v}] if v and v != u else []


CHOOSE_SYSTEM = """Anda memeriksa hasil ekstraksi tabel Rincian Anggaran Biaya (RAB). Untuk setiap baris diberikan
data asli dan beberapa opsi tafsiran yang semuanya sudah cocok secara aritmetika. Pilih opsi yang paling masuk akal
sebagai baris RAB: uraian = nama barang/jasa (tanpa angka perhitungan), rincian = faktor perkalian
(mis. '1 ORG x 5 BLN'), satuan = satuan volume total. Pilih 0 bila data asli sudah benar.
Jawab HANYA JSON: {"pilihan":[{"id":"...","no":0}]}"""


def choose_with_llm(groups: list[dict]) -> dict[str, int]:
    """groups: [{id, data, opsi:[...]}] -> {id: nomor opsi (0 = biarkan)}."""
    payload = [{"id": g["id"], "asli": g["data"],
                "opsi": [{"no": i + 1, **o} for i, o in enumerate(g["opsi"])]} for g in groups]
    schema = {"type": "object", "properties": {"pilihan": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "string", "enum": [g["id"] for g in groups]},
                       "no": {"type": "integer", "minimum": 0,
                              "maximum": max(len(g["opsi"]) for g in groups)}},
        "required": ["id", "no"], "additionalProperties": False}}},
        "required": ["pilihan"], "additionalProperties": False}
    msgs = [{"role": "system", "content": CHOOSE_SYSTEM},
            {"role": "user", "content": json.dumps({"baris": payload}, ensure_ascii=False, separators=(",", ":"))}]
    resp = call_llm(msgs, None, schema=schema)
    out = {}
    for p in resp.get("pilihan", []):
        if isinstance(p, dict) and isinstance(p.get("no"), int):
            out[str(p.get("id"))] = p["no"]
    return out


def _fmt_num(v) -> str:
    return str(int(v)) if float(v).is_integer() else str(v)


def refine(doc: dict, dry_run: bool = False) -> dict:
    suspects = find_suspects(doc)
    if not suspects:
        doc.setdefault("koreksi_llm", {"dipanggil": False, "alasan": "tidak ada kandidat"})
        return doc
    log, errors = [], []
    auto, choose, free = [], [], []
    for s in suspects:
        obj = _get(doc, s["path"])
        opts = item_options(obj) if s["jenis"] == "item" else node_options(obj)
        if len(opts) == 1:
            auto.append((s, opts[0]))
        elif len(opts) > 1:
            choose.append({"id": s["path"], "data": s["data"], "opsi": opts, "s": s})
        elif "angka tidak boleh diubah" not in s["alasan"] or len(s["alasan"].split(";")) > 1:
            free.append(s)                               # selisih hitung milik dokumen saja: bukan urusan LLM

    def apply_option(s, opt, sumber, extra=None):
        ps = [{"path": s["path"], "field": k, "value": v or "", "sumber": sumber, **(extra or {})}
              for k, v in opt.items()]
        return validate_and_apply(doc, [s], ps)

    # 1) satu-satunya tafsiran sah -> terapkan tanpa LLM
    for s, opt in auto:
        log += apply_option(s, opt, "aturan")

    if dry_run:
        print("Otomatis :", [s["path"] for s, _ in auto])
        print("Pilihan  :", json.dumps([{k: g[k] for k in ("id", "opsi")} for g in choose], ensure_ascii=False, indent=1))
        print("Bebas    :", [s["path"] for s in free])
        return doc

    # 2) beberapa tafsiran sah -> LLM memilih nomor
    llm_called = False
    for i in range(0, len(choose), MAX_PER_CALL):
        grp = choose[i:i + MAX_PER_CALL]
        try:
            llm_called = True
            picks = choose_with_llm(grp)
        except Exception as e:
            errors.append(str(e))
            if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403):
                break
            continue
        for g in grp:
            no = picks.get(g["id"])
            if no is None:
                log.append({"path": g["id"], "status": "tidak_dijawab", "opsi": g["opsi"]})
            elif no == 0:
                log.append({"path": g["id"], "status": "dibiarkan_llm", "opsi": g["opsi"]})
            elif 1 <= no <= len(g["opsi"]):
                log += apply_option(g["s"], g["opsi"][no - 1], "llm_pilihan", {"opsi_no": no, "jumlah_opsi": len(g["opsi"])})
            else:
                log.append({"path": g["id"], "status": "ditolak", "sebab": f"nomor opsi {no} di luar rentang"})

    # 3) tanpa tafsiran yang bisa dibuat kode -> patch bebas (tetap divalidasi ketat)
    chunks = [free[i:i + MAX_PER_CALL] for i in range(0, len(free), MAX_PER_CALL)]
    for ch in chunks:
        if errors and any("403" in e or "401" in e for e in errors):
            break
        llm_called = True
        try:
            resp = call_llm(build_messages(ch), ch)
        except Exception as e:                           # LLM gagal -> bagian ini tetap hasil parser
            errors.append(str(e))
            if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403):
                break                                    # izin ditolak: potongan lain pasti ditolak juga
            continue
        log += validate_and_apply(doc, ch, resp.get("patches", []))
    doc["koreksi_llm"] = {"dipanggil": llm_called, "model": os.environ.get("LLM_MODEL", DEFAULT_MODEL),
                          "kandidat": len(suspects),
                          "ringkas": {"otomatis": len(auto), "pilihan_llm": len(choose), "bebas_llm": len(free)},
                          "patch": log}
    if errors:
        doc["koreksi_llm"]["galat"] = errors
    return doc


def main(argv=None):
    ap = argparse.ArgumentParser(description="Penyempurnaan JSON RAB dengan LLM (angka terkunci)")
    ap.add_argument("input")
    ap.add_argument("-o", "--output")
    ap.add_argument("--dry-run", action="store_true", help="tampilkan kandidat & prompt tanpa memanggil LLM")
    a = ap.parse_args(argv)
    doc = json.load(open(a.input, encoding="utf-8"))
    targets = doc["rab"] if doc.get("multi_rab") else [doc]
    for d in targets:
        refine(d, a.dry_run)
    if not a.dry_run:
        txt = json.dumps(doc, ensure_ascii=False, indent=2)
        (open(a.output, "w", encoding="utf-8").write(txt) if a.output else print(txt))
    return 0


if __name__ == "__main__":
    sys.exit(main())