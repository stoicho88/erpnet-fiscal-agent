"""Входна точка на desktop приложението (и на PyInstaller .exe)."""
import sys

from app.gui import run

if __name__ == "__main__":
    sys.exit(run(sys.argv))
