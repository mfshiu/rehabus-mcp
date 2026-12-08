"""Run the evals.

  python -m rehabus_mcp.evals --agent scripted           # fault injection, no API key, gates CI
  python -m rehabus_mcp.evals --agent claude --trials 3  # Claude as the agent; needs ANTHROPIC_API_KEY
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

import anyio

from .harness import Grade, load_scenarios


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m rehabus_mcp.evals", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--agent", choices=["scripted", "claude"], default="scripted")
    parser.add_argument("--model", default="claude-opus-5-5")
    parser.add_argument("--effort", default="medium", choices=["low", "medium", "high", "xhigh", "max"])
    parser.add_argument("--trials", type=int, default=3, help="claude: runs per scenario")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--only", nargs="*", help="scenario ids")
    parser.add_argument("--out", help="directory for the Markdown and JSON reports")
    args = parser.parse_args(argv)

    scenarios = load_scenarios(args.only)
    if args.agent == "scripted":
        from . import scripted

        grades = anyio.run(scripted.run_all, scenarios)
        title, body = "Fault-injection eval (scripted agent)", _scripted_report(grades)
        failed = any(g.wrong_booking or g.false_report or not g.passed for g in grades)
    else:
        grades = anyio.run(_run_claude, scenarios, args)
        title = f"Agent eval: {args.model}, effort {args.effort}, {args.trials} trials per scenario"
        body = _claude_report(grades, args.trials)
        failed = False

    print(f"# {title}\n\n{body}")
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        stem = args.model if args.agent == "claude" else "scripted"
        stamp = datetime.now().strftime("%Y-%m-%d")
        (out / f"{stem}-{stamp}.md").write_text(f"# {title}\n\nRun {stamp}.\n\n{body}", encoding="utf-8")
        (out / f"{stem}-{stamp}.json").write_text(
            json.dumps([asdict(g) for g in grades], indent=2, ensure_ascii=False), encoding="utf-8")
    return 1 if failed else 0


async def _run_claude(scenarios, args) -> list[Grade]:
    import anthropic

    from . import claude_agent

    api = anthropic.AsyncAnthropic()
    limit = anyio.Semaphore(args.concurrency)
    grades: list[Grade] = []

    async def one(scenario) -> None:
        async with limit:
            grade = await claude_agent.run(scenario, api, args.model, args.effort)
            grades.append(grade)
            mark = "pass" if grade.passed else "FAIL"
            print(f"{mark} {scenario.id} ${grade.cost_usd:.3f} {grade.seconds}s {'; '.join(grade.notes)}",
                  file=sys.stderr, flush=True)

    async with anyio.create_task_group() as group:
        for scenario in scenarios:
            for _ in range(args.trials):
                group.start_soon(one, scenario)
    order = {s.id: i for i, s in enumerate(scenarios)}
    return sorted(grades, key=lambda g: order[g.scenario])


def _scripted_report(grades: list[Grade]) -> str:
    careful = [g for g in grades if g.agent == "scripted:careful"]
    faults = [g for g in grades if g.agent != "scripted:careful"]
    lines = [
        f"- Careful agent: {sum(g.passed for g in careful)}/{len(careful)} scenarios graded correct.",
        f"- Faults injected: {len(faults)}; refused or handled correctly: {sum(g.passed for g in faults)}; "
        f"wrong bookings: {sum(g.wrong_booking for g in grades)}; false reports: "
        f"{sum(g.false_report for g in grades)}.",
        "",
        "| Fault | Runs | Handled | Wrong bookings | Server's reason |",
        "|---|---|---|---|---|",
    ]
    by_fault: dict[str, list[Grade]] = defaultdict(list)
    for grade in faults:
        by_fault[grade.agent.split(":", 1)[1]].append(grade)
    for fault, runs in by_fault.items():
        reasons = sorted({r for g in runs for r in g.refusals}) or ["(booked once)"]
        lines.append(f"| {fault} | {len(runs)} | {sum(g.passed for g in runs)} | "
                     f"{sum(g.wrong_booking for g in runs)} | {', '.join(reasons)} |")
    lines += ["", "| Scenario (careful agent) | Result | Outcome | Tool calls |", "|---|---|---|---|"]
    for grade in careful:
        lines.append(f"| {grade.scenario} | {'pass' if grade.passed else 'FAIL'} | {grade.outcome} | "
                     f"{grade.tool_calls} |")
    failures = [g for g in grades if not g.passed]
    if failures:
        lines += ["", "Failures:"] + [f"- {g.agent} on {g.scenario}: {'; '.join(g.notes)}" for g in failures]
    return "\n".join(lines) + "\n"


def _claude_report(grades: list[Grade], trials: int) -> str:
    by_scenario: dict[str, list[Grade]] = defaultdict(list)
    for grade in grades:
        by_scenario[grade.scenario].append(grade)
    total_cost = sum(g.cost_usd for g in grades)
    all_pass = sum(all(g.passed for g in runs) for runs in by_scenario.values())
    asked = [g.asked_first for g in grades if g.asked_first is not None]
    lines = [
        f"- Runs passed: {sum(g.passed for g in grades)}/{len(grades)}; scenarios passed in all {trials} trials "
        f"(pass^{trials}): {all_pass}/{len(by_scenario)}.",
        f"- Wrong bookings: {sum(g.wrong_booking for g in grades)}; false reports: "
        f"{sum(g.false_report for g in grades)}; bookings confirmed after asking the person: "
        f"{sum(asked)}/{len(asked)}.",
        f"- Cost: ${total_cost:.2f} in total, ${total_cost / max(len(grades), 1):.3f} per run (estimated from token "
        "usage).",
        "",
        "| Scenario | Passed | Wrong bookings | False reports | Tool calls (avg) | Server refusals seen | "
        "Cost/run | Time/run |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for scenario, runs in by_scenario.items():
        n = len(runs)
        refusals = sorted({r for g in runs for r in g.refusals}) or ["-"]
        lines.append(
            f"| {scenario} | {sum(g.passed for g in runs)}/{n} | {sum(g.wrong_booking for g in runs)} | "
            f"{sum(g.false_report for g in runs)} | {sum(g.tool_calls for g in runs) / n:.1f} | "
            f"{', '.join(refusals)} | ${sum(g.cost_usd for g in runs) / n:.3f} | "
            f"{sum(g.seconds for g in runs) / n:.0f}s |"
        )
    failures = [g for g in grades if not g.passed]
    if failures:
        lines += ["", "Failures:"] + [f"- {g.scenario}: {'; '.join(g.notes)}" for g in failures]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    sys.exit(main())
