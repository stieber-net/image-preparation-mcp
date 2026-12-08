"""Command line entry point."""

from __future__ import annotations

import argparse
import json
import sys
from importlib.resources import files
from pathlib import Path

from .access import WriteAccess
from .models import sidecar_json_schema
from .server import SERVER_NAME, create_server, server_version


def skill_text() -> str:
    return files("image_preparation_mcp").joinpath("skill", "SKILL.md").read_text(encoding="utf-8")


def _install_skill(directory: str, force: bool) -> int:
    target = Path(directory).expanduser().resolve() / SERVER_NAME / "SKILL.md"
    text = skill_text()
    if target.exists() and target.read_text(encoding="utf-8") != text and not force:
        print(f"{target} exists and differs; use --force to replace it.", file=sys.stderr)
        return 1
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")
    print(target)
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="image-preparation-mcp",
        description="Local MCP server that prepares images and records license and attribution metadata.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {server_version()}")
    parser.add_argument(
        "--allow",
        action="append",
        default=[],
        metavar="DIR",
        help="directory the server may write to; repeatable. Default: the working directory, "
        "unless it is a home or root directory",
    )
    commands = parser.add_subparsers(dest="command", metavar="{serve,skill,schema}")
    commands.add_parser("serve", help="run the MCP server over stdio (default)")
    skill = commands.add_parser("skill", help="print the agent skill or install it into a skills directory")
    skill.add_argument("--install", metavar="SKILLS_DIR", help=f"write SKILLS_DIR/{SERVER_NAME}/SKILL.md")
    skill.add_argument("--force", action="store_true", help="replace a differing installed skill")
    commands.add_parser("schema", help="print the JSON Schema of the sidecar format")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "skill":
        if args.install:
            return _install_skill(args.install, args.force)
        sys.stdout.write(skill_text())
        return 0
    if args.command == "schema":
        print(json.dumps(sidecar_json_schema(), indent=2, ensure_ascii=False))
        return 0
    create_server(WriteAccess.from_config(args.allow)).run(transport="stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
