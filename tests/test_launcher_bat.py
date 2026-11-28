"""The Windows launcher must not let the install directory inject cmd.exe commands (SEC-07).

The directory is interpolated into a .bat file the operator runs.  cmd.exe expands
``%ANKERCTL_DIR%`` before parsing, so any metacharacter in the value (``&``, ``|``, ``<``,
``>``, ``^``, parentheses, ``!``, ``%``) would run as a command, even inside the error branch.
"""

import pytest

from web import _build_windows_launcher_bat


@pytest.mark.parametrize(
    "install_dir",
    [
        r"C:\ankerctl",
        r"C:\Users\Test User\Documents\GitHub\ankermake-m5-protocol",
        r"D:\Tools\ankerctl-1.12.0",
        r"C:\Users\Jörg\ankerctl",
        r"C:\a_b\c-d\e.f\g=h\i,j\k+l\m~n\o'p\[q]\{r}",
        r"\\nas\share\ankerctl",
    ],
)
def test_ordinary_windows_paths_are_accepted(install_dir):
    bat = _build_windows_launcher_bat(install_dir)
    assert f'set "ANKERCTL_DIR={install_dir}"' in bat


@pytest.mark.parametrize(
    "install_dir",
    [
        r"C:\ankerctl & whoami",
        r"C:\ankerctl | calc",
        r"C:\ankerctl > C:\x",
        r"C:\ankerctl < x",
        r"C:\ankerctl ^& calc",
        r"C:\ank(erctl",
        r"C:\ank)erctl",
        r"C:\ankerctl!x!",
        r"C:\%PATH%",
        r'C:\ankerctl" & calc',
        "C:\\ankerctl\r\ncalc",
        "C:\\ankerctl\x00",
        "C:\\tab\there",
        r"ankerctl",            # not absolute
        r"..\..\Windows",       # not absolute
        r"C:relative",          # drive-relative
        "",
        "   ",
    ],
)
def test_metacharacters_and_non_absolute_paths_are_rejected(install_dir):
    with pytest.raises(ValueError):
        _build_windows_launcher_bat(install_dir)


def test_error_branch_echo_is_quoted():
    bat = _build_windows_launcher_bat(r"C:\ankerctl")
    assert "echo %ANKERCTL_DIR%" not in bat
    assert 'echo "%ANKERCTL_DIR%"' in bat
