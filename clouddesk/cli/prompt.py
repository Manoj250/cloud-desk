"""Terminal prompts and formatting shared by the CLI commands."""

from __future__ import annotations

from .. import config, state, util


def ask(prompt: str, default: str = "") -> str:
    try:
        return input(prompt).strip().lstrip("\ufeff") or default
    except EOFError:
        return default


def confirm(prompt: str, yes: bool = False) -> bool:
    return yes or ask(f"{prompt} [y/N] ").lower() in ("y", "yes")


def pick(title: str, options: list[str], default: int = 1) -> int:
    """Numbered menu; returns the 0-based index."""
    print(f"\n{title}")
    for i, o in enumerate(options, 1):
        print(f"  {i:3}. {o}")
    a = ask(f"choose [{default}]: ", str(default))
    if not a.isdigit() or not 1 <= int(a) <= len(options):
        util.die(f"invalid choice {a!r}")
    return int(a) - 1


def egress_dest() -> str:
    """Where this PC is (internet egress is priced by destination); asked once and remembered."""
    prefs = state.prefs()
    if not prefs.get("egress_dest"):
        prefs["egress_dest"] = (
            config.env("CDESK_EGRESS_DEST")
            or config.EGRESS_DESTS[pick("Where is your PC? (egress is priced by destination)", config.EGRESS_DESTS)]
        )
        state.save_prefs(prefs)
    return prefs["egress_dest"]


def fmt_bytes(n: int | None) -> str:
    if n is None:
        return "?"
    for u in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or u == "TiB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024
    return "?"
