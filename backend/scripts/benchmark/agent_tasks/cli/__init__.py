"""Command line for the agent task evals."""

from .parser import build_parser
from .presentation.console import diagnostic

__all__ = ["build_parser", "main"]


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.handler(args)
    except ValueError as error:
        from .commands import failure

        # A validation error quotes input values; ``failure`` keeps field paths and types only.
        failure("error: ", error)
        return 2
    except KeyboardInterrupt:
        if args.command == "run":
            # ``run`` has already ended the running trial and recorded it as interrupted.
            diagnostic("interrupted; the trials that did not run have no record")
        else:
            # A command that leaves files behind says what state they are in before it gets here.
            diagnostic(f"{args.command.capitalize()} interrupted.")
        return 130
