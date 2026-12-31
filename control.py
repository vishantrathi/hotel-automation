"""Queue a local operator command for the running agent. Makes no API calls."""
import argparse
import json
import os
from pathlib import Path
import tempfile
import uuid

from manager import State


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", required=True)
    parser.add_argument("--session", required=True)
    sub = parser.add_subparsers(dest="action", required=True)
    block = sub.add_parser("block")
    block.add_argument("--rooms", required=True)
    block.add_argument("--until", required=True)
    block.add_argument("--move", action="store_true")
    block.add_argument("--clean", action="store_true")
    unblock = sub.add_parser("unblock")
    unblock.add_argument("--rooms", required=True)
    cleaners = sub.add_parser("cleaners")
    cleaners.add_argument("count", type=int, choices=(0, 1, 2))
    args = parser.parse_args()
    cmd = {"id": uuid.uuid4().hex, "action": args.action}
    if args.action in ("block", "unblock"):
        try:
            cmd["rooms"] = [int(x.strip()) for x in args.rooms.split(",")]
        except ValueError:
            parser.error("Rooms must be comma-separated integers")
    if args.action == "block":
        cmd.update(until=args.until, move=args.move, clean=args.clean)
    if args.action == "cleaners":
        cmd["count"] = args.count
    try:
        State().control(cmd)
    except ValueError as exc:
        parser.error(str(exc))
    path = Path(args.file)
    data = {"session": args.session, "commands": []}
    if path.exists():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if existing.get("session") == args.session:
            data = existing
    data["commands"].append(cmd)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                     delete=False) as tmp:
        json.dump(data, tmp)
        name = tmp.name
    os.replace(name, path)
    print("Queued local command", cmd["id"])


if __name__ == "__main__":
    main()
