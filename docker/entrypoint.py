"""Give the data directory to the app user, then run the server as that user."""

import os
import sys

_APP_UID = 10001
_APP_GID = 10001
_DATA_DIR = "/app/data"


def main() -> None:
    if len(sys.argv) < 2:
        sys.stderr.write("No command given.\n")
        raise SystemExit(64)
    os.makedirs(_DATA_DIR, exist_ok=True)
    os.chown(_DATA_DIR, _APP_UID, _APP_GID)
    os.setgid(_APP_GID)
    os.setuid(_APP_UID)
    os.execvp(sys.argv[1], sys.argv[1:])


if __name__ == "__main__":
    main()
