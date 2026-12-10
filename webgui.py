#!/usr/bin/env python3
"""Minimal web GUI for the pdf-parser CLI.

Upload a PDF -- or a ZIP archive of PDFs -- configure the parser options, run
`main.py` server-side, then download the generated output as a zip.

For a single PDF the output zip holds document.md + manifest.json + images/.
For a ZIP upload every PDF found in the archive (recursively) is parsed and the
input directory layout is mirrored in the result, with each `foo.pdf` replaced
by a `foo/` directory holding that PDF's output, plus a `_batch_report.json`
summarising per-file success or failure.

Run with:
    .venv/bin/python webgui.py
then open http://127.0.0.1:5000

Uploads go to POST /jobs, which returns a job id at once; the page then polls
GET /jobs/<id> until the background job finishes. POST /run is the old
synchronous path, kept for browsers without JavaScript.
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from pathlib import Path

from flask import (
    Flask,
    abort,
    jsonify,
    render_template_string,
    request,
    send_file,
    url_for,
)
from werkzeug.utils import secure_filename

BASE_DIR = Path(__file__).resolve().parent
MAIN_SCRIPT = BASE_DIR / "main.py"
RUNS_DIR = BASE_DIR / "web_runs"


def _env_mb(name: str, default_mb: int) -> int:
    """Read a megabyte-valued env override, returning bytes.

    Sizes are configured in whole MB (MAX_UPLOAD_MB=512) because that is how
    the matching limits on the proxy and the pod are usually expressed.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default_mb * 1024 * 1024
    try:
        value = int(raw)
    except ValueError:
        return default_mb * 1024 * 1024
    return max(1, value) * 1024 * 1024


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except ValueError:
        return default


MAX_UPLOAD_BYTES = _env_mb("MAX_UPLOAD_MB", 512)

# Limits applied to uploaded ZIPs. The archive is attacker-controlled input, so
# every one of these is a hard stop rather than a best-effort hint.
MAX_ZIP_ENTRIES = _env_int("MAX_ZIP_ENTRIES", 2_000)   # entries in the archive
MAX_ENTRY_BYTES = _env_mb("MAX_ENTRY_MB", 512)         # uncompressed, one entry
MAX_TOTAL_BYTES = _env_mb("MAX_TOTAL_MB", 4096)        # uncompressed, whole archive
MAX_PDFS = _env_int("MAX_PDFS", 200)                   # PDFs parsed per batch
PER_PDF_TIMEOUT = int(os.environ.get("PER_PDF_TIMEOUT", "300"))  # seconds
RUN_TTL_SECONDS = int(os.environ.get("RUN_TTL_SECONDS", str(24 * 3600)))

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES

# Created at import time so it also exists under gunicorn (which never runs
# the __main__ block below). Per-run files are keyed by job_id on disk, so
# any worker can serve a download regardless of which one produced it.
RUNS_DIR.mkdir(exist_ok=True)

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PDF Parser</title>
<style>
  :root { color-scheme: light dark; }
  body { font-family: system-ui, -apple-system, sans-serif; max-width: 680px;
         margin: 2rem auto; padding: 0 1rem; line-height: 1.5; }
  h1 { margin-bottom: .25rem; }
  .sub { color: #888; margin-top: 0; }
  form { display: grid; gap: 1rem; margin-top: 1.5rem; }
  fieldset { border: 1px solid #8884; border-radius: 8px; padding: 1rem; }
  legend { padding: 0 .4rem; font-weight: 600; }
  label { display: block; margin: .6rem 0 .2rem; font-weight: 500; }
  input[type=text], input[type=number] { width: 100%; padding: .5rem;
    border: 1px solid #8886; border-radius: 6px; box-sizing: border-box;
    background: transparent; color: inherit; }
  .row { display: flex; gap: 1rem; }
  .row > div { flex: 1; }
  .check { display: flex; align-items: center; gap: .5rem; font-weight: 500; }
  .check input { width: auto; }
  button { padding: .7rem 1.2rem; font-size: 1rem; border: 0; border-radius: 8px;
    background: #2563eb; color: #fff; cursor: pointer; }
  button:hover { background: #1d4ed8; }
  .hint { font-size: .85rem; color: #888; margin: .1rem 0 0; }
  .flash { background: #ef44441a; border: 1px solid #ef4444; color: #b91c1c;
    padding: .75rem 1rem; border-radius: 8px; }
  .result { background: #22c55e1a; border: 1px solid #22c55e; padding: 1rem;
    border-radius: 8px; }
  pre { background: #8881; padding: .75rem; border-radius: 8px; overflow-x: auto;
    white-space: pre-wrap; font-size: .85rem; }
  .dl { display: inline-block; margin-top: .5rem; padding: .6rem 1rem;
    background: #16a34a; color: #fff; border-radius: 8px; text-decoration: none; }
  button:disabled { background: #6b7280; cursor: progress; }
  .job { border: 1px solid #8884; border-radius: 8px; padding: 1rem; }
  .job[hidden] { display: none; }
  progress { width: 100%; height: 1rem; }
  .muted { color: #888; font-size: .9rem; }
</style>
</head>
<body>
  <h1>PDF Parser</h1>
  <p class="sub">Upload a PDF, or a ZIP of PDFs, tune the options, and download the parsed output.</p>

  {% if error %}<div class="flash">{{ error }}</div>{% endif %}

  {% if result %}
  <div class="result">
    <strong>Done.</strong> Parsed <code>{{ result.filename }}</code>{% if result.total %}
    &mdash; {{ result.ok }}/{{ result.total }} PDF(s) succeeded{% endif %}.
    <a class="dl" href="{{ url_for('download', job_id=result.job_id) }}">Download output (.zip)</a>
  </div>
  <label>Parser log</label>
  <pre>{{ result.log }}</pre>
  {% endif %}

  <div id="job" class="job" hidden aria-live="polite">
    <strong id="job-title">Working&hellip;</strong>
    <p id="job-detail" class="muted"></p>
    <progress id="job-bar"></progress>
    <div id="job-result"></div>
    <pre id="job-log" hidden></pre>
  </div>

  <form id="parse-form" method="post" action="{{ url_for('run') }}" enctype="multipart/form-data">
    <fieldset>
      <legend>Input</legend>
      <label for="pdf">PDF or ZIP file</label>
      <input type="file" id="pdf" name="pdf" accept="application/pdf,.pdf,application/zip,.zip" required>
      <p class="hint">A ZIP is searched recursively for PDFs; the result mirrors its
      directory layout, with each <code>foo.pdf</code> replaced by a <code>foo/</code>
      directory of parsed output. Maximum upload size: {{ max_upload_mb }} MB.</p>
    </fieldset>

    <fieldset>
      <legend>Options</legend>
      <label class="check">
        <input type="checkbox" name="ocr" value="on" checked> Run OCR on extracted images
      </label>
      <p class="hint">Requires the Tesseract binary on the server. If missing, parsing continues without OCR.</p>

      <label for="ocr_lang">OCR language(s)</label>
      <input type="text" id="ocr_lang" name="ocr_lang" value="eng">
      <p class="hint">Tesseract language code(s), e.g. <code>eng</code> or <code>eng+hun</code>.</p>

      <div class="row">
        <div>
          <label for="min_image_size">Min image size (px)</label>
          <input type="number" id="min_image_size" name="min_image_size" value="50" min="0">
          <p class="hint">Drop images smaller than this in either dimension.</p>
        </div>
        <div>
          <label for="context_chars">Context chars</label>
          <input type="number" id="context_chars" name="context_chars" value="300" min="0">
          <p class="hint">Surrounding text recorded per image.</p>
        </div>
      </div>
    </fieldset>

    <button type="submit" id="submit">Parse</button>
  </form>

<script>
// Async mode: upload with XHR, then poll /jobs/<id> until the job finishes.
// Without JavaScript the form still posts to /run and waits synchronously.
(function () {
  const form = document.getElementById("parse-form");
  const button = document.getElementById("submit");
  const box = document.getElementById("job");
  const title = document.getElementById("job-title");
  const detail = document.getElementById("job-detail");
  const bar = document.getElementById("job-bar");
  const result = document.getElementById("job-result");
  const logEl = document.getElementById("job-log");
  const POLL_MS = 2000;
  let pollTimer = null;

  function show(heading, text, value, max) {
    box.hidden = false;
    title.textContent = heading;
    detail.textContent = text || "";
    if (value == null) { bar.removeAttribute("value"); }  // indeterminate
    else { bar.max = max || 1; bar.value = value; }
  }

  function setLog(text) {
    logEl.hidden = !text;
    logEl.textContent = text || "";
  }

  function fail(message) {
    clearTimeout(pollTimer);
    show("Failed", "", 0, 1);
    bar.hidden = true;
    result.innerHTML = "";
    const div = document.createElement("div");
    div.className = "flash";
    div.style.whiteSpace = "pre-wrap";
    div.textContent = message;
    result.appendChild(div);
    button.disabled = false;
    history.replaceState(null, "", location.pathname);
  }

  function mb(bytes) { return (bytes / 1048576).toFixed(1) + " MB"; }

  function render(s) {
    bar.hidden = false;
    setLog(s.log);
    if (s.state === "queued") {
      show("Queued", s.filename + " is waiting for a free worker.", null);
    } else if (s.state === "running") {
      if (s.phase === "extracting") {
        show("Extracting archive", s.filename, null);
      } else if (s.phase === "zipping") {
        show("Packing results", s.filename, null);
      } else if (s.total > 1) {
        show("Parsing " + s.completed + " / " + s.total + " PDFs",
             s.current ? "Now: " + s.current : "", s.completed, s.total);
      } else {
        show("Parsing", s.current || s.filename, null);
      }
    } else if (s.state === "done") {
      show("Done", "Parsed " + s.filename +
           (s.total ? " \u2014 " + s.ok + "/" + s.total + " PDF(s) succeeded" : "") + ".", 1, 1);
      result.innerHTML = "";
      const a = document.createElement("a");
      a.className = "dl";
      a.href = s.download_url;
      a.textContent = "Download output (.zip)";
      result.appendChild(a);
      button.disabled = false;
      return true;
    } else if (s.state === "failed") {
      fail(s.error || "The job failed.");
      return true;
    }
    return false;
  }

  function poll(jobId, failures) {
    fetch("/jobs/" + encodeURIComponent(jobId), { cache: "no-store" })
      .then(function (r) {
        return r.json().then(function (body) { return { ok: r.ok, body: body }; });
      })
      .then(function (res) {
        if (!res.ok) { fail(res.body.error || "Lost track of the job."); return; }
        if (!render(res.body)) pollTimer = setTimeout(function () { poll(jobId, 0); }, POLL_MS);
      })
      .catch(function () {
        // Transient network trouble: keep trying, the job runs server-side.
        if (failures >= 30) { fail("Lost connection to the server."); return; }
        detail.textContent = "Connection problem, retrying\u2026";
        pollTimer = setTimeout(function () { poll(jobId, failures + 1); }, POLL_MS * 2);
      });
  }

  function track(jobId) {
    history.replaceState(null, "", "#job=" + jobId);
    button.disabled = true;
    result.innerHTML = "";
    setLog("");
    show("Starting", "", null);
    poll(jobId, 0);
  }

  form.addEventListener("submit", function (ev) {
    ev.preventDefault();
    clearTimeout(pollTimer);
    const file = form.elements.pdf.files[0];
    if (!file) return;
    button.disabled = true;
    result.innerHTML = "";
    setLog("");
    bar.hidden = false;
    show("Uploading", file.name, 0, file.size || 1);

    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/jobs");
    xhr.responseType = "json";
    xhr.upload.onprogress = function (e) {
      if (!e.lengthComputable) return;
      show("Uploading", file.name + " \u2014 " + mb(e.loaded) + " of " + mb(e.total),
           e.loaded, e.total);
    };
    xhr.upload.onload = function () {
      show("Uploaded", "Waiting for the server to accept the file\u2026", null);
    };
    xhr.onload = function () {
      const body = xhr.response || {};
      if (xhr.status === 202 && body.job_id) { track(body.job_id); return; }
      if (xhr.status === 413) {
        fail(body.error || "The upload is too large for the server or the proxy in front of it.");
        return;
      }
      fail(body.error || ("Upload failed (HTTP " + xhr.status + ")."));
    };
    xhr.onerror = function () {
      fail("The upload was interrupted. If the file is very large, it may exceed " +
           "the size limit of the server or the proxy in front of it.");
    };
    xhr.send(new FormData(form));
  });

  // Resume a job after a reload (the job id is kept in the URL hash).
  const m = /^#job=([0-9a-f]+)$/.exec(location.hash);
  if (m) track(m[1]);
})();
</script>
</body>
</html>
"""


class UnsafeArchive(Exception):
    """Raised when an uploaded ZIP violates one of the safety limits."""


def _member_target(name: str, dest: Path) -> Path:
    """Resolve a ZIP entry name to a path inside `dest`, or raise.

    Guards against zip-slip: absolute paths, `..` traversal, and anything that
    resolves outside `dest`. `dest` is expected to be already resolved.
    """
    normalized = name.replace("\\", "/")
    if normalized.startswith("/"):
        raise UnsafeArchive(f"absolute path in archive: {name!r}")
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if not parts:
        raise UnsafeArchive(f"empty entry name in archive: {name!r}")
    if ".." in parts:
        raise UnsafeArchive(f"path traversal in archive: {name!r}")

    target = (dest / Path(*parts)).resolve()
    if target != dest and dest not in target.parents:
        raise UnsafeArchive(f"entry escapes extraction root: {name!r}")
    return target


def extract_zip_safely(zip_path: Path, dest: Path) -> None:
    """Extract `zip_path` into `dest`, enforcing the MAX_* limits.

    Only regular files are written -- symlinks and other special entries are
    rejected rather than skipped, since a symlink is the other half of a
    zip-slip write. Sizes are counted from the bytes actually decompressed, not
    from the header, because a crafted archive can lie in its header.
    """
    dest.mkdir(parents=True, exist_ok=True)
    dest = dest.resolve()
    total_written = 0

    with zipfile.ZipFile(zip_path) as zf:
        entries = zf.infolist()
        if len(entries) > MAX_ZIP_ENTRIES:
            raise UnsafeArchive(
                f"archive has {len(entries)} entries (limit {MAX_ZIP_ENTRIES})")

        for info in entries:
            if info.is_dir():
                _member_target(info.filename.rstrip("/"), dest).mkdir(
                    parents=True, exist_ok=True)
                continue

            mode = info.external_attr >> 16
            if mode and (mode & 0o170000) not in (0o100000, 0):
                raise UnsafeArchive(
                    f"archive contains a non-regular file: {info.filename!r}")

            target = _member_target(info.filename, dest)
            target.parent.mkdir(parents=True, exist_ok=True)

            written = 0
            with zf.open(info) as src_fh, open(target, "wb") as out_fh:
                while True:
                    chunk = src_fh.read(64 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    total_written += len(chunk)
                    if written > MAX_ENTRY_BYTES:
                        raise UnsafeArchive(
                            f"entry {info.filename!r} exceeds "
                            f"{MAX_ENTRY_BYTES // (1024 * 1024)} MB uncompressed")
                    if total_written > MAX_TOTAL_BYTES:
                        raise UnsafeArchive(
                            f"archive exceeds {MAX_TOTAL_BYTES // (1024 * 1024)} MB "
                            "uncompressed (possible zip bomb)")
                    out_fh.write(chunk)


def find_pdfs(root: Path) -> list:
    """Every .pdf under `root`, recursively, in a stable order."""
    return sorted(
        path for path in root.rglob("*")
        if path.is_file() and path.suffix.lower() == ".pdf"
    )


def parse_one(pdf_path: Path, out_dir: Path, *, ocr_enabled: bool,
              ocr_lang: str, min_image_size: int, context_chars: int):
    """Run main.py on a single PDF. Returns (ok, log).

    argv is a list and no shell is involved, and `pdf_path` is always absolute,
    so a filename cannot be read as an option or injected into a command.
    """
    cmd = [
        sys.executable, str(MAIN_SCRIPT), str(pdf_path),
        "-o", str(out_dir),
        "--ocr-lang", ocr_lang,
        "--min-image-size", str(min_image_size),
        "--context-chars", str(context_chars),
    ]
    if not ocr_enabled:
        cmd.append("--no-ocr")

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              cwd=BASE_DIR, timeout=PER_PDF_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {PER_PDF_TIMEOUT}s"

    log = (proc.stdout + proc.stderr).strip()
    if proc.returncode != 0 or not out_dir.exists():
        return False, log or f"exit {proc.returncode}"
    return True, log


def cleanup_old_runs() -> None:
    """Drop run directories older than RUN_TTL_SECONDS. Best effort."""
    cutoff = time.time() - RUN_TTL_SECONDS
    try:
        candidates = list(RUNS_DIR.iterdir())
    except OSError:
        return
    for entry in candidates:
        try:
            if entry.is_dir() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def render(error=None, result=None):
    return render_template_string(
        PAGE, error=error, result=result,
        max_upload_mb=MAX_UPLOAD_BYTES // (1024 * 1024))


# --------------------------------------------------------------------------
# Shared job pipeline (used by both the synchronous /run and async /jobs)
# --------------------------------------------------------------------------

class JobError(Exception):
    """A user-facing failure: the message is safe to show on the page."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def parse_options(form) -> dict:
    """Validate the option fields of the upload form. Raises JobError."""
    ocr_lang = (form.get("ocr_lang") or "eng").strip() or "eng"
    if not all(c.isalnum() or c in "+_-" for c in ocr_lang):
        raise JobError("Invalid OCR language code.")
    try:
        min_image_size = int(form.get("min_image_size", "50"))
        context_chars = int(form.get("context_chars", "300"))
    except ValueError:
        raise JobError("Min image size and context chars must be integers.")
    if min_image_size < 0 or context_chars < 0:
        raise JobError("Numeric options must be non-negative.")
    return {
        "ocr_enabled": form.get("ocr") == "on",
        "ocr_lang": ocr_lang,
        "min_image_size": min_image_size,
        "context_chars": context_chars,
    }


def accept_upload(file):
    """Validate the uploaded file and save it into a fresh job directory.

    Returns (job_id, job_dir, upload_path). Raises JobError.
    """
    if file is None or not file.filename:
        raise JobError("No file uploaded.")
    filename = secure_filename(file.filename)
    lower = filename.lower()
    if not (lower.endswith(".pdf") or lower.endswith(".zip")):
        raise JobError("Please upload a .pdf or .zip file.")

    cleanup_old_runs()

    job_id = uuid.uuid4().hex
    job_dir = RUNS_DIR / job_id
    input_dir = job_dir / "input"
    input_dir.mkdir(parents=True, exist_ok=True)
    upload_path = input_dir / filename
    file.save(upload_path)
    return job_id, job_dir, upload_path


def collect_pdfs(upload_path: Path):
    """Return (extract_root, pdfs) for an uploaded PDF or ZIP. Raises JobError."""
    if upload_path.suffix.lower() != ".zip":
        return upload_path.parent, [upload_path]

    extract_root = upload_path.parent / "extracted"
    try:
        extract_zip_safely(upload_path, extract_root)
    except UnsafeArchive as exc:
        raise JobError(f"Rejected archive: {exc}")
    except zipfile.BadZipFile:
        raise JobError("That file is not a readable ZIP archive.")

    pdfs = find_pdfs(extract_root)
    if not pdfs:
        raise JobError("No PDFs found in that archive.")
    if len(pdfs) > MAX_PDFS:
        raise JobError(f"Archive holds {len(pdfs)} PDFs (limit {MAX_PDFS}).")
    return extract_root, pdfs


def process_upload(job_dir: Path, upload_path: Path, options: dict,
                   progress=lambda **_: None) -> dict:
    """Parse everything in the upload and build the result zip.

    `progress` is called with keyword updates (total, completed, ok, current,
    log) as work advances. Returns a result dict; raises JobError on failure.
    """
    is_zip = upload_path.suffix.lower() == ".zip"
    output_dir = job_dir / "output"

    progress(phase="extracting" if is_zip else "parsing")
    extract_root, pdfs = collect_pdfs(upload_path)
    progress(phase="parsing", total=len(pdfs), completed=0, ok=0)

    # Parse each PDF. One bad file fails only its own entry.
    report = []
    logs = []
    ok_count = 0
    used_dirs = set()

    for index, pdf_path in enumerate(pdfs):
        rel = pdf_path.relative_to(extract_root)
        progress(current=rel.as_posix())
        if is_zip:
            # foo/bar.pdf -> foo/bar/ , de-duplicated if two names collide
            # (e.g. "a.pdf" and "a.PDF" in the same directory).
            out_dir = output_dir / rel.parent / rel.stem
            suffix = 1
            while out_dir in used_dirs:
                suffix += 1
                out_dir = output_dir / rel.parent / f"{rel.stem}_{suffix}"
            used_dirs.add(out_dir)
        else:
            # Single PDF: keep the original flat layout in the zip.
            out_dir = output_dir

        ok, log = parse_one(pdf_path, out_dir, **options)
        if ok:
            ok_count += 1
        report.append({
            "source": rel.as_posix(),
            "output": out_dir.relative_to(output_dir).as_posix() or ".",
            "status": "ok" if ok else "failed",
            "log": log,
        })
        logs.append(f"[{'ok' if ok else 'FAILED'}] {rel.as_posix()}"
                    + ("" if ok else f"\n{log}"))
        progress(completed=index + 1, ok=ok_count, log="\n\n".join(logs))

    if ok_count == 0:
        detail = "\n\n".join(logs)
        raise JobError(f"Parsing failed for every PDF.\n\n{detail}", 500)

    progress(phase="zipping", current=None)
    if is_zip:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "_batch_report.json").write_text(
            json.dumps({"total": len(pdfs), "ok": ok_count, "files": report},
                       indent=2, ensure_ascii=False)
        )

    zip_path = job_dir / f"{upload_path.stem}_output.zip"
    tmp_zip = zip_path.with_suffix(".zip.part")
    with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for item in output_dir.rglob("*"):
            if item.is_file():
                zf.write(item, item.relative_to(output_dir))
    # Renamed into place so /download never serves a half-written zip.
    os.replace(tmp_zip, zip_path)

    return {
        "filename": upload_path.name,
        "log": "\n\n".join(logs),
        "total": len(pdfs) if is_zip else 0,
        "ok": ok_count,
    }


def remove_inputs(job_dir: Path) -> None:
    """Free disk once a job is finished: only the result zip is needed."""
    shutil.rmtree(job_dir / "input", ignore_errors=True)
    shutil.rmtree(job_dir / "output", ignore_errors=True)


# --------------------------------------------------------------------------
# Async jobs
#
# State lives in <job_dir>/status.json rather than in memory, because gunicorn
# runs several worker processes: the upload and the status polls can land on
# different workers. The worker that accepted the upload runs the job in a
# background thread and rewrites status.json as it goes.
# --------------------------------------------------------------------------

STATUS_FILE = "status.json"
TERMINAL_STATES = ("done", "failed")
# Jobs run at once per gunicorn worker; the rest wait as "queued". Parsing is
# CPU-bound (OCR), so more than one per worker mostly just splits the CPU.
JOB_CONCURRENCY = _env_int("JOB_CONCURRENCY", 1)
HEARTBEAT_SECONDS = 10
# A queued/running job whose heartbeat is older than this is reported failed:
# the worker process running it died (restart, OOM kill, redeploy).
STALE_AFTER_SECONDS = _env_int("JOB_STALE_SECONDS", 90)

_job_slots = threading.BoundedSemaphore(JOB_CONCURRENCY)


def _write_json_atomic(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    os.replace(tmp, path)


def read_status(job_id: str):
    """Load a job's status, or None if there is no such job."""
    path = RUNS_DIR / job_id / STATUS_FILE
    try:
        status = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if (status.get("state") not in TERMINAL_STATES
            and time.time() - status.get("heartbeat", 0) > STALE_AFTER_SECONDS):
        status["state"] = "failed"
        status["error"] = ("The server stopped while this job was running "
                           "(restart or crash). Please upload the file again.")
    return status


class Job:
    """Owns one job's status.json while the job runs in this process."""

    def __init__(self, job_id: str, job_dir: Path, filename: str):
        self.job_id = job_id
        self.path = job_dir / STATUS_FILE
        self._lock = threading.Lock()
        now = time.time()
        self.status = {
            "job_id": job_id,
            "state": "queued",
            "phase": None,
            "filename": filename,
            "created": now,
            "heartbeat": now,
            "total": 0,
            "completed": 0,
            "ok": 0,
            "current": None,
            "log": "",
            "error": None,
        }
        self._flush()

    def _flush(self) -> None:
        _write_json_atomic(self.path, self.status)

    def update(self, **changes) -> None:
        with self._lock:
            self.status.update(changes)
            self.status["heartbeat"] = time.time()
            self._flush()


def _run_job(job: Job, job_dir: Path, upload_path: Path, options: dict) -> None:
    stop = threading.Event()

    def beat():
        while not stop.wait(HEARTBEAT_SECONDS):
            job.update()

    threading.Thread(target=beat, daemon=True).start()
    try:
        with _job_slots:
            job.update(state="running")
            result = process_upload(job_dir, upload_path, options,
                                    progress=job.update)
        # total is 0 for a single PDF, which tells the page not to show a count.
        job.update(state="done", phase=None, current=None, log=result["log"],
                   total=result["total"], ok=result["ok"],
                   download_url=f"/download/{job.job_id}")
    except JobError as exc:
        job.update(state="failed", current=None, error=str(exc))
    except Exception as exc:  # never leave a job stuck in "running"
        app.logger.exception("job %s crashed", job.job_id)
        job.update(state="failed", current=None,
                   error=f"Internal error: {exc.__class__.__name__}")
    finally:
        stop.set()
        remove_inputs(job_dir)


def _json_error(message: str, status: int):
    return jsonify({"error": message}), status


@app.errorhandler(413)
def upload_too_large(_exc):
    """Werkzeug aborts oversized uploads before the view sees the request.

    Without this the client gets Flask's bare 413 page -- or, because the
    response goes out while the browser is still sending the body, what looks
    like a dropped connection. Answer with a real explanation instead (JSON
    for the async API, the normal page for the plain form).
    """
    limit = MAX_UPLOAD_BYTES // (1024 * 1024)
    message = (f"That upload is over the {limit} MB limit. Split the archive "
               f"into smaller ZIPs, or raise MAX_UPLOAD_MB on the server (and "
               f"the matching body-size limit on the proxy in front of it).")
    if request.path.startswith("/jobs"):
        return _json_error(message, 413)
    return render(error=message), 413


@app.get("/")
def index():
    return render()


@app.post("/jobs")
def create_job():
    """Accept an upload, start parsing in the background, return at once.

    Responds 202 with {"job_id", "status_url"}; poll status_url until its
    "state" is "done" (then fetch "download_url") or "failed" (see "error").
    """
    try:
        options = parse_options(request.form)
        job_id, job_dir, upload_path = accept_upload(request.files.get("pdf"))
    except JobError as exc:
        return _json_error(str(exc), exc.status)

    job = Job(job_id, job_dir, upload_path.name)
    threading.Thread(target=_run_job, args=(job, job_dir, upload_path, options),
                     name=f"job-{job_id}", daemon=True).start()

    status_url = url_for("job_status", job_id=job_id)
    return jsonify({"job_id": job_id, "status_url": status_url}), 202, {
        "Location": status_url}


@app.get("/jobs/<job_id>")
def job_status(job_id):
    if not job_id.isalnum():
        return _json_error("Invalid job id.", 400)
    status = read_status(job_id)
    if status is None:
        return _json_error("No such job (it may have expired).", 404)
    resp = jsonify(status)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.post("/run")
def run():
    """Synchronous fallback for the plain HTML form (JavaScript disabled).

    Holds the request open for the whole parse, so big uploads can hit proxy
    or gunicorn timeouts -- the page uses /jobs instead whenever it can.
    """
    job_dir = None
    try:
        options = parse_options(request.form)
        job_id, job_dir, upload_path = accept_upload(request.files.get("pdf"))
        result = process_upload(job_dir, upload_path, options)
    except JobError as exc:
        if job_dir is not None:
            shutil.rmtree(job_dir, ignore_errors=True)
        return render(error=str(exc)), exc.status
    remove_inputs(job_dir)
    return render(result={"job_id": job_id, **result})


@app.get("/download/<job_id>")
def download(job_id):
    if not job_id.isalnum():
        abort(400)
    job_dir = RUNS_DIR / job_id
    zips = list(job_dir.glob("*_output.zip")) if job_dir.exists() else []
    if not zips:
        abort(404)
    return send_file(zips[0], as_attachment=True, download_name=zips[0].name)


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5000"))
    debug = os.environ.get("DEBUG", "0") == "1"
    # threaded=True so status polls are answered while an upload is in flight.
    app.run(host=host, port=port, debug=debug, threaded=True)
