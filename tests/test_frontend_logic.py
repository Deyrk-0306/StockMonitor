import os
import shutil
import subprocess
import unittest


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NODE = shutil.which("node")


@unittest.skipUnless(NODE, "Node.js is required for frontend logic tests")
class FrontendLogicTests(unittest.TestCase):
    def test_dashboard_pure_functions(self):
        result = subprocess.run(
            [NODE, os.path.join(PROJECT_ROOT, "tests", "frontend_logic_test.js")],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
