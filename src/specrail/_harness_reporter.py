"""Zero-dependency pytest plugin mounted read-only into verification containers.

Load with ``PYTHONPATH=<dir> pytest -p _harness_reporter``. At session end it writes one
sentinel-prefixed JSON line to the process's real stdout describing every collected case,
each executed phase and every collection error. This module must import nothing beyond the
standard library because the target image provides only the project's own dependencies.
"""

from __future__ import annotations

import json
import sys
from typing import Any

SENTINEL = "__SPECRAIL_PYTEST_REPORT__:"
_TEXT_LIMIT = 8000


def _text(report: Any) -> str:
    try:
        text = str(report.longreprtext)
    except Exception:
        text = repr(getattr(report, "longrepr", ""))
    return text[-_TEXT_LIMIT:]


class _SpecRailReporter:
    def __init__(self) -> None:
        self.collected: list[str] = []
        self.collect_errors: list[dict[str, Any]] = []
        self.outcomes: dict[str, dict[str, Any]] = {}

    def pytest_collection_finish(self, session: Any) -> None:
        self.collected = [item.nodeid for item in session.items]

    def pytest_collectreport(self, report: Any) -> None:
        if report.outcome == "failed":
            self.collect_errors.append({"nodeid": report.nodeid, "longrepr": _text(report)})

    def pytest_runtest_logreport(self, report: Any) -> None:
        entry = self.outcomes.setdefault(report.nodeid, {"phases": {}})
        wasxfail = getattr(report, "wasxfail", None)
        entry["phases"][report.when] = {
            "outcome": report.outcome,
            "duration": max(0.0, round(float(report.duration), 4)),
            "wasxfail": None if wasxfail is None else str(wasxfail),
            "longrepr": _text(report) if report.failed or report.skipped else "",
        }

    def pytest_sessionfinish(self, session: Any, exitstatus: int) -> None:
        payload = {
            "exitstatus": int(exitstatus),
            "collected": self.collected,
            "collect_errors": self.collect_errors,
            "outcomes": self.outcomes,
        }
        # sys.__stdout__ bypasses pytest's capture of sys.stdout.
        stream = sys.__stdout__ or sys.stdout
        stream.write(f"\n{SENTINEL}{json.dumps(payload)}\n")
        stream.flush()


def pytest_configure(config: Any) -> None:
    config.pluginmanager.register(_SpecRailReporter(), "_specrail_reporter")
