#!/usr/bin/env python3
"""Stand-alone reference check.

Parses a PDF's bibliography and runs every entry through the engine the
viewer's "Check references" uses (alexandria.ref_check), printing one
line per reference and then the report a referee would paste.

Usage:
    python3 check_refs.py [path-to.pdf]

With no argument it defaults to jumper2021highly.pdf in the current
library root.
"""

import os
import sys

from alexandria import references_pdf, prefs
from alexandria.ref_check import (
    Lookups, check_entries, find_entry_doi, format_report)


def resolve_doi_only(entry):
    """The shared DOI-finding chain, returning (doi, strategy). Kept for
    tests/test_ref_check_verdicts.py, which pins that this script and the
    viewer share one chain."""
    return find_entry_doi(entry)


def print_row(result):
    """One whole line per call: this runs on worker threads."""
    e = result.entry
    doi = (result.record or {}).get("doi") or e.get("doi") or ""
    title = (result.record or {}).get("title") or ""
    line = "[{:>3}] {:<14} {:<16} {:<34} {}".format(
        e.get("n"), result.verdict.upper(), result.strategy or "", doi,
        title[:48])
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def main(argv):
    if len(argv) > 1:
        pdf = argv[1]
    else:
        pdf = os.path.join(prefs.get_library_root(), "jumper2021highly.pdf")
    if not os.path.exists(pdf):
        sys.exit("No such PDF: {}".format(pdf))

    print("PDF:", pdf)
    entries = references_pdf.parse_bibliography(pdf)
    print("Parsed {} bibliography entries\n".format(len(entries)))
    run = check_entries(entries, Lookups.live(), on_result=print_row)
    print()
    print(format_report(run))


if __name__ == "__main__":
    main(sys.argv)
