"""Owner-invoked continuation of known public bytes, never code execution.

The caller owns URL authorization, private destination, trusted hashes, storage
and process budget. This is not a sandbox, credential client or model tool.
It preserves a partial on error and never promotes it or retries automatically.
"""
from __future__ import annotations

import hashlib
import hmac
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
import urllib.error
import urllib.request


def _public_specs(specs):
    if not isinstance(specs, (list, tuple)) or not 1 <= len(specs) <= 4096:
        raise ValueError("supply 1..4096 owner-reviewed public file identities")
    result = {}
    for spec in specs:
        if (not isinstance(spec, dict) or set(spec) != {"name", "bytes", "sha256"}
                or not isinstance(spec["name"], str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+\-]{0,254}", spec["name"])
                or spec["name"].endswith(".")
                or spec["name"].split(".", 1)[0].upper() in (
                    {"CON", "PRN", "AUX", "NUL"}
                    | {f"{prefix}{n}" for prefix in ("COM", "LPT") for n in range(1, 10)})
                or type(spec["bytes"]) is not int or spec["bytes"] < 0
                or not isinstance(spec["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", spec["sha256"])
                or spec["name"] in result):
            raise ValueError("expected distinct flat filenames with exact size and SHA256")
        result[spec["name"]] = dict(spec)
    return result


def _private_directory(value):
    path = Path(value)
    if (not path.is_absolute() or not path.is_dir()
            or any(p.is_symlink() for p in (path, *path.parents))):
        raise ValueError("use an existing absolute nonsymlink owner directory")
    return path


def _bearer(token):
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token):
        raise ValueError("use a fresh owner-generated URL-safe token of 32..256 characters")
    return "Bearer " + token


def public_cache_handler(source, specs, token):
    """Build an authenticated flat-file handler; bind/lifetime stay owner-owned.

    No listener, scheduler or default bind is created. Only reviewed public
    bytes belong in this trusted owner directory. This is not a hostile-code
    sandbox or a guarantee against concurrent source-directory replacement.
    The receiver checks the complete hash, including same-size corruption.
    """
    source, expected, authorization = _private_directory(source), _public_specs(specs), _bearer(token).encode()

    class ReadOnly(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            self.connection.settimeout(30)
            if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), authorization):
                self.send_error(403)
                return
            name = self.path.removeprefix("/")
            if name not in expected or self.path != "/" + name:
                self.send_error(404)
                return
            if self.headers.get("Range") is not None:
                self.send_error(416)
                return
            path, spec = source / name, expected[name]
            if not path.is_file() or path.is_symlink() or path.stat().st_size != spec["bytes"]:
                self.send_error(409)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(spec["bytes"]))
            self.send_header("Content-Type", "application/octet-stream")
            self.end_headers()
            try:
                with path.open("rb") as stream:
                    for block in iter(lambda: stream.read(1024**2), b""):
                        self.wfile.write(block)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass

        def do_POST(self):
            self.send_error(405)

        do_PUT = do_DELETE = do_POST

    return ReadOnly


class _NoCacheRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        raise ValueError("private cache must not redirect its credentials")


def fetch_public_cache(*, base, token, spec, output, read_timeout=30):
    """One full-file request; preserve failed partials, never retry or resume.

    read_timeout is an idle socket timeout, not a whole-job deadline. The owner
    must bound the process, free storage and total work as well as authorize
    the destination. Provider/model output grants none of that authority.
    """
    spec = next(iter(_public_specs([spec]).values()))
    output, authorization = _private_directory(output), _bearer(token)
    if not isinstance(base, str):
        raise ValueError("use one authorized HTTP(S) base without credentials/query/fragment")
    address = urlsplit(base)
    if (address.scheme not in {"http", "https"} or not address.hostname
            or address.username or address.password or address.query or address.fragment
            or type(read_timeout) not in (int, float) or not 0 < read_timeout <= 60):
        raise ValueError("use one authorized HTTP(S) base and an idle timeout within60 seconds")
    partial, target = output / (spec["name"] + ".partial"), output / spec["name"]
    if partial.exists() or partial.is_symlink() or target.exists() or target.is_symlink():
        raise FileExistsError("inspect existing cache output; do not replay or overwrite")
    started = time.monotonic()
    result = dict(name=spec["name"], state="FAILED", automatic_retries=0)
    try:
        client = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoCacheRedirect())
        request = urllib.request.Request(base.rstrip("/") + "/" + spec["name"],
            headers={"Authorization": authorization})
        sha, count = hashlib.sha256(), 0
        with client.open(request, timeout=read_timeout) as response:
            if response.status != 200 or int(response.headers.get("Content-Length", "-1")) != spec["bytes"]:
                raise ValueError("cache did not offer the exact full-file response")
            with partial.open("xb") as stream:
                for block in iter(lambda: response.read(1024**2), b""):
                    count += len(block)
                    if count > spec["bytes"]:
                        raise ValueError("cache response exceeds declared bytes")
                    stream.write(block)
                    sha.update(block)
        if count != spec["bytes"] or sha.hexdigest() != spec["sha256"]:
            raise ValueError("complete public file size/hash mismatch")
        # Exclusive publication: do not replace an output created while reading.
        os.link(partial, target)
        partial.unlink()
        result.update(state="HASH_VERIFIED", bytes=count, sha256=sha.hexdigest())
    except (OSError, ValueError, HTTPException) as error:
        result.update(error_type=type(error).__name__, error=str(error)[:500])
        if isinstance(error, urllib.error.HTTPError):
            error.close()
    result["wall_seconds"] = time.monotonic() - started
    return result


def file_sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def resume_known_partial(*, curl, path, url, size, sha256, seed_sha256, timeout=600):
    """Return identity/range observations, preserving raw process diagnostics."""
    path, curl = Path(path), Path(curl)
    target = urlsplit(url)
    if (target.scheme not in {"https", "http"} or not target.hostname
            or target.username or target.password):
        raise ValueError("use an explicitly authorized HTTP(S) URL without credentials")
    if type(size) is not int or size <= 0 or type(timeout) not in (int, float) or not 0 < timeout <= 600:
        raise ValueError("positive size and finite timeout within600 seconds required")
    if any(not isinstance(v, str) or not re.fullmatch(r"[0-9a-f]{64}", v) for v in (sha256, seed_sha256)):
        raise ValueError("trusted full-file and observed seed SHA256 values required")
    if not curl.is_absolute() or not curl.is_file():
        raise ValueError("use the absolute reviewed curl executable")
    if not path.is_absolute() or not path.is_file() or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("use an existing nonsymlink private partial file")
    seed_size = path.stat().st_size
    if not 0 < seed_size < size or file_sha256(path) != seed_sha256:
        raise ValueError("partial size/hash changed or is already complete; inspect before use")
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix="resume-headers-", suffix=".txt", delete=False) as stream:
        headers = Path(stream.name)
    command = [str(curl), "--disable", "--fail", "--location", "--silent", "--show-error",
               "--connect-timeout", "10", "--max-time", str(timeout), "--retry", "0",
               "--proto", "=http,https", "--proto-redir", "=http,https",
               "--continue-at", "-", "--max-filesize", str(size),
               "--dump-header", str(headers), "--output", str(path), "--write-out", "%{json}", url]
    started = time.monotonic()
    result = dict(seed_bytes=seed_size, seed_sha256=seed_sha256, expected_bytes=size,
                  expected_sha256=sha256, curl_sha256=file_sha256(curl),
                  header_file=str(headers), complete=False, automatic_retries=0,
                  boundary="Owner-selected public-byte continuation only; not installation, native execution or publication authority.")
    try:
        environment = {"PATH": str(curl.parent) + os.pathsep + os.defpath,
                       "HOME": str(path.parent), "LANG": "C.UTF-8",
                       "NO_PROXY": "127.0.0.1,localhost"}
        if os.name == "nt" and "SYSTEMROOT" in os.environ:
            environment["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        completed = subprocess.run(command, capture_output=True, check=False,
            timeout=timeout + 5, env=environment)
        stdout_raw, stderr_raw = completed.stdout, completed.stderr
        result["exit_code"] = completed.returncode
        try:
            stats = json.loads(stdout_raw)
            if not isinstance(stats, dict):
                raise TypeError("curl write-out must be a JSON object")
            result["transport"] = {k: stats.get(k) for k in ("http_code", "size_download", "time_total", "speed_download", "num_redirects")}
        except (TypeError, ValueError):
            result["transport_parse_error"] = stdout_raw.decode("utf-8", errors="replace")[-1000:]
    except subprocess.TimeoutExpired as error:
        result.update(exit_code=None, transport_timeout=True)
        stdout_raw, stderr_raw = error.stdout or b"", error.stderr or b""
    for name, data in (("stdout", stdout_raw), ("stderr", stderr_raw)):
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix="resume-", suffix=f"-{name}.bin", delete=False) as stream:
            stream.write(data)
            result[name + "_file"] = stream.name
        result[name + "_sha256"] = hashlib.sha256(data).hexdigest()
    try:
        diagnostic = stderr_raw.decode("utf-8")
        result["stderr_utf8_valid"] = True
    except UnicodeDecodeError:
        diagnostic = stderr_raw.decode("utf-8", errors="replace")
        result["stderr_utf8_valid"] = False
    result["stderr"] = diagnostic[-4000:]
    result["wall_seconds"] = time.monotonic() - started
    result.update(actual_bytes=path.stat().st_size, actual_sha256=file_sha256(path))
    result["file_identity_verified"] = result["actual_bytes"] == size and result["actual_sha256"] == sha256
    text = headers.read_bytes().decode("iso8859-1").replace("\r\n", "\n")
    blocks = [block for block in text.split("\n\n") if block.startswith("HTTP/")]
    final = blocks[-1].splitlines() if blocks else []
    ranges = [line.split(":", 1)[1].strip() for line in final[1:] if line.lower().startswith("content-range:")]
    result["content_range"] = ranges
    stats = result.get("transport", {})
    result["resume_contract_verified"] = (result.get("exit_code") == 0 and stats.get("http_code") == 206
        and stats.get("size_download") == size - seed_size
        and ranges == [f"bytes {seed_size}-{size - 1}/{size}"])
    result["complete"] = result["file_identity_verified"] and result["resume_contract_verified"]
    return result
