"""Observe a reviewed stdlib unittest suite without replacing its assertions.

No sandbox, source selection, provisioning or PR verdict. Run only reviewed
tests inside existing process/resource controls. JSON supplements the unchanged
TextTestRunner log; subtests and fixture errors are not flattened into passes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
import unittest


def write_observation(stream, observation, *, chunk_bytes=None):
    """Optionally split a complete JSON observation under a file-size limit.

    The reserved report stays empty until every exclusive-create part is written.
    Interrupted/failed writes deliberately leave partial evidence, not success.
    This changes storage only; no events, failures or subtests are dropped.
    """
    if chunk_bytes is None:
        json.dump(observation, stream, indent=2, ensure_ascii=True)
        stream.write("\n")
        return
    if type(chunk_bytes) is not int or not 1 <= chunk_bytes <= 1024**2:
        raise ValueError("chunk_bytes must be 1..1048576")
    raw = json.dumps(observation, ensure_ascii=True, separators=(",", ":")).encode()
    if (len(raw) + chunk_bytes - 1) // chunk_bytes > 1024:
        raise ValueError("observation requires more than 1024 parts; choose larger chunks")
    report = Path(stream.name)
    chunks = []
    for index, start in enumerate(range(0, len(raw), chunk_bytes)):
        part = report.with_name(report.name + f".part{index:04d}")
        body = raw[start:start + chunk_bytes]
        with part.open("xb") as output:
            output.write(body)
        chunks.append(dict(path=part.name, bytes=len(body), sha256=hashlib.sha256(body).hexdigest()))
    json.dump(dict(format="scout-unittest-chunks-v1", bytes=len(raw),
                   sha256=hashlib.sha256(raw).hexdigest(), chunks=chunks), stream, indent=2)
    stream.write("\n")


def read_observation(path, *, max_bytes=8 * 1024**2):
    """Read ordinary/chunked observations with bounded, verified local parts.

    Content integrity is not source authenticity or a test-quality verdict.
    The caller must copy every manifest-listed part when retaining evidence.
    """
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError("max_bytes must be positive")
    path = Path(path)

    def bounded(file, limit):
        if file.is_symlink():
            raise ValueError("observation files must not be symlinks")
        with file.open("rb") as source:
            value = source.read(limit + 1)
        if len(value) > limit:
            raise ValueError("observation exceeds the read limit")
        return value

    data = json.loads(bounded(path, max_bytes))
    if isinstance(data, dict) and data.get("format") == "scout-unittest-chunks-v1":
        size, chunks = data.get("bytes"), data.get("chunks")
        if (type(size) is not int or not 1 <= size <= max_bytes
                or not isinstance(chunks, list) or not 1 <= len(chunks) <= 1024):
            raise ValueError("invalid chunked observation bounds")
        bodies = []
        remaining = size
        for index, item in enumerate(chunks):
            if (not isinstance(item, dict) or set(item) != {"path", "bytes", "sha256"}
                    or item["path"] != path.name + f".part{index:04d}"
                    or type(item["bytes"]) is not int
                    or not 1 <= item["bytes"] <= min(1024**2, remaining)):
                raise ValueError("invalid chunk identity or size")
            body = bounded(path.parent / item["path"], item["bytes"])
            if len(body) != item["bytes"] or hashlib.sha256(body).hexdigest() != item["sha256"]:
                raise ValueError("chunk content mismatch")
            bodies.append(body)
            remaining -= len(body)
        raw = b"".join(bodies)
        if remaining or hashlib.sha256(raw).hexdigest() != data.get("sha256"):
            raise ValueError("observation content mismatch")
        data = json.loads(raw)
    if not isinstance(data, dict) or data.get("format") != "scout-unittest-observation-v1":
        raise ValueError("not a unittest observation")
    return data


_CASE_PHASES = {
    method.__code__: phase for phase, method in (
        ("setUp", unittest.TestCase._callSetUp),
        ("test", unittest.TestCase._callTestMethod),
        ("tearDown", unittest.TestCase._callTearDown),
        ("cleanup", unittest.TestCase._callCleanup),
    )
}


def error_details(test, err):
    """Observe dispatch/codes without inferring a cause from names or messages."""
    details = {"exception_type": type(err[1]).__name__, "unittest_phase": "unknown"}
    traceback = err[2]
    while traceback is not None:
        frame = traceback.tb_frame
        if frame.f_code in _CASE_PHASES and frame.f_locals.get("self") is test:
            details["unittest_phase"] = _CASE_PHASES[frame.f_code]
        traceback = traceback.tb_next
    if isinstance(err[1], OSError):
        for field in ("errno", "winerror"):
            try:
                value = getattr(err[1], field, None)
            except Exception:  # noqa: BLE001 -- optional metadata must not replace the test error
                value = None
                details.setdefault("unavailable_code_fields", []).append(field)
            if type(value) is int and -(1 << 31) <= value < (1 << 32):
                details[field] = value
    return details


class ObservedResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.events = []

    def event(self, action, test, **details):
        self.events.append(dict(action=action, test=test.id(), **details))

    def startTest(self, test):
        super().startTest(test)
        self.event("start", test)

    def stopTest(self, test):
        super().stopTest(test)
        self.event("stop", test)

    def addSuccess(self, test):
        super().addSuccess(test)
        self.event("success", test)

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.event("failure", test)

    def addError(self, test, err):
        # TextTestResult can trim stdlib frames while formatting the traceback.
        details = error_details(test, err)
        super().addError(test, err)
        # Class/module fixture errors use _ErrorHolder, without startTest.
        self.event("error", test, **details)

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.event("skip", test, reason=str(reason))

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self.event("expected_failure", test)

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self.event("unexpected_success", test)

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        outcome = ("success" if err is None else
                   "failure" if issubclass(err[0], test.failureException) else "error")
        self.event("subtest", test, subtest=subtest.id(), outcome=outcome)


class ObservedRunner(unittest.TextTestRunner):
    resultclass = ObservedResult

    def run(self, test):
        # Reusing a runner must not leave an old successful observation after
        # an interrupted later execution.
        if hasattr(self, "observation"):
            del self.observation
        result = super().run(test)
        self.observation = {
            "format": "scout-unittest-observation-v1",
            "python": sys.version,
            "tests_run": result.testsRun,
            "was_successful": result.wasSuccessful(),
            "stopped_early": result.shouldStop,
            "events": result.events,
            "failures": [case.id() for case, _ in result.failures],
            "errors": [case.id() for case, _ in result.errors],
            "skips": [{"test": case.id(), "reason": reason} for case, reason in result.skipped],
            "expected_failures": [case.id() for case, _ in result.expectedFailures],
            "unexpected_successes": [case.id() for case in result.unexpectedSuccesses],
            "boundary": "Completed unittest runner observation, not complete discovery, "
                        "source/import identity, sandboxing, test quality or PR qualification. "
                        "tests_run counts parent executions; failures/errors can include subtests "
                        "and fixture events. Embedded doctest counts require separate observation.",
        }
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, add_help=False)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--report-chunk-bytes", type=int)
    options, remaining = parser.parse_known_args(argv)
    if (options.report_chunk_bytes is not None
            and not 1 <= options.report_chunk_bytes <= 1024**2):
        parser.error("--report-chunk-bytes must be 1..1048576")
    # Reserve before loading target code. Existing reports/symlinks are never
    # overwritten. Parse/import/runner abort leaves no successful JSON report.
    with options.report.open("x", encoding="utf-8") as report:
        class ReportingRunner(ObservedRunner):
            def run(self, suite):
                result = super().run(suite)
                write_observation(report, self.observation, chunk_bytes=options.report_chunk_bytes)
                return result

        # Pass the class, not an instance: unittest must apply its parsed
        # verbosity/failfast/buffer/warnings flags to the real runner.
        program = unittest.main(module=None, argv=[sys.argv[0], *remaining],
                                testRunner=ReportingRunner, exit=False)
    return 0 if program.result.wasSuccessful() else 1


if __name__ == "__main__":
    # A file entry point normally puts its tool directory at sys.path[0],
    # whereas `python -m unittest` puts the caller's working directory there.
    # Match module-mode name loading, but honor -I/-P/PYTHONSAFEPATH exclusions.
    if not getattr(sys.flags, "safe_path", False):
        sys.path[0] = str(Path.cwd())
    raise SystemExit(main())
