"""Build a Linux Lambda asset from the project lock, including native PDF and image wheels."""

import shutil
import subprocess
from pathlib import Path

BUILD = Path(".aws-build")


def bundle() -> Path:
    target = BUILD / "lambda"
    BUILD.mkdir(exist_ok=True)
    requirements = BUILD / "requirements.txt"
    subprocess.run(
        [
            "uv",
            "export",
            "--frozen",
            "--no-dev",
            "--no-emit-project",
            "--prune",
            "browser-cookie3",
            "--prune",
            "flask",
            "--prune",
            "gunicorn",
            "--no-emit-local",
            "--output-file",
            str(requirements),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    if target.exists():
        shutil.rmtree(target)
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--target",
            str(target),
            "--python-version",
            "3.12",
            "--python-platform",
            "x86_64-manylinux_2_28",
            "--link-mode",
            "copy",
            "--require-hashes",
            "-r",
            str(requirements),
        ],
        check=True,
    )
    shutil.copytree(
        "rss_to_kindle",
        target / "rss_to_kindle",
        ignore=shutil.ignore_patterns("__pycache__", "*.egg-info", "*.pyc", "web_*"),
    )
    return target
