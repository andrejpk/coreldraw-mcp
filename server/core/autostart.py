"""Find, start and check the CorelDRAW a session's COM registration names.

The bridge starts CorelDRAW when a call finds none running for its user in its Windows session
(``CorelDrawConnection.ensure_running``). This module holds the parts of that which read the system:

* which program: the ProgID's CLSID (following ``CurVer``), then that class's ``LocalServer32``, the whole chain
  read in the 64-bit registry view, or in the 32-bit one when a key is missing there; never a hard-coded path,
  and only a local drive-letter one (a share that does not answer must not hang a call);
* whether it runs for our user in our session, and whether its main window is ready, still starting, or blocked
  by a dialog (the main window is told by its window class, so a standalone sign-in dialog is not mistaken for it);
* starting it through the session's own Explorer (``%SystemRoot%\\explorer.exe``), as from the Start menu, so it is
  not our child; only when our desktop has a shell window of our own user;
* ``START_MUTEX``, held while a client checks and starts it, and a launch marker (``launch_requested_at``): a start
  requested in the last ``LAUNCH_GRACE`` seconds is waited for, never requested again, however long Explorer
  takes to create the process.

The pure parts (``exe_from_command``, ``registered_exe``, ``classify_windows``) take their inputs as arguments, so
they are tested on any platform.
"""

import ctypes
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
    """The program a LocalServer32 command names, normalized, or None unless it is a .exe on a local drive letter
    ("C:\\..."): not relative, drive-relative or root-relative, and not on a share (\\\\server\\...)."""
    match = _EXE.match(command or "")
    if not match:
        return None
    path = expand(match.group(1) or match.group(2))
    if not re.match(r"^[A-Za-z]:\\", path):
        return None
    return ntpath.normcase(ntpath.normpath(path))


class InvalidRegistrationError(Exception):
    """The registration is there but names no program the bridge may start: never a reason to read another view."""


def registered_exe(prog_id, read):
    """(program, None) for the ProgID's registered local server, or (None, why not), read in one registry view.

    ``read(path)`` returns the default value of ``HKEY_CLASSES_ROOT\\<path>`` ("" when the key exists with no value),
    or None when the key does not exist; any other failure (access denied) raises. Only a ProgID with no CLSID key
    is "not registered" here (another view may have it); a registration that is there but names no usable class or
    program raises ``InvalidRegistrationError``.
    """
    clsid = read(rf"{prog_id}\CLSID")
    if clsid is None:
        current = read(rf"{prog_id}\CurVer")
        if current and current != prog_id:
            clsid = read(rf"{current}\CLSID")
    if clsid is None:
        return None, f"{prog_id} is not registered (no CLSID)"
    if not _GUID.match(clsid.strip()):
        raise InvalidRegistrationError(f"{prog_id}'s CLSID is not a CLSID: {clsid!r}")
    command = read(rf"CLSID\{clsid.strip()}\LocalServer32")
    if not command:
        raise InvalidRegistrationError(f"{prog_id}'s class {clsid.strip()} names no LocalServer32 program")
    exe = exe_from_command(command)
    if exe is None:
        raise InvalidRegistrationError(f"{prog_id}'s LocalServer32 names no program on a local drive: {command}")
    return exe, None


#: The registry views, in the order they are read.
VIEWS = ("64-bit", "32-bit")


def registered_exe_in_views(prog_id, read_view):
    """``registered_exe`` with the whole chain read in the 64-bit view, or, only when the ProgID's CLSID key does not
    exist there, in the 32-bit view; never mixed. A 64-bit registration that is there but unusable (blank, or naming
    no program) raises rather than falling back to an older 32-bit one. ``read_view(view, path)`` reads one value
    of one view (None when the key does not exist)."""
    why = None
    for view in VIEWS:
        exe, problem = registered_exe(prog_id, lambda path, view=view: read_view(view, path))
        if exe is not None:
            return exe, None
        why = why or problem
    return None, why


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


def read_classes_root(view, path):
    """The default value of HKEY_CLASSES_ROOT\\<path> in one view: None when the key does not exist, "" when it
    exists with no usable value. Access denied, or any other failure, raises: it is the caller's ``unavailable``,
    never a reason to read another view."""
    flag = winreg.KEY_WOW64_64KEY if view == "64-bit" else winreg.KEY_WOW64_32KEY
    try:
        key = winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, path, 0, winreg.KEY_READ | flag)
    except FileNotFoundError:
        return None
    with key:
        try:
            value, kind = winreg.QueryValueEx(key, "")
        except FileNotFoundError:
            return ""
    if kind == winreg.REG_EXPAND_SZ:
        value = os.path.expandvars(value)
    return value if isinstance(value, str) else ""


def registered_program(prog_id):
    """The ProgID's registered program on this machine: (program, None) or (None, why not)."""
    return registered_exe_in_views(prog_id, read_classes_root)


def this_session():
    return win32ts.ProcessIdToSessionId(os.getpid()) if sys.platform == "win32" else 0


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
    """Why CorelDRAW cannot be started here, or None: our desktop must have a shell window (Explorer's desktop), and
    it must be our own user's, not a folder window's process or another user's shell in this session."""
    session = this_session()
    if session == 0:
        return "this bridge runs in session 0 (a service), which has no desktop for CorelDRAW"
    # pywin32 has no GetShellWindow; user32's own: the desktop's shell window, of this bridge's desktop.
    shell = ctypes.windll.user32.GetShellWindow()
    if not shell:
        return f"this bridge's desktop (session {session}) has no shell window"
    owner = win32process.GetWindowThreadProcessId(shell)[1]
    try:
        theirs = psutil.Process(owner).username().casefold()
        ours = psutil.Process(os.getpid()).username().casefold()
    except psutil.Error as exc:
        return f"the desktop shell's process cannot be read: {exc}"
    if theirs != ours:
        return f"the desktop shell belongs to {theirs}, not to this bridge's user {ours}"
    try:
        program = ntpath.normcase(psutil.Process(owner).exe())
    except psutil.Error as exc:
        return f"the desktop shell's program cannot be read: {exc}"
    if program != ntpath.normcase(system_explorer()):
        return f"the desktop shell is {program}, not {system_explorer()}"
    return None


#: How long a requested start is waited for before another may be requested.
LAUNCH_GRACE = 90.0


#: How far two readings of the machine's boot time may differ and still be the same boot.
BOOT_TOLERANCE = 2.0
#: The wall clock a boot time is worked out from (tests replace it).
wall_clock = time.time


def boot_time():
    """When this machine started, in wall-clock seconds (the wall clock less the uptime): which boot a record is
    from. A clock change moves it, so it is compared within BOOT_TOLERANCE."""
    return wall_clock() - uptime()


def uptime():
    """Seconds since this machine started (GetTickCount64): the same in every process, and unmoved by clock
    changes; which boot it counts from is ``boot_time``."""
    if sys.platform == "win32":
        ticks = ctypes.windll.kernel32.GetTickCount64
        ticks.restype = ctypes.c_uint64
        return ticks() / 1000.0
    return time.monotonic()


def marker_path(session=None):
    """Where a client records that it asked for CorelDRAW to start, for its user and its Windows session (a start
    in another session is another CorelDRAW): ``%LOCALAPPDATA%\\coreldraw-mcp\\launch-requested-<session>``."""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "coreldraw-mcp", f"launch-requested-{this_session() if session is None else session}")


def launch_requested_at():
    """The uptime at which a client of this session last asked for CorelDRAW to start in this boot, or None. The
    record is ``<boot time> <uptime>``: a record from another boot, or in another form, is none."""
    try:
        with open(marker_path(), encoding="utf-8") as file:
            boot, at = (float(part) for part in file.read().split())
    except (OSError, ValueError):
        return None
    return at if abs(boot - boot_time()) <= BOOT_TOLERANCE else None


def mark_launch_requested():
    """Records that a start was asked for now; held under START_MUTEX. Written whole: a reader never sees half."""
    path = marker_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = f"{path}.{os.getpid()}.tmp"
    now = uptime()
    with open(temporary, "w", encoding="utf-8") as file:
        file.write(f"{wall_clock() - now:.3f} {now:.3f}")
    os.replace(temporary, path)


def clear_launch_requested():
    """Forgets a start that could not be asked for."""
    try:
        os.remove(marker_path())
    except FileNotFoundError:
        pass


def launch_pending():
    """Seconds since a start was asked for in this session, while that is within LAUNCH_GRACE; else None (none, too
    old, or from another boot)."""
    at = launch_requested_at()
    if at is None:
        return None
    since = uptime() - at
    return since if 0 <= since < LAUNCH_GRACE else None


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
