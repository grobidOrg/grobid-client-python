"""
Inputs read from Hugging Face: hf://datasets/... and hf://buckets/...

A dataset or a bucket holding PDFs (or zips of them) is listed and read
through huggingface_hub's file system, and its files take the route the
s3:// ones take: fetched into memory a chunk at a time, named after their
path under the listed folder. A private or gated source needs a token: the
one passed (hf_token / --hf-token), else HF_TOKEN or `hf auth login`, and
when none gives access the error says how to authenticate.

The Hub is replaced by FakeHub below: these tests need no network.
"""
import io
import os
import re
import sys
import zipfile
from unittest.mock import Mock, patch

import pytest

huggingface_hub = pytest.importorskip("huggingface_hub")
from huggingface_hub import errors as hub_errors  # noqa: E402

from grobid_client import grobid_client as gc_module  # noqa: E402
from grobid_client.grobid_client import GrobidClient, HubAccessError  # noqa: E402

DATASET = "hf://datasets/acme/papers"
BUCKET = "hf://buckets/acme/scans"


def _hub_error(cls, status=404):
    return cls("the Hub's own, long message", response=Mock(status_code=status, headers={}))


def _glob_regex(pattern):
    """Translate a glob into a regex where only ** crosses a '/'."""
    out = ""
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out + r"\Z")


class FakeHub:
    """Stands in for HfFileSystem.

    `files` maps a path without its scheme (datasets/acme/papers/a.pdf) to its
    bytes. A path under one of the `unreachable` roots fails the way a private
    or missing repository does: FileNotFoundError caused by the given error.
    A path under one of the `gated` roots is listed and opened as any other,
    and fails when its bytes are read, the way a gated repository does for
    who has not been given access.
    """

    def __init__(self, files, unreachable=None, gated=None):
        self.files = dict(files)
        self.unreachable = dict(unreachable or {})
        self.gated = dict(gated or {})
        self.requests = []
        self.reads = 0

    @staticmethod
    def _key(path):
        return (path[len("hf://"):] if path.startswith("hf://") else path).rstrip("/")

    def _reach(self, key):
        self.requests.append(key)
        if key.count("/") < 2:
            raise NotImplementedError("Access to repositories lists is not implemented.")
        for root, error in self.unreachable.items():
            if key == root or key.startswith(root + "/"):
                raise FileNotFoundError(key) from error

    def invalidate_cache(self, path=None):
        pass

    def info(self, path):
        key = self._key(path)
        self._reach(key)
        if key in self.files:
            return {"name": key, "type": "file"}
        if any(name.startswith(key + "/") for name in self.files):
            return {"name": key, "type": "directory"}
        raise FileNotFoundError(key)

    def find(self, path):
        key = self._key(path)
        self._reach(key)
        return sorted(name for name in self.files if name.startswith(key + "/"))

    def glob(self, path, detail=False):
        regex = _glob_regex(self._key(path))
        found = {name: {"name": name, "type": "file"} for name in self.files if regex.match(name)}
        # like the real one, a glob also matches folders
        for name in self.files:
            parent = name.rsplit("/", 1)[0]
            if regex.match(parent):
                found[parent] = {"name": parent, "type": "directory"}
        return found if detail else sorted(found)

    def open(self, path, mode="rb"):
        key = self._key(path)
        self._reach(key)
        if key not in self.files:
            raise FileNotFoundError(key)
        stream = io.BytesIO(self.files[key])
        for root, error in self.gated.items():
            if key.startswith(root + "/"):
                stream = _Refusing(self, error)
        return stream


class _Refusing(io.BytesIO):
    """A file that was opened, and whose bytes the Hub refuses to send."""

    def __init__(self, hub, error):
        super().__init__(b"")
        self.hub = hub
        self.error = error

    def _refuse(self, *args, **kwargs):
        self.hub.reads += 1
        raise self.error

    read = readinto = read1 = readline = _refuse


def _client(hub=None, queue_size=1000, **kwargs):
    with patch.object(GrobidClient, "_test_server_connection", return_value=(True, 200)):
        with patch.object(GrobidClient, "_configure_logging"):
            client = GrobidClient(check_server=False, **kwargs)
    client.logger = Mock()
    client.config["queue_size"] = queue_size
    if hub is not None:
        client._hf_fs_instance = hub
    return client


def _fake_post(url, files=None, data=None, headers=None, timeout=None):
    response = Mock()
    response.text = "<TEI>ok</TEI>"
    return response, 200


def _zip_bytes(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buf.getvalue()


def _tei(out):
    found = []
    for root, _, names in os.walk(out):
        for name in names:
            if name.endswith(".grobid.tei.xml"):
                found.append(os.path.relpath(os.path.join(root, name), out).replace(os.sep, "/"))
    return sorted(found)


def _warnings(client):
    return " ".join(str(call) for call in client.logger.warning.call_args_list)


def _errors(client):
    return " ".join(str(call) for call in client.logger.error.call_args_list)


PAPERS = {
    "datasets/acme/papers/README.md": b"# papers",
    "datasets/acme/papers/.gitattributes": b"",
    "datasets/acme/papers/2020/a.pdf": b"%PDF-a",
    "datasets/acme/papers/2021/a.pdf": b"%PDF-b",
    "datasets/acme/papers/2021/deep/c.pdf": b"%PDF-c",
}


# ---------------------------------------------------------------------------
# Telling hf:// apart and naming its files
# ---------------------------------------------------------------------------

def test_hf_uris_are_remote():
    c = _client()
    assert c._is_hf(f"{DATASET}/a.pdf") and c._is_remote(f"{DATASET}/a.pdf")
    assert c._is_remote("s3://bucket/a.pdf") and not c._is_hf("s3://bucket/a.pdf")
    assert not c._is_remote("/local/hf:/a.pdf")
    assert c._remote_basename(f"{BUCKET}/in/a.pdf") == "a.pdf"


def test_files_are_named_under_the_folder_they_share():
    c = _client()
    uris = [f"{DATASET}/2020/a.pdf", f"{DATASET}/2021/a.pdf"]
    prefix = c._remote_common_prefix(uris)
    assert prefix == "datasets/acme/papers/"
    assert [c._remote_relative_name(u, prefix) for u in uris] == [
        os.path.join("2020", "a.pdf"), os.path.join("2021", "a.pdf")]


# ---------------------------------------------------------------------------
# Resolving a hf:// input into files
# ---------------------------------------------------------------------------

def test_a_document_is_resolved_without_asking_the_hub():
    hub = FakeHub(PAPERS)
    c = _client(hub)
    assert c._resolve_input_paths(f"{DATASET}/2020/a.pdf") == [f"{DATASET}/2020/a.pdf"]
    assert c._resolve_input_paths(f"{BUCKET}/batch.ZIP") == [f"{BUCKET}/batch.ZIP"]
    assert hub.requests == []


def test_a_repository_named_like_a_document_is_listed():
    """hf://datasets/Oitaaa/GDP.pdf is a real dataset, not a PDF."""
    hub = FakeHub({"datasets/acme/scans.pdf/pdfs/1.pdf": b"%PDF", "buckets/acme/all.zip/2.pdf": b"%PDF"})
    c = _client(hub)
    assert c._resolve_input_paths("hf://datasets/acme/scans.pdf") == ["hf://datasets/acme/scans.pdf/pdfs/1.pdf"]
    assert c._resolve_input_paths("hf://buckets/acme/all.zip") == ["hf://buckets/acme/all.zip/2.pdf"]
    # a model repository has no type in its path: always looked up
    assert c._is_hf_file_path("hf://acme/model/paper.pdf") is False


def test_a_dataset_is_resolved_to_all_its_files():
    c = _client(FakeHub(PAPERS))
    assert c._resolve_input_paths(DATASET) == [f"hf://{name}" for name in sorted(PAPERS)]
    # with or without the trailing slash
    assert c._resolve_input_paths(DATASET + "/") == c._resolve_input_paths(DATASET)


def test_a_folder_is_resolved_to_the_files_under_it():
    c = _client(FakeHub(PAPERS))
    assert c._resolve_input_paths(f"{DATASET}/2021") == [
        f"{DATASET}/2021/a.pdf", f"{DATASET}/2021/deep/c.pdf"]


def test_a_file_with_an_unknown_extension_is_looked_up():
    hub = FakeHub(PAPERS)
    c = _client(hub)
    assert c._resolve_input_paths(f"{DATASET}/README.md") == [f"{DATASET}/README.md"]
    assert hub.requests == ["datasets/acme/papers/README.md"]


def test_a_glob_is_resolved_to_the_matching_files_only():
    hub = FakeHub(dict(PAPERS, **{"datasets/acme/papers/x.pdf/inner.pdf": b"%PDF"}))
    c = _client(hub)
    assert c._resolve_input_paths(f"{DATASET}/202*/*.pdf") == [
        f"{DATASET}/2020/a.pdf", f"{DATASET}/2021/a.pdf"]
    # the folder x.pdf matches the pattern too: only files are kept
    assert c._resolve_input_paths(f"{DATASET}/*.pdf") == []
    assert c._resolve_input_paths(f"{DATASET}/**/*.pdf") == [
        f"{DATASET}/2020/a.pdf", f"{DATASET}/2021/a.pdf", f"{DATASET}/2021/deep/c.pdf",
        f"{DATASET}/x.pdf/inner.pdf"]


def test_buckets_and_revisions_are_resolved_alike():
    hub = FakeHub({
        "buckets/acme/scans/in/a.pdf": b"%PDF",
        "datasets/acme/papers@v1.0/old/b.pdf": b"%PDF",
    })
    c = _client(hub)
    assert c._resolve_input_paths(f"{BUCKET}/in") == [f"{BUCKET}/in/a.pdf"]
    assert c._resolve_input_paths("hf://datasets/acme/papers@v1.0/old") == [
        "hf://datasets/acme/papers@v1.0/old/b.pdf"]


def test_a_missing_folder_is_a_warning():
    c = _client(FakeHub(PAPERS))
    assert c._resolve_input_paths(f"{DATASET}/1999") == []
    assert "does not exist" in _warnings(c)


@pytest.mark.parametrize("uri", ["hf://datasets", "hf://datasets/acme", "hf://datasets/acm*/x"])
def test_the_hub_cannot_be_listed_above_a_repository(uri):
    c = _client(FakeHub(PAPERS))
    assert c._resolve_input_paths(uri) == []
    assert "Invalid hf uri" in _warnings(c)


# ---------------------------------------------------------------------------
# Processing
# ---------------------------------------------------------------------------

def test_a_dataset_folder_is_processed_and_its_tree_mirrored(tmp_path):
    c = _client(FakeHub(PAPERS))
    out = tmp_path / "out"
    with patch.object(GrobidClient, "post", side_effect=_fake_post):
        c.process("processFulltextDocument", DATASET, output=str(out))
    # README.md and .gitattributes are not inputs of the service
    assert _tei(out) == ["2020/a.grobid.tei.xml", "2021/a.grobid.tei.xml", "2021/deep/c.grobid.tei.xml"]
    # nothing but the results is written
    assert sorted(p.name for p in tmp_path.iterdir()) == ["out"]


def test_a_second_run_skips_what_is_done(tmp_path):
    c = _client(FakeHub(PAPERS))
    out = str(tmp_path / "out")
    with patch.object(GrobidClient, "post", side_effect=_fake_post) as post:
        c.process("processFulltextDocument", DATASET, output=out, force=False)
        assert post.call_count == 3
        c.process("processFulltextDocument", DATASET, output=out, force=False)
        assert post.call_count == 3


def test_a_single_document_is_processed(tmp_path):
    c = _client(FakeHub(PAPERS))
    out = str(tmp_path / "out")
    with patch.object(GrobidClient, "post", side_effect=_fake_post):
        c.process("processFulltextDocument", f"{DATASET}/2021/deep/c.pdf", output=out)
    assert _tei(out) == ["c.grobid.tei.xml"]


def test_documents_are_fetched_a_chunk_at_a_time(tmp_path):
    files = {f"buckets/acme/scans/{i}.pdf": b"%PDF" for i in range(5)}
    c = _client(FakeHub(files), queue_size=2)
    sizes = []
    real = GrobidClient.process_batch

    def spy(self, service, input_files, *args, **kwargs):
        sizes.append(len(input_files))
        return real(self, service, input_files, *args, **kwargs)

    with patch.object(GrobidClient, "post", side_effect=_fake_post):
        with patch.object(GrobidClient, "process_batch", spy):
            c.process("processFulltextDocument", BUCKET, output=str(tmp_path / "out"))
    assert sizes == [2, 2, 1]
    assert len(_tei(tmp_path / "out")) == 5


def test_a_zip_is_streamed_from_the_hub(tmp_path):
    hub = FakeHub({"buckets/acme/scans/batch.zip": _zip_bytes({
        "1.pdf": b"%PDF-1", "sub/2.pdf": b"%PDF-2", "note.txt": b"not a pdf"})})
    c = _client(hub)
    out = tmp_path / "out"
    with patch.object(GrobidClient, "post", side_effect=_fake_post):
        c.process("processFulltextDocument", f"{BUCKET}/batch.zip", output=str(out))
    assert _tei(out) == ["1.grobid.tei.xml", "sub/2.grobid.tei.xml"]


def test_only_zips_are_streamed_from_the_hub(tmp_path):
    c = _client(FakeHub({"buckets/acme/scans/batch.tar.gz": b"x"}))
    with pytest.raises(ValueError, match=r"Only \.zip archives"):
        c._open_archive(f"{BUCKET}/batch.tar.gz")


def test_citation_lists_are_read_from_the_hub(tmp_path):
    hub = FakeHub({"datasets/acme/papers/refs/one.txt": b"A. Author. A title. 2020.\n"})
    c = _client(hub)
    out = tmp_path / "out"
    seen = []

    def fake_txt(self, service, txt_file, *args, **kwargs):
        with open(txt_file) as handle:
            seen.append(handle.read())
        return txt_file, 200, "<TEI>refs</TEI>"

    with patch.object(GrobidClient, "process_txt", fake_txt):
        c.process("processCitationList", f"{DATASET}/refs", output=str(out))
    assert seen == ["A. Author. A title. 2020.\n"]
    assert _tei(out) == ["one.grobid.tei.xml"]


def test_local_and_hub_inputs_are_processed_together(tmp_path):
    local = tmp_path / "local"
    local.mkdir()
    (local / "here.pdf").write_bytes(b"%PDF")
    c = _client(FakeHub(PAPERS))
    out = tmp_path / "out"
    with patch.object(GrobidClient, "post", side_effect=_fake_post):
        c.process_paths("processFulltextDocument", [str(local), f"{DATASET}/2020"], output=str(out))
    assert _tei(out) == ["a.grobid.tei.xml", "here.grobid.tei.xml"]


def test_each_store_keeps_its_own_layout(tmp_path):
    """An s3 key and a hf path share no prefix: mixed, neither loses its own."""
    c = _client(FakeHub(PAPERS))
    out = tmp_path / "out"
    opened = {"s3://bucket/pdfs/x/s.pdf": b"%PDF-s", "s3://bucket/pdfs/y/s.pdf": b"%PDF-t"}
    with patch.object(GrobidClient, "post", side_effect=_fake_post):
        with patch.object(GrobidClient, "_s3_open", side_effect=lambda uri: io.BytesIO(opened[uri])):
            c.process_paths("processFulltextDocument", list(opened) + [f"{DATASET}/**/a.pdf"], output=str(out))
    assert _tei(out) == ["2020/a.grobid.tei.xml", "2021/a.grobid.tei.xml",
                         "x/s.grobid.tei.xml", "y/s.grobid.tei.xml"]


# ---------------------------------------------------------------------------
# The token, and what is said when access is refused
# ---------------------------------------------------------------------------

def test_the_token_is_given_to_the_hub_file_system_once():
    c = _client(hf_token="hf_secret")
    with patch.object(huggingface_hub, "HfFileSystem") as file_system:
        assert c._hf_fs() is c._hf_fs()
    file_system.assert_called_once_with(token="hf_secret", skip_instance_cache=True)


def test_without_a_token_the_hub_library_looks_for_one_itself():
    c = _client()
    with patch.object(huggingface_hub, "HfFileSystem") as file_system:
        c._hf_fs()
    # None lets huggingface_hub fall back to HF_TOKEN, then to `hf auth login`
    file_system.assert_called_once_with(token=None, skip_instance_cache=True)


def test_missing_extra_says_what_to_install():
    c = _client()
    with patch.dict(sys.modules, {"huggingface_hub": None}):
        with pytest.raises(ImportError, match=r"pip install grobid-client-python\[hf\]"):
            c._resolve_input_paths(DATASET)


@pytest.fixture
def logged_out(monkeypatch):
    monkeypatch.setattr(huggingface_hub, "get_token", lambda: None)


@pytest.fixture
def logged_in(monkeypatch):
    monkeypatch.setattr(huggingface_hub, "get_token", lambda: "hf_stored")
    monkeypatch.setattr(huggingface_hub.constants, "HF_HUB_DISABLE_IMPLICIT_TOKEN", False)


@pytest.mark.parametrize("uri, root, error", [
    (DATASET, "datasets/acme/papers", hub_errors.RepositoryNotFoundError),
    (f"{DATASET}/**/*.pdf", "datasets/acme/papers", hub_errors.RepositoryNotFoundError),
    (f"{DATASET}/2021", "datasets/acme/papers", hub_errors.GatedRepoError),
    (f"{BUCKET}/in", "buckets/acme/scans", hub_errors.BucketNotFoundError),
])
def test_a_private_source_read_logged_out_says_how_to_log_in(logged_out, uri, root, error):
    c = _client(FakeHub(PAPERS, unreachable={root: _hub_error(error)}))
    with pytest.raises(HubAccessError) as raised:
        c._resolve_input_paths(uri)
    message = str(raised.value)
    assert uri in message
    assert "hf auth login" in message and "HF_TOKEN" in message and "--hf-token" in message


def test_a_source_the_stored_token_cannot_read_says_so(logged_in):
    c = _client(FakeHub(PAPERS, unreachable={"datasets/acme/papers": _hub_error(hub_errors.RepositoryNotFoundError)}))
    with pytest.raises(HubAccessError) as raised:
        c._resolve_input_paths(DATASET)
    assert "token in use has no access" in str(raised.value)
    assert "hf auth login" not in str(raised.value)


def test_a_source_the_given_token_cannot_read_says_so(logged_out):
    hub = FakeHub(PAPERS, unreachable={"datasets/acme/papers": _hub_error(hub_errors.RepositoryNotFoundError)})
    c = _client(hub, hf_token="hf_given")
    with pytest.raises(HubAccessError, match="token in use has no access"):
        c._resolve_input_paths(DATASET)


def test_a_rejected_token_is_an_access_error(logged_in):
    c = _client(FakeHub(PAPERS))
    rejected = _hub_error(hub_errors.HfHubHTTPError, status=401)
    assert isinstance(c._hf_access_error(DATASET, rejected), HubAccessError)
    # a failing Hub is not a matter of rights
    assert c._hf_access_error(DATASET, _hub_error(hub_errors.HfHubHTTPError, status=500)) is None
    assert c._hf_access_error(DATASET, FileNotFoundError("a missing file")) is None


def test_a_private_document_stops_the_run(logged_out, tmp_path):
    """A document given by its path is not looked up: opening it tells."""
    hub = FakeHub(PAPERS, unreachable={"datasets/acme/papers": _hub_error(hub_errors.RepositoryNotFoundError)})
    c = _client(hub)
    with patch.object(GrobidClient, "post", side_effect=_fake_post) as post:
        with pytest.raises(HubAccessError, match="hf auth login"):
            c.process("processFulltextDocument", f"{DATASET}/2020/a.pdf", output=str(tmp_path / "out"))
    post.assert_not_called()


def _gated(files=PAPERS, status=401):
    return FakeHub(files, gated={"datasets/acme/papers": _hub_error(hub_errors.GatedRepoError, status=status)})


def test_a_gated_dataset_is_listed_by_anyone():
    c = _client(_gated())
    assert len(c._resolve_input_paths(f"{DATASET}/2021")) == 2


def test_a_gated_dataset_read_logged_out_stops_at_the_first_document(logged_out, tmp_path):
    """Its files are refused one by one: the run says so once, not once per file."""
    hub = _gated()
    c = _client(hub)
    with patch.object(GrobidClient, "post", side_effect=_fake_post) as post:
        with pytest.raises(HubAccessError) as raised:
            c.process("processFulltextDocument", DATASET, output=str(tmp_path / "out"))
    post.assert_not_called()
    assert hub.reads == 1
    message = str(raised.value)
    assert "is gated" in message and "Ask for access" in message
    assert "hf auth login" in message and "--hf-token" in message
    assert "Failed to fetch" not in _errors(c)


def test_a_gated_dataset_the_account_has_no_access_to_says_so(logged_in, tmp_path):
    c = _client(_gated(status=403))
    with pytest.raises(HubAccessError) as raised:
        c.process("processFulltextDocument", DATASET, output=str(tmp_path / "out"))
    assert "has not been given access" in str(raised.value)
    assert "hf auth login" not in str(raised.value)


def test_gated_citation_lists_stop_the_run(logged_out, tmp_path):
    c = _client(_gated({"datasets/acme/papers/refs/one.txt": b"A. Author. 2020.\n"}))
    with pytest.raises(HubAccessError, match="is gated"):
        c.process("processCitationList", f"{DATASET}/refs", output=str(tmp_path / "out"))
    assert not (tmp_path / "out").exists() or _tei(tmp_path / "out") == []


def test_a_gated_zip_stops_the_run(logged_out, tmp_path):
    """zipfile turns the refusal into "File is not a zip file": the cause is still told."""
    c = _client(_gated({"datasets/acme/papers/batch.zip": _zip_bytes({"1.pdf": b"%PDF"})}))
    with pytest.raises(HubAccessError, match="is gated"):
        c.process("processFulltextDocument", f"{DATASET}/batch.zip", output=str(tmp_path / "out"))


def test_a_document_that_fails_for_another_reason_does_not_stop_the_others(logged_in, tmp_path):
    hub = FakeHub(PAPERS, gated={"datasets/acme/papers/2020": _hub_error(hub_errors.HfHubHTTPError, status=500)})
    c = _client(hub)
    out = tmp_path / "out"
    with patch.object(GrobidClient, "post", side_effect=_fake_post):
        c.process("processFulltextDocument", DATASET, output=str(out))
    assert _tei(out) == ["2021/a.grobid.tei.xml", "2021/deep/c.grobid.tei.xml"]
    assert "Failed to fetch hf://datasets/acme/papers/2020/a.pdf" in _errors(c)


def test_a_private_zip_stops_the_run(logged_out, tmp_path):
    hub = FakeHub({}, unreachable={"buckets/acme/scans": _hub_error(hub_errors.BucketNotFoundError)})
    c = _client(hub)
    with pytest.raises(HubAccessError, match="hf auth login"):
        c.process("processFulltextDocument", f"{BUCKET}/batch.zip", output=str(tmp_path / "out"))


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def _run_main(monkeypatch, *argv, process_paths=None):
    client = Mock()
    if process_paths is not None:
        client.process_paths.side_effect = process_paths
    constructor = Mock(return_value=client)
    monkeypatch.setattr(gc_module, "GrobidClient", constructor)
    monkeypatch.setattr("sys.argv", ["grobid_client", *argv])
    code = None
    try:
        gc_module.main()
    except SystemExit as exc:
        code = exc.code
    return code, client, constructor


def test_cli_takes_a_hub_input_without_looking_for_it_on_disk(monkeypatch):
    code, client, constructor = _run_main(monkeypatch, "--input", DATASET, "processFulltextDocument")
    assert code is None
    assert client.process_paths.call_args.args == ("processFulltextDocument", [DATASET])
    assert constructor.call_args.kwargs["hf_token"] is None


def test_cli_hands_the_token_to_the_client(monkeypatch):
    code, _, constructor = _run_main(
        monkeypatch, "--input", DATASET, "--hf-token", "hf_secret", "processFulltextDocument")
    assert code is None
    assert constructor.call_args.kwargs["hf_token"] == "hf_secret"


@pytest.mark.parametrize("output", ["hf://datasets/acme/results", "s3://bucket/results"])
def test_cli_refuses_a_remote_output(monkeypatch, tmp_path, output):
    monkeypatch.chdir(tmp_path)
    code, client, constructor = _run_main(
        monkeypatch, "--input", DATASET, "--output", output, "processFulltextDocument")
    assert code == 1
    constructor.assert_not_called()
    assert list(tmp_path.iterdir()) == []   # no local folder named "hf:" or "s3:"


def test_cli_exits_1_with_the_hint_when_access_is_refused(monkeypatch):
    def refused(*args, **kwargs):
        raise HubAccessError(f"Cannot read {DATASET}: ... Log in with `hf auth login` ...")

    code, client, _ = _run_main(monkeypatch, "--input", DATASET, "processFulltextDocument", process_paths=refused)
    assert code == 1
    assert "hf auth login" in _errors(client)
