"""Own the CorelDRAW COM proxy and serialize operations on one Windows STA.

Timeouts. A COM call is synchronous: when the bridge stops waiting after the time limit, the worker
thread is still inside the operation and CorelDRAW keeps executing the COM call in progress. No client
action stops a COM call that CorelDRAW has started. Until the operation returns, every other request is
refused as busy. So:

* a read-only operation (``read_call``) that overruns is interrupted between COM calls: the bridge raises
  ``OperationInterruptedError`` in the worker, which takes effect when the COM call in progress returns;
* a mutating operation (``safe_call``) is never interrupted, because stopping it half-way would leave a
  partial edit; callers are told to verify its outcome;
* long read-only work checks ``time_left()`` between chunks and returns partial results with a
  continuation instead of overrunning;
* ``running()`` (reported by ``get_coreldraw_status``) names the operation, how long it has run, and
  whether it is read-only or being interrupted.

``generation`` counts finished operations that may have changed a document (every ``safe_call``).
Document structure caches (``core.structure``) are discarded when it changes.
"""

import ctypes
import os
import queue
import re
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import CancelledError, Future
from dataclasses import dataclass, field
from typing import Callable

import psutil
from loguru import logger

if sys.platform == "win32":
    import winreg

    import pythoncom
    import win32com.client
    import win32con
    import win32event
    import win32gui
    import win32process
    import win32ts

# RPC failures indicating a dead proxy, as opposed to a busy app or a tool error.
_STALE = {0x80010108, 0x800401FD, 0x800706BA, 0x800706BE, 0x80010007, 0x80010012}
_BUSY = {0x80010001, 0x8001010A}
_NOT_RUNNING = 0x800401E3
#: Whether this platform can start CorelDRAW (tests may turn it on).
_CAN_START = sys.platform == "win32"
# The clock ensure_running waits on (tests replace both).
_monotonic = time.monotonic
_sleep = time.sleep
_SESSION_MUTEX = r"Local\CorelDRAW-MCP-COM"


def _failed(state, error):
    return {"success": False, "state": state, "result": None, "error": error}


def _hresult(exc):
    return getattr(exc, "hresult", 0) & 0xFFFFFFFF


def error_text(exc) -> str:
    """A readable message for an exception: CorelDRAW's own description for COM errors, else str(exc)."""
    excepinfo = getattr(exc, "excepinfo", None)
    if isinstance(excepinfo, tuple) and len(excepinfo) > 5 and excepinfo[2]:
        code = (excepinfo[5] or getattr(exc, "hresult", 0)) & 0xFFFFFFFF
        return f"CorelDRAW error: {str(excepinfo[2]).strip()} (HRESULT 0x{code:08X})"
    if hasattr(exc, "hresult") and getattr(exc, "strerror", None):
        return f"COM error: {exc.strerror} (HRESULT 0x{_hresult(exc):08X})"
    return str(exc) or type(exc).__name__


def _registered_server_exe(prog_id):
    """The program the ProgID's class is served by (its LocalServer32), or None when it names none."""
    clsid = pythoncom.MakeIID(prog_id)
    command = None
    for root in (rf"CLSID\{clsid}\LocalServer32", rf"WOW6432Node\CLSID\{clsid}\LocalServer32"):
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, root) as key:
                command, _ = winreg.QueryValueEx(key, "")
            break
        except OSError:
            continue
    match = re.match(r'^\s*"([^"]+\.exe)"|^\s*(.+?\.exe)(?:\s|$)', command or "", re.IGNORECASE)
    if not match:
        return None
    return os.path.normcase(os.path.expandvars(match.group(1) or match.group(2)))


def _registered_server_process(prog_id):
    """The registered program's process for our user in our logon session, or None."""
    expected = _registered_server_exe(prog_id)
    if expected is None:
        return None
    pid = os.getpid()
    user = psutil.Process(pid).username().casefold()
    session = win32ts.ProcessIdToSessionId(pid)
    # Fresh Process objects avoid cached process metadata across reconnects.
    for candidate in psutil.pids():
        try:
            process = psutil.Process(candidate)
            if (
                process.name().casefold() == os.path.basename(expected).casefold()
                and os.path.normcase(process.exe()) == expected
                and process.username().casefold() == user
                and win32ts.ProcessIdToSessionId(candidate) == session
                and process.is_running()
            ):
                return process
        except (psutil.Error, OSError, pythoncom.error):
            continue
    return None


def _registered_server_is_running(prog_id):
    """Check the configured Corel executable, same Windows user and logon session."""
    return _registered_server_process(prog_id) is not None


def _window_state(pid):
    """("ready", []) when the process shows an enabled main window, ("blocked", dialog titles) when a dialog
    disables it or stands alone, else ("starting", [])."""
    main, dialogs = [], []

    def visit(hwnd, _):
        if win32process.GetWindowThreadProcessId(hwnd)[1] != pid or not win32gui.IsWindowVisible(hwnd):
            return True
        if win32gui.GetWindow(hwnd, win32con.GW_OWNER):
            dialogs.append(win32gui.GetWindowText(hwnd))
        elif win32gui.GetWindowText(hwnd):
            main.append(hwnd)
        return True

    win32gui.EnumWindows(visit, None)
    titles = [title for title in dialogs if title]
    if any(win32gui.IsWindowEnabled(hwnd) for hwnd in main):
        return "ready", []
    if main or titles:
        # A modal dialog disables the window that owns it.
        return "blocked", titles
    return "starting", []


def _launch(exe):
    """Start the program as from the Start menu: through Explorer when it runs in this session, so CorelDRAW is
    not our child and outlives this server; else detached from our process tree and job."""
    session = win32ts.ProcessIdToSessionId(os.getpid())
    for process in psutil.process_iter(["name"]):
        try:
            if (process.info["name"] or "").casefold() == "explorer.exe" and (
                    win32ts.ProcessIdToSessionId(process.pid) == session):
                subprocess.Popen(["explorer.exe", exe], close_fds=True)
                return
        except (psutil.Error, OSError, pythoncom.error):
            continue
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen([exe], close_fds=True, cwd=os.path.dirname(exe),
                         creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB)
    except OSError:
        # A job that allows no breakaway.
        subprocess.Popen([exe], close_fds=True, cwd=os.path.dirname(exe), creationflags=flags)


def _env_seconds(name, default):
    try:
        return max(0.0, float(os.environ.get(name, default)))
    except ValueError:
        return default


@dataclass
class ConnectionConfig:
    app_name: str = field(
        default_factory=lambda: os.environ.get("COREL_CORELDRAW_APP_NAME", "CorelDRAW.Application")
    )
    #: Start the registered CorelDRAW when none runs in this session (COREL_CORELDRAW_AUTOSTART=0 turns it off).
    autostart: bool = field(
        default_factory=lambda: os.environ.get("COREL_CORELDRAW_AUTOSTART", "1").strip().lower()
        not in {"0", "false", "no", "off"}
    )
    #: How long a call waits for CorelDRAW to start before answering "starting" (COREL_CORELDRAW_START_TIMEOUT).
    start_timeout: float = field(default_factory=lambda: _env_seconds("COREL_CORELDRAW_START_TIMEOUT", 75.0))
    #: How long a named dialog may stay before the call answers "blocked" instead of waiting it out.
    dialog_grace: float = 20.0
    #: After starting CorelDRAW, how long to let it finish starting once its window shows, before attaching.
    settle: float = 5.0


@dataclass(frozen=True)
class ConnectionStatus:
    connected: bool = False
    app_running: bool = False
    version: str | None = None
    last_error: str | None = None


class _BridgeError(RuntimeError):
    def __init__(self, state, message):
        super().__init__(message)
        self.state = state


class OperationInterruptedError(BaseException):
    """Raised asynchronously in the worker to stop a read-only operation past its time limit.

    A BaseException, like KeyboardInterrupt, so that tool code's ``except Exception`` fallbacks cannot swallow it.
    """


@dataclass
class _Task:
    func: Callable
    name: str = "operation"
    read_only: bool = False
    timeout: float = 60.0
    future: Future = field(default_factory=Future)
    started: threading.Event = field(default_factory=threading.Event)
    started_at: float = 0.0
    timed_out: bool = False
    interrupting: bool = False

    def describe(self):
        return {
            "operation": self.name, "read_only": self.read_only,
            "seconds": round(time.monotonic() - self.started_at, 1) if self.started_at else 0.0,
            "time_limit_seconds": self.timeout, "timed_out": self.timed_out, "interrupting": self.interrupting,
        }


def _operation_name(func):
    """Name the running work for status messages: the calling tool function, else the callback."""
    frame = sys._getframe(1)
    while frame is not None:
        # Tools are public functions in the tools package; helpers start with an underscore.
        if frame.f_globals.get("__name__", "").startswith("tools.") and not frame.f_code.co_name.startswith("_"):
            return frame.f_code.co_name
        frame = frame.f_back
    name = getattr(func, "__name__", None) or "operation"
    if name == "<lambda>":
        name = getattr(func, "__qualname__", name).split(".<locals>")[0]
    return name


def _busy_message(running):
    if running is None:
        return "CorelDRAW worker is busy."
    kind = "read-only" if running["read_only"] else "may change documents"
    message = f"CorelDRAW is still running {running['operation']} ({kind}, {running['seconds']:g} s"
    if running["timed_out"]:
        message += f", past its {running['time_limit_seconds']:g} s limit"
    message += ")"
    if running["interrupting"]:
        return message + "; it stops when the COM call in progress returns. Retry in a few seconds."
    if running["timed_out"] and not running["read_only"]:
        return message + ". Poll get_coreldraw_status until ready, then verify that operation's outcome."
    retry = max(2, round(running["time_limit_seconds"] - running["seconds"]))
    return message + f". Retry in at most {retry} s, or poll get_coreldraw_status."


class _COMThread(threading.Thread):
    def __init__(self, cleanup):
        super().__init__(daemon=True, name="CorelDRAW-COM-STA")
        self._queue = queue.Queue()
        # A bounded number of callers may wait (including the active call).
        self._slots = threading.BoundedSemaphore(4)
        self._lock = threading.Lock()
        self._closed = False
        self._init_error = None
        self._cleanup = cleanup
        self._current = None

    def run(self):
        initialized = False
        try:
            if sys.platform == "win32":
                pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
                initialized = True
        except Exception as exc:
            self._init_error = str(exc)
            logger.error("Could not initialize the CorelDRAW STA: {}", exc)

        try:
            while True:
                try:
                    task = self._queue.get(timeout=0.05)
                except queue.Empty:
                    if initialized:
                        pythoncom.PumpWaitingMessages()
                    continue
                if task is None:
                    return
                try:
                    self._run_task(task)
                except OperationInterruptedError:
                    # A late interrupt raced the end of the task, which already has its result.
                    pass
                finally:
                    self._slots.release()
                if initialized:
                    pythoncom.PumpWaitingMessages()
        finally:
            self._cleanup()
            if initialized:
                pythoncom.CoUninitialize()

    def _run_task(self, task):
        if not task.future.set_running_or_notify_cancel():
            return
        with self._lock:
            task.started_at = time.monotonic()
            self._current = task
        task.started.set()
        try:
            try:
                if self._init_error:
                    raise _BridgeError("unavailable", self._init_error)
                result = task.func()
            finally:
                # Once cleared, no interrupt can be scheduled for this task (see _interrupt).
                with self._lock:
                    self._current = None
            task.future.set_result(result)
        except OperationInterruptedError:
            task.future.set_exception(_BridgeError(
                "timeout", f"{task.name} was cancelled after exceeding its {task.timeout:g} s time limit"))
        except Exception as exc:
            task.future.set_exception(exc.with_traceback(None))

    def running(self):
        """The operation the worker is executing, or None."""
        with self._lock:
            task = self._current
            return task.describe() if task is not None else None

    def time_left(self):
        """Seconds left before the current operation's time limit (infinite off the worker thread)."""
        task = self._current
        if task is None or threading.current_thread() is not self:
            return float("inf")
        return task.timeout - (time.monotonic() - task.started_at)

    def _interrupt(self, task):
        """Raise OperationInterruptedError in the worker if it is still running ``task``."""
        with self._lock:
            if self._current is not task or self.ident is None:
                return False
            task.interrupting = True
            changed = ctypes.pythonapi.PyThreadState_SetAsyncExc(
                ctypes.c_ulong(self.ident), ctypes.py_object(OperationInterruptedError))
            return changed == 1

    def call(self, func, *, timeout=60.0, queue_timeout=2.0, name=None, read_only=False):
        with self._lock:
            if self._closed or not self.is_alive():
                raise _BridgeError("unavailable", "CorelDRAW worker is not running")
            if not self._slots.acquire(blocking=False):
                running = self._current.describe() if self._current is not None else None
                raise _BridgeError("busy", _busy_message(running) + " The request was not started.")
            task = _Task(func, name=name or _operation_name(func), read_only=read_only, timeout=timeout)
            self._queue.put(task)

        if not task.started.wait(queue_timeout) and task.future.cancel():
            raise _BridgeError(
                "busy", _busy_message(self.running()) + " The queued request was cancelled before it started.")
        try:
            return task.future.result(timeout)
        except CancelledError:
            raise _BridgeError("unavailable", "CorelDRAW worker stopped; request was not started") from None
        except TimeoutError:
            if task.future.done():
                return task.future.result()
            task.timed_out = True
            if read_only and self._interrupt(task):
                try:
                    # The interrupt lands when the COM call in progress returns, usually well under a second.
                    return task.future.result(5.0)
                except TimeoutError:
                    pass
                raise _BridgeError(
                    "timeout", f"{task.name} (read-only) did not finish within {timeout:g} s and is being "
                    "cancelled; CorelDRAW is finishing the COM call in progress. Retry in a few seconds."
                ) from None
            raise _BridgeError(
                "timeout", f"CorelDRAW did not finish {task.name} within {timeout:g}s. The operation may still be "
                "running; poll get_coreldraw_status and verify its outcome before retrying."
            ) from None

    def shutdown(self):
        with self._lock:
            self._closed = True
            while True:
                try:
                    task = self._queue.get_nowait()
                except queue.Empty:
                    break
                if task is not None:
                    task.future.cancel()
                    task.started.set()
                    self._slots.release()
            self._queue.put(None)


class CorelDrawConnection:
    def __init__(self, config=None):
        self.config = config or ConnectionConfig()
        self._app = None
        self._status = ConnectionStatus()
        #: One caller starts CorelDRAW at a time; the others wait for it.
        self._start_lock = threading.Lock()
        #: Incremented on the worker after every operation that may have changed a document.
        self.generation = 0
        self._com_thread = _COMThread(self._clear_proxy)
        self._com_thread.start()

    @property
    def app(self):
        if threading.current_thread() is not self._com_thread:
            raise RuntimeError("Access to CorelDRAW must run on the COM worker")
        return self._app

    @property
    def status(self):
        """Last successful attachment or known disconnect; use probe for live state."""
        return self._status

    def _clear_proxy(self, error=None):
        self._app = None
        self._status = ConnectionStatus(last_error=error)

    def _attach(self):
        if sys.platform != "win32" or struct.calcsize("P") != 8:
            raise _BridgeError("unavailable", "CorelDRAW automation requires 64-bit Python on Windows")
        try:
            app = win32com.client.GetActiveObject(self.config.app_name)
        except Exception as exc:
            if _hresult(exc) != _NOT_RUNNING:
                raise
            # CorelDRAW 2022 can run without publishing an application object in
            # the ROT. Only use its class factory when the registered program is
            # already running for our interactive user in this session.
            if not _registered_server_is_running(self.config.app_name):
                raise _BridgeError(
                    "not_running", "CorelDRAW is not running in this Windows session"
                    + ("" if self.config.autostart else " and starting it is turned off (COREL_CORELDRAW_AUTOSTART)")
                    + ". Open it in the desktop session and dismiss any startup dialog."
                ) from None
            app = win32com.client.Dispatch(self.config.app_name)
        version = str(app.Version)
        self._app = app
        self._status = ConnectionStatus(connected=True, app_running=True, version=version)
        return version

    def _ensure_attached(self):
        if self._app is not None:
            try:
                return str(self._app.Version)
            except Exception as exc:
                if _hresult(exc) not in _STALE:
                    raise
                self._clear_proxy(str(exc))
        return self._attach()

    def _execute(self, func, args, kwargs, *, probe=False, read_only=False):
        try:
            return self._execute_locked(func, args, kwargs, probe=probe)
        finally:
            if not (probe or read_only):
                self.generation += 1

    def _execute_locked(self, func, args, kwargs, *, probe=False):
        if sys.platform != "win32":
            return self._execute_exclusive(func, args, kwargs, probe=probe)
        # Separate Codex chats can launch separate stdio bridges. Never run
        # simultaneous operations against the same interactive CorelDRAW session.
        mutex = win32event.CreateMutex(None, False, _SESSION_MUTEX)
        try:
            state = win32event.WaitForSingleObject(mutex, 0)
            if state == win32event.WAIT_TIMEOUT:
                raise _BridgeError("busy", "Another CorelDRAW MCP client is working; request was not started")
            try:
                return self._execute_exclusive(func, args, kwargs, probe=probe)
            finally:
                win32event.ReleaseMutex(mutex)
        finally:
            mutex.Close()

    def _execute_exclusive(self, func, args, kwargs, *, probe=False):
        # Catch and convert here, so COM exceptions/references never leave the STA.
        action_started = False
        try:
            version = self._ensure_attached()
            if probe:
                return {"success": True, "state": "ready", "version": version}
            action_started = True
            return {"success": True, "result": func(*args, **kwargs)}
        except Exception as exc:
            code = _hresult(exc)
            if code in _STALE:
                self._clear_proxy(str(exc))
                state = "disconnected"
                error = "CorelDRAW disconnected. The next call will attach to the running instance."
                if action_started:
                    error += " Verify the document or output before retrying; the operation was not replayed."
            elif code in _BUSY:
                state = "busy"
                error = "CorelDRAW rejected a COM request while busy. Check for an open dialog and verify any partial changes."
            elif isinstance(exc, _BridgeError):
                state, error = exc.state, str(exc)
                self._clear_proxy(error)
            else:
                state, error = ("tool_error" if action_started else "unavailable"), error_text(exc)
                if not action_started:
                    self._clear_proxy(error)
            return {"success": False, "state": state, "result": None, "error": error}

    def ensure_running(self):
        """Start CorelDRAW when it is not running in this session, and wait until its main window is enabled.

        Runs on the caller's thread, before a call reaches the COM worker, so starting CorelDRAW never counts
        against a call's time limit. Returns None when CorelDRAW is up (or attached already, or this platform
        cannot start it), else a failed result: ``not_running`` (not registered, would not start, or starting
        is off), ``starting`` (started, not ready within ``start_timeout``) or ``blocked`` (a dialog needs a
        person in the desktop session).
        """
        if self._app is not None or not _CAN_START:
            return None
        with self._start_lock:
            name = self.config.app_name
            process = _registered_server_process(name)
            started = _monotonic()
            launched = process is None
            if process is None:
                if not self.config.autostart:
                    return None  # The attach reports not_running.
                exe = _registered_server_exe(name)
                if exe is None or not os.path.isfile(exe):
                    return _failed("not_running", f"CorelDRAW is not installed as {name}: its registration names "
                                   f"{exe or 'no program'}. Install CorelDRAW or set COREL_CORELDRAW_APP_NAME.")
                logger.info("Starting CorelDRAW ({}): not running in this session", exe)
                try:
                    _launch(exe)
                except OSError as exc:
                    return _failed("not_running", f"Could not start CorelDRAW ({exe}): {exc}")
            state = "starting"
            while True:
                waited = _monotonic() - started
                if process is None:
                    process = _registered_server_process(name)
                if process is not None:
                    try:
                        state, dialogs = _window_state(process.pid)
                    except Exception as exc:  # The process went away, or its windows changed while read.
                        logger.debug("CorelDRAW window check: {}", exc)
                        state, dialogs, process = "starting", [], None
                    if state == "ready":
                        if launched:
                            # Its window shows before it serves COM; attaching too early starts another copy.
                            _sleep(self.config.settle)
                        if waited > 1:
                            logger.info("CorelDRAW is ready after {:.0f} s", waited)
                        return None
                    named = [title for title in dialogs if title]
                    if state == "blocked" and named and waited >= self.config.dialog_grace:
                        return _failed("blocked", f"A CorelDRAW dialog needs an answer in the desktop session: "
                                       f"{'; '.join(named)}. Answer it, then retry.")
                if waited >= self.config.start_timeout:
                    if process is not None and state == "blocked":
                        return _failed("blocked", "CorelDRAW's main window stays disabled: a dialog may need an "
                                       "answer in the desktop session. Answer it, then retry.")
                    if process is None:
                        return _failed("not_running", f"CorelDRAW did not start within "
                                       f"{self.config.start_timeout:g} s. Open it in the desktop session.")
                    return _failed("starting", f"CorelDRAW is still starting after {self.config.start_timeout:g} s."
                                   " Poll get_coreldraw_status, then retry.")
                _sleep(1.0)

    def _call(self, func, args=(), kwargs=None, *, probe=False, read_only=False):
        not_ready = self.ensure_running()
        if not_ready is not None:
            logger.warning("CorelDRAW {}: {}", not_ready["state"], not_ready["error"])
            return not_ready
        try:
            result = self._com_thread.call(
                lambda: self._execute(func, args, kwargs or {}, probe=probe, read_only=read_only),
                timeout=2.0 if probe else 60.0,
                queue_timeout=0.1 if probe else 2.0,
                name="get_coreldraw_status" if probe else _operation_name(func),
                read_only=probe or read_only,
            )
        except _BridgeError as exc:
            result = {"success": False, "state": exc.state, "result": None, "error": str(exc)}
        except Exception as exc:
            result = {"success": False, "state": "unavailable", "result": None, "error": str(exc)}
        if result.get("state") in {"timeout", "disconnected", "unavailable"}:
            logger.warning("CorelDRAW {}: {}", result["state"], result["error"])
        return result

    def probe(self):
        """Check the COM apartment and running application without opening a document.

        While another operation runs, answer at once with what is running instead of queueing.
        """
        running = self._com_thread.running()
        if running is not None:
            return {"success": False, "state": "busy", "result": None, "error": _busy_message(running),
                    "running": running}
        return self._call(None, probe=True)

    def running(self):
        """The operation the bridge is executing (name, seconds, read_only, timed_out, interrupting), or None."""
        return self._com_thread.running()

    def time_left(self):
        """Seconds before the current operation's time limit. Long read-only work stops early and continues later."""
        return self._com_thread.time_left()

    def connect(self):
        return self.probe()["success"]

    def disconnect(self):
        # Only the worker releases its COM proxy. Never close the user's CorelDRAW.
        self._com_thread.shutdown()

    def is_alive(self):
        return self.probe()["success"]

    def safe_call(self, func, *args, **kwargs):
        """Run one operation once. Never replay a callback after any error. Counts as a possible document change."""
        return self._call(func, args, kwargs)

    def read_call(self, func, *args, **kwargs):
        """Run one operation that changes no document. It is interrupted, not left running, past the time limit."""
        return self._call(func, args, kwargs, read_only=True)


_connection = None
_connection_lock = threading.Lock()


def get_connection():
    global _connection
    with _connection_lock:
        if _connection is None:
            _connection = CorelDrawConnection()
        return _connection


def init_connection(config=None):
    global _connection
    with _connection_lock:
        if _connection is None:
            _connection = CorelDrawConnection(config)
        conn = _connection
    return conn.connect()


def close_connection():
    global _connection
    with _connection_lock:
        if _connection is not None:
            _connection.disconnect()
            _connection = None
