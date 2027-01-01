"""Entry point for `python -m sift` (including windowless `pythonw.exe -m sift` on Windows)."""

from sift.subprocess_utils import ensure_headless_stdio

ensure_headless_stdio()

from sift.cli import app  # noqa: E402

if __name__ == "__main__":
    app()
