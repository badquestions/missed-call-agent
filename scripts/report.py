"""Print (or send) a business's monthly front-desk report:
    python -m scripts.report +15555550100            # last full month, printed
    python -m scripts.report +15555550100 --send     # text it to the owner
    python -m scripts.report +15555550100 --month 2026-09
In production this runs on the 1st from cron on the server (SETUP.md §8)."""
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

from app import db, report, sms  # noqa: E402
from app.config import get_business  # noqa: E402

db.init()


def main(argv) -> int:
    args = [a for a in argv if not a.startswith("--")]
    if not args:
        print(__doc__)
        return 1
    number = args[0]
    biz = get_business(number)
    if not biz:
        print(f"No business configured for {number}")
        return 1
    if "--month" in argv:
        year, month = (int(x) for x in argv[argv.index("--month") + 1].split("-"))
    else:
        s = biz.get("scheduling") or {}
        now = datetime.now(ZoneInfo(s.get("timezone", "America/New_York")))
        year, month = (now.year - 1, 12) if now.month == 1 else (now.year, now.month - 1)
    text = report.monthly_report_text(number, year, month)
    if "--send" in argv:
        sms.send_sms(biz["owner_phone"], number, text)
        print(f"Sent to {biz['owner_phone']}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
