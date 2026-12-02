"""Tests for the standalone Celery tasks/helpers in spiderfoot.tasks.scan.

The full run_scan pipeline is integration-tested elsewhere; this module covers
the smaller, side-effecting tasks and DB helpers with Redis and the DB handle
mocked: progress publishing, abort requests, batch submission, and status
updates.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from test.unit.utils.fake_redis import FakeRedis

import spiderfoot.tasks.scan as scan_tasks


class TestUpdateScanProgress:
    def test_writes_hash_and_publishes(self, monkeypatch):
        fake = FakeRedis()
        monkeypatch.setattr("redis.from_url", lambda *a, **k: fake)

        scan_tasks.update_scan_progress.run(
            scan_id="s1", progress=50, modules_completed=5,
            modules_total=10, events_produced=42,
        )

        stored = fake.hgetall("sf:scan:progress:s1")
        assert stored["progress"] == "50"
        assert stored["events_produced"] == "42"
        # A progress event was published for WebSocket subscribers.
        assert fake.published
        channel, payload = fake.published[0]
        assert channel == "sf:scan:events:s1"
        assert json.loads(payload)["progress"] == 50


class TestAbortScan:
    def test_sets_abort_requested_status(self, monkeypatch):
        dbh = MagicMock()
        fake_db_module = MagicMock()
        fake_db_module.SpiderFootDb.return_value = dbh
        with patch.dict("sys.modules", {"spiderfoot.db": fake_db_module}):
            result = scan_tasks.abort_scan.run("s1", {})
        assert result["status"] == "abort-requested"
        dbh.scanInstanceSet.assert_called_once_with("s1", status="ABORT-REQUESTED")

    def test_db_failure_is_swallowed(self, monkeypatch):
        fake_db_module = MagicMock()
        fake_db_module.SpiderFootDb.side_effect = RuntimeError("db down")
        with patch.dict("sys.modules", {"spiderfoot.db": fake_db_module}):
            # Must not raise even if the DB is unavailable.
            result = scan_tasks.abort_scan.run("s1", {})
        assert result["status"] == "abort-requested"


class TestRunBatchScans:
    def test_submits_each_scan(self, monkeypatch):
        submitted_ids = iter(["task-1", "task-2"])

        def fake_apply_async(*args, **kwargs):
            m = MagicMock()
            m.id = next(submitted_ids)
            return m

        monkeypatch.setattr(scan_tasks.run_scan, "apply_async", fake_apply_async)

        scans = [
            {"scan_name": "a", "scan_id": "s1", "target_value": "x",
             "target_type": "IP_ADDRESS", "module_list": [], "global_opts": {}},
            {"scan_name": "b", "scan_id": "s2", "target_value": "y",
             "target_type": "IP_ADDRESS", "module_list": [], "global_opts": {}},
        ]
        result = scan_tasks.run_batch_scans.run(scans)
        assert result["count"] == 2
        assert result["submitted"] == {"s1": "task-1", "s2": "task-2"}


class TestUpdateScanStatusHelper:
    def test_logs_error_event_when_error_given(self):
        dbh = MagicMock()
        fake_db_module = MagicMock()
        fake_db_module.SpiderFootDb.return_value = dbh
        with patch.dict("sys.modules", {"spiderfoot.db": fake_db_module}):
            scan_tasks._update_scan_status("s1", {}, "ERROR-FAILED", error="boom")
        dbh.scanInstanceSet.assert_called_once_with("s1", status="ERROR-FAILED")
        dbh.scanLogEvent.assert_called_once()
        assert "boom" in dbh.scanLogEvent.call_args.args

    def test_no_error_event_when_no_error(self):
        dbh = MagicMock()
        fake_db_module = MagicMock()
        fake_db_module.SpiderFootDb.return_value = dbh
        with patch.dict("sys.modules", {"spiderfoot.db": fake_db_module}):
            scan_tasks._update_scan_status("s1", {}, "FINISHED")
        dbh.scanInstanceSet.assert_called_once_with("s1", status="FINISHED")
        dbh.scanLogEvent.assert_not_called()


# ---------------------------------------------------------------------------
# run_scan: dedup guard, stealth, success / timeout / failure paths
# ---------------------------------------------------------------------------

import sys
import time

from celery.exceptions import SoftTimeLimitExceeded


class _Env:
    """Fake collaborator modules injected into sys.modules for run_scan."""

    def __init__(self):
        self.dbh = MagicMock()
        self.dbh.scanInstanceGet.return_value = None
        self.db_mod = MagicMock()
        self.db_mod.SpiderFootDb.return_value = self.dbh
        self.scanner_mod = MagicMock()
        self.logger_mod = MagicMock()
        self.log_listener = MagicMock()
        self.logger_mod.logListenerSetup.return_value = self.log_listener
        self.stealth_mod = MagicMock()
        self.stealth_ctx = MagicMock()
        self.stealth_ctx.get_stats.return_value = {"requests": 3}
        self.stealth_mod.create_stealth_context.return_value = self.stealth_ctx
        self.notify_mod = MagicMock()
        self.notify_mod.NotificationEvent.SCAN_COMPLETED = "completed"
        self.notify_mod.NotificationEvent.SCAN_FAILED = "failed"
        self.redis_client = MagicMock()
        self.redis_mod = MagicMock()
        self.redis_mod.from_url.return_value = self.redis_client

    def modules(self):
        return {
            "spiderfoot.db": self.db_mod,
            "spiderfoot.scan.scanner": self.scanner_mod,
            "spiderfoot.observability.logger": self.logger_mod,
            "spiderfoot.recon.stealth_integration": self.stealth_mod,
            "spiderfoot.notifications.channels": self.notify_mod,
            "redis": self.redis_mod,
        }


@pytest.fixture
def env():
    e = _Env()
    with patch.dict(sys.modules, e.modules()), \
            patch.object(scan_tasks.mp, "Queue", return_value=MagicMock()), \
            patch.object(scan_tasks.run_scan, "update_state") as upd:
        e.update_state = upd
        yield e


def _run(opts=None, **kwargs):
    opts = {} if opts is None else opts
    return scan_tasks.run_scan.run(
        "name", "sid", "example.com", "INTERNET_NAME", ["m1", "m2"], opts, **kwargs
    )


class TestRunScanDedupGuard:
    @pytest.mark.parametrize("status", [
        "FINISHED", "COMPLETED", "ERROR-FAILED", "ABORTED",
        "ABORT-REQUESTED", "FAILED",
    ])
    def test_terminal_status_dict_skips(self, env, status):
        env.dbh.scanInstanceGet.return_value = {"status": status}
        result = _run()
        assert result["status"] == "skipped"
        assert status in result["reason"]
        env.scanner_mod.startSpiderFootScanner.assert_not_called()
        env.update_state.assert_not_called()
        env.dbh.close.assert_called_once()

    def test_terminal_status_tuple_row_skips(self, env):
        env.dbh.scanInstanceGet.return_value = ["n", "t", 0, 0, 0, 0, "ABORTED"]
        result = _run()
        assert result["status"] == "skipped"
        assert "ABORTED" in result["reason"]
        env.scanner_mod.startSpiderFootScanner.assert_not_called()

    def test_short_tuple_row_does_not_skip(self, env):
        env.dbh.scanInstanceGet.return_value = ("a", "b")
        result = _run()
        assert result["status"] == "completed"
        env.scanner_mod.startSpiderFootScanner.assert_called_once()

    def test_running_with_recent_progress_skips(self, env):
        env.dbh.scanInstanceGet.return_value = {"status": "RUNNING"}
        env.redis_client.hget.return_value = str(time.time() - 5)
        result = _run()
        assert result["status"] == "skipped"
        assert "Another worker" in result["reason"]
        env.redis_client.hget.assert_called_once_with(
            "sf:scan:progress:sid", "updated_at"
        )
        env.scanner_mod.startSpiderFootScanner.assert_not_called()

    def test_running_with_stale_progress_reclaims(self, env):
        env.dbh.scanInstanceGet.return_value = {"status": "RUNNING"}
        env.redis_client.hget.return_value = str(time.time() - 1000)
        result = _run()
        assert result["status"] == "completed"
        env.scanner_mod.startSpiderFootScanner.assert_called_once()

    def test_running_without_progress_reclaims(self, env):
        env.dbh.scanInstanceGet.return_value = {"status": "RUNNING"}
        env.redis_client.hget.return_value = None
        result = _run()
        assert result["status"] == "completed"

    def test_redis_url_from_environment(self, env, monkeypatch):
        monkeypatch.setenv("SF_REDIS_URL", "redis://custom:1/2")
        env.dbh.scanInstanceGet.return_value = {"status": "RUNNING"}
        env.redis_client.hget.return_value = None
        _run()
        env.redis_mod.from_url.assert_called_once_with("redis://custom:1/2")

    def test_guard_failure_does_not_block_scan(self, env):
        env.db_mod.SpiderFootDb.side_effect = [
            RuntimeError("db down"), env.dbh,
        ]
        result = _run()
        assert result["status"] == "completed"
        env.scanner_mod.startSpiderFootScanner.assert_called_once()

    def test_non_terminal_status_proceeds(self, env):
        env.dbh.scanInstanceGet.return_value = {"status": "STARTING"}
        assert _run()["status"] == "completed"


class TestRunScanSuccess:
    def test_returns_result_and_updates_state(self, env):
        result = _run(engine_name="eng")
        assert result["scan_id"] == "sid"
        assert result["scan_name"] == "name"
        assert result["target"] == "example.com"
        assert result["status"] == "completed"
        assert result["engine"] == "eng"
        assert result["duration_seconds"] >= 0
        assert "stealth_stats" not in result
        kwargs = env.update_state.call_args.kwargs
        assert kwargs["state"] == "SCANNING"
        assert kwargs["meta"]["modules_total"] == 2
        assert kwargs["meta"]["engine"] == "eng"
        env.log_listener.stop.assert_called_once()

    def test_scanner_receives_arguments(self, env):
        opts = {}
        _run(opts)
        args = env.scanner_mod.startSpiderFootScanner.call_args.args
        assert args[1:] == (
            "name", "sid", "example.com", "INTERNET_NAME", ["m1", "m2"], opts
        )
        env.logger_mod.logListenerSetup.assert_called_once_with(args[0], opts)

    def test_logging_defaults_set_without_overriding(self, env):
        opts = {"_debug": True}
        _run(opts)
        assert opts["__logging"] is True
        assert opts["_debug"] is True

    def test_creates_missing_scan_instance(self, env):
        _run()
        env.dbh.scanInstanceCreate.assert_called_once_with(
            "sid", "name", "example.com"
        )

    def test_does_not_create_existing_instance(self, env):
        env.dbh.scanInstanceGet.return_value = {"status": "STARTING"}
        _run()
        env.dbh.scanInstanceCreate.assert_not_called()

    def test_preflight_create_failure_is_tolerated(self, env):
        env.dbh.scanInstanceCreate.side_effect = RuntimeError("fk")
        assert _run()["status"] == "completed"

    def test_notification_sent(self, env):
        _run()
        kw = env.notify_mod.notify.call_args.kwargs
        assert kw["event"] == "completed"
        assert "name" in kw["title"]
        assert kw["data"]["scan_id"] == "sid"

    def test_notification_failure_is_tolerated(self, env):
        env.notify_mod.notify.side_effect = RuntimeError("smtp")
        assert _run()["status"] == "completed"

    def test_log_listener_stop_failure_is_tolerated(self, env):
        env.log_listener.stop.side_effect = RuntimeError("stuck")
        assert _run()["status"] == "completed"


class TestRunScanStealth:
    def test_no_stealth_level_no_context(self, env):
        opts = {}
        _run(opts)
        assert "_stealth_level" not in opts
        env.stealth_mod.create_stealth_context.assert_not_called()

    def test_maximum_maps_to_paranoid(self, env):
        opts = {}
        _run(opts, stealth_level="maximum")
        assert opts["_stealth_level"] == "paranoid"

    def test_other_level_passes_through(self, env):
        opts = {}
        _run(opts, stealth_level="low")
        assert opts["_stealth_level"] == "low"

    def test_level_none_sets_option_but_no_context(self, env):
        opts = {}
        _run(opts, stealth_level="none")
        assert opts["_stealth_level"] == "none"
        env.stealth_mod.create_stealth_context.assert_not_called()

    def test_context_registered_stats_returned_and_unregistered(self, env):
        opts = {}
        result = _run(opts, stealth_level="high")
        env.stealth_mod.create_stealth_context.assert_called_once_with(
            sf_options=opts
        )
        env.stealth_mod.register_scan_context.assert_called_once_with(
            "sid", env.stealth_ctx
        )
        env.stealth_mod.unregister_scan_context.assert_called_once_with("sid")
        assert result["stealth_stats"] == {"requests": 3}

    def test_context_creation_failure_is_tolerated(self, env):
        env.stealth_mod.create_stealth_context.side_effect = RuntimeError("x")
        result = _run(stealth_level="high")
        assert result["status"] == "completed"
        assert "stealth_stats" not in result
        env.stealth_mod.unregister_scan_context.assert_not_called()

    def test_stats_failure_omits_stats(self, env):
        env.stealth_ctx.get_stats.side_effect = RuntimeError("x")
        result = _run(stealth_level="high")
        assert result["status"] == "completed"
        assert "stealth_stats" not in result

    def test_unregister_failure_is_tolerated(self, env):
        env.stealth_mod.unregister_scan_context.side_effect = RuntimeError("x")
        assert _run(stealth_level="high")["status"] == "completed"


class TestRunScanTimeout:
    def test_soft_timeout_aborts_and_returns_timeout(self, env):
        env.scanner_mod.startSpiderFootScanner.side_effect = SoftTimeLimitExceeded()
        result = _run(stealth_level="high")
        assert result["status"] == "timeout"
        assert result["scan_id"] == "sid"
        assert str(scan_tasks.run_scan.soft_time_limit) in result["error"]
        env.dbh.scanInstanceSet.assert_called_once_with(
            "sid", status="ABORT-REQUESTED"
        )
        env.stealth_mod.unregister_scan_context.assert_called_once_with("sid")
        env.log_listener.stop.assert_called_once()

    def test_soft_timeout_without_stealth_skips_unregister(self, env):
        env.scanner_mod.startSpiderFootScanner.side_effect = SoftTimeLimitExceeded()
        result = _run()
        assert result["status"] == "timeout"
        env.stealth_mod.unregister_scan_context.assert_not_called()

    def test_timeout_cleanup_failures_are_tolerated(self, env):
        env.scanner_mod.startSpiderFootScanner.side_effect = SoftTimeLimitExceeded()
        env.stealth_mod.unregister_scan_context.side_effect = RuntimeError("x")
        env.log_listener.stop.side_effect = RuntimeError("y")
        assert _run(stealth_level="high")["status"] == "timeout"


class TestRunScanFailure:
    def test_failure_marks_db_notifies_and_reraises(self, env):
        env.scanner_mod.startSpiderFootScanner.side_effect = ValueError("bad")
        with pytest.raises(ValueError, match="bad"):
            _run(stealth_level="high")
        env.dbh.scanInstanceSet.assert_called_once_with(
            "sid", status="ERROR-FAILED"
        )
        assert "ValueError: bad" in env.dbh.scanLogEvent.call_args.args
        env.stealth_mod.unregister_scan_context.assert_called_once_with("sid")
        env.log_listener.stop.assert_called_once()
        kw = env.notify_mod.notify.call_args.kwargs
        assert kw["event"] == "failed"
        assert kw["data"]["error"] == "ValueError: bad"

    def test_failure_cleanup_and_notify_errors_do_not_mask_original(self, env):
        env.scanner_mod.startSpiderFootScanner.side_effect = ValueError("bad")
        env.stealth_mod.unregister_scan_context.side_effect = RuntimeError("x")
        env.log_listener.stop.side_effect = RuntimeError("y")
        env.notify_mod.notify.side_effect = RuntimeError("z")
        with pytest.raises(ValueError, match="bad"):
            _run(stealth_level="high")

    def test_failure_before_listener_exists_still_reraises(self, env):
        # log_listener is unbound if logListenerSetup fails; the cleanup
        # NameError is swallowed and the original error propagates.
        env.logger_mod.logListenerSetup.side_effect = OSError("pipe")
        with pytest.raises(OSError, match="pipe"):
            _run()
        env.dbh.scanInstanceSet.assert_called_once_with(
            "sid", status="ERROR-FAILED"
        )


class TestBatchAndHelpersExtra:
    def test_batch_passes_args_and_engine_name(self, monkeypatch):
        calls = []

        def fake_apply_async(**kwargs):
            calls.append(kwargs)
            m = MagicMock()
            m.id = "t1"
            return m

        monkeypatch.setattr(scan_tasks.run_scan, "apply_async", fake_apply_async)
        spec = {"scan_name": "a", "scan_id": "s1", "target_value": "x",
                "target_type": "IP_ADDRESS", "module_list": ["m"],
                "global_opts": {"k": 1}, "engine_name": "eng"}
        scan_tasks.run_batch_scans.run([spec])
        assert calls[0]["args"] == ["a", "s1", "x", "IP_ADDRESS", ["m"], {"k": 1}]
        assert calls[0]["kwargs"] == {"engine_name": "eng"}

    def test_batch_empty(self):
        assert scan_tasks.run_batch_scans.run([]) == {"submitted": {}, "count": 0}

    def test_abort_scan_passes_opts_to_db(self):
        db_mod = MagicMock()
        with patch.dict(sys.modules, {"spiderfoot.db": db_mod}):
            scan_tasks.abort_scan.run("s1", {"a": 1})
        db_mod.SpiderFootDb.assert_called_once_with({"a": 1})

    def test_abort_scan_defaults_opts_to_empty(self):
        db_mod = MagicMock()
        with patch.dict(sys.modules, {"spiderfoot.db": db_mod}):
            scan_tasks.abort_scan.run("s1")
        db_mod.SpiderFootDb.assert_called_once_with({})

    def test_update_status_db_failure_is_swallowed(self):
        db_mod = MagicMock()
        db_mod.SpiderFootDb.side_effect = RuntimeError("down")
        with patch.dict(sys.modules, {"spiderfoot.db": db_mod}):
            assert scan_tasks._update_scan_status("s1", {}, "FAILED", "e") is None

    def test_progress_sets_ttl_and_serialises_values(self):
        fake = MagicMock()
        redis_mod = MagicMock()
        redis_mod.from_url.return_value = fake
        with patch.dict(sys.modules, {"redis": redis_mod}):
            scan_tasks.update_scan_progress.run("s1", 10, 1, 4, 7)
        fake.expire.assert_called_once_with("sf:scan:progress:s1", 86400)
        mapping = fake.hset.call_args.kwargs["mapping"]
        assert mapping["modules_total"] == "4"
        assert mapping["scan_id"] == "s1"
        channel, payload = fake.publish.call_args.args
        assert channel == "sf:scan:events:s1"
        assert json.loads(payload)["modules_completed"] == 1
