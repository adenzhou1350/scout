"""Opt-in lossless storage for pytest's original JUnit XML writer.

The pytest hook changes only the file opener used by the existing reporter.
It does not replace test discovery, assertions, XML construction or exit status.
Importing this module outside pytest has no execution or installation side effect.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import zlib
from pathlib import Path

MAX_COMPRESSED_BYTES = 2 * 1024 * 1024
MAX_DECODED_BYTES = 16 * 1024 * 1024


def read_report(path, *, max_decoded_bytes):
    """Read bounded gzip bytes and require a complete, CRC-valid UTF-8 stream.

    Returns text and both stored/decoded digests. This is content accounting,
    not an authenticity, isolation or test-quality judgment.
    """
    if (type(max_decoded_bytes) is not int
            or not 0 < max_decoded_bytes <= MAX_DECODED_BYTES):
        raise ValueError("decoded JUnit budget must be within 1..16777216 bytes")
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("missing or non-regular compressed JUnit report")
    with path.open("rb") as stream:
        raw = stream.read(MAX_COMPRESSED_BYTES + 1)
    if len(raw) > MAX_COMPRESSED_BYTES:
        raise ValueError("compressed JUnit exceeds 2 MiB; no partial-report verdict")
    if not raw.startswith(b"\x1f\x8b\x08"):
        raise ValueError("invalid or incomplete gzip JUnit report")
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb") as stream:
            decoded = stream.read(max_decoded_bytes + 1)
    except (OSError, EOFError, zlib.error) as error:
        raise ValueError("invalid or incomplete gzip JUnit report") from error
    if len(decoded) > max_decoded_bytes:
        raise ValueError("decoded JUnit exceeds its explicit budget; no partial-report verdict")
    return decoded.decode("utf-8"), {
        "encoding": "gzip",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "decoded_sha256": hashlib.sha256(decoded).hexdigest(),
        "stored_bytes": len(raw),
        "decoded_bytes": len(decoded),
    }


def pytest_configure(config):
    """Explicit ``-p scout_junit_gzip`` writer adapter, not an autoload plugin."""
    from _pytest import junitxml

    path = getattr(config.option, "xmlpath", None)
    writer = getattr(junitxml.LogXML, "pytest_sessionfinish", None)
    if (not isinstance(path, str) or not path.endswith(".xml.gz")
            or writer is None or "open" not in writer.__code__.co_names
            or hasattr(junitxml, "open")
            or hasattr(config, "_scout_junit_gzip_opener")):
        raise ValueError("gzip JUnit requires the original open-based pytest reporter and an .xml.gz path")
    expected = Path(path).absolute()

    def compressed_open(file, mode="r", *args, **kwargs):
        # Refuse a changed reporter contract rather than redirecting other I/O.
        if (Path(file).absolute() != expected or mode != "w" or args
                or kwargs != {"encoding": "utf-8"}):
            raise ValueError("unexpected pytest JUnit writer path or open contract")
        return gzip.open(expected, "wt", encoding="utf-8")

    junitxml.open = compressed_open
    config._scout_junit_gzip_opener = compressed_open


def pytest_unconfigure(config):
    from _pytest import junitxml

    opener = getattr(config, "_scout_junit_gzip_opener", None)
    if opener is not None:
        if getattr(junitxml, "open", None) is not opener:
            raise ValueError("pytest JUnit opener changed during capture")
        del junitxml.open
        del config._scout_junit_gzip_opener
