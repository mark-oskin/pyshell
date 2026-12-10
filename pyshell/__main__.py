"""Entry point for `python -m pyshell`: delegates to main()."""

import sys

from pyshell import main

if __name__ == "__main__":
    # Propagate main()'s exit code (the installed `pyshell` console script
    # does this automatically; `python -m pyshell` must do it here).
    raise SystemExit(main())