"""Command-line entry point: ``agent <command> ...``.

Subcommands are registered as the build progresses (migrate, run, sim, verify, ...).
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from agent import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent", description="Always-On Investment Agent")
    parser.add_argument("--version", action="version", version=f"agent {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    secrets = sub.add_parser("secrets", help="manage secrets in Windows Credential Manager")
    secrets_sub = secrets.add_subparsers(dest="secrets_command", metavar="<action>", required=True)
    secrets_sub.add_parser("status", help="show which secrets are stored (never their values)")
    set_p = secrets_sub.add_parser("set", help="store a secret (prompts with hidden input)")
    set_p.add_argument("name", help="secret name, e.g. pg-owner, anthropic, fred")
    return parser


def _cmd_secrets(args: argparse.Namespace) -> int:
    from agent import secrets

    if args.secrets_command == "status":
        print("\n".join(secrets.status_lines()))
        return 0
    if args.secrets_command == "set":
        if args.name not in secrets.OWNER_SECRETS:
            known = ", ".join(secrets.OWNER_SECRETS)
            print(f"Unknown secret '{args.name}'. Known: {known}")
            return 2
        secrets.prompt_and_set(args.name)
        print(f"Stored {secrets.SERVICE_PREFIX}{args.name}.")
        return 0
    return 2


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    if args.command == "secrets":
        return _cmd_secrets(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
