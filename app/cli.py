"""Small command line helpers, run at the server PC:

  python -m app.cli backup | cleanup | absences | reset-admin-password [username]
  python -m app.cli devices                 list devices (pending first) with their ids
  python -m app.cli approve-device [id]     approve a device (the first admin device, or recovery);
                                            without an id it lists pending devices and asks
"""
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
        elif cmd == "devices":
            _print_devices(db)
        elif cmd == "approve-device":
            from .models import DEVICE_PENDING, Device
            from .services import devices as dev_svc
            if len(argv) > 2:
                dev_id = argv[2]
            else:
                pending = [d for d in dev_svc.listing(db) if d.status == DEVICE_PENDING]
                if not pending:
                    print("No device is waiting for approval. Sign in on the device first (with the device lock on).")
                    return 1
                _print_devices(db, pending)
                dev_id = input("Device id to approve: ").strip()
            dev = db.get(Device, int(dev_id)) if str(dev_id).isdigit() else None
            if dev is None:
                print("No device with that id.")
                return 1
            owner = db.get(User, dev.user_id)
            answer = input(f"Approve '{dev.name}' for {owner.full_name} ({owner.username})? Type yes: ").strip().lower()
            if answer != "yes":
                print("Nothing changed.")
                return 1
            try:
                dev_svc.approve(db, dev, dev_svc.SERVER_CONSOLE)
            except dev_svc.DeviceError as ex:
                print(ex)
                return 1
            db.commit()
            print(f"Approved device #{dev.id}. {owner.full_name} can now sign in on it.")
        else:
            print(__doc__)
    finally:
        db.close()
    return 0


def _print_devices(db, rows=None) -> None:
    from .services import devices as dev_svc
    rows = dev_svc.listing(db) if rows is None else rows
    if not rows:
        print("No devices.")
        return
    for d in rows:
        owner = db.get(User, d.user_id)
        print(f"#{d.id:<4} {d.status:<9} {owner.full_name if owner else '?':<28} {d.name:<30} "
              f"requested {d.created_at:%Y-%m-%d %H:%M} UTC from {d.created_ip}")


if __name__ == "__main__":
    sys.exit(main(sys.argv))
