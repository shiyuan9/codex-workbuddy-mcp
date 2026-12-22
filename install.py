"""Install the stdio MCP and matching inline skill together."""

import argparse
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOME = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
PY = ROOT / ".venv" / "Scripts" / "python.exe"
SKILL = ROOT / "skills" / "workbuddy-inline"
TARGET = HOME / "skills" / SKILL.name
SERVER = "workbuddy_bridge"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--prepare-only",
        action="store_true",
        help="Set up the virtual environment without changing Codex",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Use an existing environment with installed dependencies",
    )
    args = parser.parse_args()
    if sys.platform != "win32":
        sys.exit("Windows desktop is required.")
    if not args.prepare_only:
        cli = shutil.which("codex.exe")
        if not cli:
            sys.exit("codex.exe not found on PATH")
        config = HOME / "config.toml"
        if config.exists():
            current = tomllib.loads(config.read_text(encoding="utf-8-sig"))
            if SERVER in current.get("mcp_servers", {}):
                sys.exit(
                    "Existing workbuddy_bridge registration preserved. See README for upgrade instructions."
                )
        if TARGET.exists():
            sys.exit(f"Existing skill preserved: {TARGET}. See README.")
    if not args.offline:
        if not PY.exists():
            subprocess.run(
                [sys.executable, "-m", "venv", str(ROOT / ".venv")], check=True
            )
        subprocess.run(
            [str(PY), "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")],
            check=True,
        )
    if not PY.is_file():
        sys.exit("Missing .venv. Run without --offline first.")
    subprocess.run(
        [
            str(PY),
            "-X",
            "utf8",
            "-c",
            "import workbuddy_bridge.server, workbuddy_bridge.card",
        ],
        cwd=ROOT,
        check=True,
    )
    if args.prepare_only:
        return
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    staging = TARGET.with_name("workbuddy-inline-install-" + str(os.getpid()))
    shutil.copytree(SKILL, staging)
    try:
        subprocess.run(
            [
                cli,
                "mcp",
                "add",
                SERVER,
                "--",
                str(PY),
                "-X",
                "utf8",
                str(ROOT / "run.py"),
            ],
            check=True,
        )
        staging.rename(TARGET)
    except Exception:
        if staging.is_dir():
            shutil.rmtree(staging)
        raise
    print(f"Installed {SERVER} and {TARGET}. Restart Codex.")


if __name__ == "__main__":
    main()
