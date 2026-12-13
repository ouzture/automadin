"""Qt lifecycle boundary for transient visual-target teaching bursts."""

from __future__ import annotations

import logging
from uuid import uuid4

from PySide6.QtCore import QObject, QThread, Signal, Slot

from automadin.models.device import AndroidDevice, DeviceSession, WindowsDevice
from automadin.services.capture_burst import (
    CaptureBurst,
    CaptureBurstCancelledError,
    CaptureBurstError,
    CaptureBurstService,
)
from automadin.services.device_operation_leases import (
    DeviceOperationConflictError,
    DeviceOperationLease,
    DeviceOperationLeaseRegistry,
    DeviceOperationUse,
    default_device_operation_registry,
    device_operation_key,
)
from automadin.services.qt_worker_lifecycle import qthread_start_may_have_succeeded

logger = logging.getLogger(__name__)


class CaptureBurstBusyError(RuntimeError):
    """A new burst was requested before the previous worker really ended."""


class CaptureBurstStartError(RuntimeError):
    """A burst worker could not be safely started."""


class _BurstThread(QThread):
    def __init__(
        self,
        service: CaptureBurstService,
        session: DeviceSession,
        *,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._service = service
        self._session = session
        self.burst: CaptureBurst | None = None
        self.error_message: str | None = None
        self.cancelled = False

    def run(self) -> None:
        try:
            self.burst = self._service.capture_session(
                self._session,
                is_cancelled=self.isInterruptionRequested,
            )
        except CaptureBurstCancelledError:
            self.cancelled = True
        except CaptureBurstError as exc:
            self.error_message = str(exc).strip() or "Example burst capture failed."
        except Exception:
            logger.exception("Unexpected visual-target burst capture failure")
            self.error_message = "Example burst capture failed unexpectedly. Try again."


class CaptureBurstOperationController(QObject):
    """Single-flight, cancellation-safe owner for one in-memory burst."""

    busy_changed = Signal(bool)
    capture_succeeded = Signal(str, object)  # operation id, CaptureBurst
    capture_failed = Signal(str, str)
    capture_cancelled = Signal(str)
    capture_finished = Signal(str)

    def __init__(
        self,
        service: CaptureBurstService,
        parent: QObject | None = None,
        *,
        device_operation_registry: DeviceOperationLeaseRegistry | None = None,
    ) -> None:
        super().__init__(parent)
        self._service = service
        self._registry = device_operation_registry or default_device_operation_registry()
        self._lease: DeviceOperationLease | None = None
        self._worker: _BurstThread | None = None
        self._operation_id: str | None = None
        self._cancel_requested = False
        self._delivering = False

    @property
    def is_busy(self) -> bool:
        return self._worker is not None or self._lease is not None or self._delivering

    def is_operation_active(self, operation_id: str | None) -> bool:
        return bool(operation_id) and operation_id == self._operation_id

    def capture_session(self, session: DeviceSession) -> str:
        if self.is_busy:
            raise CaptureBurstBusyError("An example burst is still finishing. Try again shortly.")
        operation_id = str(uuid4())
        if isinstance(getattr(session, "device", None), (AndroidDevice, WindowsDevice)):
            try:
                self._lease = self._registry.acquire(
                    device_operation_key(session.device),
                    DeviceOperationUse(
                        kind="visual-target-teaching",
                        label="Visual target teaching",
                        operation_id=operation_id,
                    ),
                )
            except DeviceOperationConflictError as exc:
                raise CaptureBurstStartError(
                    f"The selected device is already being used by {exc.current.label}. "
                    "Stop that operation and try again."
                ) from exc
            except Exception as exc:
                logger.exception("Could not reserve device for visual target teaching")
                raise CaptureBurstStartError("The example burst could not be started. Try again.") from exc
        worker: _BurstThread | None = None
        try:
            worker = _BurstThread(self._service, session, parent=self)
            worker.finished.connect(self._on_finished)
            self._worker = worker
            self._operation_id = operation_id
            self._cancel_requested = False
            self.busy_changed.emit(True)
            worker.start()
        except Exception as exc:
            logger.exception("Visual target burst worker could not be started")
            if qthread_start_may_have_succeeded(worker):
                self._cancel_requested = True
                worker.requestInterruption()
            else:
                self._worker = None
                self._operation_id = None
                self._release_lease()
                if worker is not None:
                    worker.deleteLater()
                self.busy_changed.emit(False)
            raise CaptureBurstStartError("The example burst could not be started. Try again.") from exc
        return operation_id

    def cancel(self, operation_id: str | None = None) -> bool:
        worker = self._worker
        if worker is None or (operation_id is not None and operation_id != self._operation_id):
            return False
        self._cancel_requested = True
        worker.requestInterruption()
        return True

    def shutdown(self, wait_ms: int = 0) -> bool:
        worker = self._worker
        if worker is None:
            self._release_lease()
            return not self.is_busy
        self.cancel(self._operation_id)
        if worker.isRunning() and not worker.wait(max(0, int(wait_ms))):
            return False
        self._finalize(worker)
        return self._worker is None

    @Slot()
    def _on_finished(self) -> None:
        worker = self.sender()
        if isinstance(worker, _BurstThread):
            self._finalize(worker)

    def _finalize(self, worker: _BurstThread) -> None:
        if worker is not self._worker or self._operation_id is None:
            return
        operation_id = self._operation_id
        cancelled = self._cancel_requested or worker.cancelled
        burst, error_message = worker.burst, worker.error_message
        worker.burst = None
        self._worker = None
        self._operation_id = None
        self._cancel_requested = False
        self._release_lease()
        self._delivering = True
        try:
            if cancelled:
                self.capture_cancelled.emit(operation_id)
            elif burst is not None:
                self.capture_succeeded.emit(operation_id, burst)
            else:
                self.capture_failed.emit(operation_id, error_message or "Example burst capture failed.")
            self.capture_finished.emit(operation_id)
        finally:
            self._delivering = False
            worker.deleteLater()
            self.busy_changed.emit(self.is_busy)

    def _release_lease(self) -> None:
        lease = self._lease
        if lease is None:
            return
        try:
            lease.release()
        except BaseException:
            logger.exception("Could not release visual target teaching device lease")
        else:
            if lease is self._lease:
                self._lease = None
