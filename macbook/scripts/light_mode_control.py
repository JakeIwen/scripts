"""Mac Panel light mode CLI. Requires the panel interpreter and PYTHONPATH=shared/python."""
import argparse
import json
import os
from pathlib import Path
import sys

from light_mode.appearance import AppearanceError, AutomationDenied
from light_mode.control import Controller, ControlError


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('status', 'on', 'off', 'tick'))
    command = parser.parse_args(argv).command
    os.umask(0o077)
    controller = Controller(Path.home())
    try:
        result = controller.status() if command == 'status' else controller.change(command)
    except (ControlError, AppearanceError) as error:
        print(error, file=sys.stderr)
        return 4 if isinstance(error, AutomationDenied) else 1
    except OSError:
        print('Check access to the light mode recovery directory before retrying.', file=sys.stderr)
        return 1
    print(json.dumps(result, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
