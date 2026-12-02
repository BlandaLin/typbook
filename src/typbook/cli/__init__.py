
"""Console launcher for the local publishing workbench."""

import sys


def entrypoint():
    if sys.argv[1:2] == ["doctor"]:
        from argparse import ArgumentParser

        from typbook.cli.doctor import print_report

        parser = ArgumentParser(prog="typbook doctor", description=print_report.__doc__)
        parser.add_argument("--json", action="store_true", help="Print the machine-readable report.")
        print_report(as_json=parser.parse_args(sys.argv[2:]).json)
    else:
        from typbook.cli.main import app

        app()
