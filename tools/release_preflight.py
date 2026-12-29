"""Initialization-stage release check: fail closed, with no deploy capability."""

import sys


def main() -> int:
    print("RELEASE DENIED: architecture and owner-controlled release gate not approved.",
          file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
