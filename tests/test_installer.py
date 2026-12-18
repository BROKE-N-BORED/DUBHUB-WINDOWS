import unittest
from pathlib import Path


class InstallerToolkitCheckTests(unittest.TestCase):
    def test_underscore_wheel_name_is_recognised(self):
        # Proven 2026-12-15 in a clean venv: pip installs
        # PySide6-Essentials, but the wheel's own Name metadata is
        # "PySide6_Essentials", so an exact-name check failed every
        # clean install at the success verification.
        source = (Path(__file__).parent.parent / "installer.py").read_text()
        self.assertIn(".replace('_','-')", source)
        self.assertIn("'pyside6-essentials' in names", source)
        self.assertNotIn("d.metadata['Name']=='PySide6-Essentials'", source)


if __name__ == "__main__":
    unittest.main()
