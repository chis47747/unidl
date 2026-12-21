"""Do not treat local test modules inside shipped packages as runtime code."""
import shutil

from setuptools import setup
from setuptools.command.build_py import build_py


class ReleaseBuildPy(build_py):
    def run(self):
        # setuptools does not remove stale modules from build/lib. A previous
        # private build can therefore leak untracked service files into a
        # direct ``uv build`` even though the package allowlist is correct.
        shutil.rmtree(self.build_lib, ignore_errors=True)
        super().run()

    def find_package_modules(self, package, package_dir):
        return [
            item for item in super().find_package_modules(package, package_dir)
            if not (item[1].startswith("test_") or item[1].endswith("_test") or item[1] in {"conftest", "test", "tests"})
        ]


setup(cmdclass={"build_py": ReleaseBuildPy})
