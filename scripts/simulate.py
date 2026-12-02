"""Play the whole thing in your terminal, no phone and no server:
    python -m scripts.simulate
You play the customer; the agent's texts print as they would be sent."""
import random

from dotenv import load_dotenv

load_dotenv()

from app import agent, db  # noqa: E402
from app.config import first_business  # noqa: E402

db.init()
number, biz = first_business()
customer = f"+1555{random.randint(1000000, 9999999)}"
print(f"\nSimulating a missed call to {biz['name']} from {customer}. Blank line to quit.\n")
agent.start_conversation(number, customer)
while True:
    msg = input("customer> ").strip()
    if not msg:
        break
    agent.handle_inbound(number, customer, msg)
