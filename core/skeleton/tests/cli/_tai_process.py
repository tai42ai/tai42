"""Run ``tai`` in this process after processing the given site directories as the interpreter's ``site`` does.

Usage: ``python _tai_process.py <site dir>... -- <tai arguments>``. Each site directory is added
with ``site.addsitedir``, so its ``.pth`` files run as at interpreter start.
"""

from __future__ import annotations

import site
import sys


def main() -> None:
    separator = sys.argv.index("--")
    for site_dir in sys.argv[1:separator]:
        site.addsitedir(site_dir)
    sys.argv = ["tai", *sys.argv[separator + 1 :]]
    from tai42_cli.app import app

    app()


if __name__ == "__main__":
    main()
