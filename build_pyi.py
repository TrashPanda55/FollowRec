"""Run PyInstaller with a workaround for a Python 3.10.0 bug (bpo-45757).

Python 3.10.0's dis module can index past the constants table when bytecode uses
EXTENDED_ARG, which makes PyInstaller's import scanner crash with
"IndexError: tuple index out of range" on some third-party modules (fixed in 3.10.1).
On 3.10.0 only, this returns a placeholder for the bad constant instead of crashing; the
affected packages are bundled whole by build.cmd's --collect-all options anyway.

Usage: python build_pyi.py <PyInstaller arguments>
"""
import dis
import sys

if sys.version_info[:3] == (3, 10, 0):
    _orig = dis._get_const_info
    _skipped = set()

    def _get_const_info(const_index, const_list):
        try:
            return _orig(const_index, const_list)
        except IndexError:
            _skipped.add(const_index)
            return None, "<unknown constant>"

    dis._get_const_info = _get_const_info

from PyInstaller.__main__ import run  # noqa: E402

if __name__ == "__main__":
    run(sys.argv[1:])
