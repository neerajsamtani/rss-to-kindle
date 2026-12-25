"""Build a Linux Lambda asset from the project lock, including native PDF and image wheels."""

import os
import shutil
import subprocess
from pathlib import Path

BUILD = Path(".aws-build")
KINDLING = "0.46.4"


def dictionary_compiler() -> Path:
    """Compile kindling once per version, statically linked.

    The released Linux binary needs a newer glibc than the Lambda runtime has.
    """
    root = BUILD / f"kindling-{KINDLING}"
    binary = root / "bin" / "kindling-cli"
    if not binary.exists():
        root.mkdir(parents=True, exist_ok=True)
        target = "x86_64-unknown-linux-musl"
        script = (
            f"rustup target add {target} && cargo install kindling-mobi --version {KINDLING} "
            f"--locked --target {target} --root /out && chown -R {os.getuid()}:{os.getgid()} /out"
        )
        linker = "CARGO_TARGET_X86_64_UNKNOWN_LINUX_MUSL_LINKER=rust-lld"
        volume = f"{root.resolve()}:/out"
        image = "rust:1-slim-bookworm"
        subprocess.run(
            ["docker", "run", "--rm", "-e", linker, "-v", volume, image, "sh", "-ec", script],
            check=True,
        )
    return binary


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
    shutil.copytree("kindle_client", target / "kindle_client")
    (target / "bin").mkdir(exist_ok=True)
    shutil.copy(dictionary_compiler(), target / "bin" / "kindling-cli")
    return target
