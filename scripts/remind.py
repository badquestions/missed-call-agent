"""Text appointment double-checks (confirmation reminders) to customers:
    python -m scripts.remind                  # every reminders-enabled business, printed only
    python -m scripts.remind --send           # actually text them
    python -m scripts.remind +15555550100     # one business, printed only
    python -m scripts.remind +15555550100 --send
In production this runs hourly from cron on the server (SETUP.md §8). Each
business's `reminders` block decides whether it gets double-checks and when
they go out (default: the day before the appointment at 18:00 business-local).
Safe to re-run: a sent reminder is stamped on the appointment and never sent
twice."""
import sys

from dotenv import load_dotenv

load_dotenv()

from app import db, reminders  # noqa: E402
from app.config import _load, get_business  # noqa: E402

db.init()


def main(argv) -> int:
    send = "--send" in argv
    args = [a for a in argv if not a.startswith("--")]
    numbers = args or list(_load())
    for number in numbers:
        biz = get_business(number)
        if not biz or not reminders.get_config(biz):
            continue
        if send:
            sent = reminders.send_due(number, biz)
            for customer, body in sent:
                print(f"Texted {customer} (from {number}): {body}")
            if not sent:
                print(f"{biz['name']}: nothing due")
        else:
            planned = reminders.plan_due(number, biz)
            for customer, body in planned:
                print(f"WOULD text {customer} (from {number}): {body}")
            if not planned:
                print(f"{biz['name']}: nothing due")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
