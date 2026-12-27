"""Small command line helpers: python -m app.cli backup | cleanup | absences | reset-admin-password"""
from __future__ import annotations

import getpass
import sys

from sqlalchemy import select

from .auth import hash_password, validate_password_strength
from .database import SessionLocal, init_db
from .models import ROLE_ADMIN, User
from .services import absences, retention


def main(argv: list[str]) -> int:
    init_db()
    cmd = argv[1] if len(argv) > 1 else "help"
    db = SessionLocal()
    try:
        if cmd == "backup":
            p = retention.backup_database(db, label="manual")
            db.commit()
            print(f"Backup written: {p}")
        elif cmd == "cleanup":
            res = retention.run_retention(db)
            db.commit()
            print(res)
        elif cmd == "absences":
            n = absences.evaluate_absences(db)
            db.commit()
            print(f"{n} absence(s) recorded")
        elif cmd == "reset-admin-password":
            username = argv[2] if len(argv) > 2 else input("Admin username: ")
            u = db.execute(select(User).where(User.username == username.lower(), User.role == ROLE_ADMIN)).scalar_one_or_none()
            if u is None:
                print("No admin with that username.")
                return 1
            pw = getpass.getpass("New password: ")
            err = validate_password_strength(pw)
            if err:
                print(err)
                return 1
            u.password_hash = hash_password(pw)
            db.commit()
            print("Password updated.")
        else:
            print(__doc__)
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
