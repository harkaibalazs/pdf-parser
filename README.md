# pdf-parser

Extract text and images from large PDF study materials into a format that downstream LLMs can reason about — including OCR text and surrounding context for every image, so a study-guide generator can decide whether to include each figure.

## What it does

For each PDF, the parser produces:

- **`document.md`** — the full text in reading order, with inline image references and metadata comments next to each figure.
- **`manifest.json`** — structured per-image metadata: page number, bounding box, dimensions, OCR text, and surrounding paragraphs.
- **`images/`** — every extracted image, named `page_<N>_img_<idx>.<ext>`.

Example fragment of `document.md`:

```markdown
## Page 12

The mitochondrion is a double-membrane-bound organelle...

![page_12_img_1](images/page_12_img_1.png)
<!-- image-meta id="page_12_img_1" page="12" size="640x420" ocr="Inner membrane Outer membrane Cristae Matrix" -->

These structures are responsible for ATP production...
```

The OCR text and the surrounding paragraphs give an LLM enough signal to judge whether to embed the image when generating a study guide on a given topic.

## Install

Requires Python 3.10+ and (optionally) the Tesseract binary for OCR.

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt

# OCR (optional — the parser runs without it and skips ocr_text)
brew install tesseract                # macOS
# brew install tesseract-lang         # for non-English language packs
```

Dependencies:

- [PyMuPDF](https://pymupdf.readthedocs.io/) — PDF parsing and image extraction
- [pytesseract](https://github.com/madmaze/pytesseract) — Tesseract wrapper
- [Pillow](https://python-pillow.org/) — image decoding for OCR

## Usage

```bash
.venv/bin/python main.py input/study.pdf
```

Default output goes to `output/<pdf-stem>/`.

### Options

| Flag | Default | Description |
| --- | --- | --- |
| `-o, --output DIR` | `output/<stem>/` | Output directory |
| `--no-ocr` | off | Skip OCR even if Tesseract is installed |
| `--ocr-lang LANG` | `eng` | Tesseract language code(s), e.g. `eng+hun` |
| `--min-image-size N` | `50` | Drop images smaller than N px in either dimension (filters decorative icons) |
| `--context-chars N` | `300` | Chars of surrounding text recorded per image |

### Examples

```bash
# English study material, full OCR
.venv/bin/python main.py input/biology.pdf

# Hungarian + English content
.venv/bin/python main.py input/biology.pdf --ocr-lang hun+eng

# Fast pass without OCR (useful for a first look)
.venv/bin/python main.py input/biology.pdf --no-ocr

# Keep tiny icons too
.venv/bin/python main.py input/biology.pdf --min-image-size 10
```

If the Tesseract binary is not on `PATH`, the parser prints a warning and continues without OCR — `ocr_text` fields will be empty but everything else still works.

## Web GUI

A small Flask front-end (`webgui.py`) wraps the CLI so you can upload a PDF —
or a ZIP archive of PDFs — set the options in a browser, run the parser
server-side, and download the output as a zip.

```bash
.venv/bin/pip install -r requirements.txt   # includes Flask
.venv/bin/python webgui.py                   # serves http://127.0.0.1:5000
```

Open the URL, pick a file, adjust the options (OCR on/off, OCR language, min
image size, context chars), and click **Parse**. The parser runs as a
subprocess of `main.py`; on success a download button returns the output as a
single `.zip`. Per-run files live under `web_runs/` (gitignored) and are
deleted after 24h (`RUN_TTL_SECONDS`).

### Async mode (upload, then poll)

The page does not wait for parsing inside one request. It uploads the file
(with a progress bar), the server answers right away with a job id, and the
page polls the job's status every 2 s until it is done. Big batches therefore
never hit a proxy or gunicorn request timeout. The job id is kept in the URL
(`#job=<id>`), so reloading the page, or opening that URL again later, resumes
tracking the job.

The same API is usable from scripts:

```bash
curl -F pdf=@papers.zip -F ocr=on -F ocr_lang=eng http://127.0.0.1:5000/jobs
# 202 {"job_id": "3f2a…", "status_url": "/jobs/3f2a…"}

curl http://127.0.0.1:5000/jobs/3f2a…
# {"state": "running", "phase": "parsing", "completed": 12, "total": 40,
#  "current": "chapters/bio.pdf", "log": "…", "error": null, …}
```

| `state` | Meaning |
| --- | --- |
| `queued` | Waiting for a free job slot (`JOB_CONCURRENCY` per gunicorn worker, default 1) |
| `running` | `phase` is `extracting`, `parsing` (see `completed`/`total`/`current`) or `zipping` |
| `done` | Fetch `download_url` (`/download/<job_id>`) |
| `failed` | `error` says why |

Job state is stored in `web_runs/<job_id>/status.json`, so any gunicorn worker
can answer a poll. The job runs in a background thread of the worker that
received the upload and writes a heartbeat every 10 s; if that worker dies
(redeploy, OOM kill), the job is reported `failed` once the heartbeat is older
than `JOB_STALE_SECONDS` (default 90). Inputs are deleted as soon as a job
finishes, and only the result zip is kept until `RUN_TTL_SECONDS`.

With JavaScript disabled the form falls back to the old synchronous `POST /run`,
which still holds the request open for the whole parse.

### Batch mode: upload a ZIP

Upload a `.zip` instead of a `.pdf` and every PDF inside it is parsed. The
archive is searched recursively, and the result mirrors its directory layout
with each `foo.pdf` replaced by a `foo/` directory of parsed output:

```
study.zip                        study_output.zip
├── intro.pdf            →       ├── intro/
├── chapters/                    │   ├── document.md
│   ├── bio.pdf                  │   ├── manifest.json
│   └── sub/                     │   └── images/
│       └── chem.pdf             ├── chapters/
└── notes.txt                    │   ├── bio/…
    (non-PDFs ignored)           │   └── sub/chem/…
                                 └── _batch_report.json
```

PDFs are parsed sequentially, and one bad file fails only its own entry — the
rest still come back. `_batch_report.json` records the outcome of each:

```json
{
  "total": 4,
  "ok": 3,
  "files": [
    {"source": "chapters/bio.pdf", "output": "chapters/bio", "status": "ok", "log": "..."},
    {"source": "chapters/broken.pdf", "output": "chapters/broken", "status": "failed", "log": "..."}
  ]
}
```

### Upload limits

Uploaded archives are untrusted input, so extraction is bounded on every axis.
Entries with absolute paths, `..` traversal, or symlinks are rejected outright
(zip-slip), and sizes are counted from the bytes actually decompressed rather
than the archive header, which a crafted zip can lie about.

| Limit | Default | Env var |
| --- | --- | --- |
| Upload size | 512 MB | `MAX_UPLOAD_MB` |
| Entries per archive | 2 000 | `MAX_ZIP_ENTRIES` |
| Uncompressed size, one entry | 512 MB | `MAX_ENTRY_MB` |
| Uncompressed size, whole archive | 4 GB | `MAX_TOTAL_MB` |
| PDFs parsed per batch | 200 | `MAX_PDFS` |
| Time per PDF | 300 s | `PER_PDF_TIMEOUT` |
| Run retention | 24 h | `RUN_TTL_SECONDS` |

Nested ZIPs are not unpacked — only PDFs in the uploaded archive are parsed.

An upload over `MAX_UPLOAD_MB` is refused with a 413 and an explanatory message
on the page. Raising the variable is only half the job when the app sits behind
a proxy: the proxy enforces its own request-body limit, and the smaller of the
two wins. In Kubernetes that limit belongs to the Gateway the `HTTPRoute`
attaches to, not to this app.

Disk matters as much as the size cap. A run holds the upload, the extracted
PDFs, the parsed output and the result zip on local disk simultaneously, so
allow several times `MAX_UPLOAD_MB` of scratch space (`k8s/deploy.yaml` sizes
the `web_runs` volume and the pod's `ephemeral-storage` accordingly).

Parsing runs as a background job (see [Async mode](#async-mode-upload-then-poll)),
so processing time is no longer bounded by request timeouts. Only the upload
itself is a long request: the proxy has to allow enough time to receive
`MAX_UPLOAD_MB` at the client's upload speed. The synchronous no-JavaScript
fallback (`POST /run`) can still outlast `GUNICORN_TIMEOUT` on big archives.

The app has **no authentication or rate limiting**. It is built for personal/local use; put
it behind an authenticating proxy before exposing it to a network you do not
control.

### Run it in Docker

The `Dockerfile` builds an image that serves the web GUI with
[gunicorn](https://gunicorn.org/) (multiple workers, so several uploads can be
parsed concurrently) and Tesseract preinstalled for OCR:

```bash
docker build -t pdf-parser-web .
docker run --rm -p 5000:5000 pdf-parser-web
```

Then open http://127.0.0.1:5000. Tunables (env vars, with defaults):

| Var | Default | Description |
| --- | --- | --- |
| `PORT` | `5000` | Port gunicorn binds inside the container |
| `WEB_CONCURRENCY` | `4` | Number of worker processes |
| `GUNICORN_THREADS` | `2` | Threads per worker |
| `GUNICORN_TIMEOUT` | `600` | Worker timeout (s); only the upload and the no-JS `/run` fallback are long requests |
| `JOB_CONCURRENCY` | `1` | Parse jobs run at once per worker; others wait as `queued` |
| `JOB_STALE_SECONDS` | `90` | Report a job `failed` when its worker stopped sending heartbeats this long ago |

Running `python webgui.py` directly still uses Flask's built-in dev server
(single-process) and honours `HOST` / `PORT` / `DEBUG` — handy for local work.

### Published image (CI)

The [`docker-publish`](.github/workflows/docker-publish.yml) GitHub Action
builds the image and pushes it to the GitHub Container Registry on every push
to `main` and every `v*` tag (pull requests are built but not pushed). Pull the
latest published image with:

```bash
docker pull ghcr.io/harkaibalazs/pdf-parser:latest
docker run --rm -p 5000:5000 ghcr.io/harkaibalazs/pdf-parser:latest
```

Tags follow the branch/tag (`main`, `v1.2.3`, `1.2`), plus the commit SHA and
`latest` for the default branch. The image uses the repo's built-in
`GITHUB_TOKEN`, so no extra secrets are needed — just ensure the package is
allowed to be created under the repo/org settings.

### Kubernetes

Manifests in [`k8s/`](k8s/) deploy the published image behind the Gateway API:

- `deploy.yaml` — Deployment of the gunicorn image with health probes and an
  `emptyDir` scratch volume for `web_runs/`.
- `service.yaml` — ClusterIP Service exposing port `80` → container `5000`.
- `httproute.yaml` — HTTPRoute attaching to a Gateway named `default-gateway`.

```bash
kubectl apply -f k8s/
```

The Deployment runs a single replica because per-run output is stored on the
pod's local disk; to scale out, back `web_runs/` with a shared `ReadWriteMany`
volume or add session affinity. Edit the `namespace`/`hostnames` fields in
`httproute.yaml` to match your cluster's Gateway.

## Output schema

### `manifest.json`

```json
{
  "source": "input/biology.pdf",
  "pages": 312,
  "ocr_enabled": true,
  "ocr_lang": "eng",
  "images": [
    {
      "id": "page_12_img_1",
      "page": 12,
      "path": "images/page_12_img_1.png",
      "bbox": [72.0, 150.0, 412.0, 470.0],
      "width": 640,
      "height": 420,
      "ocr_text": "Inner membrane\nOuter membrane\nCristae\nMatrix",
      "nearby_before": "The mitochondrion is a double-membrane-bound organelle...",
      "nearby_after": "These structures are responsible for ATP production..."
    }
  ]
}
```

`bbox` is in PDF points (1 pt = 1/72 inch), ordered `[x0, y0, x1, y1]` with the origin in the top-left of the page.

### Image-meta comments

Each image reference in `document.md` is followed by an HTML comment carrying its key metadata inline, so an LLM reading the Markdown alone (no JSON) can still reason about the figure:

```html
<!-- image-meta id="page_12_img_1" page="12" size="640x420" ocr="..." -->
```

The OCR snippet inside the comment is truncated to 500 characters; the full text lives in `manifest.json`.

## Downstream use

The intended consumer is an LLM-based study-guide generator. A typical flow:

1. Parse the PDF once with this tool.
2. Feed `document.md` (or chunks of it) to the LLM along with a topic prompt.
3. When the model encounters an `image-meta` comment, it can check the OCR text and nearby context to decide whether to embed the referenced image in the generated guide.
4. Resolve the referenced path against `manifest.json` to attach the actual image file.

## Limitations

- **Reading order** follows PyMuPDF's block order. Multi-column layouts and complex page furniture (sidebars, callouts) may interleave awkwardly.
- **No image deduplication.** Repeated logos and headers are extracted on every page they appear on.
- **Tesseract OCR** is fine for printed text inside diagrams but weak on handwriting and stylised labels. Swap in a vision LLM if accuracy matters more than cost.
- **Vector graphics** drawn directly in the PDF (not embedded as raster images) are not extracted — only raster images are pulled out.

## Project layout

```
pdf-parser/
├── main.py            # CLI + parser
├── requirements.txt
├── input/             # put source PDFs here (gitignored if you wish)
└── output/            # generated per-PDF subdirectories
```
