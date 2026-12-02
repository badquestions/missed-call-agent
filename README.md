# Missed Call Agent

A service business misses a call. The caller gets a text, describes the job, and can choose an appointment from the business's available slots. The owner receives a short summary with the details needed to call back or prepare for the visit.

## Where it fits

I?m building Symbiote around a local Ollama runtime, with a longer-term goal of assigning selected tasks to cloud models and bringing reviewed results back into local memory. This receptionist demonstrates one piece of that idea. You can swap the conversation provider and still use the same Python booking rules and local database.

In a local Ollama run, a fictional caller reported a leaking sink, supplied an address and name, and selected the first available appointment. The owner?s console received the time and the intake summary. The scripted provider makes the same workflow repeatable in tests.

## Try a missed call

The terminal demo uses a fictional business, a scripted conversation provider, and console SMS. It runs without an API key or a phone number.

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python -m scripts.simulate
```

At the customer prompt, try ?My kitchen sink is leaking.? Answer the follow-up questions and watch which messages go to the caller and which go to the owner. A blank line ends the demo.

## How a call becomes a booking

| Step | What the system does | Where to look |
| --- | --- | --- |
| Missed call | Rings the owner first. An unanswered call starts intake for the business that was dialed. | [Voice and SMS webhooks](app/main.py) |
| Intake | The model interprets the reply. Python tracks required fields, opt-outs, and which action is allowed next. Each business can define its own questions. | [Conversation logic](app/agent.py) ? [Example businesses](config/businesses.example.json) |
| Booking | Scheduling code calculates openings from business hours and existing appointments. The selected slot and conversation state are stored in SQLite. | [Availability](app/schedule.py) ? [Database](app/db.py) |
| Follow-up | The owner receives the lead summary. Configured businesses can use waitlists, priority triage, and appointment reminders. | [Triage](app/triage.py) ? [Reminders](app/reminders.py) |

## Run with a local model

Install Ollama and pull `qwen3.5:9b`. Copy `env.example` to `.env`, set `LLM_PROVIDER=ollama`, and keep `SMS_MODE=console`. Run the same simulator command. The model handles language while the scheduling rules and database stay on your machine. The repository also includes an Anthropic adapter and a Twilio SMS adapter.

## Verify the behavior

```powershell
.\.venv\Scripts\python -m pytest -q
```

The 105 tests cover intake, business-specific questions, scheduling, triage, reminders, and support. They use temporary data and simulated messaging. To inspect the local web API, run `.\.venv\Scripts\python -m uvicorn app.main:app` and open `http://127.0.0.1:8000/docs`.

For a live Twilio installation, configure the public HTTPS base URL, enable signature validation with `TWILIO_VALIDATE=1`, and disable development routes with `DEV_ROUTES=0` before connecting a phone number.
