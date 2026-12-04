"""requirements.txt keeps the web framework working. FastAPI depends on opentelemetry-api without an upper limit, and opentelemetry-api 1.46.0 changed
get_logger() so that FastAPI 0.165.x failed on every request (the live site answered every page with a 500 after Render rebuilt it). The cap
stays until a FastAPI release is known to work with newer versions."""
import re
import unittest
from importlib import metadata

import _path  # noqa: F401

CAP = (1, 46)


def requirement_lines():
    with open(f"{_path.ROOT}/requirements.txt", encoding="utf-8") as f:
        return [line.split("#")[0].strip() for line in f if line.split("#")[0].strip()]


class TheFrameworkStaysCompatible(unittest.TestCase):
    def test_opentelemetry_api_is_capped_below_the_release_that_broke_fastapi(self):
        found = [re.match(r"opentelemetry-api\s*<\s*(\d+)\.(\d+)", line) for line in requirement_lines() if line.startswith("opentelemetry-api")]
        self.assertEqual(len(found), 1, "requirements.txt must list opentelemetry-api once (see this file's docstring)")
        self.assertIsNotNone(found[0], "...with an upper limit, like: opentelemetry-api<1.46")
        self.assertLessEqual((int(found[0].group(1)), int(found[0].group(2))), CAP, "the limit must stay below the release that broke FastAPI")

    def test_every_other_requirement_is_still_listed(self):
        names = {re.split(r"[<>=~! ]", line)[0].lower() for line in requirement_lines()}
        for needed in ("fastapi", "uvicorn", "mysql-connector-python", "stripe", "python-dotenv", "requests"):
            self.assertIn(needed, names)

    def test_the_installed_one_here_is_below_the_cap(self):
        try:
            installed = metadata.version("opentelemetry-api")
        except metadata.PackageNotFoundError:
            self.skipTest("opentelemetry-api is not installed here")
        numbers = tuple(int(n) for n in re.findall(r"\d+", installed)[:2])
        self.assertLess(numbers, CAP, f"opentelemetry-api {installed} is installed, and it breaks FastAPI. Run: pip install -r requirements.txt")


if __name__ == "__main__":
    unittest.main()
