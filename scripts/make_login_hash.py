"""Make the DESK_LOGIN_HASH line for .env. The password is typed here and never saved.

Run:  .venv\Scripts\python.exe scripts\make_login_hash.py
Copy the printed line into .env.
"""

import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from desk.auth import MIN_PASSWORD_LENGTH, hash_password  # noqa: E402


def main() -> int:
    first = getpass.getpass("New Desk password: ")
    again = getpass.getpass("Type it again: ")
    if first != again:
        print("The two passwords do not match.")
        return 1
    if len(first) < MIN_PASSWORD_LENGTH:
        print(f"Use at least {MIN_PASSWORD_LENGTH} characters.")
        return 1
    print("DESK_LOGIN_HASH=" + hash_password(first))
    return 0


if __name__ == "__main__":
    sys.exit(main())
