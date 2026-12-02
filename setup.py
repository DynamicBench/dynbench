"""Bundle the benchmark catalog, task files, registry, schemas and examples into the wheel.

They live at the repository root (where contributors edit them); an installed package finds
them under ``dynbench/_data`` through ``dynbench.core.resources``.
"""
import shutil
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py

DATA_DIRS = ("configs", "benchmarks", "registry", "schemas", "examples")
SKIP = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")


class BuildWithData(build_py):
    def run(self):
        super().run()
        root = Path(__file__).parent
        target = Path(self.build_lib) / "dynbench" / "_data"
        for name in DATA_DIRS:
            if (root / name).is_dir():
                shutil.copytree(root / name, target / name, ignore=SKIP, dirs_exist_ok=True)


setup(cmdclass={"build_py": BuildWithData})
