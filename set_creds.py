"""One-off helper: store Publisher email + password into .env (gitignored).

Run:  python3 set_creds.py
Email is typed normally; password input is hidden (getpass). Nothing is printed
back except the lengths, so the password never shows on screen.
"""

import getpass
import os

ENV = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")

email = input("Email Publisher: ").strip()
password = getpass.getpass("Пароль Publisher (ввод скрыт): ")

existing = []
if os.path.exists(ENV):
    existing = [
        line
        for line in open(ENV).read().splitlines()
        if not line.startswith(("VYUD_EMAIL=", "VYUD_PASSWORD="))
    ]

existing += [f"VYUD_EMAIL={email}", f"VYUD_PASSWORD={password}"]
with open(ENV, "w") as f:
    f.write("\n".join(existing) + "\n")
os.chmod(ENV, 0o600)

print(f"OK: записано в .env — email длина {len(email)}, пароль длина {len(password)}")
