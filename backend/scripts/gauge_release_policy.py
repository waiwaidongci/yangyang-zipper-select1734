"""Command line entry for gauge conversion/release policy checks.

Examples:
  python -m scripts.gauge_release_policy --payload case.json
  echo '{"events":[...]}' | python -m scripts.gauge_release_policy --events
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from src.domain.gauge_release import GaugeReleaseWorkflow, evaluate_batch, run_events


def _read_json(path: str | None) -> object:
    if path:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    return json.loads(sys.stdin.read())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="量具线性换算与批次放行策略")
    parser.add_argument("--payload", help="单个 evaluate_batch 载荷 JSON 文件")
    parser.add_argument("--input", help="payload 或 events JSON 文件")
    parser.add_argument("--events", action="store_true", help='输入为 {"events": [...]} 或事件数组')
    parser.add_argument("--state", help="工作流状态 JSON，输出更新后的状态")
    args = parser.parse_args(argv)

    source = args.payload or args.input
    data = _read_json(source)
    state = None
    if args.state:
        state = json.loads(Path(args.state).read_text(encoding="utf-8"))

    if args.events or (isinstance(data, dict) and "events" in data):
        events = data["events"] if isinstance(data, dict) else data
        outcome = run_events(events, state or (data.get("state") if isinstance(data, dict) else None))
        print(json.dumps(outcome, ensure_ascii=False, indent=2, default=str))
        return 0

    if isinstance(data, dict) and any(key in data for key in ("event", "type", "action")):
        wf = GaugeReleaseWorkflow(state)
        response = wf.handle(data)
        print(json.dumps({"response": response, "state": wf.snapshot()}, ensure_ascii=False, indent=2, default=str))
        return 0

    result = evaluate_batch(data) if isinstance(data, dict) else evaluate_batch(*data)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
