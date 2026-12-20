"""cloud-desk command line: `cdesk <command>` (or `python -m clouddesk <command>`)."""

from __future__ import annotations

import argparse
import sys

from .. import util
from . import desktop, doctor, exp, image, storage, term

DESCRIPTION = """Throwaway Ubuntu desktops and experiments on Google Cloud, with live cost tracking.

Only resources it created are touched: everything is named cdesk-*, labelled managed-by=cloud-desk,
and lives on its own VPC network (cdesk-net)."""


def _gui(a) -> None:
    from .. import gui

    gui.main()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="cdesk", description=DESCRIPTION, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("gui", help="open the desktop app").set_defaults(fn=_gui)
    doctor.add(sub)
    desktop.add(sub)
    storage.add(sub)
    image.add(sub)
    exp.add(sub)
    return p


def main(argv: list[str] | None = None) -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    a = build_parser().parse_args(argv)
    if getattr(a, "json", False):
        term.json_mode()
    try:
        a.fn(a)
    except util.CdeskError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(e.exit_code)
