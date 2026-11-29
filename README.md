# TIMA — Pemeriksaan TOR & RAB

Upload 1 TOR + 1..n RAB (PDF) → klasifikasi → ekstraksi (+ deskripsi gambar VLM) → checklist RAB → pasangan TOR–RAB →
checklist TOR (aturan + model penilai; I.Q dibandingkan dengan total RAB) → laporan + ZIP.

Alur dan format keluaran = notebook `tor_rab_checklist_integrated_v23_6_using_endpoint.ipynb` (bagian 23.3–27); VLM dan model
penilai dipanggil lewat endpoint (tanpa GPU di server ini).

```
all-tima/
├── app/
│   ├── config.py        # semua path & endpoint dari env (tanpa path lokal)
│   ├── pipeline.py      # orkestrator run (juga CLI)
│   ├── report.py        # laporan run (laporan/) + ZIP
│   ├── api.py           # FastAPI
│   └── static/index.html  # halaman uji di http://<host>:8000/ (unggah, cek ekstraksi, checklist)
├── Checklist-Rule-TOR-RAB/
│   ├── tor_rab_checklist.py  # notebook bagian 24 & 26: penilai TOR (TorJudgeEndpoint), gabungan 25 butir, banding biaya RAB,
│   │                         #   checklist RAB berformat TOR, write_bundle
│   ├── checklist_rab.py      # engine RAB: Section III + IV.B/IV.C/IV.D
│   ├── checklist_common.py   # rules loader, chunk evidence, validator (dipakai checklist_rab)
│   ├── checklist_tor.py      # (lama, tidak dipakai pipeline) checklist TOR berbasis key + kontrak SFT placeholder
│   ├── rules/  katalog_sbm/  wilayah_indonesia.csv
├── Ekstraktor-TOR-RAB/       # tor_extractor.py (v23.8 + FigureVLMEndpoint + tambalan biaya), ExtractorRAB.py
├── Dockerfile  docker-compose.yml  docker-entrypoint.sh  requirements.txt  .env.example
```

`Model-Checklist-Engine/` (adapter LoRA) **tidak** ikut ke image — model penilai berjalan di server model.

## Halaman uji (browser)

Buka `http://localhost:8000/` (atau `http://<host-vps>:8000/`) setelah API berjalan:
1. **Unggah** — kotak TOR (1 PDF) dan RAB (1..n PDF); jenis dokumen mengikuti kotaknya. Opsi deskripsi gambar VLM.
2. **Hasil ekstraksi** — tombol *Cek hasil ekstraksi TOR* (PDF asli berdampingan dengan laporan ekstraksi + isi bagian yang dinilai
   model / dikirim ke Tim B) dan *Cek hasil ekstraksi RAB* (PDF asli berdampingan dengan metadata kop, penanggung jawab, peringatan,
   dan struktur KRO › RO › komponen › akun › item).
3. **Checklist** — tabel TOR (25 butir) dan RAB (III.A–IV.D) dengan status, penilai, reasoning, saran, filter status, banding biaya
   I.Q, detail IV.B/IV.C/IV.D, dan jawaban mentah model per unit.

Run sebelumnya bisa dibuka lagi dari halaman yang sama; alamat `#run=<id>&ext=tor&ck=rab` membuka tampilan tertentu secara langsung.
Halaman harus dibuka lewat server (bukan klik ganda berkas HTML-nya).

## Menjalankan di VPS

```bash
cp .env.example .env          # isi VLM_ENDPOINT_URL dan JUDGE_ENDPOINT_URL
docker compose up -d --build
curl http://localhost:8000/health
curl "http://localhost:8000/health?cek_endpoint=true"   # + cek VLM & penilai hidup
```

```bash
# upload: field "tor" / "rab" = jenis ditentukan pengirim; field "files" = jenis dikenali otomatis (semua boleh berulang)
curl -F "tor=@TOR.pdf" -F "rab=@RAB1.pdf" -F "rab=@RAB2.pdf" "http://localhost:8000/runs?vlm=true"
# -> {"run_id": "...", "status_url": "/runs/<id>", "zip_url": "/runs/<id>/zip"}
curl http://localhost:8000/runs/<id>                 # status: menunggu | berjalan | selesai | gagal
curl -o hasil.zip http://localhost:8000/runs/<id>/zip
curl -O http://localhost:8000/runs/<id>/laporan/checklist_tor.json
```

Hasil tersimpan di `./data/workspace/runs/<run_id>/` (volume).

## Menjalankan lokal (tanpa Docker)

```bash
pip install -r requirements.txt          # + Tesseract (ind, eng) terpasang di sistem
uvicorn app.api:app --env-file .env --port 8000      # API + halaman uji di http://localhost:8000/
# atau tanpa API (env dari .env dulu; bash: set -a; . ./.env; set +a):
python -m app.pipeline TOR.pdf RAB1.pdf RAB2.pdf
```
Di Windows, bila Tesseract tidak ada di PATH: `set TESSERACT_CMD=C:\Program Files\Tesseract-OCR\tesseract.exe`.

Ekstraktor TOR tetap bisa dipakai sendiri:
```bash
python Ekstraktor-TOR-RAB/tor_extractor.py folder_pdf -o hasil --vlm-url https://<host-vlm>
```

## Alur satu run

1. **Klasifikasi** (`classify_pdf`): nama berkas (`rab` / `tor`, `kak`), lalu judul halaman 1 ("RINCIAN ANGGARAN/BELANJA" = RAB); bawaan TOR.
2. **Ekstraksi TOR** → JSON detail; tiap gambar raster dideskripsikan VLM (masuk ke isi bagian yang dinilai & JSON LLM).
3. **Ekstraksi RAB** (ExtractorRAB) → JSON ringkas per RAB (PDF gabungan dipecah) → **checklist RAB** (III.A–III.L, IV.B BAS, IV.C SBM, IV.D 30%).
4. **Pemasangan**: satu TOR → semua RAB miliknya; beberapa TOR → kode RO sama, lalu kemiripan kata kegiatan/RO (`PAIR_MIN_SCORE`).
5. **Checklist TOR** (25 butir): I.A–I.L, I.S, I.T = aturan (isi ada + label eksplisit); I.M–I.R = model penilai (6 unit, prompt persis
   data latih, system prompt dari `sysprompts_kelompok.json` di repo HF model); induk I.M.1/I.O.1 = model + aturan; I.Q dibandingkan
   dengan total RAB ber-RO sama (beda nominal / RAB tidak ada = Belum Memenuhi).
6. **Keluaran** (`write_bundle`) per kelompok `hasil/<kelompok>/`, disalin ke `laporan/` bila run berisi satu TOR:
   `checklist_tor.json/.md`, `checklist_rab.json/.md`, `checklist_rab_engine.json` (laporan lengkap engine RAB), `llm_tor.json`
   (10 bagian `[{section_title, context}]` untuk Tim B), `hasil_gabungan.json`, `ringkasan.html`.
   Status: **Memenuhi / Belum Memenuhi / Perlu Dicek**, setiap butir dengan `reasoning` dan `saran`.

## Kontrak endpoint model

Keduanya **OpenAI-compatible** (mis. vLLM) — `mode=auto` membaca `{url}/openapi.json`; ada `/v1/chat/completions` → mode openai,
id model dibaca dari `{url}/v1/models`. Server FastAPI buatan sendiri juga didukung (`mode=custom`, lihat docstring kelas).

**VLM** (`FigureVLMEndpoint`, Qwen3-VL-2B): `POST {VLM_ENDPOINT_URL}/v1/chat/completions` berisi `image_url`
`data:image/png;base64,...` (≤ 1 MP) + prompt `DESC_PROMPT`, `temperature=0`, `max_tokens=400`. Jawaban berformat
`JENIS: … / TEKS: … / DESKRIPSI: …`. Bila endpoint mati di awal run, gambar dilewati; bila mati di tengah run, gambar berikutnya
langsung dilewati setelah 2 kegagalan berturut-turut.

**Penilai** (`TorJudgeEndpoint`, `qwen3-4b-aitf-tim-a`): `POST {JUDGE_ENDPOINT_URL}/v1/chat/completions` dengan `messages`
(system prompt kelompok + user prompt seperti data latih), `temperature=0`, `max_tokens=1024`; 6 unit per TOR dikirim paralel.
Jawaban = satu objek JSON `{"<kode>": {"logis": true/false, "alasan": "...", "saran": "..."}}`. Permintaan yang gagal 3x (termasuk prompt
yang melebihi `max_model_len` server) → butir unit itu "Perlu Dicek". Endpoint mati / tidak diisi → semua butir model "Perlu Dicek".

## Variabel environment

Lihat `.env.example`. Path bawaan relatif terhadap root repo, jadi tidak perlu diisi di Docker.
