"""Optional module-level sharding for CI. Local runs use the full collection."""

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
