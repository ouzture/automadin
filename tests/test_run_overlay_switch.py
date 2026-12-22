from __future__ import annotations

import os
from threading import Event

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from automadin.execution.context import FlowContext
from automadin.execution.run_coordinator import PreparedRun
from automadin.execution.runner import FlowRunWorker
from automadin.models.device import AndroidDevice, DeviceSession
from automadin.models.flow import AutomationFlow
from automadin.models.run_config import RunConfig, RunStatus, SavedRunConfig
from automadin.services.database import DatabaseService
from automadin.services.flow_preflight import PreflightReport
from automadin.ui.launcher.launcher_view import LauncherView


class _StoppingWorker(FlowRunWorker):
    def __init__(self, flow, device):
        super().__init__(None, flow, FlowContext(DeviceSession(device=device)), RunConfig())
        self.running = Event()
        self.allow_exit = Event()

    def run(self) -> None:
        self._set_status(RunStatus.RUNNING)
        self.running.set()
        self.allow_exit.wait(5)
        self._set_status(RunStatus.STOPPED)


def test_overlay_switch_filters_mu_mu_instances_and_waits_for_the_old_worker(
    tmp_path,
    monkeypatch,
) -> None:
    app = QApplication.instance() or QApplication([])
    db = DatabaseService(str(tmp_path / "automadin.db"))
    launcher = LauncherView(db)
    target = AndroidDevice("127.0.0.1:16384", provider_id="mumu", provider_instance_id="3")
    other = AndroidDevice(target.device_id, provider_id="mumu", provider_instance_id="4")
    flow = AutomationFlow(name="Routine")
    worker = _StoppingWorker(flow, target)
    current = SavedRunConfig("Current", flow.name, target.id)
    next_setup = SavedRunConfig("Next", flow.name, target.id)
    other_setup = SavedRunConfig("Other instance", flow.name, other.id)
    launcher._configs_by_id.update({1: current, 2: next_setup, 3: other_setup})
    prepared = PreparedRun(next_setup, flow, target, PreflightReport((), ()), {}, {})
    started = []

    def launch(_coordinator, selection, _parent):
        assert worker.isFinished()
        started.append(selection.saved_config.name)
        return True

    monkeypatch.setattr(launcher, "_launch_prepared", launch)
    launcher.runner_service.register_run("current", worker)
    worker.start()
    try:
        assert worker.running.wait(2)
        assert launcher._overlay_setups(worker) == [(1, "Current"), (2, "Next")]
        assert launcher._queue_overlay_switch(worker, prepared)
        assert not launcher._queue_overlay_switch(worker, prepared)
        assert worker.status is RunStatus.STOPPING
        assert not started
        worker.allow_exit.set()
        assert worker.wait(2000)
        QTest.qWait(10)
        assert started == ["Next"]
    finally:
        worker.allow_exit.set()
        worker.wait(2000)
        launcher.shutdown()
        launcher.deleteLater()
        app.processEvents()
        db.close()
