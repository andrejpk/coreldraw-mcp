"""The parts of starting CorelDRAW that read no system state: the registered program and the window check."""

import unittest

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

    def test_accepts_a_unc_path(self):
        self.assertEqual(exe_from_command('"\\\\server\\apps\\CorelDRW.exe"'), "\\\\server\\apps\\coreldrw.exe")

    def test_refuses_anything_not_fully_qualified(self):
        for command in ("CorelDRW.exe /Automation", '"Corel\\CorelDRW.exe"', "\\Corel\\CorelDRW.exe",
                        "C:CorelDRW.exe", "", None, '"C:\\Corel\\CorelDRW.dll"'):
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
        self.assertIn("not registered", registered_exe("CorelDRAW.Application", registry({}))[1])
        self.assertIn("not registered", registered_exe(
            "CorelDRAW.Application", registry({"CorelDRAW.Application\\CLSID": "not a guid"}))[1])
        self.assertIn("no LocalServer32", registered_exe(
            "CorelDRAW.Application", registry({"CorelDRAW.Application\\CLSID": CLSID}))[1])
        exe, why = registered_exe("CorelDRAW.Application", registry({
            "CorelDRAW.Application\\CLSID": CLSID, f"CLSID\\{CLSID}\\LocalServer32": "CorelDRW.exe"}))
        self.assertIsNone(exe)
        self.assertIn("fully qualified", why)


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
