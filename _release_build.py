"""Validate the final distribution as well as setuptools' source selection."""
import tarfile
import zipfile
from pathlib import Path, PurePosixPath

from setuptools import build_meta as _backend
from setuptools.build_meta import (
    build_editable,
    get_requires_for_build_editable,
    get_requires_for_build_sdist,
    get_requires_for_build_wheel,
    prepare_metadata_for_build_editable,
    prepare_metadata_for_build_wheel,
)

__all__ = [
    "build_editable", "build_sdist", "build_wheel", "get_requires_for_build_editable",
    "get_requires_for_build_sdist", "get_requires_for_build_wheel",
    "prepare_metadata_for_build_editable", "prepare_metadata_for_build_wheel",
]


def _checked(directory, filename):
    archive = Path(directory) / filename
    if filename.endswith(".whl"):
        with zipfile.ZipFile(archive) as wheel:
            names = wheel.namelist()
    else:
        with tarfile.open(archive) as source:
            names = source.getnames()
    for name in names:
        path = PurePosixPath(name.lower())
        if ({"test", "tests"} & set(path.parts) or path.name in {"test.py", "tests.py", "conftest.py", "agents.md"}
                or path.match("test_*.py") or path.match("*_test.py")):
            archive.unlink()
            raise ValueError(f"Refusing distribution containing development file: {name}")
    return filename


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    filename = _backend.build_wheel(wheel_directory, config_settings, metadata_directory)
    return _checked(wheel_directory, filename)


def build_sdist(sdist_directory, config_settings=None):
    return _checked(sdist_directory, _backend.build_sdist(sdist_directory, config_settings))
