"""Regression checks for the bridge with no running CorelDRAW dependency."""

import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from core import autostart, connection


class FakeClock:
    """The clock ensure_running waits on: sleeping moves it on at once."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


CORELDRAW = SimpleNamespace(pid=4242)
MAIN = autostart.Window(title="CorelDRAW 2022", window_class="CorelDRAW24", owned=False, enabled=True)


class FakeStartMutex:
    """START_MUTEX as a lock: another holder (a test) can take it, and a client that cannot is refused."""

    def __init__(self):
        self.lock = threading.Lock()

    @contextmanager
    def __call__(self, _timeout):
        held = self.lock.acquire(blocking=False)
        try:
            yield held
        finally:
            if held:
                self.lock.release()


class RpcError(Exception):
    hresult = -2147023174  # RPC_S_SERVER_UNAVAILABLE


class BridgeTests(unittest.TestCase):
    def setUp(self):
        isolated_mutex = patch.object(connection, "_SESSION_MUTEX", rf"Local\CorelDRAW-MCP-Test-{uuid4()}")
        isolated_mutex.start()
        self.addCleanup(isolated_mutex.stop)
        # Never start a real CorelDRAW from a test; the ensure_running tests turn it back on with fakes.
        no_start = patch.object(connection, "_CAN_START", False)
        no_start.start()
        self.addCleanup(no_start.stop)

    def test_expired_queued_work_never_runs(self):
        worker = connection._COMThread(lambda: None)
        worker.start()
        release = threading.Event()
        active = Mock(side_effect=lambda: release.wait(3))
        queued = Mock()
        try:
            with self.assertRaisesRegex(connection._BridgeError, "may still be running"):
                worker.call(active, timeout=0.01)
            with self.assertRaisesRegex(connection._BridgeError, "cancelled before it started"):
                worker.call(queued, queue_timeout=0.01)
            release.set()
            self.assertEqual(worker.call(lambda: "usable"), "usable")
            active.assert_called_once()
            queued.assert_not_called()
        finally:
            release.set()
            worker.shutdown()
            worker.join(3)

    def test_disconnected_callback_is_not_replayed_and_next_request_reattaches(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        app = SimpleNamespace(Version="24")
        callback = Mock(side_effect=RpcError())
        with patch.object(bridge, "_attach", wraps=lambda: self._attach_fake(bridge, app)) as attach:
            self.assertEqual(bridge.safe_call(callback)["state"], "disconnected")
            callback.assert_called_once()
            self.assertFalse(bridge.status.connected)
            self.assertTrue(bridge.safe_call(lambda: bridge.app.Version)["success"])
            self.assertEqual(attach.call_count, 2)

    def test_stale_proxy_is_replaced_before_starting_the_callback(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)

        def get_version(_self):
            raise RpcError()

        dead_app = type("DeadApp", (), {"Version": property(get_version)})
        bridge._com_thread.call(lambda: setattr(bridge, "_app", dead_app()))
        replacement = SimpleNamespace(Version="24")
        with patch.object(bridge, "_attach", side_effect=lambda: self._attach_fake(bridge, replacement)):
            result = bridge.safe_call(lambda: bridge.app.Version)
        self.assertEqual(result, {"success": True, "result": "24"})

    @unittest.skipUnless(sys.platform == "win32", "Windows COM attachment")
    def test_no_activation_when_registered_executable_is_absent(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        missing = connection.pythoncom.com_error(-2147221021, "Operation unavailable", None, None)
        client = connection.win32com.client
        with (
            patch.object(client, "GetActiveObject", side_effect=missing),
            patch.object(connection, "_registered_server_is_running", return_value=False),
            patch.object(client, "Dispatch") as dispatch,
        ):
            self.assertEqual(bridge.probe()["state"], "not_running")
            dispatch.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows named mutex")
    def test_busy_session_does_not_start_a_callback(self):
        events = connection.win32event
        mutex = events.CreateMutex(None, True, connection._SESSION_MUTEX)
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        callback = Mock()
        try:
            self.assertEqual(bridge.safe_call(callback)["state"], "busy")
            callback.assert_not_called()
        finally:
            events.ReleaseMutex(mutex)
            mutex.Close()

    def test_overrunning_read_is_interrupted_and_frees_the_worker(self):
        worker = connection._COMThread(lambda: None)
        worker.start()
        steps = []

        def long_read():
            # Stands in for a loop of COM calls: the interrupt lands between calls.
            for _ in range(500):
                steps.append(1)
                time.sleep(0.01)
            return "finished"

        try:
            with self.assertRaisesRegex(connection._BridgeError, "cancelled"):
                worker.call(long_read, timeout=0.2, read_only=True)
            self.assertLess(len(steps), 100)
            self.assertIsNone(worker.running())
            self.assertEqual(worker.call(lambda: "usable"), "usable")
        finally:
            worker.shutdown()
            worker.join(3)

    def test_generic_handlers_cannot_swallow_the_interrupt(self):
        worker = connection._COMThread(lambda: None)
        worker.start()

        def stubborn_read():
            for _ in range(500):
                try:
                    time.sleep(0.01)
                except Exception:
                    pass
            return "finished"

        try:
            with self.assertRaisesRegex(connection._BridgeError, "cancelled"):
                worker.call(stubborn_read, timeout=0.2, read_only=True)
        finally:
            worker.shutdown()
            worker.join(3)

    def test_mutating_work_is_not_interrupted_and_status_names_it(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        release = threading.Event()
        bridge._com_thread.call(lambda: setattr(bridge, "_app", SimpleNamespace(Version="24")))

        def edit_shapes():
            release.wait(3)
            return "edited"

        try:
            outcome = {}
            caller = threading.Thread(target=lambda: outcome.setdefault("r", bridge._call(edit_shapes)))
            caller.start()
            time.sleep(0.2)
            status = bridge.probe()
            self.assertEqual(status["state"], "busy")
            self.assertEqual(status["running"]["operation"], "edit_shapes")
            self.assertFalse(status["running"]["read_only"])
            self.assertIn("edit_shapes", status["error"])
            busy = bridge.read_call(lambda: "never")
            self.assertEqual(busy["state"], "busy")
            self.assertIn("still running edit_shapes", busy["error"])
            release.set()
            caller.join(3)
            self.assertEqual(outcome["r"]["result"], "edited")
        finally:
            release.set()

    def test_only_possible_edits_advance_the_generation(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        bridge._com_thread.call(lambda: setattr(bridge, "_app", SimpleNamespace(Version="24")))
        start = bridge.generation
        self.assertTrue(bridge.read_call(lambda: 1)["success"])
        self.assertEqual(bridge.generation, start)
        self.assertTrue(bridge.safe_call(lambda: 1)["success"])
        self.assertEqual(bridge.generation, start + 1)
        bridge.safe_call(Mock(side_effect=ValueError("failed edit")))
        self.assertEqual(bridge.generation, start + 2)

    def _ensure_patches(self, bridge, *, processes, windows, exe=r"c:\corel\programs64\coreldrw.exe",
                        age=60.0, shell=None):
        """Patches the Windows parts of ensure_running: the registered program, its process, its windows and the
        desktop shell. The start mutex is a real lock another holder can take (``self.start_mutex``), and the
        launch marker is the real file code in a temporary LOCALAPPDATA, on the fake clock."""
        clock = FakeClock()
        process_seq = iter(processes)
        window_seq = iter(windows)
        last = {"process": None, "windows": []}

        def next_process(_exe):
            last["process"] = next(process_seq, last["process"])
            return last["process"]

        def next_windows(_pid):
            last["windows"] = next(window_seq, last["windows"])
            return last["windows"]

        self.start_mutex = FakeStartMutex()
        local = tempfile.TemporaryDirectory()
        self.addCleanup(local.cleanup)
        launch = Mock()
        for target in (
            patch.object(connection, "_CAN_START", True),
            patch.object(connection, "_monotonic", clock.monotonic),
            patch.object(connection, "_sleep", clock.sleep),
            patch.object(autostart, "uptime", clock.monotonic),
            patch.object(autostart, "wall_clock", lambda: 1_796_000_000.0 + clock.now),
            patch.object(autostart, "this_session", return_value=1),
            patch.dict(connection.os.environ, {"LOCALAPPDATA": local.name}),
            patch.object(autostart, "registered_program",
                         return_value=(exe, None) if exe else (None, "CorelDRAW.Application is not registered")),
            patch.object(autostart, "find_process", side_effect=next_process),
            patch.object(autostart, "windows_of", side_effect=next_windows),
            patch.object(autostart, "process_age", return_value=age),
            patch.object(autostart, "session_shell", return_value=shell),
            patch.object(autostart, "start_mutex", self.start_mutex),
            patch.object(autostart, "launch", launch),
            patch.object(connection.os.path, "isfile", return_value=True),
        ):
            target.start()
            self.addCleanup(target.stop)
        attach_mock = self._attach_patch(bridge)
        return clock, launch, attach_mock

    def _attach_patch(self, bridge):
        attach = patch.object(bridge, "_attach", side_effect=lambda: self._attach_fake(
            bridge, SimpleNamespace(Version="24")))
        attach_mock = attach.start()
        self.addCleanup(attach.stop)
        return attach_mock

    def test_starts_corel_and_attaches_once_its_main_window_is_up(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        clock, launch, attach = self._ensure_patches(
            bridge, processes=[None, None, None, CORELDRAW], windows=[[], [MAIN]], age=2.0)
        status = bridge.probe()
        self.assertEqual(status, {"success": True, "state": "ready", "version": "24"})
        launch.assert_called_once_with(r"c:\corel\programs64\coreldrw.exe")
        attach.assert_called_once()
        # Waited for the window, then let it settle, all within start_wait.
        self.assertEqual(clock.sleeps[-1], bridge.config.settle)
        self.assertLessEqual(clock.now, bridge.config.start_wait)
        # Attached: the next call neither looks for the process nor starts anything.
        self.assertTrue(bridge.read_call(lambda: "read")["success"])
        launch.assert_called_once()

    def test_a_slow_start_answers_starting_within_start_wait(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        clock, launch, attach = self._ensure_patches(
            bridge, processes=[None, None, CORELDRAW], windows=[[]], age=4.0)
        status = bridge.safe_call(Mock())
        self.assertEqual(status["state"], "starting")
        self.assertIn("get_coreldraw_status", status["error"])
        self.assertLessEqual(clock.now, bridge.config.start_wait)
        launch.assert_called_once()
        attach.assert_not_called()

    def test_waiting_for_corel_comes_out_of_the_operation_time_limit(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        clock, _, _ = self._ensure_patches(
            bridge, processes=[None, None, None, CORELDRAW], windows=[[], [MAIN]], age=2.0)
        call = Mock(return_value={"success": True, "result": "done"})
        with patch.object(bridge._com_thread, "call", call):
            bridge.safe_call(lambda: "done")
        self.assertAlmostEqual(call.call_args.kwargs["timeout"],
                               connection.OPERATION_TIMEOUT - clock.now - connection.QUEUE_TIMEOUT)

    def test_a_running_corel_is_not_started_again(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        clock, launch, _ = self._ensure_patches(bridge, processes=[CORELDRAW], windows=[[MAIN]])
        self.assertTrue(bridge.probe()["success"])
        launch.assert_not_called()
        self.assertEqual(clock.sleeps, [])

    def test_a_standalone_sign_in_dialog_is_blocked_not_ready(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        sign_in = autostart.Window(title="Sign In", window_class="#32770", owned=False, enabled=True)
        _, launch, attach = self._ensure_patches(bridge, processes=[CORELDRAW], windows=[[sign_in]], age=60.0)
        status = bridge.probe()
        self.assertEqual(status["state"], "blocked")
        self.assertIn("Sign In", status["error"])
        launch.assert_not_called()
        attach.assert_not_called()

    def test_a_young_corel_behind_a_dialog_is_still_starting(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        licence = autostart.Window(title="Licence", window_class="#32770", owned=True, enabled=True)
        disabled = autostart.Window(title="CorelDRAW", window_class="CorelDRAW24", owned=False, enabled=False)
        _, _, attach = self._ensure_patches(bridge, processes=[CORELDRAW], windows=[[disabled, licence]], age=5.0)
        self.assertEqual(bridge.probe()["state"], "starting")
        attach.assert_not_called()

    def test_another_client_holding_the_start_mutex_answers_starting(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        _, launch, _ = self._ensure_patches(bridge, processes=[None], windows=[])
        self.start_mutex.lock.acquire()  # Another bridge, or the runner probe, is starting CorelDRAW.
        try:
            status = bridge.probe()
        finally:
            self.start_mutex.lock.release()
        self.assertEqual(status["state"], "starting")
        self.assertIn("Another client", status["error"])
        launch.assert_not_called()

    def test_a_slow_explorer_is_waited_for_not_asked_again_within_the_grace(self):
        first = connection.CorelDrawConnection()
        second = connection.CorelDrawConnection()
        self.addCleanup(first.disconnect)
        self.addCleanup(second.disconnect)
        # Explorer has the request but no CorelDRAW process appears for a long while.
        clock, launch, _ = self._ensure_patches(first, processes=[None], windows=[])
        self._attach_patch(second)
        status = first.probe()
        self.assertEqual(status["state"], "starting")  # Not not_running: the start may still come.
        self.assertIn("asked to start 0 s ago", status["error"])
        self.assertEqual(launch.call_count, 1)
        self.assertFalse(self.start_mutex.lock.locked())
        # Another bridge within the grace: no second request, however long it waits.
        status = second.probe()
        self.assertEqual(status["state"], "starting")
        self.assertEqual(launch.call_count, 1)
        self.assertIsNotNone(autostart.launch_pending())
        # Past the grace with still no process: asked again.
        clock.now += autostart.LAUNCH_GRACE
        self.assertEqual(second.probe()["state"], "starting")
        self.assertEqual(launch.call_count, 2)

    def test_a_start_that_cannot_be_asked_for_is_not_running_and_forgotten(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        _, launch, _ = self._ensure_patches(bridge, processes=[None], windows=[])
        launch.side_effect = OSError("explorer.exe: access denied")
        status = bridge.probe()
        self.assertEqual(status["state"], "not_running")
        self.assertIn("access denied", status["error"])
        self.assertIsNone(autostart.launch_requested_at())

    def test_a_start_wait_longer_than_a_call_is_cut_to_the_call(self):
        with patch.dict(connection.os.environ, {"COREL_CORELDRAW_START_WAIT": "90"}):
            bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        self.assertEqual(bridge.config.start_wait, 90.0)
        clock, _, _ = self._ensure_patches(bridge, processes=[None, None, CORELDRAW], windows=[[]], age=4.0)
        self.assertEqual(bridge.probe()["state"], "starting")
        budget = connection.OPERATION_TIMEOUT - connection.QUEUE_TIMEOUT - connection.INTERRUPT_GRACE
        self.assertLess(clock.now, budget)

    def test_an_unusable_registration_is_unavailable(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        _, launch, _ = self._ensure_patches(bridge, processes=[None], windows=[])
        broken = autostart.InvalidRegistrationError("LocalServer32 names no program on a local drive: CorelDRW.exe")
        with patch.object(autostart, "registered_program", side_effect=broken):
            status = bridge.probe()
        self.assertEqual(status["state"], "unavailable")
        self.assertIn("local drive", status["error"])
        launch.assert_not_called()

    def test_a_registered_program_that_was_deleted_is_unavailable(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        _, launch, _ = self._ensure_patches(bridge, processes=[None], windows=[])
        with patch.object(connection.os.path, "isfile", return_value=False):
            status = bridge.probe()
        self.assertEqual(status["state"], "unavailable")
        self.assertIn("missing", status["error"])
        launch.assert_not_called()

    def test_a_registry_read_that_is_refused_is_unavailable(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        _, launch, _ = self._ensure_patches(bridge, processes=[None], windows=[])
        with patch.object(autostart, "registered_program", side_effect=PermissionError("access denied")):
            status = bridge.probe()
        self.assertEqual(status["state"], "unavailable")
        launch.assert_not_called()

    def test_a_corel_started_meanwhile_by_another_client_is_not_started_again(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        # Not running at the first look; running at the look under the start mutex.
        _, launch, _ = self._ensure_patches(bridge, processes=[None, CORELDRAW], windows=[[MAIN]])
        self.assertTrue(bridge.probe()["success"])
        launch.assert_not_called()

    def test_no_start_without_a_desktop_shell(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        _, launch, _ = self._ensure_patches(
            bridge, processes=[None], windows=[], shell="this bridge runs in session 0 (a service)")
        status = bridge.probe()
        self.assertEqual(status["state"], "not_running")
        self.assertIn("session 0", status["error"])
        launch.assert_not_called()

    def test_no_start_when_autostart_is_off(self):
        with patch.dict(connection.os.environ, {"COREL_CORELDRAW_AUTOSTART": "0"}):
            bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        self.assertFalse(bridge.config.autostart)
        _, launch, attach = self._ensure_patches(bridge, processes=[None], windows=[])
        attach.side_effect = connection._BridgeError("not_running", "CorelDRAW is not running")
        self.assertEqual(bridge.probe()["state"], "not_running")
        launch.assert_not_called()

    def test_an_unregistered_program_is_not_running(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        _, launch, _ = self._ensure_patches(bridge, processes=[None], windows=[], exe=None)
        status = bridge.probe()
        self.assertEqual(status["state"], "not_running")
        self.assertIn("not registered", status["error"])
        launch.assert_not_called()

    def test_a_lookup_that_raises_is_an_answer_not_an_exception(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        self._ensure_patches(bridge, processes=[], windows=[])
        with patch.object(autostart, "find_process", side_effect=OSError("access denied")):
            status = bridge.probe()
        self.assertEqual(status["state"], "unavailable")
        self.assertIn("access denied", status["error"])

    def test_a_stalled_read_ends_within_the_operation_time_limit(self):
        # The real worker, attached; a read stuck in a call that ignores the interrupt (as a COM call does).
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        bridge._com_thread.call(lambda: setattr(bridge, "_app", SimpleNamespace(Version="24")))
        release = threading.Event()
        self.addCleanup(release.set)
        with (
            patch.object(connection, "OPERATION_TIMEOUT", 4.0),
            patch.object(connection, "INTERRUPT_GRACE", 1.0),
            patch.object(connection, "QUEUE_TIMEOUT", 0.5),
        ):
            began = time.monotonic()
            status = bridge.read_call(lambda: release.wait(10))
            took = time.monotonic() - began
        self.assertEqual(status["state"], "timeout")
        self.assertLessEqual(took, 4.0)
        # Without the queue and the grace folded in, the read would get 4 s and then 1 s more.
        self.assertGreaterEqual(took, 2.0)

    def test_a_stalled_edit_ends_within_the_operation_time_limit(self):
        bridge = connection.CorelDrawConnection()
        self.addCleanup(bridge.disconnect)
        bridge._com_thread.call(lambda: setattr(bridge, "_app", SimpleNamespace(Version="24")))
        release = threading.Event()
        self.addCleanup(release.set)
        with (
            patch.object(connection, "OPERATION_TIMEOUT", 3.0),
            patch.object(connection, "QUEUE_TIMEOUT", 0.5),
        ):
            began = time.monotonic()
            status = bridge.safe_call(lambda: release.wait(10))
            took = time.monotonic() - began
        self.assertEqual(status["state"], "timeout")
        self.assertLessEqual(took, 3.0)

    @staticmethod
    def _attach_fake(bridge, app):
        bridge._app = app
        bridge._status = connection.ConnectionStatus(connected=True, app_running=True, version=app.Version)
        return app.Version
