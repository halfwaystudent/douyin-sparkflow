"""Optional module-level sharding for CI. Local runs use the full collection."""

import os
import re

import pytest


def pytest_addoption(parser):
    parser.addoption("--shard-index", type=int, default=0, help="Zero-based CI shard")
    parser.addoption("--shard-count", type=int, default=1, help="Number of CI shards")


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    index = config.getoption("--shard-index")
    count = config.getoption("--shard-count")
    if not 0 <= index < count:
        raise pytest.UsageError("Expected 0 <= --shard-index < --shard-count")
    if count == 1:
        return
    modules = sorted({item.path for item in items})
    selected = set(modules[index::count])
    deselected = [item for item in items if item.path not in selected]
    items[:] = [item for item in items if item.path in selected]
    config.hook.pytest_deselected(items=deselected)


def pytest_terminal_summary(terminalreporter):
    """Make failures visible in Actions without publishing arguments or tracebacks."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    failures = set()
    for kind in ("failed", "error"):
        for report in terminalreporter.stats.get(kind, ()):
            node = report.nodeid.partition("[")[0]
            if re.fullmatch(r"tests/test_\w+\.py(?:::\w+)*", node):
                failures.add(node)
    if not failures:
        return
    # Keep one annotation per module to avoid exhausting the per-step limit.
    for path in sorted({node.partition("::")[0] for node in failures}):
        names = [node for node in sorted(failures) if node.partition("::")[0] == path]
        terminalreporter.write_line(f"::error file=DouYinSparkFlow/{path}::{', '.join(names)}")
