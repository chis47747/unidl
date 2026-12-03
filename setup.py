"""Do not treat local test modules inside shipped packages as runtime code."""
from setuptools import setup
from setuptools.command.build_py import build_py


class ReleaseBuildPy(build_py):
    def find_package_modules(self, package, package_dir):
        return [
            item for item in super().find_package_modules(package, package_dir)
            if not (item[1].startswith("test_") or item[1].endswith("_test") or item[1] in {"conftest", "test", "tests"})
        ]


setup(cmdclass={"build_py": ReleaseBuildPy})
