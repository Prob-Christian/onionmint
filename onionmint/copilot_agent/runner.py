"""CLI entrypoint for OnionMint 3-Controller Planner + Grounder Copilot."""

from __future__ import annotations

import argparse
import json
import sys

from onionmint.copilot_agent.planner import ThreeControllerAgent


def main() -> int:
    ap = argparse.ArgumentParser(description="OnionMint 3-Controller Copilot (NOCA + Agent-S architecture)")
    ap.add_argument("--goal", required=True, help="Natural language goal for the agent")
    ap.add_argument("--model", default="", help="Preferred pooled GPU model ID")
    ap.add_argument("--proxy-url", default="", help="Local OnionMint proxy URL (default auto-discover 11442..11449)")
    ap.add_argument("--hook-port", type=int, default=17442, help="OnionMint Island HUD hook port")
    ap.add_argument("--max-steps", type=int, default=20, help="Maximum planner steps")
    ap.add_argument("--headless", action="store_true", help="Run Chromium headless (default is visible for interactive Island runs)")
    ap.add_argument("--auto-approve", action="store_true", help="Auto-approve permission prompts (benchmark/testing only)")
    ap.add_argument("--json", action="store_true", help="Emit full JSON result to stdout")
    args = ap.parse_args()

    agent = ThreeControllerAgent(
        proxy_url=args.proxy_url,
        planner_model=args.model,
        hook_port=args.hook_port,
        headless_browser=args.headless,
        auto_approve=args.auto_approve,
        max_steps=args.max_steps,
    )
    res = agent.run(args.goal)
    if args.json:
        print(json.dumps({
            "ok": res.ok,
            "goal": res.goal,
            "planner_model": res.planner_model,
            "elapsed_sec": res.elapsed_sec,
            "answer": res.answer,
            "error": res.error,
            "steps": res.steps,
        }, indent=2, ensure_ascii=False))
    else:
        print(f"[{'OK' if res.ok else 'FAIL'}] ({res.planner_model}, {res.elapsed_sec}s): {res.answer or res.error}")
    return 0 if res.ok else 1


if __name__ == "__main__":
    sys.exit(main())
