"""

Grobid Python Client

This version uses the standard ThreadPoolExecutor for parallelizing the
concurrent calls to the GROBID services.  Given the limits of
ThreadPoolExecutor (input stored in memory, blocking Executor.map until the 
whole input is acquired), it works with batches of PDF of a size indicated 
in the config.json file (default is 1000 entries). We are moving from first 
batch to the second one only when the first is entirely processed - which 
means it is slightly sub-optimal, but should scale better. Working without 
batch would mean acquiring a list of millions of files in directories and 
would require something scalable too (e.g. done in a separate thread), 
which is not implemented for the moment.

"""
from __future__ import annotations

import math
import os
import io
import sys
import json
import argparse
import fnmatch
import glob
import hashlib
import time
import concurrent.futures
import ntpath
import re
import requests
import pathlib
import logging
import shutil
import tarfile
import tempfile
import threading
import zipfile
from typing import Any, BinaryIO, Callable, List, Optional, Tuple, Union
import copy

from .format.TEI2LossyJSON import TEI2LossyJSONConverter
from .client import ApiClient
from .ocr import NoTextFoundError, OcrEngine, OcrError, make_searchable


def _default_file_mode() -> int:
    """The mode open(..., 'w') would have produced, i.e. 0666 minus the umask.

    tempfile.mkstemp hardcodes 0600, so files written through it and renamed
    into place would end up private -- unreadable to the group on shared
    scratch, where the outputs of a cluster run usually have to be. Read the
    umask once here, at import, because querying it means temporarily setting
    it and that is not safe to do from worker threads.
    """
    umask = os.umask(0o022)
    os.umask(umask)
    return 0o666 & ~umask


_DEFAULT_FILE_MODE = _default_file_mode()


class ServerUnavailableException(Exception):
    """Exception raised when GROBID server is not available or not responding."""

    def __init__(self, message: str = "GROBID server is not available") -> None:
        super().__init__(message)
        self.message = message


class HubAccessError(Exception):
    """Raised when a Hugging Face dataset, bucket or repository cannot be read.

    The Hub answers "not found" both for a source that does not exist and for
    one the caller may not read, so the message covers both and says how to
    authenticate.
    """


class TypedAreasError(Exception):
    """Raised when the typed areas asked for a document cannot be obtained."""


class GrobidClient(ApiClient):
    # Below this client-side timeout (in seconds) citation consolidation is
    # likely to trigger HTTP 408 (Request Timeout) errors, so we warn the user.
    # See https://github.com/grobidOrg/grobid-client-python/issues/54
    CONSOLIDATE_CITATIONS_MIN_TIMEOUT = 120

    # Archive extensions that can be streamed entry-by-entry via --input instead
    # of being fully decompressed first. Order matters: multi-dot suffixes must
    # come before their single-dot prefixes when stripping (see _archive_stem).
    ARCHIVE_EXTENSIONS = (".tar.gz", ".tar.bz2", ".tgz", ".tbz2", ".zip", ".tar")

    # Suffix of the TEI result files, and the naming of the error files written
    # next to them when a document fails (e.g. paper_500.txt). The latter is what
    # skip_errors looks for to know that a document already failed.
    # See https://github.com/grobidOrg/grobid-client-python/issues/119
    # Error markers are <stem>_<HTTP status>.txt
    ERROR_FILE_RE = re.compile(r"_[1-5]\d{2}\.txt$")
    TEI_SUFFIX = ".grobid.tei.xml"

    # Typed areas - the layout of a document: its figures, tables, and what
    # to leave out - are sent along with the PDF to the services that take
    # them. They are kept in <document name>.typed_areas.json; a document
    # they were asked for and could not be had for is not sent to GROBID,
    # and gets an error marker with this status instead.
    TYPED_AREAS_SUFFIX = ".typed_areas.json"
    TYPED_AREAS_SERVICES = ("processFulltextDocument", "processHeaderDocument", "processReferences")
    TYPED_AREAS_FAILED = 424

    # What GROBID answers, with status 500, to a PDF without text: a scan.
    # With the ``ocr`` option the text of its pages is read and added to it,
    # and it is sent again. A document whose OCR fails gets an error marker
    # with the status OCR_FAILED.
    NO_TEXT_ANSWER = "[NO_BLOCKS]"
    OCR_FAILED = 424
    OCR_SUFFIX = ".ocr.pdf"
    # Upper limit of the default number of OCR workers, each busy on one core
    OCR_MAX_DEFAULT_WORKERS = 4

    # Name given to a PDF that is passed as bytes and left unnamed by the caller.
    # A multipart part needs a filename, and GROBID echoes it in its own logs and
    # error messages, so an anonymous document should still be recognisable.
    DEFAULT_IN_MEMORY_NAME = "document.pdf"

    # Default configuration values
    DEFAULT_CONFIG: dict = {
        'grobid_server': 'http://localhost:8070',
        # None means "follow the concurrency n at processing time", so the
        # default queue never starves the thread pool
        'queue_size': None,
        'sleep_time': 5,
        'timeout': 180,
        # With dynamic_timeout a request that times out is sent again with
        # twice the timeout, up to max_timeout, and the raised timeout is
        # kept for the requests that follow
        'dynamic_timeout': False,
        'max_timeout': 720,
        # OCR of the PDFs GROBID finds no text in (see _send_with_ocr)
        'ocr': False,
        # Pages read at the same time; None follows the number of cores
        'ocr_workers': None,
        # Where the PDFs with their text are kept, for the runs to come.
        # Naming a directory turns the OCR on, as ``ocr`` does
        'ocr_dir': None,
        'coordinates': [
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
        ],
        'logging': {
            'level': 'WARNING',
            'format': '%(asctime)s - %(levelname)s - %(message)s',
            'console': True,
            'file': None,  # Disabled by default
            'max_file_size': '10MB',
            'backup_count': 3
        }
    }

    def __init__(
            self,
            grobid_server: Optional[str] = None,
            queue_size: Optional[int] = None,
            coordinates: Optional[list] = None,
            sleep_time: Optional[int] = None,
            timeout: Optional[int] = None,
            config_path: Optional[str] = None,
            check_server: bool = True,
            verbose: bool = False,
            s3_no_sign_request: bool = False,
            hf_token: Optional[str] = None,
            dynamic_timeout: Optional[bool] = None,
            max_timeout: Optional[int] = None,
            ocr: Optional[bool] = None,
            ocr_workers: Optional[int] = None,
            ocr_dir: Optional[str] = None
    ) -> None:
        # Store verbose parameter for logging configuration
        self.verbose = verbose
        # Read s3:// inputs anonymously (public buckets, like the AWS CLI's
        # --no-sign-request) instead of with the default credential chain
        self.s3_no_sign_request = s3_no_sign_request
        self._s3_client_instance: Any = None
        # Token for hf:// inputs that are private or gated. Left to None, the
        # Hugging Face library falls back to the HF_TOKEN environment variable
        # and then to the token stored by `hf auth login`
        self.hf_token = hf_token
        self._hf_fs_instance: Any = None
        # Set when a run is being interrupted: the worker threads waiting to
        # re-post a document to a busy server give up instead of retrying
        self._stopping = threading.Event()
        # Held while the timeout is raised (see _raise_timeout): the worker
        # threads that time out together must raise it once, not once each
        self._timeout_lock = threading.Lock()
        # Output file -> the input writing it in the current run (see
        # _claim_output_file)
        self._output_claims: dict = {}
        # Services already warned that they do not take typed areas
        self._typed_areas_warned: set = set()
        # Reads scanned PDFs; None when the OCR is off
        self._ocr_engine: Optional[OcrEngine] = None
        # Scanned PDFs processed thanks to the OCR in the current run
        self._ocr_count = 0
        self._ocr_count_lock = threading.Lock()

        # Initialize config with defaults
        self.config = copy.deepcopy(self.DEFAULT_CONFIG)

        # Load config file (which may override current values)
        if config_path:
            self._load_config(config_path)

        # Constructor parameters take precedence over config file values
        # This ensures CLI arguments override config file values
        self._set_config_params({
            'grobid_server': grobid_server,
            'queue_size': queue_size,
            'coordinates': coordinates,
            'sleep_time': sleep_time,
            'timeout': timeout,
            'dynamic_timeout': dynamic_timeout,
            'max_timeout': max_timeout,
            'ocr': ocr,
            'ocr_workers': ocr_workers,
            'ocr_dir': ocr_dir
        })

        # Configure logging based on config and verbose flag
        self._configure_logging()

        if check_server:
            # A server that answers isalive with anything but 200 (a wrong
            # URL, a proxy error page) is no more usable than one that does
            # not answer: fail now rather than record one error marker per
            # document, which --skip_errors would then honour on the rerun.
            is_up, status = self._test_server_connection()
            if not is_up:
                raise ServerUnavailableException(
                    f"GROBID server {self.config['grobid_server']} does not appear up and running "
                    f"(status: {status})")

        if self.config.get('ocr') or self.config.get('ocr_dir'):
            self._ocr_engine = self._load_ocr_engine()

    def _load_ocr_engine(self) -> OcrEngine:
        """Load the OCR now: a missing package or model stops the run before it
        starts, instead of failing on every scanned PDF."""
        from .ocr.indra_engine import IndraEngine

        workers = self.config.get('ocr_workers')
        if workers is None:
            workers = max(1, min(self.OCR_MAX_DEFAULT_WORKERS, (os.cpu_count() or 1) // 2))
        self.logger.info(f"Loading the OCR, for {workers} page(s) at the same time")
        return IndraEngine(workers=workers)

    def _set_config_params(self, params: dict) -> None:
        """Set configuration parameters, only if they are not None."""
        for key, value in params.items():
            if value is not None:
                self.config[key] = value

    # Default chunk size when walking a local directory: only file paths are
    # queued (nothing is pre-loaded), so a large chunk costs next to nothing.
    LOCAL_DIR_QUEUE_SIZE = 1000

    def _effective_queue_size(self, n: int, local_files: bool = False) -> int:
        """Return the configured queue_size, or a default derived from n.

        A queue smaller than the thread pool leaves workers idle, so when no
        explicit value is configured the chunk size follows the concurrency n,
        with 20% headroom to keep the pool busy around the chunk boundary. For
        local directories, where the queue holds only file paths, a large
        fixed default is used instead.
        """
        configured = self.config.get("queue_size")
        if configured:
            return configured
        if local_files:
            return self.LOCAL_DIR_QUEUE_SIZE
        return math.ceil(max(1, n) * 1.2)

    def _warn_on_consolidation_timeout(self, consolidate_citations: bool) -> None:
        """Warn when citation consolidation is enabled with a low client timeout.

        Consolidating citations makes GROBID query external services and can be
        much slower than a plain extraction. A short client-side timeout often
        leads to HTTP 408 errors, so we recommend at least a couple of minutes.
        See https://github.com/grobidOrg/grobid-client-python/issues/54
        """
        if not consolidate_citations:
            return

        timeout = self.config.get("timeout", self.DEFAULT_CONFIG["timeout"])
        if timeout < self.CONSOLIDATE_CITATIONS_MIN_TIMEOUT:
            self.logger.warning(
                f"Citation consolidation is enabled but the timeout is only {timeout}s. "
                f"Consolidation queries external services and can be slow; a low timeout "
                f"frequently causes HTTP 408 (Request Timeout) errors. Consider increasing "
                f"the 'timeout' setting to at least {self.CONSOLIDATE_CITATIONS_MIN_TIMEOUT}s "
                f"(2-3 minutes is recommended)."
            )

    BUSY_SERVER_INTERRUPTED = "Interrupted while waiting for the busy server"

    def _wait_for_busy_server(self, file_path: str) -> bool:
        """Pause before re-posting a document the server answered 503 to.

        Returns False, at once, when the run is being interrupted: a server
        that stays busy would otherwise keep the worker threads retrying, and
        the process alive, long after Ctrl-C.
        """
        if self._stopping.is_set():
            return False
        self.logger.warning(f"Server busy (503), retrying {file_path} after {self.config['sleep_time']} seconds")
        return not self._stopping.wait(self.config["sleep_time"])

    def _raise_timeout(self, name: str, used: float) -> bool:
        """Raise the timeout after a request that timed out with `used` seconds.

        Returns True when the document is to be sent again: the timeout is
        now above the one it failed with. Without dynamic_timeout, at the
        maximum, or when the run is being interrupted, returns False and the
        document is reported as timed out.

        The timeout is doubled up to max_timeout and stays raised for the
        requests that follow, in every worker thread: a server slow enough
        to time out once is likely to do so again. Workers that timed out
        with the same timeout raise it once between them.
        """
        if not self.config.get("dynamic_timeout") or self._stopping.is_set():
            return False
        with self._timeout_lock:
            current = self.config["timeout"]
            if current > used:
                # another worker raised it while this request was waiting
                return True
            max_timeout = self.config.get("max_timeout", self.DEFAULT_CONFIG["max_timeout"])
            if current >= max_timeout:
                return False
            raised = min(current * 2, max_timeout)
            self.config["timeout"] = raised
        self.logger.warning(
            f"Request timeout for {name} after {used}s: timeout raised to {raised}s "
            f"(maximum {max_timeout}s), sending the document again"
        )
        return True

    EMPTY_ANSWER = "The server answered 200 with an empty body"

    def _checked_answer(self, name: str, status: int, text: Optional[str]) -> Tuple[str, int, Optional[str]]:
        """Turn a 200 without content into an error.

        Written out as is, it became an empty TEI file, which every later run
        took for a finished document: the document was never retried.
        """
        if status == 200 and not (text or "").strip():
            self.logger.error(f"Empty answer from the server for {name}")
            return (name, 500, self.EMPTY_ANSWER)
        return (name, status, text)

    def _stop_workers(self, futures: list) -> None:
        """Called when a batch is interrupted: drop queued work, end busy-server retries."""
        self._stopping.set()
        for future in futures:
            future.cancel()

    def _handle_request_error(
            self, file_path: str, error: Exception, error_type: str = "Request"
    ) -> Tuple[str, int, str]:
        """Handle request errors with consistent logging and return format."""
        self.logger.error(f"{error_type} failed for {file_path}: {str(error)}")
        return (file_path, 500, f"{error_type} failed: {str(error)}")

    def _handle_unexpected_error(self, file_path: str, error: Exception) -> Tuple[str, int, str]:
        """Handle unexpected errors with consistent logging and return format."""
        self.logger.error(f"Unexpected error processing {file_path}: {str(error)}")
        return (file_path, 500, f"Unexpected error: {str(error)}")

    def _configure_logging(self) -> None:
        """Configure logging based on the configuration settings."""
        # Get logging config with defaults
        log_config = self.config.get('logging', {})

        # Parse log level - verbose flag takes precedence over config
        if self.verbose:
            # When verbose is explicitly set via command line, always use INFO level
            log_level_str = 'INFO'
            log_level = logging.INFO
        else:
            # Use config file level when not verbose, but default to WARNING
            config_level_str = log_config.get('level', 'WARNING').upper()
            # If config specifies INFO but verbose is False, use WARNING instead
            if config_level_str == 'INFO':
                log_level_str = 'WARNING'
            else:
                log_level_str = config_level_str
            log_level = getattr(logging, log_level_str, logging.WARNING)

        # Parse log format
        log_format = log_config.get('format', '%(asctime)s - %(levelname)s - %(message)s')

        # Create formatter
        formatter = logging.Formatter(log_format)

        # Configure the logger
        self.logger = logging.getLogger(__name__)
        self.logger.setLevel(log_level)
        self.logger.propagate = False  # Prevent propagation to root logger to avoid duplicates

        # Clear any existing handlers to avoid duplicates
        for handler in self.logger.handlers[:]:
            self.logger.removeHandler(handler)

        # Console handler
        if log_config.get('console', True):
            console_handler = logging.StreamHandler()
            console_handler.setLevel(log_level)
            console_handler.setFormatter(formatter)
            self.logger.addHandler(console_handler)

        # File handler
        log_file = log_config.get('file')
        if log_file:
            try:
                # Parse file size (support formats like "10MB", "1GB", etc.)
                max_bytes = self._parse_file_size(log_config.get('max_file_size', '10MB'))
                backup_count = log_config.get('backup_count', 3)

                from logging.handlers import RotatingFileHandler
                file_handler: logging.Handler = RotatingFileHandler(
                    log_file,
                    maxBytes=max_bytes,
                    backupCount=backup_count
                )
                file_handler.setLevel(log_level)
                file_handler.setFormatter(formatter)
                self.logger.addHandler(file_handler)

                self.logger.debug(
                    f"File logging configured: {log_file} (max size: {max_bytes}, backups: {backup_count})")
            except Exception as e:
                # Fallback to basic file handler if rotating handler fails
                try:
                    file_handler = logging.FileHandler(log_file)
                    file_handler.setLevel(log_level)
                    file_handler.setFormatter(formatter)
                    self.logger.addHandler(file_handler)
                    self.logger.warning(f"Using basic file handler due to error with rotating handler: {e}")
                except Exception as file_error:
                    self.logger.warning(f"Could not configure file logging: {file_error}")

        self.logger.info(
            f"Logging configured - Level: {log_level_str}, Console: {log_config.get('console', True)}, File: {log_file or 'disabled'}")

    def _parse_file_size(self, size_str: Union[str, int]) -> int:
        """Parse file size string like '10MB', '1GB' to bytes."""
        size_str = str(size_str).upper().strip()

        # Extract number and unit
        match = re.match(r'(\d+(?:\.\d+)?)\s*([KMGT]?B?)', size_str)
        if not match:
            return 10 * 1024 * 1024  # Default 10MB

        number = float(match.group(1))
        unit = match.group(2)

        # Convert to bytes
        multipliers = {
            '': 1,
            'B': 1,
            'KB': 1024,
            'MB': 1024 ** 2,
            'GB': 1024 ** 3,
            'TB': 1024 ** 4
        }

        return int(number * multipliers.get(unit, 1))

    def _load_config(self, path: str = "./config.json") -> None:
        """
        Load and merge configuration from a JSON file with default values.
        If the file doesn't exist, keep the default values.

        Args:
            path (str): Path to the JSON configuration file

        Raises:
            FileNotFoundError: If the config file is not found
            json.JSONDecodeError: If the config file contains invalid JSON
            Exception: For other file reading errors
        """
        # Create a temporary logger for configuration loading since main logger isn't configured yet
        temp_logger = logging.getLogger(f"{__name__}.config_loader")
        temp_logger.propagate = False  # Prevent propagation to avoid duplicates
        if not temp_logger.handlers:
            temp_handler = logging.StreamHandler()
            temp_handler.setFormatter(logging.Formatter('%(levelname)s - %(message)s'))
            temp_logger.addHandler(temp_handler)
            temp_logger.setLevel(logging.INFO)

        try:
            temp_logger.info(f"Loading configuration file from {path}")
            with open(path, 'r') as config_file:
                config_json = config_file.read()
                # Update the default config with values from the file
                file_config = json.loads(config_json)
                if 'batch_size' in file_config:
                    file_config.setdefault('queue_size', file_config.pop('batch_size'))
                    temp_logger.warning(
                        "Config key 'batch_size' is deprecated, use 'queue_size' instead"
                    )
                self.config.update(file_config)
                temp_logger.info("Configuration file loaded successfully")
        except FileNotFoundError as e:
            # If config file doesn't exist, keep using default values
            error_msg = f"The specified config file {path} was not found. Check the path or leave it blank to use the default configuration."
            temp_logger.error(error_msg)
            raise FileNotFoundError(error_msg) from e
        except json.JSONDecodeError as e:
            # If config exists, but it's invalid, we raise an exception
            error_msg = f"Could not parse config file at {path}: {str(e)}"
            temp_logger.error(error_msg)
            raise json.JSONDecodeError(error_msg, e.doc, e.pos) from e
        except Exception as e:
            error_msg = f"Error reading config file at {path}: {str(e)}"
            temp_logger.error(error_msg)
            raise Exception(error_msg) from e

    def _test_server_connection(self) -> Tuple[bool, int]:
        """Test if the server is up and running.

        Returns:
            tuple: (is_available, status_code)

        Raises:
            ServerUnavailableException: If server is not reachable
        """
        the_url = self.get_server_url("isalive")
        try:
            r = requests.get(the_url, timeout=10)
            status = r.status_code

            if status != 200:
                error_msg = f"GROBID server {self.config['grobid_server']} does not appear up and running (status: {status})"
                self.logger.error(error_msg)
                return False, status
            else:
                self.logger.info(f"GROBID server {self.config['grobid_server']} is up and running")
                return True, status

        except requests.exceptions.RequestException as e:
            error_msg = f"GROBID server {self.config['grobid_server']} does not appear up and running, connection failed: {str(e)}"
            self.logger.error(error_msg)
            raise ServerUnavailableException(error_msg) from e

    def _warn_on_engine_concurrency(self, n: int) -> None:
        """Preflight for in-memory runs: compare client concurrency to the server pool.

        An in-memory run keeps up to ``n`` documents in flight against the
        server, so asking for more concurrency than the server has engines only
        piles up requests that queue there or come back as 503, while asking
        for less leaves engines idle. The pool size comes from ``/api/health``
        (``pool.maxActive``); a server without that endpoint (older GROBID) or
        an unreadable answer is left alone - this is advisory, not a gate.
        """
        try:
            response = requests.get(self.get_server_url("health"), timeout=10)
            payload = response.json()
        except Exception as e:
            self.logger.debug(f"Concurrency preflight skipped, /api/health not readable: {str(e)}")
            return

        if not isinstance(payload, dict):
            return

        if payload.get("ready") is False:
            self.logger.warning(
                f"GROBID server {self.config['grobid_server']} reports it is not ready (/api/health)")

        pool = payload.get("pool")
        max_active = pool.get("maxActive") if isinstance(pool, dict) else None
        if not isinstance(max_active, int) or max_active <= 0:
            return

        if n > max_active:
            self.logger.warning(
                f"Client concurrency {n} exceeds the {max_active} engine(s) of the GROBID server: "
                f"the surplus requests will queue on the server or be retried on 503. "
                f"Consider n={max_active}, or raising 'concurrency' in the server's grobid.yaml.")
        elif n < max_active:
            self.logger.info(
                f"The GROBID server has {max_active} engines but the client concurrency is only {n}; "
                f"n={max_active} would use them all.")

    def _output_file_name(
            self,
            input_file: str,
            input_path: str,
            output: Optional[str],
    ) -> str:
        # Use pathlib for consistent cross-platform path handling
        input_file_path = pathlib.Path(input_file)

        if output is not None:
            output = os.path.expanduser(output)
            # Mirror the input tree under the output directory: the path of the
            # file relative to input_path is kept (only the extension changes),
            # so sub/paper.pdf -> <output>/sub/paper.grobid.tei.xml. Keeping the
            # subdirectories also prevents two inputs that share a basename
            # from mapping to the same output file.
            # os.path.abspath, not Path.resolve(): resolving follows symlinks,
            # and a PDF that is a link to somewhere outside the input directory
            # would then not be "relative to" it any more.
            input_path_abs = pathlib.Path(os.path.abspath(input_path))
            try:
                input_file_rel = pathlib.Path(os.path.abspath(input_file)).relative_to(input_path_abs)
            except ValueError:
                # Not under the input directory at all (e.g. an in-memory
                # document named with an absolute path): keep only the name.
                input_file_rel = pathlib.Path(input_file_path.name)
            filename = pathlib.Path(output) / input_file_rel.with_name(
                f"{input_file_rel.stem}.grobid.tei.xml")
        else:
            # Use the same directory as the input file
            filename = input_file_path.parent / f"{input_file_path.stem}.grobid.tei.xml"

        return str(filename)

    def _claim_output_file(self, filename: str, source: str, suffix: str) -> str:
        """Give an output file to one input of the run, and another name to the next.

        Two inputs of one run can map to the same output: paper.pdf and
        paper.PDF in one directory, two directories or two archives listed
        together that both hold paper.pdf. The second one used to overwrite
        the first, or to be skipped as already done. The first input of the
        run keeps the name; a later one gets ``suffix`` (its extension, or
        the archive it comes from) added to the stem, e.g.
        paper.PDF.grobid.tei.xml or doc.batch1.grobid.tei.xml, and -2, -3...
        when that is taken too. Inputs are met in the same order on every
        run, so a rerun finds the same names again.
        """
        claims = self._output_claims
        owner = claims.setdefault(os.path.abspath(filename), source)
        if owner == source:
            return filename
        stem = self._output_stem(filename)
        candidate = f"{stem}.{suffix or 'dup'}{self.TEI_SUFFIX}"
        k = 2
        while claims.get(os.path.abspath(candidate), source) != source:
            candidate = f"{stem}.{suffix or 'dup'}-{k}{self.TEI_SUFFIX}"
            k += 1
        if os.path.abspath(candidate) not in claims:
            claims[os.path.abspath(candidate)] = source
            self.logger.warning(
                f"{source} and {owner} would both be written to {filename}; "
                f"writing {source} to {candidate}")
        return candidate

    @staticmethod
    def _input_source(input_file: Any, input_name: str, sources: Optional[dict]) -> Tuple[str, str]:
        """Who an input is, for _claim_output_file: (identity, suffix for its stem)."""
        if sources and input_name in sources:
            return sources[input_name]
        suffix = os.path.splitext(input_name)[1].lstrip(".")
        if isinstance(input_file, str):
            return os.path.abspath(input_name), suffix
        return input_name, suffix

    def _write_atomic(self, filename: str, content: Union[str, bytes]) -> None:
        """Write text, or bytes, to filename via a temp file in the same directory, then os.replace.

        A killed process must never leave a partial output behind. process_batch
        decides a document is already done with os.path.isfile() alone, so a TEI
        truncated by an OOM kill or a wall-clock timeout is indistinguishable
        from a complete one and is skipped on every subsequent run -- the
        corruption is permanent and silent. Writing to a temp file and renaming
        means the destination either does not exist or is the whole document.

        The temp file goes in the DESTINATION directory, not TMPDIR: os.replace
        is only atomic within a filesystem, and on a cluster TMPDIR is usually a
        different mount. The "." prefix and ".tmp" suffix keep the temp file from
        matching *.grobid.tei.xml or *_[0-9]*.txt, so output counting is
        unaffected while a write is in flight.

        Residual risk: a SIGKILL between mkstemp and replace leaks a temp file.
        That is visible and harmless, unlike a truncated TEI.
        """
        dest = pathlib.Path(os.path.expanduser(filename))
        dest.parent.mkdir(parents=True, exist_ok=True)
        # mkstemp names are unique, so concurrent writers from the
        # ThreadPoolExecutor cannot collide on the temp path.
        fd, tmp_path = tempfile.mkstemp(dir=str(dest.parent), prefix=".", suffix=".tmp")
        try:
            tmp_file: Any = (
                os.fdopen(fd, "wb") if isinstance(content, bytes) else os.fdopen(fd, "w", encoding="utf8"))
        except BaseException:
            # fdopen did not take ownership of fd, so we still have to close it.
            # Past this point the file object owns it and closing it here too
            # could close an unrelated descriptor that reused the number.
            os.close(fd)
            self._unlink_quietly(tmp_path)
            raise
        try:
            with tmp_file:
                tmp_file.write(content)
            os.chmod(tmp_path, _DEFAULT_FILE_MODE)   # mkstemp gives 0600
            os.replace(tmp_path, str(dest))
        except BaseException:
            self._unlink_quietly(tmp_path)
            raise

    @staticmethod
    def _unlink_quietly(path: str) -> None:
        try:
            os.unlink(path)
        except OSError:
            pass

    def _error_file_name(self, tei_filename: str, status: int) -> str:
        """Name of the error file recording a failed processing of a document."""
        return self._output_stem(tei_filename) + f"_{status}.txt"

    def _output_stem(self, tei_filename: str) -> str:
        """Strip the TEI suffix from an output file name."""
        if tei_filename.endswith(self.TEI_SUFFIX):
            return tei_filename[:-len(self.TEI_SUFFIX)]
        return tei_filename

    def _find_error_files(self, tei_filename: str) -> list:
        """Return the error files left by previous failed runs for this output.

        Errors are recorded as ``<stem>_<status>.txt`` next to the TEI file (the
        status code varies from run to run), so we glob on the stem and keep only
        the names that actually look like an error marker.
        """
        stem = os.path.expanduser(self._output_stem(tei_filename))
        # The whole name must be <stem>_<HTTP status>.txt: a looser match
        # would take report_500_503.txt (report_500.pdf's marker) for one of
        # report.pdf, or refs_001.txt (an input) for a marker of refs.txt.
        stem_name = os.path.basename(stem)
        found = []
        for candidate in sorted(glob.glob(glob.escape(stem) + "_*.txt")):
            name = os.path.basename(candidate)
            match = self.ERROR_FILE_RE.search(name)
            if match and name[:match.start()] == stem_name:
                found.append(candidate)
        return found

    def _remove_error_files(self, tei_filename: str, keep: Optional[str] = None) -> None:
        """Delete stale error markers for an output, optionally keeping one.

        Called after a document has been (re)processed so that a document which
        now succeeds - or fails with a different status - does not keep dragging
        along the marker of an older failure.
        """
        for error_file in self._find_error_files(tei_filename):
            if keep is not None and os.path.abspath(error_file) == os.path.abspath(os.path.expanduser(keep)):
                continue
            try:
                os.remove(error_file)
                self.logger.debug(f"Removed stale error file: {error_file}")
            except OSError as e:
                self.logger.warning(f"Could not remove stale error file {error_file}: {str(e)}")

    def ping(self) -> Tuple[bool, int]:
        """
        Check the Grobid service. Returns True if the service is up.
        In addition, returns also the status code, which is 0 when the
        server could not be reached at all (connection refused, DNS, timeout):
        a server that is down is an answer to a ping, not an exception.
        """
        try:
            return self._test_server_connection()
        except ServerUnavailableException:
            return False, 0

    def process(
            self,
            service: str,
            input_path: str,
            output: Optional[str] = None,
            n: int = 10,
            generate_ids: bool = False,
            consolidate_header: bool = True,
            consolidate_citations: bool = False,
            include_raw_citations: bool = False,
            include_raw_affiliations: bool = False,
            tei_coordinates: bool = False,
            segment_sentences: bool = False,
            force: bool = True,
            verbose: bool = False,
            flavor: Optional[str] = None,
            json_output: bool = False,
            markdown_output: bool = False,
            skip_errors: bool = False,
            typed_area: bool = False,
            typed_areas_dir: Optional[str] = None,
            typed_area_server: Optional[str] = None
    ) -> None:
        if input_path is None:
            self.logger.warning("No input path provided")
            return
        return self.process_paths(
            service, [input_path], output=output, n=n, generate_ids=generate_ids,
            consolidate_header=consolidate_header, consolidate_citations=consolidate_citations,
            include_raw_citations=include_raw_citations,
            include_raw_affiliations=include_raw_affiliations,
            tei_coordinates=tei_coordinates, segment_sentences=segment_sentences,
            force=force, verbose=verbose, flavor=flavor,
            json_output=json_output, markdown_output=markdown_output,
            skip_errors=skip_errors,
            typed_area=typed_area,
            typed_areas_dir=typed_areas_dir,
            typed_area_server=typed_area_server,
        )

    def process_paths(
            self,
            service: str,
            inputs: list,
            output: Optional[str] = None,
            n: int = 10,
            generate_ids: bool = False,
            consolidate_header: bool = True,
            consolidate_citations: bool = False,
            include_raw_citations: bool = False,
            include_raw_affiliations: bool = False,
            tei_coordinates: bool = False,
            segment_sentences: bool = False,
            force: bool = True,
            verbose: bool = False,
            flavor: Optional[str] = None,
            json_output: bool = False,
            markdown_output: bool = False,
            skip_errors: bool = False,
            typed_area: bool = False,
            typed_areas_dir: Optional[str] = None,
            typed_area_server: Optional[str] = None
    ) -> None:
        """Process a list of inputs.

        Each input may be a local path, a shell glob (``**/*.pdf``), a directory,
        a local archive, an ``s3://`` object/prefix/glob, or a ``hf://``
        file/folder/glob of a Hugging Face dataset or bucket. This backs both the
        ``--input`` option (a single input) and ``--input-list`` (a manifest file
        of paths). Results from all inputs are aggregated into one summary.

        ``typed_area``, ``typed_areas_dir`` and ``typed_area_server`` send the
        typed areas of each PDF along with it (see _resolve_typed_areas); a
        PDF they cannot be had for is counted as an error and not processed.
        """
        start_time = time.time()
        self._output_claims = {}
        self._ocr_count = 0

        # Expanded once here: every path derived from it below (the exists
        # check, the error markers, the JSON/Markdown siblings) must agree
        # with the one the TEI is written to.
        if output is not None:
            output = os.path.expanduser(output)

        # See https://github.com/grobidOrg/grobid-client-python/issues/54
        self._warn_on_consolidation_timeout(consolidate_citations)

        matched_paths = []
        for inp in inputs:
            matched_paths.extend(self._resolve_input_paths(inp))
        if not matched_paths:
            self.logger.warning(f"No files match input(s): {inputs}")
            return

        # Partition into archives (streamed), remote loose files (s3, hf) and local
        # filesystem files (directories are expanded to their eligible files).
        # Local files are grouped with the base directory their output paths
        # are computed from: a directory given as input is the base of the
        # files found inside it (so the output mirrors its tree), while loose
        # files (single paths, glob matches) share a common ancestor.
        archive_paths = []
        remote_files = []
        fs_groups: List[Tuple[str, list]] = []
        loose_files = []
        for path in matched_paths:
            if self._is_remote(path):
                if self._looks_like_archive(path):
                    archive_paths.append(path)
                elif self._is_eligible_input(self._remote_basename(path), service):
                    remote_files.append(path)
                else:
                    self.logger.debug(f"Skipping remote input (not an eligible file/archive): {path}")
            elif self._is_archive(path):
                archive_paths.append(path)
            elif os.path.isdir(path):
                dir_files = self._collect_directory_files(path, service)
                if dir_files:
                    fs_groups.append((path, dir_files))
            elif os.path.isfile(path) and self._is_eligible_input(os.path.basename(path), service):
                loose_files.append(path)
            elif not os.path.exists(path):
                self.logger.warning(f"Input path does not exist: {path}")
            else:
                self.logger.debug(f"Skipping input (not an eligible file/dir/archive): {path}")

        if loose_files:
            fs_groups.append((self._common_base(loose_files), loose_files))
        fs_files = [f for _, files in fs_groups for f in files]

        if not fs_files and not archive_paths and not remote_files:
            self.logger.warning(f"No eligible files found in input(s): {inputs}")
            return

        # Archives and remote files are about to be processed from memory with
        # up to n documents in flight, so check upfront that the server has the
        # engines to take them (citation lists take the disk route instead).
        if (archive_paths or remote_files) and service != 'processCitationList':
            self._warn_on_engine_concurrency(n)

        processed_files_count = 0
        errors_files_count = 0
        skipped_files_count = 0
        total_files = 0

        # Local files gathered from directories and/or loose glob matches
        if fs_files:
            print(f"Found {len(fs_files)} local file(s) to process", flush=True)
            for base_dir, group_files in fs_groups:
                bp, be, bs = self._run_file_batches(
                    service, group_files, base_dir, output, n,
                    generate_ids, consolidate_header, consolidate_citations,
                    include_raw_citations, include_raw_affiliations, tei_coordinates,
                    segment_sentences, force, verbose, flavor, json_output, markdown_output,
                    skip_errors=skip_errors,
                    typed_area=typed_area,
                    typed_areas_dir=typed_areas_dir,
                    typed_area_server=typed_area_server
                )
                processed_files_count += bp
                errors_files_count += be
                skipped_files_count += bs
            total_files += len(fs_files)

        # Loose remote files: streamed into memory one chunk at a time. Each
        # store goes on its own, as its files are named relative to the prefix
        # they share, and an s3 key shares none with a hf path.
        for store_files in (
                [f for f in remote_files if self._is_s3(f)],
                [f for f in remote_files if self._is_hf(f)]):
            if not store_files:
                continue
            rt, rp, re_count, rs = self._process_remote_files(
                service, store_files, output, n,
                generate_ids, consolidate_header, consolidate_citations,
                include_raw_citations, include_raw_affiliations, tei_coordinates,
                segment_sentences, force, verbose, flavor, json_output, markdown_output,
                skip_errors=skip_errors,
                typed_area=typed_area,
                typed_areas_dir=typed_areas_dir,
                typed_area_server=typed_area_server
            )
            processed_files_count += rp
            errors_files_count += re_count
            skipped_files_count += rs
            total_files += rt

        # Archives (local, or a zip on s3/hf) are streamed entry-by-entry per chunk
        for archive_path in archive_paths:
            at, ap, ae, as_count = self._process_archive_core(
                service, archive_path, output, n,
                generate_ids, consolidate_header, consolidate_citations,
                include_raw_citations, include_raw_affiliations, tei_coordinates,
                segment_sentences, force, verbose, flavor, json_output, markdown_output,
                skip_errors=skip_errors,
                typed_area=typed_area,
                typed_areas_dir=typed_areas_dir,
                typed_area_server=typed_area_server
            )
            processed_files_count += ap
            errors_files_count += ae
            skipped_files_count += as_count
            total_files += at

        if total_files == 0:
            self.logger.warning(f"No eligible files found in input(s): {inputs}")
            return

        runtime = time.time() - start_time
        self._print_processing_summary(
            processed_files_count, errors_files_count, skipped_files_count, total_files, runtime,
            skip_errors=skip_errors
        )

    def _resolve_input_paths(self, input_path: str) -> list:
        """Resolve an input into a sorted list of concrete paths.

        Handles ``s3://`` and ``hf://`` URIs/prefixes/globs, shell-style glob patterns
        (including the recursive ``**``) and ``~`` expansion. A plain local path
        without glob metacharacters is returned as-is (so callers can still
        handle a missing path themselves).
        """
        if self._is_s3(input_path):
            return self._resolve_s3_paths(input_path)
        if self._is_hf(input_path):
            return self._resolve_hf_paths(input_path)
        expanded = os.path.expanduser(input_path)
        if glob.has_magic(expanded):
            return sorted(glob.glob(expanded, recursive=True))
        return [expanded]

    def _collect_directory_files(self, directory: str, service: str) -> list:
        """Recursively collect eligible input files from a directory."""
        files = []
        for path in sorted(pathlib.Path(directory).rglob('*')):
            if path.is_file() and self._is_eligible_input(path.name, service):
                files.append(str(path))
        return files

    def _common_base(self, files: list) -> str:
        """Return a directory that is an ancestor of all given files.

        Used as ``input_path`` for output-name computation; only needs to be a
        common ancestor so ``Path.relative_to`` does not fail.
        """
        abs_files = [os.path.abspath(f) for f in files]
        if len(abs_files) == 1:
            return os.path.dirname(abs_files[0])
        try:
            base = os.path.commonpath(abs_files)
        except ValueError:
            # e.g. paths on different drives (Windows); fall back to first parent
            return os.path.dirname(abs_files[0])
        return base if os.path.isdir(base) else os.path.dirname(base)

    # ---- Remote inputs: what s3:// and hf:// have in common ----

    def _is_remote(self, path: Any) -> bool:
        """Return True if path is a remote URI (s3:// or hf://)."""
        return self._is_s3(path) or self._is_hf(path)

    def _remote_key(self, uri: str) -> str:
        """Return the path of a remote object inside its store.

        For s3:// that is the key, without the bucket. For hf:// it is
        everything after the scheme (e.g. datasets/user/repo/pdfs/a.pdf): the
        repository is part of it, and falls into the common prefix that
        _remote_common_prefix strips.
        """
        if self._is_hf(uri):
            return uri[len("hf://"):]
        return self._split_s3(uri)[1]

    def _remote_basename(self, uri: str) -> str:
        """Return the last path component of a remote object."""
        return self._remote_key(uri).rsplit("/", 1)[-1]

    def _remote_common_prefix(self, uris: list) -> str:
        """Return the key prefix (up to a '/') shared by all the given objects.

        Plays the role _common_base plays for local files: loose remote
        objects are named relative to it, so pdfs/a/x.pdf and pdfs/b/x.pdf
        listed under pdfs/ become a/x.pdf and b/x.pdf and do not collide on
        the same output file.
        """
        keys = [self._remote_key(uri) for uri in uris]
        if not keys:
            return ""
        if len(keys) == 1:
            prefix = keys[0]
        else:
            prefix = os.path.commonprefix(keys)
        return prefix[:prefix.rfind("/") + 1] if "/" in prefix else ""

    def _remote_relative_name(self, uri: str, prefix: str) -> str:
        """Name a remote object by its key relative to prefix (see above)."""
        key = self._remote_key(uri)
        name = key[len(prefix):] if prefix and key.startswith(prefix) else key
        safe = self._safe_member_path("", name)
        return safe if safe else self._remote_basename(uri)

    def _remote_open(self, uri: str) -> BinaryIO:
        """Open a remote object as a seekable binary stream."""
        if self._is_hf(uri):
            return self._hf_open(uri)
        return self._s3_open(uri)

    # ---- S3 support (optional 's3' extra: smart_open + boto3) ----

    @staticmethod
    def _is_s3(path: Any) -> bool:
        """Return True if path is an s3:// URI."""
        return isinstance(path, str) and path.startswith("s3://")

    @staticmethod
    def _split_s3(uri: str) -> Tuple[str, str]:
        """Split an s3://bucket/key URI into (bucket, key)."""
        bucket, _, key = uri[len("s3://"):].partition("/")
        return bucket, key

    def _import_smart_open(self) -> Any:
        try:
            import smart_open  # noqa: F401
            return smart_open
        except ImportError as e:
            raise ImportError(
                "Reading from s3:// requires the optional 's3' extra. "
                "Install it with: pip install grobid-client-python[s3]"
            ) from e

    def _import_boto3(self) -> Any:
        try:
            import boto3  # noqa: F401
            return boto3
        except ImportError as e:
            raise ImportError(
                "Listing s3:// requires the optional 's3' extra. "
                "Install it with: pip install grobid-client-python[s3]"
            ) from e

    def _s3_client(self) -> Any:
        """Return the boto3 S3 client shared by listing and reading.

        With ``s3_no_sign_request`` requests go out unsigned, which is how
        public buckets are read without AWS credentials. boto3 clients are
        thread-safe, so one client serves every worker.
        """
        if self._s3_client_instance is None:
            boto3 = self._import_boto3()
            if self.s3_no_sign_request:
                from botocore import UNSIGNED
                from botocore.config import Config
                self._s3_client_instance = boto3.client("s3", config=Config(signature_version=UNSIGNED))
            else:
                self._s3_client_instance = boto3.client("s3")
        return self._s3_client_instance

    def _s3_open(self, uri: str) -> BinaryIO:
        """Open an S3 object as a seekable binary stream (HTTP range-streamed).

        The returned stream lets zipfile read only the central directory and the
        requested entries, so a remote zip is never fully downloaded.
        """
        return self._import_smart_open().open(uri, "rb", transport_params={"client": self._s3_client()})

    def _resolve_s3_paths(self, uri: str) -> list:
        """Resolve an s3:// object/prefix/glob into a sorted list of object URIs.

        - ``s3://bucket/path/file.zip``  -> that single object
        - ``s3://bucket/prefix/``        -> every object under the prefix
        - ``s3://bucket/prefix/*.zip``   -> objects under the prefix matching the glob
        """
        bucket, key = self._split_s3(uri)
        if not bucket:
            self.logger.warning(f"Invalid s3 uri: {uri}")
            return []

        pattern = None
        if glob.has_magic(key):
            magic = min(key.find(c) for c in "*?[" if c in key)
            prefix = key[:magic]
            pattern = key
        elif key == "" or key.endswith("/"):
            prefix = key
        else:
            return [uri]  # a concrete object key

        s3 = self._s3_client()
        keys = []
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                k = obj["Key"]
                if k.endswith("/"):
                    continue
                if pattern is None or fnmatch.fnmatch(k, pattern):
                    keys.append(k)
        return [f"s3://{bucket}/{k}" for k in sorted(keys)]

    # ---- Hugging Face support (optional 'hf' extra: huggingface_hub) ----

    # A hf:// path inside a repository and ending like this is taken for a file
    # without asking the Hub, so that a long list of documents does not cost
    # one request each to resolve
    HF_FILE_EXTENSIONS = (".pdf", ".txt", ".xml") + ARCHIVE_EXTENSIONS

    @staticmethod
    def _is_hf(path: Any) -> bool:
        """Return True if path is a hf:// URI (dataset, bucket or other Hub repository)."""
        return isinstance(path, str) and path.startswith("hf://")

    def _is_hf_file_path(self, uri: str) -> bool:
        """Tell, from its name alone, whether a hf:// URI is a document or an archive.

        Only a path below the repository can be: hf://datasets/user/scans.pdf
        is a dataset named scans.pdf (they exist), to be listed.
        """
        parts = uri[len("hf://"):].split("/")
        return (len(parts) >= 4 and parts[0] in ("datasets", "buckets", "spaces")
                and parts[-1].lower().endswith(self.HF_FILE_EXTENSIONS))

    def _import_huggingface_hub(self) -> Any:
        try:
            import huggingface_hub
            return huggingface_hub
        except ImportError as e:
            raise ImportError(
                "Reading from hf:// requires the optional 'hf' extra. "
                "Install it with: pip install grobid-client-python[hf]"
            ) from e

    def _hf_fs(self) -> Any:
        """Return the Hugging Face filesystem shared by listing and reading.

        It resolves hf://datasets/..., hf://buckets/... (and the other
        repository types) and reads files over HTTP ranges. The instance is
        this client's own rather than the one fsspec shares process-wide, so
        that the token of one client is never used by another.
        """
        if self._hf_fs_instance is None:
            hub = self._import_huggingface_hub()
            self._hf_fs_instance = hub.HfFileSystem(token=self.hf_token, skip_instance_cache=True)
        return self._hf_fs_instance

    def _hf_access_error(self, uri: str, error: BaseException) -> Optional[HubAccessError]:
        """Return the error to raise if `error` means that uri cannot be reached.

        That is a repository or bucket the Hub reports as not found (its answer
        for a private one read without the rights, as for a missing one), a
        gated one, or a rejected token. Anything else (a file missing from a
        readable repository, a network failure) gives None.

        A gated repository can be listed by anyone: it is reading a file of it
        that fails, so this is asked on reads as well as on listings.
        """
        # The Hub's error is seldom the one that surfaces: the file system
        # raises FileNotFoundError from it, and zipfile, reading a zip it is
        # refused, reports "not a zip file" over it
        chain: List[BaseException] = []
        link: Optional[BaseException] = error
        while link is not None and link not in chain:
            chain.append(link)
            link = link.__cause__ or link.__context__
        names = {cls.__name__ for link in chain for cls in type(link).__mro__}
        statuses = {getattr(getattr(link, "response", None), "status_code", None) for link in chain}
        unreachable = bool(names & {"RepositoryNotFoundError", "BucketNotFoundError"})
        if not unreachable and not ("HfHubHTTPError" in names and statuses & {401, 403}):
            return None

        hub = self._import_huggingface_hub()
        token = self.hf_token
        if token is None and not hub.constants.HF_HUB_DISABLE_IMPLICIT_TOKEN:
            token = hub.get_token()
        if "GatedRepoError" in names:
            if token is None:
                return HubAccessError(
                    f"Cannot read {uri}: the repository is gated and no Hugging Face token was "
                    "found. Ask for access on its page, then log in with `hf auth login`, set the "
                    "HF_TOKEN environment variable, or pass a token (--hf-token on the command "
                    "line, hf_token= in Python)."
                )
            return HubAccessError(
                f"Cannot read {uri}: the repository is gated and the account of the Hugging Face "
                "token in use has not been given access. Ask for it on the repository's page "
                "(`hf auth whoami` tells which account that is)."
            )
        if token is None:
            return HubAccessError(
                f"Cannot read {uri}: it does not exist, or it is private or gated and no "
                "Hugging Face token was found. Log in with `hf auth login`, set the HF_TOKEN "
                "environment variable, or pass a token (--hf-token on the command line, "
                "hf_token= in Python)."
            )
        return HubAccessError(
            f"Cannot read {uri}: it does not exist, or the Hugging Face token in use has no "
            "access to it. Check the name, and the account with `hf auth whoami`."
        )

    def _raise_if_unreachable(self, uri: str, error: BaseException) -> None:
        """Raise HubAccessError when `error` means the source of uri cannot be read.

        Such a failure is not one document's: no file of that repository will
        be read until the caller authenticates, so the run stops and says so
        rather than report every document as failed.
        """
        if isinstance(error, HubAccessError):
            raise error
        if self._is_hf(uri):
            access_error = self._hf_access_error(uri, error)
            if access_error is not None:
                raise access_error from error

    def _hf_open(self, uri: str) -> BinaryIO:
        """Open a Hub file as a seekable binary stream (HTTP range-streamed).

        As for S3, zipfile can then read the central directory and the
        requested entries of a remote zip without downloading all of it.
        """
        try:
            return self._hf_fs().open(uri, "rb")
        except Exception as e:
            self._raise_if_unreachable(uri, e)
            raise

    def _resolve_hf_paths(self, uri: str) -> list:
        """Resolve a hf:// file/folder/glob into a sorted list of file URIs.

        - ``hf://datasets/user/repo/papers/a.pdf``  -> that single file
        - ``hf://datasets/user/repo``               -> every file of the dataset
        - ``hf://buckets/user/bucket/papers``       -> every file under the folder
        - ``hf://datasets/user/repo/**/*.pdf``      -> the files matching the glob

        A revision can follow the repository name (``user/repo@v1.0``).
        Raises HubAccessError when the repository or bucket cannot be reached.
        """
        key = uri[len("hf://"):]
        has_magic = glob.has_magic(key)
        if not has_magic and self._is_hf_file_path(uri):
            return [uri]  # a concrete file: whether it can be read is found out when opening it

        try:
            fs = self._hf_fs()
            # A long-lived client must not list from a previous run's cache
            fs.invalidate_cache()
            if has_magic:
                magic = min(uri.find(c) for c in "*?[" if c in uri)
                # Checked first: glob() itself reports an unreachable
                # repository as nothing matched
                fs.info(uri[:magic].rsplit("/", 1)[0])
                found = [name for name, info in fs.glob(uri, detail=True).items() if info["type"] == "file"]
            elif fs.info(uri)["type"] == "file":
                return [uri]
            else:
                found = fs.find(uri)
        except NotImplementedError:
            # The Hub cannot be listed above a repository (hf://datasets, hf://datasets/user)
            self.logger.warning(f"Invalid hf uri (a dataset, bucket or repository is expected): {uri}")
            return []
        except ImportError:
            raise
        except Exception as e:
            self._raise_if_unreachable(uri, e)
            if isinstance(e, FileNotFoundError):
                self.logger.warning(f"Input path does not exist: {uri}")
                return []
            raise
        return [f"hf://{name}" for name in sorted(found)]

    def _print_processing_summary(
            self,
            processed: int,
            errors: int,
            skipped: int,
            total: int,
            runtime: float,
            skip_errors: bool = False
    ) -> None:
        """Print the final processing statistics (shared by all input modes)."""
        docs_per_second = processed / runtime if runtime > 0 else 0
        seconds_per_doc = runtime / processed if processed > 0 else 0

        print(f"Processing completed: {processed} out of {total} files processed", flush=True)
        print(f"Errors: {errors} out of {total} files processed", flush=True)
        if self._ocr_engine is not None:
            print(f"OCR: {self._ocr_count} scanned file(s) among the processed ones", flush=True)
        if skipped > 0:
            reason = "already existed or previously failed" if skip_errors else "already existed"
            print(f"Skipped: {skipped} out of {total} files ({reason}, use --force to reprocess)", flush=True)

        print(f"⏱️  Total runtime: {runtime:.2f} seconds", flush=True)
        print(f"🚀 Speed: {docs_per_second:.2f} documents/second", flush=True)
        print(f" Throughput: {seconds_per_doc:.2f} seconds/document", flush=True)

    def _run_file_batches(
            self,
            service: str,
            input_files: list,
            input_path: str,
            output: Optional[str],
            n: int,
            generate_ids: bool,
            consolidate_header: bool,
            consolidate_citations: bool,
            include_raw_citations: bool,
            include_raw_affiliations: bool,
            tei_coordinates: bool,
            segment_sentences: bool,
            force: bool,
            verbose: bool,
            flavor: Optional[str],
            json_output: bool,
            markdown_output: bool,
            skip_errors: bool = False,
            typed_area: bool = False,
            typed_areas_dir: Optional[str] = None,
            typed_area_server: Optional[str] = None
    ) -> Tuple[int, int, int]:
        """Run process_batch over a list of files in chunks of queue_size.

        Returns the aggregated (processed, errors, skipped) counts.
        """
        queue_size = self._effective_queue_size(n, local_files=True)
        processed_files_count = 0
        errors_files_count = 0
        skipped_files_count = 0

        batch = []
        for input_file in input_files:
            if verbose:
                try:
                    self.logger.info(f"Found file: {os.path.basename(input_file)}")
                except UnicodeEncodeError:
                    # may happen on linux see https://stackoverflow.com/questions/27366479/python-3-os-walk-file-paths-unicodeencodeerror-utf-8-codec-cant-encode-s
                    self.logger.warning("Could not log filename due to encoding issues")

            batch.append(input_file)

            if len(batch) == queue_size:
                batch_processed, batch_errors, batch_skipped = self.process_batch(
                    service, batch, input_path, output, n, generate_ids,
                    consolidate_header, consolidate_citations, include_raw_citations,
                    include_raw_affiliations, tei_coordinates, segment_sentences,
                    force, verbose, flavor, json_output, markdown_output,
                    skip_errors=skip_errors,
                    typed_area=typed_area,
                    typed_areas_dir=typed_areas_dir,
                    typed_area_server=typed_area_server
                )
                processed_files_count += batch_processed
                errors_files_count += batch_errors
                skipped_files_count += batch_skipped
                batch = []

        if batch:
            batch_processed, batch_errors, batch_skipped = self.process_batch(
                service, batch, input_path, output, n, generate_ids,
                consolidate_header, consolidate_citations, include_raw_citations,
                include_raw_affiliations, tei_coordinates, segment_sentences,
                force, verbose, flavor, json_output, markdown_output,
                skip_errors=skip_errors,
                typed_area=typed_area,
                typed_areas_dir=typed_areas_dir,
                typed_area_server=typed_area_server
            )
            processed_files_count += batch_processed
            errors_files_count += batch_errors
            skipped_files_count += batch_skipped

        return processed_files_count, errors_files_count, skipped_files_count

    def _is_eligible_input(self, filename: str, service: str) -> bool:
        """Return True if a file name is a valid input for the given service."""
        # macOS AppleDouble metadata entries (._paper.pdf), which tar and zip
        # add next to the real files, carry the extension but not the document
        if filename.startswith("._"):
            return False
        if service == 'processCitationList':
            # The input is a text file with one raw citation per line; a PDF
            # would be read as text by process_txt and fail. An error marker
            # (<stem>_<status>.txt, written next to the inputs when no output
            # directory is given) is not an input either, or a rerun would
            # post the markers of the previous run as citation lists.
            if self.ERROR_FILE_RE.search(filename):
                return False
            return filename.endswith(".txt") or filename.endswith(".TXT")
        if service == 'processCitationPatentST36':
            # ST.36 patent documents are XML; GROBID answers a PDF posted
            # there with 204 No Content, which became an error marker
            return filename.endswith(".xml") or filename.endswith(".XML")
        return filename.endswith(".pdf") or filename.endswith(".PDF")

    def _looks_like_archive(self, path: str) -> bool:
        """Return True if the path/URI name has a known archive extension."""
        lower = path.lower()
        return any(lower.endswith(ext) for ext in self.ARCHIVE_EXTENSIONS)

    def _is_archive(self, path: str) -> bool:
        """Return True if path is an existing local zip/tar archive file."""
        return os.path.isfile(path) and self._looks_like_archive(path)

    def _archive_stem(self, path: str) -> str:
        """Strip a known archive extension from path (e.g. docs.tar.gz -> docs)."""
        lower = path.lower()
        for ext in self.ARCHIVE_EXTENSIONS:
            if lower.endswith(ext):
                return path[:-len(ext)]
        return os.path.splitext(path)[0]

    def _safe_member_path(self, dest_dir: str, arcname: str) -> Optional[str]:
        """Resolve an archive entry name to a safe path under dest_dir.

        Leading slashes, drive letters and '..' components are stripped to
        prevent path-traversal ("zip slip") outside of dest_dir. Returns None
        if the entry name has no usable path component.
        """
        normalized = arcname.replace("\\", "/")
        parts = [
            p for p in normalized.split("/")
            if p not in ("", ".", "..") and not re.fullmatch(r"[A-Za-z]:", p)
        ]
        if not parts:
            return None
        return os.path.join(dest_dir, *parts)

    def _open_archive(self, archive_path: str) -> Tuple[str, Any, list]:
        """Open a zip/tar archive and return (kind, handle, member_names).

        member_names contains only regular files (directories are skipped).
        For s3:// and hf:// zips the archive is range-streamed (not fully
        downloaded); the underlying stream is stashed on the handle so the
        caller can close it.

        The handle is a ZipFile or a TarFile, which share no common interface
        here: which one it is, is what the returned "kind" tag is for, and it is
        the tag - not the type - that the callers dispatch on.
        """
        archive: Any
        if self._is_remote(archive_path):
            if not archive_path.lower().endswith(".zip"):
                raise ValueError(
                    f"Only .zip archives can be range-streamed from s3:// or hf://: {archive_path}"
                )
            stream = self._remote_open(archive_path)
            try:
                archive = zipfile.ZipFile(stream)
            except BaseException:
                stream.close()   # not a zip: nobody else will close the stream
                raise
            archive._grobid_stream = stream  # closed by _process_archive_core
            names = [n for n in archive.namelist() if not n.endswith("/")]
            return "zip", archive, names

        if archive_path.lower().endswith(".zip"):
            archive = zipfile.ZipFile(archive_path)
            names = [n for n in archive.namelist() if not n.endswith("/")]
            return "zip", archive, names

        archive = tarfile.open(archive_path, "r:*")
        try:
            names = [m.name for m in archive.getmembers() if m.isfile()]
        except BaseException:
            archive.close()  # a truncated tar fails while listing
            raise
        return "tar", archive, names

    def _extract_archive_member(
            self,
            kind: str,
            archive: Any,
            member_name: str,
            dest_dir: str
    ) -> Optional[str]:
        """Stream a single archive entry to dest_dir, preserving its relative path.

        Returns the path of the extracted file, or None if it was skipped.
        """
        target = self._safe_member_path(dest_dir, member_name)
        if target is None:
            self.logger.warning(f"Skipping archive entry with unsafe path: {member_name}")
            return None

        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)

        if kind == "zip":
            source = archive.open(member_name)
        else:
            source = archive.extractfile(archive.getmember(member_name))
            if source is None:
                return None

        try:
            with open(target, "wb") as out_file:
                shutil.copyfileobj(source, out_file)
        finally:
            source.close()

        return target

    def _read_archive_member(self, kind: str, archive: Any, member_name: str) -> Optional[BinaryIO]:
        """Read a single archive entry into memory as a named document.

        The entry never touches the disk: it goes straight from the archive to
        process_pdf, which accepts a named stream. The stream is named after the
        entry (sanitized the same way extraction is), and that name is what the
        output file is derived from. Returns None if the entry is unusable.
        """
        name = self._safe_member_path("", member_name)
        if name is None:
            self.logger.warning(f"Skipping archive entry with unsafe path: {member_name}")
            return None

        if kind == "zip":
            source = archive.open(member_name)
        else:
            source = archive.extractfile(archive.getmember(member_name))
            if source is None:
                return None

        try:
            document = io.BytesIO(source.read())
        finally:
            source.close()

        document.name = name
        return document

    def process_archive(
            self,
            service: str,
            archive_path: str,
            output: Optional[str] = None,
            n: int = 10,
            generate_ids: bool = False,
            consolidate_header: bool = True,
            consolidate_citations: bool = False,
            include_raw_citations: bool = False,
            include_raw_affiliations: bool = False,
            tei_coordinates: bool = False,
            segment_sentences: bool = False,
            force: bool = True,
            verbose: bool = False,
            flavor: Optional[str] = None,
            json_output: bool = False,
            markdown_output: bool = False,
            skip_errors: bool = False,
            typed_area: bool = False,
            typed_areas_dir: Optional[str] = None,
            typed_area_server: Optional[str] = None
    ) -> None:
        """Process the eligible files contained in a zip/tar archive.

        The archive is never fully decompressed: entries are read straight into
        memory in chunks of ``queue_size`` (from the config) and each chunk is
        sent to GROBID via ``process_batch``, so memory usage stays bounded by
        the chunk size and nothing but the results ever touches the disk. (The
        exception is ``processCitationList``, whose ``.txt`` inputs are read
        from a path and therefore still go through a temporary directory.)
        Output files follow the same naming convention as directory
        processing: the entry's path inside the archive is mirrored under
        ``output`` (``nested/y.pdf`` -> ``<output>/nested/y.grobid.tei.xml``).
        """
        start_time = time.time()
        self._output_claims = {}
        self._ocr_count = 0
        if output is not None:
            output = os.path.expanduser(output)
        self._warn_on_consolidation_timeout(consolidate_citations)

        # Entries are about to be posted from memory with up to n in flight
        if service != 'processCitationList':
            self._warn_on_engine_concurrency(n)

        total_files, processed, errors, skipped = self._process_archive_core(
            service, archive_path, output, n, generate_ids, consolidate_header,
            consolidate_citations, include_raw_citations, include_raw_affiliations,
            tei_coordinates, segment_sentences, force, verbose, flavor,
            json_output, markdown_output, skip_errors=skip_errors,
            typed_area=typed_area, typed_areas_dir=typed_areas_dir,
            typed_area_server=typed_area_server
        )

        if total_files == 0:
            return

        runtime = time.time() - start_time
        self._print_processing_summary(
            processed, errors, skipped, total_files, runtime, skip_errors=skip_errors
        )

    def _archive_member_is_done(self, member_name: str, output: str, force: bool, skip_errors: bool,
                                json_output: bool, markdown_output: bool,
                                source: Optional[Tuple[str, str]] = None) -> bool:
        """Tell, before reading it, whether an archive entry would be skipped.

        process_batch makes the same decision, but only once it holds the
        entry's bytes: for an s3:// zip that means downloading every entry a
        previous run already finished just to skip it. An entry whose TEI is
        there but whose requested JSON or Markdown is missing is not done:
        process_batch regenerates those from the TEI.
        """
        name = self._safe_member_path("", member_name)
        if name is None:
            return False  # _read_archive_member reports it
        filename = self._output_file_name(name, ".", output)
        if source is not None:
            # Claimed even when done or forced: an entry finished by an
            # earlier run still owns its name in this one
            filename = self._claim_output_file(filename, *source)
        if force:
            return False
        if os.path.isfile(filename):
            if json_output and not os.path.isfile(filename.replace(self.TEI_SUFFIX, '.json')):
                return False
            if markdown_output and not os.path.isfile(filename.replace(self.TEI_SUFFIX, '.md')):
                return False
            return True
        return skip_errors and bool(self._find_error_files(filename))

    def _process_archive_core(
            self,
            service: str,
            archive_path: str,
            output: Optional[str],
            n: int,
            generate_ids: bool,
            consolidate_header: bool,
            consolidate_citations: bool,
            include_raw_citations: bool,
            include_raw_affiliations: bool,
            tei_coordinates: bool,
            segment_sentences: bool,
            force: bool,
            verbose: bool,
            flavor: Optional[str],
            json_output: bool,
            markdown_output: bool,
            skip_errors: bool = False,
            typed_area: bool = False,
            typed_areas_dir: Optional[str] = None,
            typed_area_server: Optional[str] = None
    ) -> Tuple[int, int, int, int]:
        """Stream and process an archive; return (total, processed, errors, skipped).

        Does not print the final summary (the caller does), so it can be
        aggregated with other inputs when resolving a glob pattern.
        """
        queue_size = self._effective_queue_size(n)

        # Results must survive the temporary extraction directories, so when no
        # output is given we default to a directory named after the archive. For
        # remote archives there is no local home, so use the object's basename.
        if output is None:
            if self._is_remote(archive_path):
                output = self._archive_stem(self._remote_basename(archive_path))
            else:
                output = self._archive_stem(archive_path)

        try:
            kind, archive, member_names = self._open_archive(archive_path)
        except Exception as e:
            # Without credentials no s3:// archive of the run can be read:
            # stop, so that the caller can say so (and suggest
            # --no-sign-request) rather than report nothing to process.
            # The same goes for a hf:// repository that cannot be read.
            self._raise_if_unreachable(archive_path, e)
            if _is_missing_credentials(e):
                raise
            self.logger.error(f"Could not open archive {archive_path}: {str(e)}")
            return 0, 0, 0, 0

        processed_files_count = 0
        errors_files_count = 0
        skipped_files_count = 0
        total_files = 0

        try:
            eligible_members = [
                name for name in member_names
                if self._is_eligible_input(os.path.basename(name), service)
            ]
            total_files = len(eligible_members)
            if total_files == 0:
                self.logger.warning(f"No eligible files found in archive {archive_path}")
                return 0, 0, 0, 0

            print(f"Found {total_files} file(s) to process in {archive_path}", flush=True)

            # Citation lists go through process_txt, which reads from a path, so
            # they still take the extract-to-a-temp-dir route. Everything else is
            # read straight from the archive into memory and posted from there.
            use_disk = service == 'processCitationList'

            # Entries are told apart from same-named ones of another input of
            # the run by the archive they come from
            archive_label = self._archive_stem(os.path.basename(archive_path))

            def member_source(member: str) -> Tuple[str, str]:
                return f"{archive_path}::{member}", archive_label

            # Entries a previous run finished are skipped up front, so that a
            # resumed run does not read (for s3, download) them again
            pending_members = [
                name for name in eligible_members
                if not self._archive_member_is_done(name, output, force, skip_errors,
                                                    json_output, markdown_output,
                                                    source=member_source(name))
            ]
            skipped_files_count += total_files - len(pending_members)
            if skipped_files_count:
                self.logger.info(
                    f"{skipped_files_count} file(s) in {archive_path} already processed, skipping "
                    f"(use --force to reprocess them)")

            for chunk_start in range(0, len(pending_members), queue_size):
                chunk = pending_members[chunk_start:chunk_start + queue_size]

                if not use_disk:
                    documents = []
                    sources = {}
                    for member_name in chunk:
                        if verbose:
                            self.logger.info(f"Reading {member_name} from {archive_path}")
                        document = self._read_archive_member(kind, archive, member_name)
                        if document is not None:
                            documents.append(document)
                            sources[document.name] = member_source(member_name)

                    if not documents:
                        continue

                    batch_processed, batch_errors, batch_skipped = self.process_batch(
                        service,
                        documents,
                        ".",
                        output,
                        n,
                        generate_ids,
                        consolidate_header,
                        consolidate_citations,
                        include_raw_citations,
                        include_raw_affiliations,
                        tei_coordinates,
                        segment_sentences,
                        force,
                        verbose,
                        flavor,
                        json_output,
                        markdown_output,
                        skip_errors=skip_errors,
                        typed_area=typed_area,
                        typed_areas_dir=typed_areas_dir,
                        typed_area_server=typed_area_server,
                        sources=sources
                    )
                    processed_files_count += batch_processed
                    errors_files_count += batch_errors
                    skipped_files_count += batch_skipped
                    continue

                temp_dir = tempfile.mkdtemp(prefix="grobid_archive_")
                try:
                    extracted_files = []
                    extracted_sources = {}
                    for member_name in chunk:
                        if verbose:
                            self.logger.info(f"Extracting {member_name} from {archive_path}")
                        extracted = self._extract_archive_member(kind, archive, member_name, temp_dir)
                        if extracted is not None:
                            extracted_files.append(extracted)
                            extracted_sources[extracted] = member_source(member_name)

                    if not extracted_files:
                        continue

                    batch_processed, batch_errors, batch_skipped = self.process_batch(
                        service,
                        extracted_files,
                        temp_dir,
                        output,
                        n,
                        generate_ids,
                        consolidate_header,
                        consolidate_citations,
                        include_raw_citations,
                        include_raw_affiliations,
                        tei_coordinates,
                        segment_sentences,
                        force,
                        verbose,
                        flavor,
                        json_output,
                        markdown_output,
                        skip_errors=skip_errors,
                        typed_area=typed_area,
                        typed_areas_dir=typed_areas_dir,
                        typed_area_server=typed_area_server,
                        sources=extracted_sources
                    )
                    processed_files_count += batch_processed
                    errors_files_count += batch_errors
                    skipped_files_count += batch_skipped
                finally:
                    shutil.rmtree(temp_dir, ignore_errors=True)
        finally:
            try:
                archive.close()
            finally:
                # ZipFile does not close a file object we passed in (the s3 stream)
                stream = getattr(archive, "_grobid_stream", None)
                if stream is not None:
                    stream.close()

        return total_files, processed_files_count, errors_files_count, skipped_files_count

    def _process_remote_files(
            self,
            service: str,
            uris: list,
            output: Optional[str],
            n: int,
            generate_ids: bool,
            consolidate_header: bool,
            consolidate_citations: bool,
            include_raw_citations: bool,
            include_raw_affiliations: bool,
            tei_coordinates: bool,
            segment_sentences: bool,
            force: bool,
            verbose: bool,
            flavor: Optional[str],
            json_output: bool,
            markdown_output: bool,
            skip_errors: bool = False,
            typed_area: bool = False,
            typed_areas_dir: Optional[str] = None,
            typed_area_server: Optional[str] = None
    ) -> Tuple[int, int, int, int]:
        """Stream loose remote (s3 or hf) files into memory in chunks and process them.

        Returns (total, processed, errors, skipped). Objects are fetched a
        batch at a time straight into memory, so nothing is written to disk and
        memory stays bounded by the chunk size.
        """
        total = len(uris)
        if total == 0:
            return 0, 0, 0, 0
        # Remote files have no local home; default output to the current dir.
        if output is None:
            output = "."

        queue_size = self._effective_queue_size(n)
        print(f"Found {total} remote file(s) to process", flush=True)
        # Objects are named relative to their common prefix so that the
        # output mirrors the listed "directory", as it does for local ones
        prefix = self._remote_common_prefix(uris)
        processed_count = 0
        error_count = 0
        skipped_count = 0

        # Citation lists go through process_txt, which reads from a path, so
        # they still take the download-to-a-temp-dir route. Everything else is
        # fetched straight into memory and posted from there.
        use_disk = service == 'processCitationList'

        for chunk_start in range(0, total, queue_size):
            chunk = uris[chunk_start:chunk_start + queue_size]

            if not use_disk:
                documents = []
                for uri in chunk:
                    if verbose:
                        self.logger.info(f"Fetching {uri}")
                    try:
                        with self._remote_open(uri) as source:
                            document = io.BytesIO(source.read())
                    except Exception as e:
                        self._raise_if_unreachable(uri, e)
                        self.logger.error(f"Failed to fetch {uri}: {str(e)}")
                        error_count += 1
                        continue
                    document.name = self._remote_relative_name(uri, prefix)
                    documents.append(document)

                if not documents:
                    continue

                batch_processed, batch_errors, batch_skipped = self.process_batch(
                    service,
                    documents,
                    ".",
                    output,
                    n,
                    generate_ids,
                    consolidate_header,
                    consolidate_citations,
                    include_raw_citations,
                    include_raw_affiliations,
                    tei_coordinates,
                    segment_sentences,
                    force,
                    verbose,
                    flavor,
                    json_output,
                    markdown_output,
                    skip_errors=skip_errors,
                    typed_area=typed_area,
                    typed_areas_dir=typed_areas_dir,
                    typed_area_server=typed_area_server
                )
                processed_count += batch_processed
                error_count += batch_errors
                skipped_count += batch_skipped
                continue

            temp_dir = tempfile.mkdtemp(prefix="grobid_remote_")
            try:
                local_files = []
                for uri in chunk:
                    if verbose:
                        self.logger.info(f"Fetching {uri}")
                    dest = os.path.join(temp_dir, self._remote_relative_name(uri, prefix))
                    try:
                        os.makedirs(os.path.dirname(dest), exist_ok=True)
                        with self._remote_open(uri) as src, open(dest, "wb") as out_file:
                            shutil.copyfileobj(src, out_file)
                        local_files.append(dest)
                    except Exception as e:
                        self._raise_if_unreachable(uri, e)
                        self.logger.error(f"Failed to fetch {uri}: {str(e)}")
                        error_count += 1

                if not local_files:
                    continue

                batch_processed, batch_errors, batch_skipped = self.process_batch(
                    service,
                    local_files,
                    temp_dir,
                    output,
                    n,
                    generate_ids,
                    consolidate_header,
                    consolidate_citations,
                    include_raw_citations,
                    include_raw_affiliations,
                    tei_coordinates,
                    segment_sentences,
                    force,
                    verbose,
                    flavor,
                    json_output,
                    markdown_output,
                    skip_errors=skip_errors,
                    typed_area=typed_area,
                    typed_areas_dir=typed_areas_dir,
                    typed_area_server=typed_area_server
                )
                processed_count += batch_processed
                error_count += batch_errors
                skipped_count += batch_skipped
            finally:
                shutil.rmtree(temp_dir, ignore_errors=True)

        return total, processed_count, error_count, skipped_count

    def process_batch(
            self,
            service: str,
            input_files: list,
            input_path: str,
            output: Optional[str],
            n: int,
            generate_ids: bool,
            consolidate_header: bool,
            consolidate_citations: bool,
            include_raw_citations: bool,
            include_raw_affiliations: bool,
            tei_coordinates: bool,
            segment_sentences: bool,
            force: bool,
            verbose: bool = False,
            flavor: Optional[str] = None,
            json_output: bool = False,
            markdown_output: bool = False,
            skip_errors: bool = False,
            typed_area: bool = False,
            typed_areas_dir: Optional[str] = None,
            typed_area_server: Optional[str] = None,
            sources: Optional[dict] = None
    ) -> Tuple[int, int, int]:
        """Process one batch of inputs, writing a TEI (or an error marker) for each.

        ``sources`` optionally maps an input's name to ``(identity, suffix)``,
        for inputs whose name does not tell where they come from (archive
        entries): see _claim_output_file.
        """
        batch_start_time = time.time()
        if verbose:
            self.logger.info(f"{len(input_files)} files to process in current batch")

        processed_count = 0
        error_count = 0
        skipped_count = 0

        # we use ThreadPoolExecutor and not ProcessPoolExecutor because it is an I/O intensive process
        # A pool of one is still a pool: n < 1 would make ThreadPoolExecutor raise
        self._stopping.clear()
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, n)) as executor:
            results = []
            # Output file of every input sent, by the name process_pdf returns
            planned = {}
            try:
                for input_file in input_files:
                    # An entry is either a path or an in-memory document (a named
                    # stream, as fed by the archive/s3 streaming). Either way it goes
                    # by its name here, and process_pdf returns that same name, so
                    # the results below land on the same output file.
                    input_name = input_file if isinstance(input_file, str) else self._document_name(input_file)
                    # check if TEI file is already produced
                    filename = self._claim_output_file(
                        self._output_file_name(input_name, input_path, output),
                        *self._input_source(input_file, input_name, sources))
                    if not force and os.path.isfile(filename):
                        self.logger.info(
                            f"{filename} already exists, skipping... (use --force to reprocess pdf input files)")
                        skipped_count += 1

                        # Check if JSON output is needed but JSON file doesn't exist
                        if json_output:
                            json_filename = filename.replace('.grobid.tei.xml', '.json')
                            # Expand ~ to home directory before checking file existence
                            json_filename_expanded = os.path.expanduser(json_filename)
                            if not os.path.isfile(json_filename_expanded):
                                self.logger.info(f"JSON file {json_filename} does not exist, generating JSON from existing TEI...")
                                try:
                                    converter: Any = TEI2LossyJSONConverter()
                                    json_data = converter.convert_tei_file(filename, stream=False)

                                    if json_data:
                                        self._write_atomic(
                                            json_filename_expanded,
                                            json.dumps(json_data, indent=2, ensure_ascii=False))
                                        self.logger.debug(f"Successfully created JSON file: {json_filename_expanded}")
                                    else:
                                        self.logger.warning(f"Failed to convert TEI to JSON for {filename}")
                                except Exception as e:
                                    self.logger.error(f"Failed to convert TEI to JSON for {filename}: {str(e)}")

                        # Check if Markdown output is needed but Markdown file doesn't exist
                        if markdown_output:
                            markdown_filename = filename.replace('.grobid.tei.xml', '.md')
                            # Expand ~ to home directory before checking file existence
                            markdown_filename_expanded = os.path.expanduser(markdown_filename)
                            if not os.path.isfile(markdown_filename_expanded):
                                self.logger.info(f"Markdown file {markdown_filename} does not exist, generating Markdown from existing TEI...")
                                try:
                                    from .format.TEI2Markdown import TEI2MarkdownConverter
                                    converter = TEI2MarkdownConverter()
                                    markdown_data = converter.convert_tei_file(filename)

                                    if markdown_data:
                                        self._write_atomic(markdown_filename_expanded, markdown_data)
                                        self.logger.debug(f"Successfully created Markdown file: {markdown_filename_expanded}")
                                    else:
                                        self.logger.warning(f"Failed to convert TEI to Markdown for {filename}")
                                except Exception as e:
                                    self.logger.error(f"Failed to convert TEI to Markdown for {filename}: {str(e)}")

                        continue

                    # Documents that already failed are usually going to fail again
                    # as long as nothing changed, so --skip-errors lets a re-run go
                    # straight past them. See issue #119.
                    if not force and skip_errors:
                        previous_errors = self._find_error_files(filename)
                        if previous_errors:
                            self.logger.info(
                                f"{input_name} previously failed ({os.path.basename(previous_errors[0])}), "
                                f"skipping... (use --force to retry it)")
                            skipped_count += 1
                            continue

                    selected_process: Any = self.process_pdf
                    if service == 'processCitationList':
                        selected_process = self.process_txt

                    if verbose:
                        self.logger.info(f"Adding {input_name} to the queue")

                    # Typed areas describe the layout of a PDF: a citation list
                    # (process_txt) has none, and does not take the arguments.
                    typed_area_args: dict = {}
                    if service != 'processCitationList':
                        typed_area_args = {
                            "typed_area": typed_area,
                            "typed_areas_dir": typed_areas_dir,
                            "typed_area_server": typed_area_server,
                        }

                    r = executor.submit(
                        selected_process,
                        service,
                        input_file,
                        generate_ids,
                        consolidate_header,
                        consolidate_citations,
                        include_raw_citations,
                        include_raw_affiliations,
                        tei_coordinates,
                        segment_sentences,
                        flavor,
                        -1,
                        -1,
                        **typed_area_args)

                    results.append(r)
                    planned[input_name] = filename

                for r in concurrent.futures.as_completed(results):
                    input_file, status, text = r.result()
                    filename = planned.get(input_file) or self._output_file_name(input_file, input_path, output)

                    if status != 200 or text is None:
                        self.logger.error(f"Processing of {input_file} failed with error {status}: {text}")
                        error_count += 1
                        # writing error file with suffixed error code
                        error_filename = self._error_file_name(filename, status)
                        try:
                            self._write_atomic(error_filename, text if text is not None else "")
                            self.logger.info(f"Error details written to {error_filename}")
                            # A previous run may have failed with a different status code;
                            # keep only the marker of this run so the error state of the
                            # document stays unambiguous (and skippable).
                            self._remove_error_files(filename, keep=error_filename)
                        except OSError as e:
                            self.logger.error(f"Failed to write error file {filename}: {str(e)}")
                    else:
                        # writing TEI file
                        try:
                            self._write_atomic(filename, text)
                            self.logger.debug(f"Successfully wrote TEI file: {filename}")
                            # Counted once the TEI is on disk: a failed write
                            # leaves no output and must not be reported as done
                            processed_count += 1

                            # The document no longer is in error: drop the marker left by
                            # a previous failed run so it is not skipped by --skip-errors.
                            self._remove_error_files(filename)


                            # Convert to JSON if requested
                            if json_output:
                                try:
                                    converter = TEI2LossyJSONConverter()
                                    json_data = converter.convert_tei_file(filename, stream=False)
                                
                                    if json_data:
                                        json_filename = filename.replace('.grobid.tei.xml', '.json')
                                        # Always write JSON file when TEI is written (respects --force behavior)
                                        json_filename_expanded = os.path.expanduser(json_filename)
                                        self._write_atomic(
                                            json_filename_expanded,
                                            json.dumps(json_data, indent=2, ensure_ascii=False))
                                        self.logger.debug(f"Successfully wrote JSON file: {json_filename_expanded}")
                                    else:
                                        self.logger.warning(f"Failed to convert TEI to JSON for {filename}")
                                except Exception as e:
                                    self.logger.error(f"Failed to convert TEI to JSON for {filename}: {str(e)}")
                        
                            # Convert to Markdown if requested
                            if markdown_output:
                                try:
                                    from .format.TEI2Markdown import TEI2MarkdownConverter
                                    converter = TEI2MarkdownConverter()
                                    markdown_data = converter.convert_tei_file(filename)

                                    if markdown_data is not None:
                                        markdown_filename = filename.replace('.grobid.tei.xml', '.md')
                                        # Always write Markdown file when TEI is written (respects --force behavior)
                                        markdown_filename_expanded = os.path.expanduser(markdown_filename)
                                        self._write_atomic(markdown_filename_expanded, markdown_data)
                                        self.logger.debug(f"Successfully wrote Markdown file: {markdown_filename_expanded}")
                                    else:
                                        self.logger.warning(f"Failed to convert TEI to Markdown for {filename}")
                                except Exception as e:
                                    self.logger.error(f"Failed to convert TEI to Markdown for {filename}: {str(e)}")
                                
                        except OSError as e:
                            self.logger.error(f"Failed to write TEI XML file {filename}: {str(e)}")
                            error_count += 1
            except BaseException:
                # Ctrl-C (or any error) while results are awaited: the pool is
                # about to be joined, so its threads must not keep retrying
                self._stop_workers(results)
                raise


        # Calculate batch statistics
        batch_runtime = time.time() - batch_start_time
        batch_docs_per_second = processed_count / batch_runtime if batch_runtime > 0 else 0
        batch_seconds_per_docs = batch_runtime / processed_count if processed_count > 0 else 0
        
        if verbose:
            self.logger.info(f"⏱️  Runtime: {batch_runtime:.2f} seconds")
            self.logger.info(f"🚀 Speed: {batch_docs_per_second:.2f} documents/second")
            self.logger.info(f" Throughput: {batch_seconds_per_docs:.2f} seconds/document")

        return processed_count, error_count, skipped_count

    def process_pdf(
            self,
            service: str,
            pdf_file: Union[str, bytes, bytearray, memoryview, BinaryIO],
            generate_ids: bool = False,
            consolidate_header: bool = True,
            consolidate_citations: bool = False,
            include_raw_citations: bool = False,
            include_raw_affiliations: bool = False,
            tei_coordinates: bool = False,
            segment_sentences: bool = False,
            flavor: Optional[str] = None,
            start: int = -1,
            end: int = -1,
            typed_area: bool = False,
            typed_areas_dir: Optional[str] = None,
            typed_area_server: Optional[str] = None
    ) -> Tuple[str, int, Optional[str]]:
        """Send a single PDF to GROBID.

        ``pdf_file`` is either a path to read from disk, or the document itself
        already in memory - bytes, or any binary stream - for callers that got
        the PDF from somewhere else than the filesystem: a database, an HTTP
        response, an object store. They would otherwise have to write it out just
        to have this client read it back.
        See https://github.com/grobidOrg/grobid-client-python/pull/67

        The document names itself: a path is its own name, and a stream is named
        after its ``name`` attribute, which ``open()`` sets and which can be set
        on anything else, ``io.BytesIO`` included:

            pdf = io.BytesIO(downloaded_bytes)
            pdf.name = "paper.pdf"

        Bytes without a stream around them have nothing to be named after, so
        they fall back to ``DEFAULT_IN_MEMORY_NAME``.

        ``typed_area``, ``typed_areas_dir`` and ``typed_area_server`` send the
        layout of the document along with it: see _resolve_typed_areas.

        Returns:
            tuple: (document name, status code, response text)
        """
        return self._process_named_pdf(
            service, self._document_name(pdf_file), pdf_file, generate_ids,
            consolidate_header, consolidate_citations, include_raw_citations,
            include_raw_affiliations, tei_coordinates, segment_sentences,
            flavor, start, end,
            typed_area=typed_area, typed_areas_dir=typed_areas_dir,
            typed_area_server=typed_area_server
        )

    def _document_name(self, pdf_file: Any) -> str:
        """Name a document after itself: its path, or its stream's name."""
        if isinstance(pdf_file, str):
            return pdf_file
        name = getattr(pdf_file, "name", None)
        # A file opened from a descriptor has an int here, not a name
        return name if isinstance(name, str) else self.DEFAULT_IN_MEMORY_NAME

    def _pdf_opener(self, pdf_file: Any) -> Callable[[], BinaryIO]:
        """Return a callable handing out a fresh stream over the document.

        Not a stream but a way to get one: a 503 makes us send the same document
        again, and a stream that has already been posted is sitting at its end.
        Rewinding is not enough either - the caller's stream may not be seekable
        - so a stream is read once, here, and re-served from memory afterwards.
        """
        if isinstance(pdf_file, str):
            return lambda: open(pdf_file, "rb")
        if isinstance(pdf_file, (bytes, bytearray, memoryview)):
            return lambda: io.BytesIO(pdf_file)
        content = pdf_file.read()
        return lambda: io.BytesIO(content)

    def _process_named_pdf(
            self,
            service: str,
            name: str,
            pdf_file: Any,
            generate_ids: bool,
            consolidate_header: bool,
            consolidate_citations: bool,
            include_raw_citations: bool,
            include_raw_affiliations: bool,
            tei_coordinates: bool,
            segment_sentences: bool,
            flavor: Optional[str] = None,
            start: int = -1,
            end: int = -1,
            typed_area: bool = False,
            typed_areas_dir: Optional[str] = None,
            typed_area_server: Optional[str] = None
    ) -> Tuple[str, int, Optional[str]]:
        """Process a document under a name already decided by the caller."""
        try:
            open_handle = self._pdf_opener(pdf_file)
        except Exception as e:
            self.logger.error(f"Failed to read PDF {name}: {str(e)}")
            return (name, 400, f"Failed to open file: {str(e)}")

        # Resolved here, once per document, and not in _send_pdf: a busy
        # GROBID makes that one post the document again and again, and the
        # layout of the document does not change in between.
        typed_areas = None
        if self._wants_typed_areas(service, typed_area, typed_areas_dir, typed_area_server):
            try:
                typed_areas = self._resolve_typed_areas(
                    name,
                    os.path.dirname(pdf_file) if isinstance(pdf_file, str) else None,
                    open_handle, typed_areas_dir, typed_area_server)
            except TypedAreasError as e:
                # Not sent without them: the TEI would look like any other
                # and no later run would process the document again.
                self.logger.error(f"No typed areas for {name}: {str(e)}")
                return (name, self.TYPED_AREAS_FAILED, f"Typed areas not available: {str(e)}")

        def send(handle: Callable[[], BinaryIO]) -> Tuple[str, int, Optional[str]]:
            return self._send_pdf(
                service, name, handle, generate_ids, consolidate_header,
                consolidate_citations, include_raw_citations, include_raw_affiliations,
                tei_coordinates, segment_sentences, flavor, start, end,
                typed_areas=typed_areas
            )

        answer = send(open_handle)
        if self._ocr_engine is not None and self._is_without_text(answer):
            return self._send_with_ocr(name, open_handle, send, answer, self._ocr_engine)
        return answer

    def _is_without_text(self, answer: Tuple[str, int, Optional[str]]) -> bool:
        """Tell whether GROBID found no text at all in a PDF, as in a scan."""
        _, status, text = answer
        return status == 500 and self.NO_TEXT_ANSWER in (text or "")

    def _send_with_ocr(
            self,
            name: str,
            open_handle: Callable[[], BinaryIO],
            send: Callable[[Callable[[], BinaryIO]], Tuple[str, int, Optional[str]]],
            answer: Tuple[str, int, Optional[str]],
            engine: OcrEngine
    ) -> Tuple[str, int, Optional[str]]:
        """Add the text of its pages to a scanned PDF, and send it again, once.

        ``answer`` is what GROBID said of the PDF as it is. It is the one
        returned when there is no text on the pages either.
        """
        self.logger.info(f"No text in {name}, reading its pages with the OCR")
        try:
            searchable = self._searchable_pdf(name, open_handle, engine)
        except NoTextFoundError:
            self.logger.warning(f"The OCR found no text in {name}")
            return answer
        except (OcrError, OSError) as e:
            self.logger.error(f"OCR failed for {name}: {str(e)}")
            return (name, self.OCR_FAILED, f"OCR failed: {str(e)}")

        answer = send(lambda: io.BytesIO(searchable))
        if answer[1] == 200:
            with self._ocr_count_lock:
                self._ocr_count += 1
        return answer

    def _searchable_pdf(self, name: str, open_handle: Callable[[], BinaryIO], engine: OcrEngine) -> bytes:
        """Return a scanned PDF with its text, from ocr_dir when it is there already.

        The files of ocr_dir are named after the content of the scan too:
        those of two documents with the same name must not be mixed up, nor
        one be used for a scan that was replaced since.
        """
        with open_handle() as handle:
            pdf = handle.read()
        directory = self.config.get('ocr_dir')
        if not directory:
            return make_searchable(pdf, engine, self._stopping.is_set)

        digest = hashlib.sha256(pdf).hexdigest()[:16]
        kept = os.path.join(
            os.path.expanduser(directory), f"{pathlib.Path(name).stem}.{digest}{self.OCR_SUFFIX}")
        if os.path.isfile(kept):
            self.logger.info(f"Using {kept}")
            with open(kept, "rb") as f:
                return f.read()
        searchable = make_searchable(pdf, engine, self._stopping.is_set)
        try:
            self._write_atomic(kept, searchable)
        except OSError as e:
            # Not lost for this run, only for the next ones
            self.logger.warning(f"Failed to save {kept}: {str(e)}")
        return searchable

    def _wants_typed_areas(
            self,
            service: str,
            typed_area: bool,
            typed_areas_dir: Optional[str],
            typed_area_server: Optional[str]
    ) -> bool:
        """Tell whether typed areas are asked for, and mean something to the service.

        Naming a directory or a server asks for them as much as the flag does.
        """
        if not (typed_area or typed_areas_dir or typed_area_server):
            return False
        if service not in self.TYPED_AREAS_SERVICES:
            if service not in self._typed_areas_warned:
                self._typed_areas_warned.add(service)
                self.logger.warning(
                    f"{service} does not take typed areas, they are not sent "
                    f"(services that do: {', '.join(self.TYPED_AREAS_SERVICES)})")
            return False
        return True

    def _resolve_typed_areas(
            self,
            name: str,
            pdf_dir: Optional[str],
            open_handle: Callable[[], BinaryIO],
            typed_areas_dir: Optional[str],
            typed_area_server: Optional[str]
    ) -> str:
        """Return the typed areas of a document, as the JSON array GROBID expects.

        They come from the layout server when ``typed_area_server`` is set
        (the document is posted to it), and otherwise from the file
        ``<document name>.typed_areas.json`` that a previous run or another
        tool left. That file is looked up - and the answer of the server
        saved - in ``typed_areas_dir``, or next to the PDF when the document
        is a local file. A document read from an archive, an object store or
        memory has no such place: it needs ``typed_areas_dir`` or the server.

        The file is not called ``<document name>.json``: that is the name of
        the JSON output of this client (``--json``), which would overwrite
        it, or be read as typed areas on the next run.

        Raises TypedAreasError when there is nothing to send. GROBID drops
        without a word what is not an array of areas, so this is checked here.
        """
        stem = pathlib.Path(name).stem
        directory = os.path.expanduser(typed_areas_dir) if typed_areas_dir else pdf_dir
        sidecar = None
        if directory is not None:
            sidecar = os.path.join(directory, f"{stem}{self.TYPED_AREAS_SUFFIX}")

        if typed_area_server:
            layout = self._fetch_typed_areas(name, open_handle, typed_area_server)
            source = typed_area_server
            if sidecar is not None:
                # Kept for the runs to come, which can then do without the server
                try:
                    self._write_atomic(sidecar, json.dumps(layout, ensure_ascii=False, indent=2))
                    self.logger.debug(f"Saved typed areas to {sidecar}")
                except OSError as e:
                    self.logger.warning(f"Failed to save typed areas to {sidecar}: {str(e)}")
        elif sidecar is None:
            raise TypedAreasError(
                "the document is not a local file, so there is no directory to look for "
                f"{stem}{self.TYPED_AREAS_SUFFIX} in: give typed_areas_dir or typed_area_server")
        else:
            source = sidecar
            try:
                with open(sidecar, "r", encoding="utf-8") as f:
                    layout = json.load(f)
            except FileNotFoundError:
                raise TypedAreasError(f"{sidecar} not found")
            except (OSError, ValueError) as e:
                raise TypedAreasError(f"{sidecar} cannot be read: {str(e)}")

        # A layout server answers with the areas under "elements";
        # GROBID takes the array alone
        areas = layout.get("elements") if isinstance(layout, dict) else layout
        if not isinstance(areas, list):
            raise TypedAreasError(f"{source} does not hold a JSON array of areas")
        return json.dumps(areas)

    def _fetch_typed_areas(self, name: str, open_handle: Callable[[], BinaryIO], server: str) -> Any:
        """Post a document to the layout server and return its JSON answer."""
        try:
            with open_handle() as pdf_handle:
                response = requests.post(
                    server,
                    files={"file": (os.path.basename(name), pdf_handle, "application/pdf")},
                    timeout=self.config["timeout"]
                )
        except (requests.exceptions.RequestException, OSError) as e:
            raise TypedAreasError(f"request to {server} failed: {str(e)}")
        if response.status_code != 200:
            raise TypedAreasError(f"{server} answered {response.status_code}")
        try:
            return response.json()
        except ValueError as e:
            raise TypedAreasError(f"{server} did not answer with JSON: {str(e)}")

    def _send_pdf(
            self,
            service: str,
            name: str,
            open_handle: Callable[[], BinaryIO],
            generate_ids: bool,
            consolidate_header: bool,
            consolidate_citations: bool,
            include_raw_citations: bool,
            include_raw_affiliations: bool,
            tei_coordinates: bool,
            segment_sentences: bool,
            flavor: Optional[str] = None,
            start: int = -1,
            end: int = -1,
            typed_areas: Optional[str] = None
    ) -> Tuple[str, int, Optional[str]]:
        """Post one document, re-posting it from a fresh stream while the server answers 503.

        A loop rather than a recursive call: every attempt opens, posts and
        closes its own stream before the wait, so a server that stays busy
        costs nothing but time. (Recursing kept one open file per attempt
        and ended in exhausted descriptors or a RecursionError, recorded as
        a bogus error marker.)
        """
        the_url = self.get_server_url(service)

        # set the GROBID parameters
        the_data = {}
        if generate_ids:
            the_data["generateIDs"] = "1"
        if consolidate_header:
            the_data["consolidateHeader"] = "1"
        if consolidate_citations:
            the_data["consolidateCitations"] = "1"
        if include_raw_citations:
            the_data["includeRawCitations"] = "1"
        if include_raw_affiliations:
            the_data["includeRawAffiliations"] = "1"
        if tei_coordinates:
            the_data["teiCoordinates"] = self.config["coordinates"]
        if segment_sentences:
            the_data["segmentSentences"] = "1"
        if flavor:
            the_data["flavor"] = flavor
        if start and start > 0:
            the_data["start"] = str(start)
        if end and end > 0:
            the_data["end"] = str(end)
        if typed_areas is not None:
            the_data["typedAreas"] = typed_areas

        while True:
            pdf_handle: Optional[BinaryIO] = None
            timeout = self.config['timeout']
            try:
                pdf_handle = open_handle()
                files = {
                    "input": (
                        name,
                        pdf_handle,
                        "application/pdf",
                        {"Expires": "0"},
                    )
                }
                res, status = self.post(
                    url=the_url, files=files, data=the_data, headers={"Accept": "text/plain"},
                    timeout=timeout
                )
            # requests' exceptions derive from IOError, so they have to be
            # caught before it or every timeout/connection error would be
            # reported as a failure to open the file (status 400).
            except requests.exceptions.ReadTimeout as e:
                if self._raise_timeout(name, timeout):
                    continue
                self.logger.error(f"Request timeout for {name}: {str(e)}")
                return (name, 408, f"Request timeout: {str(e)}")
            except requests.exceptions.RequestException as e:
                return self._handle_request_error(name, e)
            except IOError as e:
                self.logger.error(f"Failed to open PDF file {name}: {str(e)}")
                return (name, 400, f"Failed to open file: {str(e)}")
            except Exception as e:
                return self._handle_unexpected_error(name, e)
            finally:
                # Always ours to close: the caller's own stream is never kept,
                # only the bytes read out of it.
                if pdf_handle:
                    pdf_handle.close()

            if status != 503:
                return self._checked_answer(name, status, res.text)
            if not self._wait_for_busy_server(name):
                return (name, 503, self.BUSY_SERVER_INTERRUPTED)

    def process_documents(
            self,
            service: str,
            documents: Any,
            n: int = 10,
            generate_ids: bool = False,
            consolidate_header: bool = True,
            consolidate_citations: bool = False,
            include_raw_citations: bool = False,
            include_raw_affiliations: bool = False,
            tei_coordinates: bool = False,
            segment_sentences: bool = False,
            flavor: Optional[str] = None,
            verbose: bool = False,
            typed_area: bool = False,
            typed_areas_dir: Optional[str] = None,
            typed_area_server: Optional[str] = None
    ) -> list:
        """Process several documents concurrently and return their results.

        ``process_pdf`` handles one document per call, so a caller holding a list
        of PDFs would have to build its own thread pool to get any concurrency
        out of the server. This runs them through the same ThreadPoolExecutor the
        file-based processing uses, but writes nothing: use ``process()`` for the
        directory-oriented processing that produces TEI files on disk.

        Each document is whatever ``process_pdf`` accepts - a path, bytes, or a
        stream - and names itself the same way. Unnamed documents (bare bytes)
        are named after their position, so that every result stays identifiable.

        Returns:
            list: one ``(name, status code, response text)`` per document, in the
            order the documents were given - not in completion order, so results
            can be zipped back onto whatever the caller has them keyed by.
            A document that fails does not stop the others: its own entry carries
            the error status, as with the file-based processing.
        """
        items = self._name_documents(documents)
        if not items:
            self.logger.warning("No documents to process")
            return []

        if verbose:
            self.logger.info(f"{len(items)} document(s) to process")

        self._warn_on_engine_concurrency(max(1, n))

        # A pool of one is still a pool: n < 1 would make ThreadPoolExecutor raise
        self._stopping.clear()
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, n)) as executor:
            futures: list = []
            try:
                for name, document in items:
                    futures.append(executor.submit(
                        self._process_named_pdf,
                        service,
                        name,
                        document,
                        generate_ids,
                        consolidate_header,
                        consolidate_citations,
                        include_raw_citations,
                        include_raw_affiliations,
                        tei_coordinates,
                        segment_sentences,
                        flavor,
                        typed_area=typed_area,
                        typed_areas_dir=typed_areas_dir,
                        typed_area_server=typed_area_server
                    ))
                # Collected in submission order rather than with as_completed():
                # in-memory documents have no filenames to be matched back on later.
                return [future.result() for future in futures]
            except BaseException:
                # Ctrl-C while results are awaited: the pool is about to be
                # joined, so its threads must not keep retrying a busy server
                self._stop_workers(futures)
                raise

    def _name_documents(self, documents: Any) -> list:
        """Pair every document with the name it will be known by.

        Documents that name themselves (a path, a stream with a ``name``) keep
        their own; the rest are numbered after their position, because a batch of
        documents all called ``document.pdf`` could not be told apart in the
        results or in GROBID's logs.
        """
        if isinstance(documents, (bytes, bytearray, memoryview)):
            # Iterating a single PDF would yield its individual bytes, so catch
            # the mistake here rather than sending thousands of empty documents.
            raise TypeError(
                "process_documents expects several documents; "
                "use process_pdf for a single one"
            )

        items = []
        stem, extension = os.path.splitext(self.DEFAULT_IN_MEMORY_NAME)
        for position, document in enumerate(documents, start=1):
            name = self._document_name(document)
            if name == self.DEFAULT_IN_MEMORY_NAME:
                name = f"{stem}-{position}{extension}"
            items.append((name, document))
        return items

    def get_server_url(self, service: str) -> str:
        # "https://host/" names the same server as "https://host",
        # but host//api/isalive is a different path: some servers (a Hugging
        # Face Space among them) answer it with 400, and the client then
        # reported a server that is up as unavailable
        return str(self.config['grobid_server']).rstrip('/') + "/api/" + service

    def process_txt(
            self,
            service: str,
            txt_file: str,
            generate_ids: bool,
            consolidate_header: bool,
            consolidate_citations: bool,
            include_raw_citations: bool,
            include_raw_affiliations: bool,
            tei_coordinates: bool,
            segment_sentences: bool,
            flavor: Optional[str] = None,
            start_page: int = -1,
            end_page: int = -1
    ) -> Tuple[str, int, Optional[str]]:
        # create request based on file content
        try:
            with open(txt_file, 'r', encoding='utf-8') as f:
                references = [line.rstrip() for line in f]
        except IOError as e:
            self.logger.error(f"Failed to read text file {txt_file}: {str(e)}")
            return (txt_file, 500, f"Failed to read file: {str(e)}")
        except UnicodeDecodeError as e:
            self.logger.error(f"Unicode decode error reading {txt_file}: {str(e)}")
            return (txt_file, 500, f"Unicode decode error: {str(e)}")

        the_url = self.get_server_url(service)

        # set the GROBID parameters
        the_data: dict = {}
        if consolidate_citations:
            the_data["consolidateCitations"] = "1"
        if include_raw_citations:
            the_data["includeRawCitations"] = "1"
        the_data["citations"] = references

        while True:
            timeout = self.config['timeout']
            try:
                res, status = self.post(
                    url=the_url, data=the_data, headers={"Accept": "application/xml"},
                    timeout=timeout
                )
            except requests.exceptions.ReadTimeout as e:
                if self._raise_timeout(txt_file, timeout):
                    continue
                self.logger.error(f"Request timeout for {txt_file}: {str(e)}")
                return (txt_file, 408, f"Request timeout: {str(e)}")
            except requests.exceptions.RequestException as e:
                return self._handle_request_error(txt_file, e)
            except Exception as e:
                return self._handle_unexpected_error(txt_file, e)

            if status != 503:
                return self._checked_answer(txt_file, status, res.text)
            if not self._wait_for_busy_server(txt_file):
                return (txt_file, 503, self.BUSY_SERVER_INTERRUPTED)


def _is_missing_credentials(error: BaseException) -> bool:
    """Tell botocore's "no AWS credentials" errors apart, without importing botocore."""
    return any(cls.__name__ in ("NoCredentialsError", "PartialCredentialsError")
               for cls in type(error).__mro__)


def main() -> None:
    # Basic logging setup for initialization only
    # The actual logging configuration will be done by GrobidClient based on config.json
    temp_logger = logging.getLogger(__name__)
    temp_logger.propagate = False  # Prevent propagation to avoid duplicates
    if not temp_logger.handlers:
        temp_handler = logging.StreamHandler()
        temp_handler.setFormatter(logging.Formatter('%(levelname)s - %(message)s'))
        temp_logger.addHandler(temp_handler)
        temp_logger.setLevel(logging.INFO)

    valid_services = [
        "processFulltextDocument",
        "processHeaderDocument",
        "processReferences",
        "processCitationList",
        "processCitationPatentST36",
        "processCitationPatentPDF"
    ]

    parser = argparse.ArgumentParser(description="Client for GROBID services")
    parser.add_argument(
        "service",
        choices=valid_services,
        help="Grobid service to be called.",
    )
    parser.add_argument(
        "--input",
        default=None,
        help="input to process: a directory, a file, a .zip/.tar/.tar.gz archive, a glob pattern (e.g. '**/*.pdf', 'paper*.zip'), an s3:// object/prefix/glob (requires the 's3' extra), or a hf:// file/folder/glob of a Hugging Face dataset or bucket, e.g. hf://datasets/user/repo/pdfs (requires the 'hf' extra). Archives are streamed and never fully decompressed."
    )
    parser.add_argument(
        "--input-list",
        default=None,
        help="path to a text file with one input per line (local path, glob, s3:// or hf:// URI); all are processed together. Lines starting with '#' are ignored."
    )
    parser.add_argument(
        "--output",
        default=None,
        help="path to the directory where to put the results (optional)",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="path to the config file (optional)",
    )
    parser.add_argument(
        "--n",
        default=10,
        help="concurrency for service usage"
    )
    parser.add_argument(
        "--generate_ids", "--generateIDs",
        dest="generate_ids",
        action="store_true",
        help="generate random xml:id to textual XML elements of the result files",
    )
    parser.add_argument(
        "--consolidate_header",
        action="store_true",
        help="call GROBID with consolidation of the metadata extracted from the header",
    )
    parser.add_argument(
        "--consolidate_citations",
        action="store_true",
        help="call GROBID with consolidation of the extracted bibliographical references",
    )
    parser.add_argument(
        "--include_raw_citations",
        action="store_true",
        help="call GROBID requesting the extraction of raw citations",
    )
    parser.add_argument(
        "--include_raw_affiliations",
        action="store_true",
        help="call GROBID requesting the extraction of raw affiliations",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="force re-processing pdf input files when tei output files already exist",
    )
    parser.add_argument(
        "--skip_errors", "--skip-errors",
        dest="skip_errors",
        action="store_true",
        help="skip input files that already failed in a previous run (an error file <name>_<status>.txt exists next to the expected tei output); ignored when --force is used",
    )
    parser.add_argument(
        "--dynamic-timeout", "--dynamic_timeout",
        dest="dynamic_timeout",
        action="store_true",
        help="when a request times out, send the document again with twice the timeout, up to the 'max_timeout' of the config file (720 seconds by default); the raised timeout is kept for the rest of the run",
    )
    parser.add_argument(
        "--tei_coordinates", "--teiCoordinates",
        dest="tei_coordinates",
        action="store_true",
        help="add the original PDF coordinates (bounding boxes) to the extracted elements",
    )
    parser.add_argument(
        "--segment_sentences", "--segmentSentences",
        dest="segment_sentences",
        action="store_true",
        help="segment sentences in the text content of the document with additional <s> elements",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="enable detailed logging (INFO level) - shows file-by-file processing details, server status, and JSON conversion messages. Without this flag, only essential statistics and warnings/errors are shown.",
    )

    parser.add_argument(
        "--flavor",
        default=None,
        help="Define the flavor to be used for the fulltext extraction",
    )
    parser.add_argument(
        "--server",
        default=None,
        help="GROBID server URL override of the config file. If config not provided, default is http://localhost:8070",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Convert TEI output to JSON format using the TEI2LossyJSON converter",
    )
    parser.add_argument(
        "--markdown",
        action="store_true",
        help="Convert TEI output to Markdown format",
    )
    parser.add_argument(
        "--typed_area", "--typed-area",
        dest="typed_area",
        action="store_true",
        help="send the typed areas of each PDF (its figures, tables and areas to ignore) to GROBID, read from <name>.typed_areas.json next to the PDF; a PDF without them is reported as an error",
    )
    parser.add_argument(
        "--typed_areas_dir", "--typed-areas-dir",
        dest="typed_areas_dir",
        default=None,
        help="directory of the <name>.typed_areas.json files, instead of the directory of each PDF (implies --typed_area)",
    )
    parser.add_argument(
        "--typed_area_server", "--typed-area-server",
        dest="typed_area_server",
        default=None,
        help="URL of a layout server (e.g. PaddlePaddle) each PDF is posted to for its typed areas; the answers are saved as <name>.typed_areas.json (implies --typed_area)",
    )
    parser.add_argument(
        "--ocr",
        action="store_true",
        help='read the pages of the PDFs GROBID finds no text in (scans) with an OCR on this machine, and send them again with their text; needs pip install "grobid-client-python[ocr]"',
    )
    parser.add_argument(
        "--ocr_workers", "--ocr-workers",
        dest="ocr_workers",
        type=int,
        default=None,
        help="number of pages the OCR reads at the same time, each on one core (default: half of the cores, at most 4)",
    )
    parser.add_argument(
        "--ocr_dir", "--ocr-dir",
        dest="ocr_dir",
        default=None,
        help="directory to keep the PDFs with the text of the OCR in, reused by later runs (implies --ocr)",
    )
    parser.add_argument(
        "--no-sign-request",
        dest="no_sign_request",
        action="store_true",
        help="read s3:// inputs anonymously, without AWS credentials (for public buckets, as the AWS CLI option of the same name)",
    )
    parser.add_argument(
        "--hf-token",
        dest="hf_token",
        default=None,
        help="Hugging Face token for hf:// inputs that are private or gated. Prefer `hf auth login` or the HF_TOKEN environment variable, which need no option and keep the token out of the shell history",
    )

    args = parser.parse_args()

    input_path = args.input
    input_list = args.input_list
    config_path = args.config
    # Results are written to a local directory: caught here, a remote --output
    # would otherwise be created as a local directory named "hf:" or "s3:"
    if args.output is not None and args.output.startswith(("hf://", "s3://")):
        temp_logger.error(f"--output must be a local directory, {args.output} is only supported as an input")
        sys.exit(1)
    output_path = os.path.expanduser(args.output) if args.output is not None else None
    flavor = args.flavor
    json_output = args.json
    markdown_output = args.markdown
    typed_area = args.typed_area
    typed_areas_dir = args.typed_areas_dir
    typed_area_server = args.typed_area_server

    # Initialize n with default value
    n = 10
    if args.n is not None:
        try:
            n = int(args.n)
        except ValueError:
            temp_logger.warning(f"Invalid concurrency parameter n: {args.n}. Using default value n = 10")
    if n < 1:
        temp_logger.error(f"Invalid concurrency parameter n: {n}. It must be at least 1")
        sys.exit(1)

    # Initialize GrobidClient which will configure logging based on config.json and verbose flag
    try:
        # Only pass grobid_server if it was explicitly provided (not the default)
        client_kwargs = {'config_path': config_path, 'verbose': args.verbose,
                         's3_no_sign_request': args.no_sign_request,
                         'hf_token': args.hf_token}
        if args.server is not None:  # Only override if user specified a different server
            client_kwargs['grobid_server'] = args.server
        if args.dynamic_timeout:  # Absent, the option leaves the config file its say
            client_kwargs['dynamic_timeout'] = True
        if args.ocr:  # Likewise
            client_kwargs['ocr'] = True
        if args.ocr_workers is not None:
            client_kwargs['ocr_workers'] = args.ocr_workers
        if args.ocr_dir is not None:
            client_kwargs['ocr_dir'] = args.ocr_dir

        client = GrobidClient(**client_kwargs)
        # Now use the client's logger for all subsequent logging
        logger = client.logger
    except ServerUnavailableException as e:
        temp_logger.error(f"Server unavailable: {str(e)}")
        sys.exit(1)
    except Exception as e:
        temp_logger.error(f"Failed to initialize GrobidClient: {str(e)}")
        sys.exit(1)

    # if output path does not exist, we create it
    if output_path is not None and not os.path.isdir(output_path):
        try:
            logger.info(f"Output directory does not exist but will be created: {output_path}")
            os.makedirs(output_path)
            logger.info(f"Successfully created the directory {output_path}")
        except OSError as e:
            logger.error(f"Creation of the directory {output_path} failed: {str(e)}")
            sys.exit(1)

    service = args.service
    generate_ids = args.generate_ids
    consolidate_header = args.consolidate_header
    consolidate_citations = args.consolidate_citations
    include_raw_citations = args.include_raw_citations
    include_raw_affiliations = args.include_raw_affiliations
    force = args.force
    skip_errors = args.skip_errors
    tei_coordinates = args.tei_coordinates
    segment_sentences = args.segment_sentences
    verbose = args.verbose

    if service is None or service not in valid_services:
        logger.error(f"Missing or invalid service '{service}', must be one of {valid_services}")
        sys.exit(1)

    # Build the list of inputs from --input and/or --input-list
    inputs = []
    if input_path is not None:
        inputs.append(input_path)
    if input_list is not None:
        try:
            with open(input_list, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith('#'):
                        inputs.append(line)
        except OSError as e:
            logger.error(f"Could not read --input-list {input_list}: {str(e)}")
            sys.exit(1)

    if not inputs:
        logger.error("No input provided (use --input and/or --input-list)")
        sys.exit(1)

    # A mistyped --input used to log a warning and exit 0, which a script
    # cannot tell from a run that had nothing left to do
    if (input_path is not None and not input_path.startswith(("s3://", "hf://"))
            and not glob.has_magic(input_path) and not os.path.exists(os.path.expanduser(input_path))):
        logger.error(f"Input path does not exist: {input_path}")
        sys.exit(1)

    start_time = time.time()

    try:
        client.process_paths(
            service,
            inputs,
            output=output_path,
            n=n,
            generate_ids=generate_ids,
            consolidate_header=consolidate_header,
            consolidate_citations=consolidate_citations,
            include_raw_citations=include_raw_citations,
            include_raw_affiliations=include_raw_affiliations,
            tei_coordinates=tei_coordinates,
            segment_sentences=segment_sentences,
            force=force,
            verbose=verbose,
            flavor=flavor,
            json_output=json_output,
            markdown_output=markdown_output,
            skip_errors=skip_errors,
            typed_area=typed_area,
            typed_areas_dir=typed_areas_dir,
            typed_area_server=typed_area_server
        )
    except KeyboardInterrupt:
        # Outputs are written atomically and finished documents are skipped
        # on the next run, so an interrupted run loses only work in flight
        logger.error("Interrupted. Finished documents are kept: run the same command again to resume.")
        sys.exit(130)
    except Exception as e:
        logger.error(f"Processing failed: {str(e)}")
        if _is_missing_credentials(e) and not args.no_sign_request:
            logger.error("To read a public s3:// bucket without AWS credentials, add --no-sign-request")
        sys.exit(1)

    runtime = round(time.time() - start_time, 3)
    print(f"Processing completed in {runtime} seconds", flush=True)


if __name__ == "__main__":
    main()
