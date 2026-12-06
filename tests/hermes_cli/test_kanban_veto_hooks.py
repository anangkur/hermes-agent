"""Tests for the ``kanban_pre_claim`` / ``kanban_pre_complete`` veto hooks.

Unlike the observer hooks (``kanban_task_claimed`` & co.), these two fire BEFORE the
board write and may refuse the transition by returning ``{"refuse": "<reason>"}``.
A plugin that raises, times out, or returns anything else must never block the board
(fail-open): only an explicit refusal vetoes.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient



class _Lazy:
    """Resolve a hermes_cli module at use time, not collection time.

    Some kanban tests purge every ``hermes_cli*`` entry from ``sys.modules`` to re-import
    under a fresh HERMES_HOME. A module object bound at collection time would then be a
    stale copy whose plugin registry is not the one ``kanban_db`` fires through, and the
    hook callbacks registered here would silently never run."""

    def __init__(self, name: str):
        self._name = name

    def __getattr__(self, attr):
        return getattr(importlib.import_module(self._name), attr)


kb = _Lazy("hermes_cli.kanban_db")
kbc = _Lazy("hermes_cli.kanban_db_connect")
plugins = _Lazy("hermes_cli.plugins")


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def register():
    """Register a hook callback on the plugin manager's registry; restored afterward."""
    mgr = plugins.get_plugin_manager()
    saved = {k: list(v) for k, v in mgr._hooks.items()}

    def _register(hook, callback):
        mgr._hooks.setdefault(hook, []).append(callback)

    try:
        yield _register
    finally:
        mgr._hooks = saved


def _kinds(conn, tid):
    return [e.kind for e in kb.list_events(conn, tid)]


def test_hooks_are_valid_and_not_fail_closed():
    from hermes_cli import plugins_dispatch

    assert "kanban_pre_claim" in plugins.VALID_HOOKS
    assert "kanban_pre_complete" in plugins.VALID_HOOKS
    assert "kanban_pre_claim" not in plugins_dispatch._HOOK_TIMEOUT_FAIL_CLOSED_HOOKS
    assert "kanban_pre_complete" not in plugins_dispatch._HOOK_TIMEOUT_FAIL_CLOSED_HOOKS


# --- kanban_pre_claim ---------------------------------------------------------

def test_pre_claim_refusal_keeps_task_ready(kanban_home, register):
    register("kanban_pre_claim", lambda **kw: {"refuse": "resource matrix/_run busy"})
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="deploy")
        assert kb.claim_task(conn, tid) is None
        assert kb.get_task(conn, tid).status == "ready"
        assert _kinds(conn, tid).count("claim_refused") == 1
        assert kb.claim_task(conn, tid) is None
        assert _kinds(conn, tid).count("claim_refused") == 1  # dedupe


def test_pre_claim_refusal_event_payload_and_no_run_opened(kanban_home, register):
    register("kanban_pre_claim", lambda **kw: {"refuse": "busy"})
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="deploy")
        assert kb.claim_task(conn, tid) is None
        refused = [e for e in kb.list_events(conn, tid) if e.kind == "claim_refused"]
        assert refused[0].payload == {"reason": "busy", "by": "plugin"}
        task = kb.get_task(conn, tid)
        assert task.current_run_id is None
        assert task.claim_lock is None
        assert "claimed" not in _kinds(conn, tid)


def test_pre_claim_new_reason_logs_new_event(kanban_home, register):
    reason = {"v": "first"}
    register("kanban_pre_claim", lambda **kw: {"refuse": reason["v"]})
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="deploy")
        assert kb.claim_task(conn, tid) is None
        reason["v"] = "second"
        assert kb.claim_task(conn, tid) is None
        assert kb.claim_task(conn, tid) is None
        refused = [e.payload["reason"] for e in kb.list_events(conn, tid) if e.kind == "claim_refused"]
        assert refused == ["first", "second"]


def test_pre_claim_passes_documented_kwargs(kanban_home, register):
    seen = []
    register("kanban_pre_claim", lambda **kw: seen.append(kw))
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", assignee="worker")
        assert kb.claim_task(conn, tid, claimer="host:1") is not None
    assert len(seen) == 1
    kw = seen[0]
    assert kw["task_id"] == tid
    assert kw["assignee"] == "worker"
    assert kw["claimer"] == "host:1"
    assert "board" in kw and "workspace_path" in kw


def test_pre_claim_callback_error_fails_open(kanban_home, register):
    def boom(**kw):
        raise RuntimeError("x")

    register("kanban_pre_claim", boom)
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t")
        assert kb.claim_task(conn, tid) is not None


def test_pre_claim_invoke_failure_fails_open(kanban_home, register, monkeypatch):
    register("kanban_pre_claim", lambda **kw: {"refuse": "never reached"})
    from hermes_cli import lifecycle

    def broken_invoke(*a, **k):
        raise RuntimeError("dispatch exploded")

    monkeypatch.setattr(lifecycle, "invoke_hook", broken_invoke)
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t")
        assert kb.claim_task(conn, tid) is not None


@pytest.mark.parametrize("ret", ["no", {"refuse": ""}, {"refuse": None}, {"other": 1}, {"refuse": 3}])
def test_pre_claim_malformed_result_is_not_a_refusal(kanban_home, register, ret):
    register("kanban_pre_claim", lambda **kw: ret)
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t")
        assert kb.claim_task(conn, tid) is not None


def test_pre_claim_not_fired_when_task_not_ready(kanban_home, register):
    calls = []
    register("kanban_pre_claim", lambda **kw: calls.append(kw))
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t")
        assert kb.claim_task(conn, tid) is not None
        assert len(calls) == 1
        assert kb.claim_task(conn, tid) is None  # already running
        assert len(calls) == 1


# --- kanban_pre_complete ------------------------------------------------------

def test_pre_complete_refusal_raises_with_reason(kanban_home, register):
    register("kanban_pre_complete", lambda **kw: {"refuse": "gate sem veredito"})
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="gate")
        with pytest.raises(kb.CompletionRefused) as ei:
            kb.complete_task(conn, tid, summary="ok", actor="cli:della")
        assert ei.value.reason == "gate sem veredito"
        assert kb.get_task(conn, tid).status != "done"
        events = [e for e in kb.list_events(conn, tid) if e.kind == "completion_refused"]
        assert len(events) == 1
        assert events[0].payload["reason"] == "gate sem veredito"
        assert events[0].payload["by"] == "plugin"
        assert "completed" not in _kinds(conn, tid)


def test_pre_complete_refusal_keeps_running_task_running(kanban_home, register):
    register("kanban_pre_complete", lambda **kw: {"refuse": "nope"})
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", assignee="w")
        run_id = kb.claim_task(conn, tid).current_run_id
        with pytest.raises(kb.CompletionRefused):
            kb.complete_task(conn, tid, summary="ok", expected_run_id=run_id)
        task = kb.get_task(conn, tid)
        assert task.status == "running"
        assert task.current_run_id == run_id


def test_pre_complete_passes_documented_kwargs(kanban_home, register):
    seen = []
    register("kanban_pre_complete", lambda **kw: seen.append(kw))
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", assignee="w")
        run_id = kb.claim_task(conn, tid).current_run_id
        assert kb.complete_task(
            conn, tid, summary="s", metadata={"k": 1}, expected_run_id=run_id,
            force=True, actor="alice",
        )
    kw = seen[0]
    assert kw["task_id"] == tid
    assert kw["assignee"] == "w"
    assert kw["actor"] == "alice"
    assert kw["force"] is True
    assert kw["summary"] == "s"
    assert kw["metadata"] == {"k": 1}
    assert kw["run_id"] == run_id
    assert "board" in kw


def test_pre_complete_callback_error_fails_open(kanban_home, register):
    def boom(**kw):
        raise RuntimeError("x")

    register("kanban_pre_complete", boom)
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t")
        assert kb.complete_task(conn, tid, summary="ok")
        assert kb.get_task(conn, tid).status == "done"


def test_pre_complete_not_fired_for_unknown_task(kanban_home, register):
    calls = []
    register("kanban_pre_complete", lambda **kw: calls.append(kw))
    with kbc.connect_closing() as conn:
        assert kb.complete_task(conn, "t_missing", summary="ok") is False
    assert calls == []


def test_completion_refused_is_runtime_error():
    err = kb.CompletionRefused("why")
    assert isinstance(err, RuntimeError)
    assert err.reason == "why"
    assert "why" in str(err)


def test_pre_claim_new_episode_logs_refusal_again(kanban_home, register):
    """The dedupe is per claim episode: a ``claimed`` event newer than the last
    ``claim_refused`` resets it, so the same reason is logged again."""
    veto = {"on": True}
    register("kanban_pre_claim", lambda **kw: {"refuse": "busy"} if veto["on"] else None)
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="deploy")
        assert kb.claim_task(conn, tid) is None
        assert kb.claim_task(conn, tid) is None
        assert _kinds(conn, tid).count("claim_refused") == 1
        veto["on"] = False
        assert kb.claim_task(conn, tid) is not None
        assert kb.reclaim_task(conn, tid)
        assert kb.get_task(conn, tid).status == "ready"
        veto["on"] = True
        assert kb.claim_task(conn, tid) is None
        assert kb.claim_task(conn, tid) is None
        assert _kinds(conn, tid).count("claim_refused") == 2


def test_pre_complete_not_fired_for_terminal_card(kanban_home, register):
    calls = []
    register("kanban_pre_complete", lambda **kw: calls.append(kw))
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t")
        assert kb.complete_task(conn, tid, summary="ok")
        assert len(calls) == 1
        assert kb.complete_task(conn, tid, summary="again") is False  # already done
        assert len(calls) == 1


def test_veto_hooks_not_queried_without_subscribers(kanban_home, monkeypatch):
    """No subscriber -> no hook-only SELECT, no dispatch."""
    from hermes_cli import lifecycle

    fired = []
    monkeypatch.setattr(lifecycle, "invoke_hook", lambda *a, **k: fired.append(a))
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t")
        assert kb.claim_task(conn, tid) is not None
        assert kb.complete_task(conn, tid, summary="ok", force=True)
    assert not [a for a in fired if a and str(a[0]).startswith("kanban_pre_")]


# --- bounded callbacks (fail-open on a hung plugin) -----------------------------

def test_veto_hooks_are_bounded():
    from hermes_cli import plugins_dispatch

    assert "kanban_pre_claim" in plugins_dispatch._HOOK_TIMEOUT_BOUNDED_HOOKS
    assert "kanban_pre_complete" in plugins_dispatch._HOOK_TIMEOUT_BOUNDED_HOOKS


def test_veto_timeout_resolution(monkeypatch):
    mod = importlib.import_module("hermes_cli.plugins")
    dispatch = importlib.import_module("hermes_cli.plugins_dispatch")

    def cfg(value):
        monkeypatch.setattr(mod, "load_config_readonly", lambda: {"kanban": {"veto_hook_timeout_seconds": value}})
        return mod._resolve_kanban_veto_timeout()

    monkeypatch.setattr(mod, "load_config_readonly", dict)
    assert mod._resolve_kanban_veto_timeout() == 3.0
    assert cfg(0.25) == 0.25
    assert cfg(0) == 3.0 and cfg(-1) == 3.0 and cfg("x") == 3.0
    assert cfg(10**6) == mod._MAX_HOOK_CALLBACK_TIMEOUT_SECS
    # the dedicated cap applies to the veto hooks only
    monkeypatch.setattr(mod, "load_config_readonly", lambda: {
        "kanban": {"veto_hook_timeout_seconds": 0.5}, "plugins": {"hook_callback_timeout": 12}})
    assert dispatch._hook_timeout_for("kanban_pre_claim") == 0.5
    assert dispatch._hook_timeout_for("kanban_pre_complete") == 0.5
    assert dispatch._hook_timeout_for("post_tool_call") == 12


def test_hung_callbacks_fail_open_within_the_cap(kanban_home, register, monkeypatch):
    mod = importlib.import_module("hermes_cli.plugins")
    monkeypatch.setattr(mod, "load_config_readonly", lambda: {"kanban": {"veto_hook_timeout_seconds": 0.3}})
    release = threading.Event()

    def hung(**kw):
        release.wait(30)  # far longer than the cap
        return {"refuse": "too late"}

    register("kanban_pre_claim", hung)
    register("kanban_pre_complete", hung)
    try:
        with kbc.connect_closing() as conn:
            tid = kb.create_task(conn, title="t")
            started = time.monotonic()
            assert kb.claim_task(conn, tid) is not None  # fail-open: claim proceeds
            assert time.monotonic() - started < 5
            assert "claim_refused" not in _kinds(conn, tid)
            started = time.monotonic()
            assert kb.complete_task(conn, tid, summary="ok", force=True)  # fail-open
            assert time.monotonic() - started < 5
            assert kb.get_task(conn, tid).status == "done"
            assert "completion_refused" not in _kinds(conn, tid)
    finally:
        release.set()


# --- surfaces -----------------------------------------------------------------

def test_cli_complete_prints_refused_and_exits_1(kanban_home, register, capsys):
    from hermes_cli import kanban as kc

    register("kanban_pre_complete", lambda **kw: {"refuse": "gate sem veredito"})
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="gate")
    args = argparse.Namespace(
        task_ids=[tid], result=None, summary="ok", metadata=None, force=False,
    )
    assert kc._cmd_complete(args) == 1
    assert "refused: gate sem veredito" in capsys.readouterr().err
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, tid).status != "done"


def test_cli_complete_passes_cli_actor(kanban_home, register):
    from hermes_cli import kanban as kc

    seen = []
    register("kanban_pre_complete", lambda **kw: seen.append(kw))
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t")
    args = argparse.Namespace(
        task_ids=[tid], result=None, summary="ok", metadata=None, force=False,
    )
    assert kc._cmd_complete(args) == 0
    assert seen[0]["actor"].startswith("cli:")


def test_tool_complete_returns_error_with_reason(kanban_home, register, monkeypatch):
    from tools import kanban_tools as kt

    monkeypatch.setenv("HERMES_PROFILE", "test-worker")
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", assignee="test-worker")
        run_id = kb.claim_task(conn, tid).current_run_id
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    seen = []

    def veto(**kw):
        seen.append(kw)
        return {"refuse": "gate sem veredito"}

    register("kanban_pre_complete", veto)
    out = json.loads(kt._handle_complete({"summary": "done"}))
    assert "gate sem veredito" in out["error"]
    assert seen[0]["actor"] == "test-worker"
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, tid).status == "running"


def test_dashboard_done_returns_409_completion_refused(kanban_home, register):
    plugin_file = Path(__file__).resolve().parents[2] / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_dashboard_plugin_kanban_veto_test", plugin_file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    app = FastAPI()
    app.include_router(mod.router, prefix="/api/plugins/kanban")
    client = TestClient(app)

    seen = []

    def veto(**kw):
        seen.append(kw)
        return {"refuse": "gate sem veredito"}

    register("kanban_pre_complete", veto)
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="gate")
    r = client.patch(
        f"/api/plugins/kanban/tasks/{tid}",
        json={"status": "done", "result": "done", "summary": "done"},
    )
    assert r.status_code == 409
    assert r.json() == {
        "error": "completion_refused", "reason": "gate sem veredito", "detail": "gate sem veredito",
    }
    assert seen[0]["actor"] == "dashboard"
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, tid).status != "done"


def test_no_hook_registered_behaviour_unchanged(kanban_home):
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t")
        assert kb.claim_task(conn, tid) is not None
        assert kb.complete_task(conn, tid, summary="ok", force=True)
