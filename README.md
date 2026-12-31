# Hotel Operations Agent

A Python automation agent for the pretend hotel assessment. It polls the hotel API, allocates suitable clean rooms, schedules housekeeping and repairs, replies to guests, and handles room-closure notices while continuing normal operations.

## Requirements

Python 3.10 or newer. The project uses only the standard library. Internet access to the assessment API is required for a live day. Offline tests need no key or connection.

## Local setup

1. Extract the ZIP and open a terminal in the extracted `hotel-ops` folder.
2. Check Python with `python --version` (use `python3` where appropriate).
3. Copy the example environment file and edit it privately.

Windows PowerShell

```powershell
Copy-Item .env.example .env
notepad .env
```

macOS or Linux

```bash
cp .env.example .env
${EDITOR:-nano} .env
```

Set `HOTEL_API_KEY` to the assessment key in `.env`. An existing environment variable of the same name takes precedence. Keep the key private. The file is ignored by Git and is excluded from the release ZIP.

## Offline checks

```bash
python -m unittest discover -s tests -v
```

The tests use synthetic bookings and a fake client. They make no API requests and do not start a hotel day.

## Practice and final use

1. Run the offline tests first.
2. On the assessment page, start a practice day. Immediately launch the agent in the terminal.

```bash
python manager.py
```

3. Leave the terminal running for the whole day. Monitor the output for notices, API errors and successful actions. Each new launch starts with an empty in-memory state. Do not run two agents against the same day.
4. Review the score and make adjustments before starting another practice. The final day can be started only once. Start it on the assessment page before its deadline, then launch the same command immediately. This program never starts a day itself.
5. The agent exits when the day ends. Prepare the requested video and submit the sanitized source repository through the assessment page. Never commit `.env` or private output.

For a custom Python command, replace `python` with `python3` or `py -3`. Use Ctrl+C only if you intentionally need to stop the agent. A restart replays events and can leave a service gap.

## Handling an unexpected notice

Explicit room closures, empty-and-clean requirements, and simple cleaner counts are handled automatically. The agent blocks affected rooms until the specified end, moves occupants when the notice calls for it, and prioritizes required cleaning. It continues polling arrivals and messages during this work. Natural-language rules cannot cover every possible notice, so read the notice printed in the terminal.

For optional live operator controls, launch with a local control file from the beginning

```bash
python manager.py --control-file control.json
```

The terminal prints a control session ID. In a second terminal in the same folder, substitute that ID and the room numbers and time from the actual notice

```bash
python control.py --file control.json --session SESSION_ID block --rooms 101,201 --until 17:30 --move --clean
python control.py --file control.json --session SESSION_ID unblock --rooms 101,201
python control.py --file control.json --session SESSION_ID cleaners 1
```

These commands only write a local control file. The running agent applies commands for its own session and logs their IDs. Use `--move` only when occupants must be relocated and `--clean` when the notice requires cleaning. Cleaner counts set through the control remain in effect until changed again. Use `cleaners 2` to restore normal staffing. Old session commands are ignored on a new launch. Wait for the applied log before issuing a conflicting command. Local control files should remain private.

## Design

- `manager.py` owns the API client, event reconciliation, concurrent polling and scheduling. A shared limiter spaces request starts below the API limit. Room snapshots are invalidated after mutations. Booking reports are merged with newer event data.
- `rules.py` contains room suitability and message classification rules. Safety and refund requests are escalated, and replies never promise refunds.
- `control.py` queues optional local operator commands without stopping the agent.
- `tests/test_operations.py` covers floor constraints, scarce rooms, notice relocation and cleaning, simultaneous work, API failures, stale data and session isolation.

The initial practice exposed an unattended interval while the earlier agent was stopped for a notice. Two arrivals were assigned only after the agent resumed. The available logs did not establish which of those booking IDs belonged to each guest. The release keeps notice processing in the scheduler and avoids assigning arrivals whose 30-minute wait has expired.

## Limitations

This release has been verified offline. Its live score has not been measured. Classification and notice handling use rules, so unusual language or a notice requiring a different action may need the local operator controls. API outages or a lack of suitable rooms can still cause missed deadlines. State is kept in memory and resets on every launch. The console may contain operational details; do not publish it.

## GitHub

Initialize a repository in this folder and commit only the source, tests, README, `.gitignore` and `.env.example`. Check `git status` before committing. Do not add the private `.env`, control files or logs.
