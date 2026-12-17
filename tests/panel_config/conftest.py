"""Shared setup for the panel_config tests.

``custom_components/visonic/panel_config`` is standard library only, but its parent package
(``custom_components/visonic/__init__.py``) imports Home Assistant. These tests never import
the parent. Instead the package directory is registered under the top-level name
``panel_config``, so a test can write::

    from panel_config import frames
    from panel_config.settings_map import SettingsMap

and relative imports inside the package keep working. Nothing else from the integration
directory becomes importable (it has modules named ``select`` and ``image`` that must not
shadow the standard library).

Run with:  python3 -m pytest tests/panel_config -q
"""

import importlib.util
import pathlib
import sys
import types

REPO = pathlib.Path(__file__).resolve().parents[2]
PANEL_CONFIG_DIR = REPO / "custom_components" / "visonic" / "panel_config"
MAP_DIR = PANEL_CONFIG_DIR / "maps"
TOOLS_DIR = REPO / "tools" / "panel_config"
PACKAGE = "panel_config"


def _register_package() -> None:
    if PACKAGE in sys.modules or not PANEL_CONFIG_DIR.is_dir():
        return
    init = PANEL_CONFIG_DIR / "__init__.py"
    if init.is_file():
        spec = importlib.util.spec_from_file_location(
            PACKAGE, init, submodule_search_locations=[str(PANEL_CONFIG_DIR)]
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[PACKAGE] = module
        spec.loader.exec_module(module)
    else:
        module = types.ModuleType(PACKAGE)
        module.__path__ = [str(PANEL_CONFIG_DIR)]
        sys.modules[PACKAGE] = module


_register_package()


# --------------------------------------------------------------------------------------
# Async tests without a plugin.
#
# An ``async def test_...`` in this folder is run with plain ``asyncio.run``, so the tests
# need nothing but pytest (and nothing breaks when pytest-asyncio is installed too).
#
# * Each async test has a time limit: 30 s, or ``@pytest.mark.async_timeout(seconds)``.
# * An async test fails when it leaves asyncio tasks running. A link or fake panel that is
#   not closed would be a leak inside Home Assistant, not just in a test. Use
#   ``@pytest.mark.allow_task_leak`` to switch the check off for one test.
# * Fixtures stay synchronous. Open links and servers inside the test (``async with``).
# * ``PANEL_CONFIG_TEST_LOOP=uvloop`` runs them on uvloop (what Home Assistant uses), when
#   uvloop is installed.
# --------------------------------------------------------------------------------------

import asyncio
import inspect
import os

import pytest

ASYNC_TEST_TIMEOUT = 30.0
_LEAK_GRACE = 0.5  # seconds a finishing task gets before it counts as leaked


def pytest_configure(config):
    config.addinivalue_line("markers", "async_timeout(seconds): time limit for one async test")
    config.addinivalue_line("markers", "allow_task_leak: do not fail the test for asyncio tasks left running")
    config.addinivalue_line("markers", "asyncio: accepted and ignored, async tests run without a plugin")


async def _run_async_test(func, kwargs, timeout, check_leaks):
    try:
        async with asyncio.timeout(timeout):
            await func(**kwargs)
    except TimeoutError:
        pytest.fail(f"async test did not finish within {timeout} s", pytrace=False)
    if not check_leaks:
        return
    me = asyncio.current_task()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _LEAK_GRACE
    while True:
        leaked = [task for task in asyncio.all_tasks() if task is not me and not task.done()]
        if not leaked or loop.time() >= deadline:
            break
        await asyncio.sleep(0.01)
    if leaked:
        names = ", ".join(sorted(repr(task.get_coro()) for task in leaked))
        pytest.fail(
            f"test left {len(leaked)} asyncio task(s) running: {names}. "
            "Close every link and server, or mark the test allow_task_leak.",
            pytrace=False,
        )


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem):
    """Run coroutine tests ourselves; leave every other test to pytest."""
    func = pyfuncitem.obj
    if not inspect.iscoroutinefunction(func):
        return None
    marker = pyfuncitem.get_closest_marker("async_timeout")
    timeout = float(marker.args[0]) if marker and marker.args else ASYNC_TEST_TIMEOUT
    check_leaks = pyfuncitem.get_closest_marker("allow_task_leak") is None
    argnames = pyfuncitem._fixtureinfo.argnames  # the same lookup pytest itself does
    kwargs = {name: pyfuncitem.funcargs[name] for name in argnames}
    loop_factory = None
    if os.environ.get("PANEL_CONFIG_TEST_LOOP") == "uvloop":
        import uvloop  # an explicit request: a missing uvloop is an error, not a silent fallback

        loop_factory = uvloop.new_event_loop
    asyncio.run(_run_async_test(func, kwargs, timeout, check_leaks), loop_factory=loop_factory)
    return True
