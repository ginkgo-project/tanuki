import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _tracked() -> list[str]:
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=True,
                         text=True).stdout
    return [f for f in out.split("\0") if f]


def test_no_local_home_paths_committed():
    """The repository is public: no file may name the developer's home directory."""
    home = Path.home()
    needles = [f"{str(home).rstrip('/')}/".encode(), f"~{home.name}/".encode()]
    leaks = [f for f in _tracked() if (ROOT / f).is_file()
             and any(n in (ROOT / f).read_bytes() for n in needles)]
    assert leaks == []


def test_no_editor_files_committed():
    """Swap and backup files carry the user and host names."""
    names = [Path(f).name for f in _tracked()]
    assert [n for n in names if re.fullmatch(r"\..*\.sw[a-p]|.*~|.*\.(orig|rej|bak)", n)] == []
