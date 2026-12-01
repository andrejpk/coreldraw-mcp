"""The parts of starting CorelDRAW that read no system state: the registered program and the window check."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core import autostart
from core.autostart import Window, classify_windows, exe_from_command, registered_exe

CLSID = "{CBA90002-0F8D-4A20-B926-5E850738E4BD}"
COMMAND = '"c:\\Program Files\\Corel\\CorelDRAW Graphics Suite 2022\\Programs64\\CorelDRW.exe" /Automation'
EXE = "c:\\program files\\corel\\coreldraw graphics suite 2022\\programs64\\coreldrw.exe"


def registry(values):
    return lambda path: values.get(path)


class ExeFromCommandTests(unittest.TestCase):
    def test_takes_the_quoted_program_and_drops_its_arguments(self):
        self.assertEqual(exe_from_command(COMMAND), EXE)

    def test_takes_an_unquoted_program(self):
        self.assertEqual(exe_from_command("C:\\Corel\\CorelDRW.exe -Embedding"), "c:\\corel\\coreldrw.exe")

    def test_expands_variables(self):
        expand = lambda text: text.replace("%ProgramFiles%", "C:\\Program Files")  # noqa: E731
        self.assertEqual(exe_from_command('"%ProgramFiles%\\Corel\\CorelDRW.exe"', expand),
                         "c:\\program files\\corel\\coreldrw.exe")

    def test_refuses_anything_but_a_local_drive_letter_path(self):
        # A share that does not answer must not hang a call: no UNC paths.
        for command in ("CorelDRW.exe /Automation", '"Corel\\CorelDRW.exe"', "\\Corel\\CorelDRW.exe",
                        "C:CorelDRW.exe", "", None, '"C:\\Corel\\CorelDRW.dll"',
                        '"\\\\server\\apps\\CorelDRW.exe"', "\\\\?\\C:\\Corel\\CorelDRW.exe"):
            self.assertIsNone(exe_from_command(command), command)


class RegisteredExeTests(unittest.TestCase):
    def test_reads_the_clsid_then_its_local_server(self):
        read = registry({"CorelDRAW.Application\\CLSID": CLSID, f"CLSID\\{CLSID}\\LocalServer32": COMMAND})
        self.assertEqual(registered_exe("CorelDRAW.Application", read), (EXE, None))

    def test_follows_curver_when_the_progid_has_no_clsid(self):
        read = registry({
            "CorelDRAW.Application\\CurVer": "CorelDRAW.Application.24",
            "CorelDRAW.Application.24\\CLSID": CLSID,
            f"CLSID\\{CLSID}\\LocalServer32": COMMAND,
        })
        self.assertEqual(registered_exe("CorelDRAW.Application", read), (EXE, None))

    def test_says_why_when_it_cannot_resolve(self):
        # No CLSID key: an answer, and a reason to read the other view.
        self.assertIn("not registered", registered_exe("CorelDRAW.Application", registry({}))[1])
        # Present but unusable: raised, never a reason to read another view.
        with self.assertRaisesRegex(autostart.InvalidRegistrationError, "no LocalServer32"):
            registered_exe("CorelDRAW.Application", registry({"CorelDRAW.Application\\CLSID": CLSID}))
        with self.assertRaisesRegex(autostart.InvalidRegistrationError, "not a CLSID"):
            registered_exe("CorelDRAW.Application", registry({"CorelDRAW.Application\\CLSID": ""}))
        with self.assertRaisesRegex(autostart.InvalidRegistrationError, "not a CLSID"):
            registered_exe("CorelDRAW.Application", registry({"CorelDRAW.Application\\CLSID": "not a guid"}))
        with self.assertRaisesRegex(autostart.InvalidRegistrationError, "local drive"):
            registered_exe("CorelDRAW.Application", registry({
                "CorelDRAW.Application\\CLSID": CLSID, f"CLSID\\{CLSID}\\LocalServer32": "CorelDRW.exe"}))


def views(values_by_view):
    """A per-view reader: ``values_by_view[view]`` maps paths to values or to an exception to raise."""
    def read(view, path):
        value = values_by_view.get(view, {}).get(path)
        if isinstance(value, Exception):
            raise value
        return value
    return read


CHAIN = {"CorelDRAW.Application\\CLSID": CLSID, f"CLSID\\{CLSID}\\LocalServer32": COMMAND}
OTHER = "{F3150002-2C6D-4630-B100-8F6EE502AF96}"


class RegisteredExeInViewsTests(unittest.TestCase):
    def test_reads_the_64_bit_view(self):
        read = views({"64-bit": CHAIN, "32-bit": {}})
        self.assertEqual(autostart.registered_exe_in_views("CorelDRAW.Application", read), (EXE, None))

    def test_falls_back_to_the_32_bit_view_when_a_key_is_missing(self):
        read = views({"64-bit": {}, "32-bit": CHAIN})
        self.assertEqual(autostart.registered_exe_in_views("CorelDRAW.Application", read), (EXE, None))

    def test_never_mixes_the_views(self):
        # 64-bit names a class whose server is only in the 32-bit view: unusable, not completed from 32-bit.
        read = views({
            "64-bit": {"CorelDRAW.Application\\CLSID": OTHER},
            "32-bit": {**CHAIN, f"CLSID\\{OTHER}\\LocalServer32": COMMAND},
        })
        with self.assertRaisesRegex(autostart.InvalidRegistrationError, "no LocalServer32"):
            autostart.registered_exe_in_views("CorelDRAW.Application", read)

    def test_a_blank_64_bit_local_server_never_falls_back(self):
        # The key is there with no value (""), not absent (None): no older 32-bit registration stands in.
        read = views({
            "64-bit": {"CorelDRAW.Application\\CLSID": CLSID, f"CLSID\\{CLSID}\\LocalServer32": ""},
            "32-bit": CHAIN,
        })
        with self.assertRaisesRegex(autostart.InvalidRegistrationError, "no LocalServer32"):
            autostart.registered_exe_in_views("CorelDRAW.Application", read)

    def test_a_64_bit_registration_naming_no_usable_program_never_falls_back(self):
        # An older 32-bit registration must not stand in for a broken 64-bit one.
        read = views({
            "64-bit": {"CorelDRAW.Application\\CLSID": CLSID, f"CLSID\\{CLSID}\\LocalServer32": "CorelDRW.exe"},
            "32-bit": CHAIN,
        })
        with self.assertRaisesRegex(autostart.InvalidRegistrationError, "local drive"):
            autostart.registered_exe_in_views("CorelDRAW.Application", read)

    def test_a_refused_read_raises_instead_of_falling_back(self):
        read = views({"64-bit": {"CorelDRAW.Application\\CLSID": PermissionError("access denied")}, "32-bit": CHAIN})
        with self.assertRaises(PermissionError):
            autostart.registered_exe_in_views("CorelDRAW.Application", read)


class LaunchMarkerTests(unittest.TestCase):
    def setUp(self):
        self.local = tempfile.TemporaryDirectory()
        self.addCleanup(self.local.cleanup)
        self.now = 1000.0  # Seconds of uptime.
        self.boot = 1_796_000_000.0  # When this boot started, wall clock.
        self.session = 1
        for target in (patch.dict(os.environ, {"LOCALAPPDATA": self.local.name}),
                       patch.object(autostart, "uptime", lambda: self.now),
                       patch.object(autostart, "wall_clock", lambda: self.boot + self.now),
                       patch.object(autostart, "this_session", lambda: self.session)):
            target.start()
            self.addCleanup(target.stop)

    def test_a_request_is_pending_for_the_grace_then_not(self):
        self.assertIsNone(autostart.launch_pending())
        autostart.mark_launch_requested()
        self.assertTrue(os.path.isfile(autostart.marker_path()))
        self.now += 30
        self.assertEqual(autostart.launch_pending(), 30)
        self.now += autostart.LAUNCH_GRACE
        self.assertIsNone(autostart.launch_pending())

    def test_a_request_belongs_to_its_session(self):
        autostart.mark_launch_requested()
        self.assertTrue(autostart.marker_path().endswith("launch-requested-1"))
        self.session = 2  # The console while an RDP session started its own CorelDRAW.
        self.assertIsNone(autostart.launch_pending())
        self.session = 1
        self.assertEqual(autostart.launch_pending(), 0)

    def test_it_is_written_whole_by_replacing_the_file(self):
        written = []
        real_replace = os.replace

        def replace(source, target):
            # The reader's view at the moment of the swap: the file is either absent or complete.
            written.append((open(source, encoding="utf-8").read(), os.path.exists(target)))
            real_replace(source, target)

        with patch.object(autostart.os, "replace", side_effect=replace):
            autostart.mark_launch_requested()
            self.now += 5
            autostart.mark_launch_requested()
        self.assertEqual(written, [("1796000000.000 1000.000", False), ("1796000000.000 1005.000", True)])
        self.assertEqual(os.listdir(os.path.dirname(autostart.marker_path())), ["launch-requested-1"])

    def test_a_cleared_or_unreadable_marker_is_no_request(self):
        autostart.mark_launch_requested()
        autostart.clear_launch_requested()
        self.assertIsNone(autostart.launch_pending())
        autostart.clear_launch_requested()  # Twice is fine.
        with open(autostart.marker_path(), "w", encoding="utf-8") as file:
            file.write("not a time")
        self.assertIsNone(autostart.launch_pending())

    def test_a_marker_from_before_a_reboot_is_no_request(self):
        autostart.mark_launch_requested()
        self.boot += 3600
        self.now = 20.0  # Uptime starts again after a reboot.
        self.assertIsNone(autostart.launch_pending())

    def test_a_marker_from_another_boot_is_no_request_even_at_a_later_uptime(self):
        # Written at 40 s of uptime; read at 55 s of the next boot, in the same session number.
        self.now = 40.0
        autostart.mark_launch_requested()
        self.boot += 600
        self.now = 55.0
        self.assertIsNone(autostart.launch_pending())
        # The same boot: pending, and a wall-clock correction within the tolerance changes nothing.
        self.boot -= 600
        self.assertEqual(autostart.launch_pending(), 15)
        self.boot += 1.5
        self.assertEqual(autostart.launch_pending(), 15)

    def test_an_old_form_record_is_no_request(self):
        os.makedirs(os.path.dirname(autostart.marker_path()))
        with open(autostart.marker_path(), "w", encoding="utf-8") as file:
            file.write("990.0")  # Uptime only, no boot.
        self.assertIsNone(autostart.launch_pending())


class SessionShellTests(unittest.TestCase):
    """The shell check with the Windows calls stood in for."""

    EXPLORER = "C:\\Windows\\explorer.exe"

    def check(self, *, user="SHOP\\andre", exe=EXPLORER, window=0x10284, session=1):
        process = SimpleNamespace(username=lambda: user, exe=lambda: exe)
        me = SimpleNamespace(username=lambda: "SHOP\\andre")
        with (
            patch.object(autostart, "this_session", return_value=session),
            patch.object(autostart, "ctypes", SimpleNamespace(
                windll=SimpleNamespace(user32=SimpleNamespace(GetShellWindow=lambda: window)))),
            patch.object(autostart, "win32process", SimpleNamespace(
                GetWindowThreadProcessId=lambda _hwnd: (1, 18480)), create=True),
            patch.object(autostart.psutil, "Process", side_effect=lambda pid: process if pid == 18480 else me),
            patch.object(autostart, "system_explorer", return_value=self.EXPLORER),
        ):
            return autostart.session_shell()

    def test_our_users_explorer_shell_passes(self):
        self.assertIsNone(self.check())

    def test_another_program_as_the_shell_fails(self):
        self.assertIn("not C:\\Windows\\explorer.exe", self.check(exe="C:\\Tools\\explorer.exe"))

    def test_another_users_shell_fails(self):
        self.assertIn("belongs to shop\\kiosk", self.check(user="SHOP\\kiosk"))

    def test_no_shell_window_or_session_0_fails(self):
        self.assertIn("no shell window", self.check(window=0))
        self.assertIn("session 0", self.check(session=0))


MAIN = Window(title="CorelDRAW - Job.cdr", window_class="CorelDRAW24", owned=False, enabled=True)


class ClassifyWindowsTests(unittest.TestCase):
    def test_an_enabled_main_window_is_ready(self):
        self.assertEqual(classify_windows([MAIN]), ("ready", []))
        x8 = Window(title="CorelDRAW X8", window_class="CorelDRAW18", owned=False, enabled=True)
        self.assertEqual(classify_windows([x8]), ("ready", []))

    def test_a_standalone_dialog_is_not_the_main_window(self):
        sign_in = Window(title="Sign In", window_class="#32770", owned=False, enabled=True)
        self.assertEqual(classify_windows([sign_in]), ("blocked", ["Sign In"]))

    def test_a_modal_dialog_disables_the_main_window(self):
        main = Window(title="CorelDRAW", window_class="CorelDRAW24", owned=False, enabled=False)
        licence = Window(title="Licence", window_class="#32770", owned=True, enabled=True)
        self.assertEqual(classify_windows([main, licence]), ("blocked", ["Licence"]))
        self.assertEqual(classify_windows([main]), ("blocked", []))

    def test_untitled_helper_windows_are_starting(self):
        helper = Window(title="", window_class="Internet Explorer_Hidden", owned=False, enabled=True)
        self.assertEqual(classify_windows([helper]), ("starting", []))
        self.assertEqual(classify_windows([]), ("starting", []))

    def test_another_main_window_class_can_be_given(self):
        main = Window(title="Corel DESIGNER", window_class="Designer24", owned=False, enabled=True)
        self.assertEqual(classify_windows([main], r"Designer\d+"), ("ready", []))
        self.assertEqual(classify_windows([main])[0], "blocked")

    def test_the_default_class_matches_only_main_windows(self):
        self.assertRegex("CorelDRAW24", autostart.DEFAULT_MAIN_WINDOW_CLASS)
        self.assertNotRegex("Afx:00007FF9F74C0000:0", autostart.DEFAULT_MAIN_WINDOW_CLASS)


if __name__ == "__main__":
    unittest.main()
