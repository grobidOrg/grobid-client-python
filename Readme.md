# GROBID Client Python

[![PyPI version](https://badge.fury.io/py/grobid_client_python.svg)](https://badge.fury.io/py/grobid_client_python)
[![SWH](https://archive.softwareheritage.org/badge/origin/https://github.com/kermitt2/grobid_client_python/)](https://archive.softwareheritage.org/browse/origin/https://github.com/kermitt2/grobid_client_python/)
[![License](http://img.shields.io/:license-apache-blue.svg)](http://www.apache.org/licenses/LICENSE-2.0.html)

A simple, efficient Python client for [GROBID](https://github.com/kermitt2/grobid) REST services that provides
concurrent processing capabilities for PDF documents, reference strings, and patents.

## 📋 Table of Contents

- [Features](#-features)
- [Prerequisites](#-prerequisites)
- [Installation](#-installation)
- [Quick Start](#-quick-start)
- [Usage](#-usage)
    - [Command Line Interface](#command-line-interface)
    - [Python Library](#python-library)
- [Configuration](#-configuration)
- [Services](#-services)
- [Testing](#-testing)
- [Performance](#-performance)
- [Development](#-development)
- [License](#-license)

## ✨ Features

- **Concurrent Processing**: Efficiently process multiple documents in parallel
- **Flexible Input**: Process PDF files, text files with references, and XML patents
- **Configurable**: Customizable server settings, timeouts, and processing options
- **Command Line & Library**: Use as a standalone CLI tool or import into your Python projects
- **Coordinate Extraction**: Optional PDF coordinate extraction for precise element positioning
- **Sentence Segmentation**: Layout-aware sentence segmentation capabilities
- **JSON Output**: Convert TEI XML output to structured JSON format with CORD-19-like structure
- **Markdown Output**: Convert TEI XML output to clean Markdown format with structured sections
- **Type Hints**: Ships inline type annotations and a `py.typed` marker (PEP 561) for static type checking
- **Archive Streaming**: Process files directly from `.zip`/`.tar`/`.tar.gz` archives without fully decompressing them
- **S3 Streaming**: Read PDFs and zips straight from `s3://` (range-streamed, no full download) with the optional `[s3]` extra
- **Hugging Face Inputs**: Read PDFs and zips straight from a dataset or a bucket (`hf://datasets/...`, `hf://buckets/...`) with the optional `[hf]` extra
- **OCR of Scanned PDFs**: Read the pages of the PDFs GROBID finds no text in, on this machine, with the optional `[ocr]` extra
- **In-Memory Documents**: Send PDFs held as bytes straight to GROBID, without writing them to disk first
- **Typed Areas**: Send the layout of each PDF (figures, tables, areas to ignore) along with it, from pre-computed files or a layout server

## 📋 Prerequisites

- **Python**: 3.10 - 3.15 (tested versions)
- **GROBID Server**: A running GROBID service instance
    - Local installation: [GROBID Documentation](http://grobid.readthedocs.io/)
    - Docker: `docker run -t --rm -p 8070:8070 lfoppiano/grobid:0.8.2`
    - Default server: `http://localhost:8070`
    - Online demo: https://lfoppiano-grobid.hf.space (usage limits apply), more
      details [here](https://grobid.readthedocs.io/en/latest/getting_started/#using-grobid-from-the-cloud).


> [!IMPORTANT]
> GROBID supports Windows only through Docker containers. See
> the [Docker documentation](https://grobid.readthedocs.io/en/latest/Grobid-docker/) for details.

## 🚀 Installation

Choose one of the following installation methods:

### PyPI (Recommended)

```bash
pip install grobid-client-python

# to stream inputs directly from S3 (s3:// URIs), install the optional 's3' extra:
pip install "grobid-client-python[s3]"

# to read inputs from Hugging Face datasets and buckets (hf:// URIs), install the optional 'hf' extra:
pip install "grobid-client-python[hf]"

# With OCR of scanned PDFs
pip install "grobid-client-python[ocr]"
```

### Development Version

```bash
pip install git+https://github.com/kermitt2/grobid_client_python.git
```

### Local Development

```bash
git clone https://github.com/kermitt2/grobid_client_python
cd grobid_client_python
pip install -e .
```

## ⚡ Quick Start

### Command Line

```bash
# Process PDFs in a directory
grobid_client --input ./pdfs --output ./output processFulltextDocument

# Process with custom server
grobid_client --server https://your-grobid-server.com --input ./pdfs processFulltextDocument
```

### Python Library

```python
from grobid_client.grobid_client import GrobidClient

# Create client instance
client = GrobidClient(config_path="./config.json")

# Process documents
client.process("processFulltextDocument", "/path/to/pdfs", n=10)
```

## 📖 Usage

### Command Line Interface

The client provides a comprehensive CLI with the following syntax:

```bash
grobid_client [OPTIONS] SERVICE
```

#### Available Services

| Service                     | Description                       | Input Format                       |
|-----------------------------|-----------------------------------|------------------------------------|
| `processFulltextDocument`   | Extract full document structure   | PDF files                          |
| `processHeaderDocument`     | Extract document metadata         | PDF files                          |
| `processReferences`         | Extract bibliographic references  | PDF files                          |
| `processCitationList`       | Parse citation strings            | Text files (one citation per line) |
| `processCitationPatentST36` | Process patent citations          | XML ST36 format                    |
| `processCitationPatentPDF`  | Process patent PDFs               | PDF files                          |

#### Common Options

| Option          | Description                                                                 | Default                 |
|-----------------|-----------------------------------------------------------------------------|-------------------------|
| `--input`       | Input: a directory, a file, an archive, a glob pattern, an `s3://` or a `hf://` URI | One of `--input`/`--input-list` |
| `--input-list`  | Text file with one input per line (`#` comments allowed); combinable with `--input` | One of `--input`/`--input-list` |
| `--output`      | Output directory path (the input tree is mirrored under it)                 | Same as input           |
| `--server`      | GROBID server URL                                 | `http://localhost:8070` |
| `--n`           | Concurrency level                                 | 10                      |
| `--config`      | Config file path                                  | Optional                |
| `--force`       | Overwrite existing files                          | False                   |
| `--skip_errors` | Also skip documents that failed in a previous run | False                   |
| `--dynamic-timeout` | When a request times out, send the document again with twice the timeout, up to `max_timeout` | False |
| `--verbose`     | Enable verbose logging                            | False                   |
| `--hf-token`    | Hugging Face token for private or gated `hf://` inputs | `HF_TOKEN`, then `hf auth login` |

#### Processing Options

| Option                       | Description                               |
|------------------------------|-------------------------------------------|
| `--generate_ids`             | Generate random XML IDs                   |
| `--consolidate_header`       | Consolidate header metadata               |
| `--consolidate_citations`    | Consolidate bibliographic references      |
| `--include_raw_citations`    | Include raw citation text                 |
| `--include_raw_affiliations` | Include raw affiliation text              |
| `--tei_coordinates`          | Add PDF coordinates to XML                |
| `--segment_sentences`        | Segment sentences with coordinates        |
| `--flavor`                   | Processing flavor for fulltext extraction |
| `--json`                     | Convert TEI output to JSON format         |
| `--markdown`                 | Convert TEI output to Markdown format     |
| `--typed_area`               | Send the typed areas of each PDF, read from `<name>.typed_areas.json` next to it |
| `--typed_areas_dir`          | Directory of the `<name>.typed_areas.json` files (implies `--typed_area`) |
| `--typed_area_server`        | URL of a layout server to ask the typed areas to (implies `--typed_area`) |
| `--ocr`                      | Read the scanned PDFs, which GROBID finds no text in, with an OCR, and send them again |
| `--ocr_workers`              | Number of pages the OCR reads at the same time (default: half of the cores, at most 4) |
| `--ocr_dir`                  | Directory to keep the PDFs with the text of the OCR in, reused by later runs (implies `--ocr`) |


#### Examples

```bash
# Basic fulltext processing
grobid_client --input ~/documents --output ~/results processFulltextDocument

# High concurrency with coordinates
grobid_client --input ~/pdfs --output ~/tei --n 20 --tei_coordinates processFulltextDocument

# Process with JSON output
grobid_client --input ~/pdfs --output ~/results --json processFulltextDocument

# Process with Markdown output
grobid_client --input ~/pdfs --output ~/results --markdown processFulltextDocument

# Process citations with custom server
grobid_client --server https://grobid.example.com --input ~/citations.txt processCitationList

# Force reprocessing with sentence segmentation and JSON output
grobid_client --input ~/docs --force --segment_sentences --json processFulltextDocument

# Resume an interrupted run without retrying the documents that already failed
grobid_client --input ~/docs --output ~/results --skip_errors processFulltextDocument

# Typed areas, asked to a layout server and kept in ~/areas
grobid_client --input ~/pdfs --output ~/results --typed_areas_dir ~/areas --typed_area_server http://localhost:8000/process processFulltextDocument

# Typed areas, from the files computed beforehand (or kept by the run above)
grobid_client --input ~/pdfs --output ~/results --typed_areas_dir ~/areas processFulltextDocument

# Process PDFs directly from a zip or tar.gz archive (streamed, not fully decompressed)
grobid_client --input ~/papers.zip --output ~/results processFulltextDocument
grobid_client --input ~/papers.tar.gz --output ~/results processFulltextDocument

# --input also accepts glob patterns (quote them so the shell does not expand them)
grobid_client --input "~/papers/*.zip"    --output ~/results processFulltextDocument   # many archives
grobid_client --input "~/data/**/*.pdf"   --output ~/results processFulltextDocument   # PDFs in subdirectories
```

> [!NOTE]
> `--input` accepts a directory, a single file, an **archive**, or a **glob pattern**:
> - **Directories** are processed recursively and the output mirrors the input tree: `~/pdfs/2023/a.pdf` →
>   `~/results/2023/a.grobid.tei.xml` (subdirectories of `--output` are created as needed, and the JSON/Markdown
>   outputs and error files sit next to each TEI file). Archives keep their internal paths the same way.
>   When two inputs of one run would get the same output (`paper.pdf` and `paper.PDF`, or two archives that both
>   hold `doc.pdf`), the first one met keeps the name and the other gets its extension or its archive's name added
>   (`paper.pdf.grobid.tei.xml`, `doc.<archive name>.grobid.tei.xml`); a warning names both.
> - **Archives** (`.zip`, `.tar`, `.tar.gz`/`.tgz`, `.tar.bz2`/`.tbz2`) are streamed: eligible entries are read into
>   memory in chunks of `queue_size` and sent to GROBID straight from there — the archive is never fully decompressed and
>   nothing but the results in `--output` ever touches the disk. If `--output` is omitted, results go to a directory named
>   after the archive (e.g. `papers.zip` → `papers/`).
> - **Glob patterns** (`paper.zip`, `paper*.zip`, `**/paper*.zip`, `**/*.pdf`, …) are expanded with `**` recursion; each
>   match is handled by type (archive → streamed, directory → recursed, file → processed). Quote the pattern so your shell
>   passes it through to the client unexpanded.
> - **S3** (requires `pip install "grobid-client-python[s3]"`): pass an `s3://` object, prefix or glob. A remote zip is
>   **range-streamed** (only its central directory and the entries are fetched — never the whole object); loose remote
>   PDFs are fetched a batch at a time, directly into memory without being written to a local file first. Credentials use
>   the standard AWS chain (env vars / `~/.aws` / IAM role).
>   ```bash
>   grobid_client --input "s3://my-bucket/papers/2021.zip"  --output ~/out processFulltextDocument   # one remote zip
>   grobid_client --input "s3://my-bucket/pdfs/*.pdf"        --output ~/out processFulltextDocument   # loose PDFs
>   grobid_client --input "s3://my-bucket/zips/"             --output ~/out processFulltextDocument   # every object under a prefix
>   ```
> - **Hugging Face** (requires `pip install "grobid-client-python[hf]"`): pass the `hf://` path of a file, a folder or
>   a glob in a **dataset** (`hf://datasets/<user>/<dataset>/...`) or a **bucket** (`hf://buckets/<user>/<bucket>/...`)
>   that holds the documents as files. A folder is read recursively and the output mirrors its tree; a dataset
>   revision can follow its name (`<dataset>@v1.0`). As with S3, a remote zip is range-streamed and loose PDFs are
>   fetched a batch at a time into memory. Only inputs are read from Hugging Face: `--output` is a local directory.
>   ```bash
>   grobid_client --input "hf://datasets/my-org/papers"            --output ~/out processFulltextDocument   # a whole dataset
>   grobid_client --input "hf://datasets/my-org/papers/2021"       --output ~/out processFulltextDocument   # one folder
>   grobid_client --input "hf://datasets/my-org/papers/**/*.pdf"   --output ~/out processFulltextDocument   # a glob
>   grobid_client --input "hf://buckets/my-org/scans/batch-01.zip" --output ~/out processFulltextDocument   # a zip in a bucket
>   ```
>   A public dataset or bucket needs no account. For a **private or gated** one, log in once with `hf auth login`, or
>   set the `HF_TOKEN` environment variable; `--hf-token` (`GrobidClient(hf_token=...)` in Python) passes a token
>   explicitly, but ends up in the shell history. When the source cannot be read, the run stops and says so.
>
> A **manifest of paths** (local, glob, `s3://` or `hf://`, one per line, `#` comments allowed) can be processed together via
> `--input-list paths.txt` (combinable with `--input`).

> [!NOTE]
> **Skipping already handled documents.** By default a re-run skips a document only when its TEI output already exists,
> so documents that failed are sent to GROBID again. Since a failed document generally fails again unless something
> changed, `--skip_errors` also skips the documents for which a previous run left an error file
> (`<name>_<status>.txt`, e.g. `paper_500.txt`) next to the expected TEI output. Drop the flag (or use `--force`) to
> retry them. Error files are kept in sync automatically: the marker is deleted once the document is processed
> successfully, and replaced when the same document fails again with a different status code.

> [!NOTE]
> **Typed areas.** GROBID can be told where the figures and tables of a PDF are, and which areas to leave out,
> instead of finding them by itself: a JSON array of areas, each one
> `{"page": 1, "x": 100, "y": 200, "width": 300, "height": 150, "type": "figure"}` (points, from the upper-left
> corner of the page; `type` is `figure`, `table`, `ignore` or `paratext`). The client sends the areas of each PDF
> in the `typedAreas` parameter of `processFulltextDocument`, `processHeaderDocument` and `processReferences`.
> - **From files**: `--typed_area` reads the areas of `paper.pdf` from `paper.typed_areas.json` next to it, and
>   `--typed_areas_dir` from that directory instead, where files are found by the name of the PDF alone, whatever
>   its subdirectory. The file holds the array, or an object with the array under `elements`. Inputs that are not
>   local files (archives, `s3://`, `hf://`) have no directory of their own and need `--typed_areas_dir`.
> - **From a layout server** (a PaddlePaddle layout service, for instance): `--typed_area_server` is the complete URL
>   each PDF is posted to (as the `file` part of a multipart request), and whose JSON answer has the same two forms.
>   The answer is saved as `<name>.typed_areas.json` (in `--typed_areas_dir`, or next to the PDF), so that later
>   runs can do without the server. The layout server gets one request per document in flight: give it as many
>   workers as the concurrency `--n` of the client.
> - **A PDF without typed areas is not processed.** When the file is missing or is not an array of areas, or when
>   the layout server fails, the PDF is not sent to GROBID and is reported as an error with the marker
>   `<name>_424.txt`: the next run takes it up again, as for any other error.
> - The GROBID server must support typed areas: one that does not ignores the parameter, without an error.

> [!NOTE]
> **Scanned PDFs.** GROBID reads the text of a PDF, not its images: it answers `[NO_BLOCKS]` to a scan. With `--ocr`
> (requires `pip install "grobid-client-python[ocr]"`), the client reads the pages of such a PDF with
> [Indra](https://github.com/datalab-to/indra), adds the words to it as invisible text, and sends it to GROBID again.
> - **On this machine**: Indra runs inside the client, on the CPU, and no document is sent to another service. Its
>   models (about 110 MB) are downloaded from Hugging Face the first time. PDFs that GROBID can read never go through it.
> - **`--ocr_workers`** pages are read at the same time, whatever the concurrency `--n`, each on one core. By default,
>   half of the cores are used, and at most 4.
> - **`--ocr_dir`** keeps the PDFs with their text, as `<name>.<hash of the scan>.ocr.pdf`. Later runs take them from
>   there instead of reading the pages again.
> - **When the OCR fails**, the PDF is reported as an error with the marker `<name>_424.txt`. When there is no text on its
>   pages either, the answer of GROBID is kept (`<name>_500.txt`).



### Python Library

#### Basic Usage

```python
from grobid_client.grobid_client import GrobidClient

# Initialize with default localhost server
client = GrobidClient()

# Initialize with custom server
client = GrobidClient(grobid_server="https://your-server.com")

# Initialize with config file
client = GrobidClient(config_path="./config.json")

# Process documents
client.process(
    service="processFulltextDocument",
    input_path="/path/to/pdfs",
    output="/path/to/output",
    n=20
)
```

#### Advanced Usage

```python
# Process with specific options
client.process(
    service="processFulltextDocument",
    input_path="/path/to/pdfs",
    output="/path/to/output",
    n=10,
    generate_ids=True,
    consolidate_header=True,
    tei_coordinates=True,
    segment_sentences=True
)

# Process with JSON output
client.process(
    service="processFulltextDocument",
    input_path="/path/to/pdfs",
    output="/path/to/output",
    json_output=True
)

# Process with Markdown output
client.process(
    service="processFulltextDocument",
    input_path="/path/to/pdfs",
    output="/path/to/output",
    markdown_output=True
)

# Re-run without retrying the documents that failed before
client.process(
    service="processFulltextDocument",
    input_path="/path/to/pdfs",
    output="/path/to/output",
    force=False,
    skip_errors=True
)

# Send the typed areas of each PDF, asked to a layout server and kept in /path/to/areas
client.process(
    service="processFulltextDocument",
    input_path="/path/to/pdfs",
    output="/path/to/output",
    typed_areas_dir="/path/to/areas",
    typed_area_server="http://localhost:8000/process"
)

# Process citation lists
client.process(
    service="processCitationList",
    input_path="/path/to/citations.txt",
    output="/path/to/output"
)

# Read the scanned PDFs too, with an OCR (pip install "grobid-client-python[ocr]")
client = GrobidClient(ocr=True)
client.process(
    service="processFulltextDocument",
    input_path="/path/to/pdfs",
    output="/path/to/output"
)
```

#### Processing a PDF from memory

A PDF that is already in memory - downloaded from an API, read from a database or an object store - can be sent
directly, without writing it to a temporary file first. `process_pdf` takes either a path or the document itself, as
`bytes` or as any binary stream, and returns the TEI as a string:

```python
import io
import requests

pdf = io.BytesIO(requests.get("https://example.org/paper.pdf").content)
pdf.name = "paper.pdf"          # optional, see below

name, status, tei = client.process_pdf(
    service="processFulltextDocument",
    pdf_file=pdf,
    consolidate_header=True,
    tei_coordinates=True
)

if status == 200:
    print(tei)
```

There is no flag to say where the document comes from: the object itself says it. A document also carries its own name,
taken from the `name` attribute that `open()` sets on files and that can be set on anything else, `io.BytesIO` included.
The name identifies the document in the request sent to GROBID, in the logs, and as the first element of the result, so
documents processed this way stay distinguishable. Bytes passed on their own have nothing to be named after and fall
back to `document.pdf`.

Several documents can be sent concurrently with `process_documents`, which runs them through the same thread pool the
file-based processing uses:

```python
results = client.process_documents(
    service="processFulltextDocument",
    documents=[pdf1, pdf2, "/path/to/paper3.pdf"],
    n=10                            # documents sent concurrently
)

for name, status, tei in results:
    ...
```

Documents that do not name themselves are named `document-1.pdf`, `document-2.pdf`, ... after their position. Results
come back **in the order the documents were given**, not in completion order, so they can be zipped back onto whatever
the caller has them keyed by. A document that fails does not stop the others: its own entry carries the error status.

Before an in-memory run starts (this includes archive, `s3://` and `hf://` streaming), the client asks the server's `/api/health`
how many engines it actually has and logs a warning when the requested concurrency `n` exceeds them - the surplus
requests would only queue on the server or bounce as 503 - and an info message when engines would sit idle. The check is
advisory: a server without the endpoint (older GROBID) never blocks the run.

> [!NOTE]
> Both return the TEI instead of writing it to disk, so the caller decides what to do with it. Use `process()` for the
> directory-oriented processing with resume and JSON/Markdown conversion.

### Standalone Conversion Tools

The library includes standalone scripts to convert TEI XML files to other formats without using the main client or server.

#### TEI to JSON Converter

Converts TEI XML files to the structured JSON format (similar to `--json` option).

```bash
# Convert a single file
python -m grobid_client.format.TEI2LossyJSON_cli --input path/to/file.tei.xml --output path/to/output.json

# Convert with verbose logging
python -m grobid_client.format.TEI2LossyJSON_cli --input path/to/file.tei.xml --verbose
```

#### TEI to Markdown Converter

Converts TEI XML files to Markdown format (similar to `--markdown` option).

```bash
# Convert a single file
python -m grobid_client.format.TEI2Markdown_cli --input path/to/file.tei.xml --output path/to/output.md
```


## ⚙️ Configuration

Configuration can be provided via a JSON file. When using the CLI, the `--server` argument overrides the config file
settings.

### Default Configuration

```json
{
  "grobid_server": "http://localhost:8070",
  "sleep_time": 5,
  "timeout": 180,
  "dynamic_timeout": false,
  "max_timeout": 720,
  "ocr": false,
  "ocr_workers": null,
  "ocr_dir": null,
  "coordinates": [
    "title",
    "persName",
    "affiliation",
    "orgName",
    "formula",
    "figure",
    "ref",
    "biblStruct",
    "head",
    "p",
    "s",
    "note"
  ]
}
```

### Configuration Parameters

| Parameter       | Description                                                                                                      | Default                 |
|-----------------|------------------------------------------------------------------------------------------------------------------|-------------------------|
| `grobid_server` | GROBID server URL                                                                                                | `http://localhost:8070` |
| `queue_size`    | Number of files queued per processing chunk. See [Choosing a queue size](#choosing-a-queue-size). | 1000 for local directories, 1.2 × `n` for archives, S3 and Hugging Face |
| `sleep_time`    | Wait time when server is busy (seconds)                                                                          | 5                       |
| `timeout`       | Client-side timeout (seconds)                                                                                    | 180                     |
| `dynamic_timeout` | Send a document that timed out again, with a longer timeout. See [Dynamic timeout](#dynamic-timeout).          | `false`                 |
| `max_timeout`   | The longest timeout `dynamic_timeout` raises to (seconds)                                                        | 720                     |
| `ocr`           | Read the PDFs GROBID finds no text in with an OCR, and send them again (needs the `[ocr]` extra)                  | `false`                 |
| `ocr_workers`   | Number of pages the OCR reads at the same time. When unset, half of the cores, at most 4                         | `null`                  |
| `ocr_dir`       | Directory to keep the PDFs with the text of the OCR in, reused by later runs (turns `ocr` on)                    | `null`                  |
| `coordinates`   | XML elements for coordinate extraction                                                                           | See above               |
| `logging`       | Logging configuration (level, format, file output)                                                              | See Logging section     |

> [!TIP]
> Since version 0.0.12, the config file is optional. The client will use default localhost settings if no configuration
> is provided.

### Dynamic timeout

A request that takes longer than `timeout` is given up and its document is reported as an `HTTP 408` error. With
`--dynamic-timeout` (or `"dynamic_timeout": true` in the config file, or `GrobidClient(dynamic_timeout=True)`), the
client adapts instead:

- the document is sent again with **twice the timeout**: 180, then 360, then 720 seconds with the defaults;
- the raised timeout is **kept for the requests that follow**, of every worker: a server slow enough to time out once
  is likely to do so again;
- the timeout is never raised above `max_timeout` (720 seconds by default). A document that still times out there is
  reported as an `HTTP 408` error, as without the option.

```bash
grobid_client --input ~/documents --output ~/results --dynamic-timeout processFulltextDocument
```

GROBID keeps working on a request the client has given up, so a document that is sent again adds to the load of the
server for a while. If most documents time out, lower the concurrency `--n` or set a longer `timeout` from the start
rather than relying on this option.

### Choosing a queue size

`queue_size` controls how many files are grouped into one processing chunk. It is a memory knob, not a
concurrency one: parallelism toward the GROBID server is set by `-n`, and each chunk is processed `n` files at a time.
When `queue_size` is not set, the client picks a sensible default per input type (see the table above); set it
explicitly only if you need to override that. A few guidelines:

- **Never set it below `n`.** Effective parallelism is `min(n, queue_size)`: a queue smaller than the thread pool
  leaves workers idle. A bit of headroom above `n` (the default streaming value is 1.2 × `n`) keeps the pool busy.
- **Results are written as they complete.** Each output file lands on disk as soon as its document has been
  processed, whatever the queue size, so an interrupted run only loses the documents that were in flight
  (already-written results are skipped on re-run unless `--force` is used).
- **Local PDF directories:** the queue holds only file paths (each file is opened when it is sent), so large values
  are essentially free — the default is 1000. At the end of each chunk the pool waits for its slowest document, so a
  large queue keeps the workers busy.
- **Archives (zip/tar), S3 and Hugging Face:** each chunk is read or downloaded *into memory* before processing starts, so peak RAM
  grows with `queue_size × average file size`. Keep it moderate — the 1.2 × `n` default is a safe floor; going up to
  a few multiples of `n` (e.g. 2–5 ×) trades memory for slightly better throughput around chunk boundaries.

> [!WARNING]
> **Citation consolidation and the `timeout` setting.** When `--consolidate_citations` (or `consolidate_citations=True`)
> is enabled, GROBID queries external services (e.g. CrossRef) to enrich the extracted references. This is considerably
> slower than a plain extraction, and a low `timeout` frequently causes `HTTP 408 (Request Timeout)` errors.
> Set the `timeout` to at least **120 seconds (2-3 minutes recommended)** when consolidating citations. The client emits
> a warning when consolidation is requested with a timeout below 120 seconds. With `--dynamic-timeout` the client
> raises the timeout by itself when a request times out: see [Dynamic timeout](#dynamic-timeout).
> See [issue #54](https://github.com/grobidOrg/grobid-client-python/issues/54).

### Logging Configuration

The client provides configurable logging with different verbosity levels. By default, only essential statistics and warnings are shown.

#### Logging Behavior

- **Without `--verbose`**: Shows only essential information and warnings/errors
- **With `--verbose`**: Shows detailed processing information at INFO level

#### Always Visible Output

The following information is always displayed regardless of the `--verbose` flag:

```bash
Found 1000 file(s) to process
Processing completed: 950 out of 1000 files processed
Errors: 50 out of 1000 files processed
Processing completed in 120.5 seconds
```

#### Verbose Output (`--verbose`)

When the `--verbose` flag is used, additional detailed information is displayed:

- Server connection status
- Individual file processing details
- JSON conversion messages
- Detailed error messages
- Processing progress information

#### Examples

```bash
# Clean output - only essential statistics
grobid_client --input pdfs/ processFulltextDocument
# Output:
# Found 1000 file(s) to process
# Processing completed: 950 out of 1000 files processed
# Errors: 50 out of 1000 files processed
# Processing completed in 120.5 seconds

# Verbose output - detailed processing information
grobid_client --input pdfs/ --verbose processFulltextDocument
# Output includes all essential stats PLUS:
# GROBID server http://localhost:8070 is up and running
# JSON file example.json does not exist, generating JSON from existing TEI...
# Successfully created JSON file: example.json
# ... and other detailed processing information
```

#### Configuration File Logging

The config file can include logging settings:

```json
{
    "grobid_server": "http://localhost:8070",
    "logging": {
        "level": "WARNING",
        "format": "%(asctime)s - %(levelname)s - %(message)s",
        "console": true,
        "file": null
    }
}
```

**Note**: The `--verbose` command line flag always takes precedence over configuration file logging settings.
Without `--verbose` the client never logs above `WARNING`: a `"level": "INFO"` in the config file is treated as
`WARNING`, so that a run stays quiet unless detail is asked for on the command line. `DEBUG` is honoured as written.

## 🔬 Services

### Fulltext Document Processing

Extracts complete document structure including headers, body text, figures, tables, and references.

```bash
grobid_client --input pdfs/ --output results/ processFulltextDocument
```

### JSON Output Format

When using the `--json` flag, the client converts TEI XML output to a structured JSON format similar to CORD-19. This provides:

- **Structured Bibliography**: Title, authors, DOI, publication date, journal information
- **Body Text**: Paragraphs and sentences with metadata and reference annotations
- **Figures and Tables**: Structured JSON format for tables with headers, rows, and metadata
- **Reference Information**: In-text citations with offsets and targets

#### JSON Structure

```json
{
  "level": "paragraph",
  "biblio": {
    "title": "Document Title",
    "authors": [
      "Author 1",
      "Author 2"
    ],
    "doi": "10.1000/example",
    "publication_date": "2023-01-01",
    "journal": "Journal Name",
    "abstract": [
      ...
    ]
  },
  "body_text": [
    {
      "id": "p_12345",
      "text": "Paragraph text with citations [1].",
      "head_section": "Introduction",
      "refs": [
        {
          "type": "bibr",
          "target": "b1",
          "text": "[1]",
          "offset_start": 25,
          "offset_end": 28
        }
      ]
    }
  ],
  "figures_and_tables": [
    {
      "id": "table_1",
      "type": "table",
      "label": "Table 1",
      "head": "Sample Data",
      "content": {
        "headers": [
          "Header 1",
          "Header 2"
        ],
        "rows": [
          [
            "Value 1",
            "Value 2"
          ]
        ],
        "metadata": {
          "row_count": 1,
          "column_count": 2,
          "has_headers": true
        }
      }
    }
  ]
}
```

#### Usage Examples

```bash
# Generate both TEI and JSON outputs
grobid_client --input pdfs/ --output results/ --json processFulltextDocument

# JSON output with coordinates and sentence segmentation
grobid_client --input pdfs/ --output results/ --json --tei_coordinates --segment_sentences processFulltextDocument
```

```python
# Python library usage
client.process(
    service="processFulltextDocument",
    input_path="/path/to/pdfs",
    output="/path/to/output",
    json_output=True
)
```

> [!NOTE]
> When using `--json`, the `--force` flag only checks for existing TEI files. If a TEI file is rewritten (due to
`--force`), the corresponding JSON file is automatically rewritten as well.

### Markdown Output Format

When using the `--markdown` flag, the client converts TEI XML output to a clean, readable Markdown format. This
provides:

- **Structured Sections**: Title, Authors, Affiliations, Publication Date, Fulltext, Annex, and References
- **Clean Formatting**: Human-readable format suitable for documentation and sharing
- **Preserved Content**: All text content with proper section organization
- **Reference Formatting**: Bibliographic references in a readable format

#### Markdown Structure

The generated Markdown follows this structure:

```markdown
# Document Title

## Authors

- Author Name 1
- Author Name 2

## Affiliations

- Affiliation 1
- Affiliation 2

## Publication Date

January 1, 2023

## Fulltext

### Introduction

Content of the introduction section...

### Methods

Content of the methods section...

## Annex

### Acknowledgements

Acknowledgement text...

### Competing Interests

Competing interests statement...

## References

**[1]** Paper Title. *Author Name*. *Journal Name* (2023).
**[2]** Another Paper. *Author et al.*. *Conference* (2022).
```

#### Usage Examples

```bash
# Generate both TEI and Markdown outputs
grobid_client --input pdfs/ --output results/ --markdown processFulltextDocument

# Markdown output with coordinates and sentence segmentation
grobid_client --input pdfs/ --output results/ --markdown --tei_coordinates --segment_sentences processFulltextDocument
```

```python
# Python library usage
client.process(
    service="processFulltextDocument",
    input_path="/path/to/pdfs",
    output="/path/to/output",
    markdown_output=True
)
```

> [!NOTE]
> When using `--markdown`, the `--force` flag only checks for existing TEI files. If a TEI file is rewritten (due to `--force`), the corresponding Markdown file is automatically rewritten as well.

### Header Document Processing

Extracts only document metadata (title, authors, abstract, etc.).

```bash
grobid_client --input pdfs/ --output headers/ processHeaderDocument
```

### Reference Processing

Extracts and structures bibliographic references from documents.

```bash
grobid_client --input pdfs/ --output refs/ processReferences
```

### Citation List Processing

Parses raw citation strings from text files.

```bash
grobid_client --input citations.txt --output parsed/ processCitationList
```

> [!TIP]
> For citation lists, input should be text files with one citation string per line.

## 🧪 Testing

The project includes comprehensive unit and integration tests using pytest.

### Running Tests

```bash
# Install development dependencies
pip install -e .[dev]

# Run all tests
pytest

# Run with coverage
pytest --cov=grobid_client

# Run specific test file
pytest tests/test_client.py

# Run with verbose output
pytest -v
```

### Test Structure

- `tests/test_client.py` - Unit tests for the base API client
- `tests/test_grobid_client.py` - Unit tests for the GROBID client
- `tests/test_integration.py` - Integration-style tests of the processing flow (the server is mocked; no GROBID instance is needed)
- `tests/conftest.py` - Test configuration and fixtures

### Continuous Integration

Tests are automatically run via GitHub Actions on:

- Push to main branch
- Pull requests
- Multiple Python versions (3.10-3.15)

## 📊 Performance

Benchmark results for processing **136 PDFs** (3,443 pages total, ~25 pages per PDF) on Intel Core i7-4790K CPU 4.00GHz:

| Concurrency | Runtime (s) | s/PDF | PDF/s |
|-------------|-------------|-------|-------|
| 1           | 209.0       | 1.54  | 0.65  |
| 2           | 112.0       | 0.82  | 1.21  |
| 3           | 80.4        | 0.59  | 1.69  |
| 5           | 62.9        | 0.46  | 2.16  |
| 8           | 55.7        | 0.41  | 2.44  |
| 10          | 55.3        | 0.40  | 2.45  |

![Runtime Plot](resources/20180928112135.png)

### Additional Benchmarks

- **Header processing**: 3.74s for 136 PDFs (36 PDF/s) with n=10
- **Reference extraction**: 26.9s for 136 PDFs (5.1 PDF/s) with n=10
- **Citation parsing**: 4.3s for 3,500 citations (814 citations/s) with n=10

## 🛠️ Development

### Setting Up Development Environment

```bash
# Clone the repository
git clone https://github.com/kermitt2/grobid_client_python
cd grobid_client_python

# Create virtual environment
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate

# Install in development mode with test dependencies
pip install -e .[dev]
```

### Creating a New Release

The project uses `bump-my-version` for version management:

```bash
# Install bump-my-version
pip install bump-my-version

# Bump version (patch, minor, or major)
bump-my-version bump patch

# The release will be automatically published to PyPI
```

### Contributing

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/amazing-feature`)
3. Make your changes
4. Add tests for new functionality
5. Run the test suite (`pytest`)
6. Commit your changes (`git commit -m 'Add amazing feature'`)
7. Push to the branch (`git push origin feature/amazing-feature`)
8. Open a Pull Request

## 📄 License

Distributed under the [Apache 2.0 License](http://www.apache.org/licenses/LICENSE-2.0). See `LICENSE` for more
information.

## 👥 Authors & Contact

**Main Author**: Patrice Lopez (patrice.lopez@science-miner.com)  
**Maintainer**: Luca Foppiano (luca@sciencialab.com)

## 🔗 Links

- [GROBID Documentation](https://grobid.readthedocs.io/)
- [PyPI Package](https://pypi.org/project/grobid-client-python/)
- [GitHub Repository](https://github.com/kermitt2/grobid_client_python)
- [Issue Tracker](https://github.com/kermitt2/grobid_client_python/issues)
