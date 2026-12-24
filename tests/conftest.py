"""A run is green only if every collected test ran."""

import pytest

_collected: set[str] = set()
_ran: set[str] = set()


def pytest_collection_finish(session):
    _collected.update(item.nodeid for item in session.items)


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_node_collection_finished(node, ids):
    _collected.update(ids)  # with several processes only they collect


def pytest_runtest_logreport(report):
    _ran.add(report.nodeid)


def pytest_sessionfinish(session, exitstatus):
    if hasattr(session.config, "workerinput") or session.config.option.collectonly:
        return  # one process of several sees only its own share
    missing = _collected - _ran
    if missing and exitstatus == 0:
        print(f"\nerror: {len(missing)} of {len(_collected)} collected tests did not run")
        session.exitstatus = 1
