import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_no_local_home_paths_committed():
    """The repository is public: no file may name the developer's home directory."""
    home = str(Path.home()).rstrip("/") + "/"
    files = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=True,
                           text=True).stdout.split("\0")
    leaks = [f for f in files if f and (ROOT / f).is_file()
             and home.encode() in (ROOT / f).read_bytes()]
    assert leaks == []
