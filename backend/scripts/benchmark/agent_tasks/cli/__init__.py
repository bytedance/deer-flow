"""Command line for the agent task evals."""

import sys

from .parser import build_parser

__all__ = ["build_parser", "main"]


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.handler(args)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        if args.command == "plan":
            print("Plan interrupted.", file=sys.stderr)
            return 130
        # ``run`` has already ended the running trial and recorded it as interrupted.
        print("interrupted; the trials that did not run have no record", file=sys.stderr)
        return 130
