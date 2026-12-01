"""Find, start and check the CorelDRAW a session's COM registration names.

The bridge starts CorelDRAW when a call finds none running for its user in its Windows session
(``CorelDrawConnection.ensure_running``). This module holds the parts of that which read the system:

* which program: the ProgID's CLSID (following ``CurVer``), then that class's ``LocalServer32``, read in the
  64-bit and then the 32-bit registry view; never a hard-coded path, and only a fully qualified one;
* whether it runs for our user in our session, and whether its main window is ready, still starting, or blocked
  by a dialog (the main window is told by its window class, so a standalone sign-in dialog is not mistaken for it);
* starting it through the session's own Explorer (``%SystemRoot%\\explorer.exe``), as from the Start menu, so it is
  not our child; never in a session without a desktop shell;
* ``START_MUTEX``, held from the check until the started process is visible, so two bridges (or Relay's runner
  probe, which takes the same mutex) never both start it.

The pure parts (``exe_from_command``, ``registered_exe``, ``classify_windows``) take their inputs as arguments, so
they are tested on any platform.
"""

import ntpath
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass

import psutil

if sys.platform == "win32":
    import winreg

    import win32api
    import win32con
    import win32event
    import win32gui
    import win32process
    import win32ts

#: Held while a client checks for CorelDRAW and starts it; Relay's corel-probe.ps1 takes the same one.
START_MUTEX = r"Local\CorelDRAW-MCP-Start"

#: The window class of CorelDRAW's main window, CorelDRAW<major version> (CorelDRAW24 for 2022), as a regular
#: expression; COREL_CORELDRAW_MAIN_WINDOW_CLASS sets another.
DEFAULT_MAIN_WINDOW_CLASS = r"CorelDRAW\d+"

_GUID = re.compile(r"^\{[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\}$")
_EXE = re.compile(r'^\s*"([^"]+\.exe)"|^\s*(.+?\.exe)(?:\s|$)', re.IGNORECASE)


def exe_from_command(command, expand=os.path.expandvars):
    """The program a LocalServer32 command names, normalized, or None unless it is a fully qualified .exe path."""
    match = _EXE.match(command or "")
    if not match:
        return None
    path = expand(match.group(1) or match.group(2))
    drive, _ = ntpath.splitdrive(path)
    # "C:\..." or "\\server\share\...": not "C:foo.exe", "\foo.exe" or "foo.exe".
    if not drive or not ntpath.isabs(path):
        return None
    return ntpath.normcase(ntpath.normpath(path))


def registered_exe(prog_id, read):
    """(program, None) for the ProgID's registered local server, or (None, why not).

    ``read(path)`` returns the default value of ``HKEY_CLASSES_ROOT\\<path>``, or None.
    """
    clsid = read(rf"{prog_id}\CLSID")
    if not clsid:
        current = read(rf"{prog_id}\CurVer")
        if current and current != prog_id:
            clsid = read(rf"{current}\CLSID")
    if not clsid or not _GUID.match(clsid.strip()):
        return None, f"{prog_id} is not registered (no CLSID)"
    command = read(rf"CLSID\{clsid.strip()}\LocalServer32")
    if not command:
        return None, f"{prog_id}'s class {clsid.strip()} has no LocalServer32"
    exe = exe_from_command(command)
    if exe is None:
        return None, f"{prog_id}'s LocalServer32 names no fully qualified program: {command}"
    return exe, None


@dataclass(frozen=True)
class Window:
    """A visible top-level window of the process."""

    title: str
    window_class: str
    owned: bool
    enabled: bool


def classify_windows(windows, main_class=DEFAULT_MAIN_WINDOW_CLASS):
    """("ready", []) when CorelDRAW's main window is enabled; ("blocked", titles) when it is disabled (a modal dialog
    disables its owner) or when only other windows show, such as a standalone sign-in or licence dialog; else
    ("starting", [])."""
    pattern = re.compile(main_class)
    main = [window for window in windows if not window.owned and pattern.fullmatch(window.window_class)]
    others = [window.title for window in windows if window not in main and window.title]
    if any(window.enabled for window in main):
        return "ready", []
    if main or others:
        return "blocked", others
    return "starting", []


# -- Windows ------------------------------------------------------------------------------------------------------


def read_classes_root(path):
    """The default value of HKEY_CLASSES_ROOT\\<path> in the 64-bit view, else the 32-bit one, or None."""
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, path, 0, winreg.KEY_READ | view) as key:
                value, kind = winreg.QueryValueEx(key, "")
        except OSError:
            continue
        if kind == winreg.REG_EXPAND_SZ:
            value = os.path.expandvars(value)
        if isinstance(value, str) and value:
            return value
    return None


def this_session():
    return win32ts.ProcessIdToSessionId(os.getpid())


def find_process(exe):
    """The process of ``exe`` for our user in our session, or None."""
    pid = os.getpid()
    user = psutil.Process(pid).username().casefold()
    session = this_session()
    name = ntpath.basename(exe).casefold()
    # Fresh Process objects avoid cached process metadata across reconnects.
    for candidate in psutil.pids():
        try:
            process = psutil.Process(candidate)
            if (
                process.name().casefold() == name
                and ntpath.normcase(process.exe()) == exe
                and process.username().casefold() == user
                and win32ts.ProcessIdToSessionId(candidate) == session
                and process.is_running()
            ):
                return process
        except (psutil.Error, OSError):
            continue
    return None


def process_age(process):
    """Seconds since the process started."""
    return max(0.0, time.time() - process.create_time())


def system_explorer():
    return ntpath.join(win32api.GetWindowsDirectory(), "explorer.exe")


def session_shell():
    """Why CorelDRAW cannot be started here (no interactive session, no desktop shell), or None."""
    session = this_session()
    if session == 0:
        return "this bridge runs in session 0 (a service), which has no desktop for CorelDRAW"
    shell = ntpath.normcase(system_explorer())
    for process in psutil.process_iter(["name"]):
        try:
            if ((process.info["name"] or "").casefold() == "explorer.exe"
                    and ntpath.normcase(process.exe()) == shell
                    and win32ts.ProcessIdToSessionId(process.pid) == session):
                return None
        except (psutil.Error, OSError):
            continue
    return f"no desktop shell (Explorer) runs in this bridge's session {session}"


def launch(exe):
    """Start ``exe`` through the session's Explorer, as from the Start menu: it is not our child and outlives us."""
    subprocess.Popen([system_explorer(), exe], close_fds=True)


def windows_of(pid):
    """The visible top-level windows of ``pid``."""
    found = []

    def visit(hwnd, _):
        if win32process.GetWindowThreadProcessId(hwnd)[1] == pid and win32gui.IsWindowVisible(hwnd):
            found.append(Window(
                title=win32gui.GetWindowText(hwnd),
                window_class=win32gui.GetClassName(hwnd),
                owned=bool(win32gui.GetWindow(hwnd, win32con.GW_OWNER)),
                enabled=bool(win32gui.IsWindowEnabled(hwnd)),
            ))
        return True

    win32gui.EnumWindows(visit, None)
    return found


@contextmanager
def start_mutex(timeout):
    """Holds START_MUTEX for the block; yields False when another client held it for ``timeout`` seconds."""
    mutex = win32event.CreateMutex(None, False, START_MUTEX)
    try:
        state = win32event.WaitForSingleObject(mutex, max(0, int(timeout * 1000)))
        held = state in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED)
        try:
            yield held
        finally:
            if held:
                win32event.ReleaseMutex(mutex)
    finally:
        mutex.Close()
