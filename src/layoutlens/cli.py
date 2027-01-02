#!/usr/bin/env python3
"""LayoutLens CLI - Simple and powerful."""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import yaml
from playwright.async_api import Error as PlaywrightError

from .api.core import AnalysisResult, BatchResult, LayoutLens
from .exceptions import LayoutLensError
from .regression.capture import capture_state
from .sarif import diff_to_sarif, scenario_to_sarif, to_sarif
from .scenarios import Scenario

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from .regression.models import DiffReport

_BROWSER_KEYS = (
    "browser",
    "color_scheme",
    "reduced_motion",
    "locale",
    "timezone_id",
    "device_scale_factor",
)


def _browser_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--browser", choices=["chromium", "firefox", "webkit"], default="chromium"
    )
    parser.add_argument(
        "--color-scheme", choices=["light", "dark", "no-preference"], default="light"
    )
    parser.add_argument(
        "--reduced-motion", choices=["reduce", "no-preference"], default="reduce"
    )
    parser.add_argument("--locale", default="en-US")
    parser.add_argument("--timezone-id", default="UTC")
    parser.add_argument("--device-scale-factor", type=float)


def _browser_kwargs(args: argparse.Namespace) -> dict:
    return {name: getattr(args, name) for name in _BROWSER_KEYS}


async def _collect(
    work: Awaitable[list[AnalysisResult]],
) -> list[AnalysisResult] | None:
    try:
        return await work
    except LayoutLensError as e:
        print(f"Error: {e}", file=sys.stderr)
    except Exception as e:
        print(f"Unexpected error: {e}", file=sys.stderr)
    return None


def _print_check_results(
    results: list[AnalysisResult],
    output: str,
    label: str,
    confidence_label: str,
    *,
    hide_unestimated_confidence: bool = False,
) -> None:
    if output == "sarif":
        print(json.dumps(to_sarif(results), indent=2))
    elif output == "json":
        for result in results:
            print(result.to_json())
    else:
        print()
        for result in results:
            print(f"📍 {result.source}")
            print(f"{label}: {result.answer}")
            unestimated = result.metadata.get("confidence_kind") == "not_estimated"
            if not (hide_unestimated_confidence and unestimated):
                print(f"📊 {confidence_label}: {result.confidence:.0%}")
            if result.reasoning:
                print(f"💭 {result.reasoning}")
            print()


async def _run_a11y(sources, args) -> int:
    """Run accessibility checks for each source and print results.

    In ``axe`` mode this works with no API key configured, since the check is
    fully deterministic.
    """
    try:
        lens = LayoutLens(
            **_browser_kwargs(args),
            api_key=args.api_key or os.getenv("OPENAI_API_KEY"),
            model=args.model,
        )
    except Exception as e:
        print(f"Error initializing LayoutLens: {e}", file=sys.stderr)
        return 1

    async def check_all() -> list[AnalysisResult]:
        return [
            await lens.check_accessibility(
                source, viewport=args.viewport, mode=args.a11y
            )
            for source in sources
        ]

    results = await _collect(check_all())
    if results is None:
        return 1
    _print_check_results(
        results, args.output, f"♿ Accessibility ({args.a11y})", "Confidence"
    )
    return 0


async def _run_layout(sources, args) -> int:
    """Run deterministic/hybrid layout checks for each source and print results.

    In ``deterministic`` mode this works with no API key configured.
    """

    async def check_all() -> list[AnalysisResult]:
        lens = LayoutLens(
            **_browser_kwargs(args),
            api_key=args.api_key or os.getenv("OPENAI_API_KEY"),
            model=args.model,
        )
        return [
            await lens.check_layout(
                source, viewport=args.viewport, mode=args.layout, policy=args.fail_on
            )
            for source in sources
        ]

    results = await _collect(check_all())
    if results is None:
        return 1
    _print_check_results(
        results,
        args.output,
        f"📐 Layout ({args.layout})",
        "Model confidence",
        hide_unestimated_confidence=True,
    )

    if any(r.metadata.get("gate_status") == "incomplete" for r in results):
        return 2
    return int(any(r.metadata.get("gate_status") == "fail" for r in results))


def _print_diff(report: DiffReport, output: str) -> int:
    if output == "sarif":
        print(json.dumps(diff_to_sarif(report), indent=2))
    elif output == "json":
        print(report.to_json())
    else:
        print(report.summary())
        for delta in report.deltas:
            if delta.defect_class:
                print(
                    f"{delta.status}: {delta.defect_class} at {delta.element}: {delta.measured_delta}"
                )
        for reason in report.incomplete_reasons:
            print(f"incomplete: {reason}")
    return {"pass": 0, "fail": 1, "incomplete": 2}[report.gate_status]


async def _regression_main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="layoutlens " + arguments[0])
    _browser_options(parser)
    parser.add_argument("sources", nargs="+")
    parser.add_argument("--base-url")
    parser.add_argument("--timeout", type=int, default=30000)
    parser.add_argument("--width", type=int)
    parser.add_argument("--height", type=int)
    parser.add_argument("--viewport", default="desktop")
    parser.add_argument("--output", default="json", choices=["json", "text", "sarif"])
    parser.add_argument(
        "--save",
        help="New artifact directory; existing baselines are never overwritten",
    )
    parser.add_argument("--revision")
    parser.add_argument("--wait-for-selector")
    parser.add_argument("--repository")
    parser.add_argument(
        "--fail-on", choices=["qualified", "findings", "nothing"], default="qualified"
    )
    parser.add_argument("--tolerance-px", type=float, default=1)
    parser.add_argument("--explain", action="store_true")
    parser.add_argument("--intent")
    args = parser.parse_args(arguments[1:])
    if (args.width is None) != (args.height is None):
        parser.error("--width and --height must be supplied together")
    viewport = (args.width, args.height) if args.width is not None else args.viewport
    try:
        if arguments[0] == "scenario":
            if len(args.sources) != 1:
                parser.error("scenario requires one JSON definition")
            report = await Scenario.load(args.sources[0], base_url=args.base_url).run(
                viewport=viewport,
                timeout=args.timeout,
                policy=args.fail_on,
                **_browser_kwargs(args),
            )
            if args.save:
                report.save(args.save)
            if args.output == "sarif":
                print(json.dumps(scenario_to_sarif(report), indent=2))
            elif args.output == "text":
                print(f"Scenario: {report.gate_status}")
                for step in report.steps:
                    print(
                        f"{step.index}: {step.action}: {step.status}"
                        + (f" - {step.error}" if step.error else "")
                    )
                for reason in report.incomplete_reasons:
                    print(f"incomplete: {reason}")
            else:
                print(report.to_json())
            return {"pass": 0, "fail": 1, "incomplete": 2}[report.gate_status]
        if arguments[0] == "capture":
            if len(args.sources) != 1 or not args.save:
                parser.error("capture requires one source and --save DIRECTORY")
            state = await capture_state(
                args.sources[0],
                viewport=viewport,
                timeout=args.timeout,
                **_browser_kwargs(args),
                revision=args.revision,
                wait_for_selector=args.wait_for_selector,
            )
            manifest = state.save(args.save)
            print(
                json.dumps(
                    {
                        "artifact": str(manifest),
                        "stable": state.stable,
                        "coverage_gaps": state.coverage_gaps,
                    }
                )
            )
            return 2 if state.coverage_gaps or not state.stable else 0
        if len(args.sources) != 2:
            parser.error("diff requires baseline and candidate")
        report = await LayoutLens(**_browser_kwargs(args)).compare(
            args.sources[0],
            args.sources[1],
            viewport=viewport,
            policy=args.fail_on,
            tolerance_px=args.tolerance_px,
            repository=args.repository,
            explain=args.explain,
            intent=args.intent,
        )
        return _print_diff(report, args.output)
    except (LayoutLensError, ValueError, OSError, PlaywrightError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2


async def _run_suite(args) -> int:
    """Load a YAML/JSON test suite, run it, and print per-case results."""
    from .api.test_suite import UITestSuite

    try:
        suite = UITestSuite.load(Path(args.suite))
    except (OSError, KeyError, ValueError, yaml.YAMLError, LayoutLensError) as e:
        # ValueError covers json.JSONDecodeError; yaml.YAMLError covers
        # malformed YAML — a bad suite file gets a message, not a traceback.
        print(f"Error loading suite {args.suite}: {e}", file=sys.stderr)
        return 1

    try:
        lens = LayoutLens(
            **_browser_kwargs(args),
            api_key=args.api_key or os.getenv("OPENAI_API_KEY"),
            model=args.model,
        )
        results = await lens.run_test_suite(suite)
    except LayoutLensError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1

    if args.output == "json":
        for r in results:
            print(r.to_json())
    else:
        print()
        for r in results:
            status = "✅" if r.failed_tests == 0 else "❌"
            print(
                f"{status} {r.test_case_name}: {r.passed_tests}/{r.total_tests} passed"
            )
        print()

    return 0 if all(r.failed_tests == 0 for r in results) else 1


async def main():
    """Main CLI entry point."""
    if len(sys.argv) > 1 and sys.argv[1] in {"capture", "diff", "scenario"}:
        return await _regression_main(sys.argv[1:])
    parser = argparse.ArgumentParser(
        prog="layoutlens",
        description="AI-powered UI testing and analysis",
        epilog="""
Examples:
  layoutlens https://example.com "Is it accessible?"
  layoutlens page1.html page2.html --compare
  layoutlens screenshot.png "What issues do you see?"
  layoutlens *.html "Is the design consistent?" --viewport mobile
        """,
    )

    _browser_options(parser)

    # Main arguments
    parser.add_argument(
        "sources", nargs="*", help="URLs, HTML files, or screenshots to analyze"
    )
    parser.add_argument("--query", "-q", help="Question to ask about the UI")
    parser.add_argument(
        "--fail-on", choices=["qualified", "findings", "nothing"], default="qualified"
    )
    parser.add_argument(
        "--compare",
        "-c",
        action="store_true",
        help="Compare sources instead of analyzing separately",
    )

    # Options
    parser.add_argument(
        "--viewport",
        "-v",
        default="desktop",
        choices=["desktop", "mobile", "tablet"],
        help="Viewport size (default: desktop)",
    )
    parser.add_argument(
        "--output",
        "-o",
        default="text",
        choices=["text", "json", "sarif"],
        help="Output format (default: text). 'sarif' emits a SARIF 2.1.0 log "
        "for GitHub Code Scanning and requires --a11y or --layout.",
    )
    parser.add_argument("--api-key", help="API key (or set OPENAI_API_KEY env)")
    parser.add_argument("--model", "-m", default="gpt-4o-mini", help="AI model to use")
    parser.add_argument(
        "--a11y",
        choices=["hybrid", "axe", "llm"],
        default=None,
        help="Run a WCAG accessibility check instead of a generic query. "
        "'axe' is deterministic and needs no API key; 'hybrid' also runs LLM vision; 'llm' is vision-only.",
    )
    parser.add_argument(
        "--layout",
        choices=["hybrid", "deterministic", "llm"],
        default=None,
        help="Run the deterministic layout/geometry scan instead of a generic "
        "query. 'deterministic' needs no API key; 'hybrid' also runs LLM "
        "vision; 'llm' is vision-only.",
    )
    parser.add_argument(
        "--suite",
        help="Run a YAML/JSON test suite file instead of ad-hoc sources. "
        "Exit code is 1 if any case fails.",
    )

    args = parser.parse_args()

    # Suite mode: sources/query/compare/a11y/layout/sarif do not apply.
    if args.suite:
        if args.sources or args.query or args.compare or args.a11y or args.layout:
            print(
                "Error: --suite runs a self-contained test suite and cannot be "
                "combined with sources, --query, --compare, --a11y, or --layout",
                file=sys.stderr,
            )
            return 1
        if args.output == "sarif":
            print(
                "Error: --output sarif is not supported for suite runs "
                "(use --output json)",
                file=sys.stderr,
            )
            return 1
        return await _run_suite(args)

    # Handle no arguments
    if not args.sources:
        parser.print_help()
        return 0

    # Extract query from sources if mixed
    sources = []
    query = args.query

    for item in args.sources:
        # If it's a URL or file, it's a source
        if item.startswith(("http://", "https://")) or Path(item).exists():
            sources.append(item)
        # Otherwise treat as query (if no explicit query given)
        elif not query:
            query = item
        else:
            sources.append(item)

    if not sources:
        print("Error: No valid sources provided", file=sys.stderr)
        return 1

    # SARIF output only makes sense for deterministic finding streams.
    if args.output == "sarif" and not (args.a11y or args.layout or args.compare):
        print(
            "Error: --output sarif requires --a11y or --layout (LLM verdicts "
            "carry no rule ids or locations)",
            file=sys.stderr,
        )
        return 1

    if args.a11y and args.layout:
        print(
            "Error: --a11y and --layout are separate check modes; run them "
            "as two invocations",
            file=sys.stderr,
        )
        return 1

    # Accessibility/layout modes: run built-in checks instead of a generic query.
    for flag, name in ((args.a11y, "--a11y"), (args.layout, "--layout")):
        if flag and query:
            print(
                f"Error: --query cannot be combined with {name} (built-in checks own the query)",
                file=sys.stderr,
            )
            return 1
        if flag and args.compare:
            print(
                f"Error: --compare cannot be combined with {name} (checks run per source, not comparatively)",
                file=sys.stderr,
            )
            return 1
    if args.a11y:
        return await _run_a11y(sources, args)
    if args.layout:
        return await _run_layout(sources, args)

    # Default query
    if not query:
        query = "Analyze this UI for accessibility, usability, and design quality."

    # Initialize LayoutLens
    try:
        lens = LayoutLens(
            **_browser_kwargs(args),
            api_key=args.api_key or os.getenv("OPENAI_API_KEY"),
            model=args.model,
        )
    except Exception as e:
        print(f"Error initializing LayoutLens: {e}", file=sys.stderr)
        return 1

    # Execute analysis
    try:
        if args.compare:
            if len(sources) != 2:
                print("Error: comparison requires exactly two sources", file=sys.stderr)
                return 2
            report = await lens.compare(
                sources[0], sources[1], viewport=args.viewport, policy=args.fail_on
            )
            return _print_diff(report, args.output)
        # Regular analysis (smart method handles single/multiple)
        source = sources[0] if len(sources) == 1 else sources
        result = await lens.analyze(source=source, query=query, viewport=args.viewport)

        # Output results
        if args.output == "json":
            print(result.to_json())
        else:
            # Human-readable output
            print()
            if isinstance(result, BatchResult):
                for r in result.results:
                    print(f"📍 {r.source}")
                    print(f"❓ {r.query}")
                    print(f"✅ {r.answer}")
                    print(f"📊 Confidence: {r.confidence:.0%}\n")
            else:
                print(f"📍 {result.source}")
                print(f"❓ {query}")
                print(f"✅ {result.answer}")
                print(f"📊 Confidence: {result.confidence:.0%}")
                if result.reasoning and len(result.reasoning) < 200:
                    print(f"💭 {result.reasoning}")
            print()

        return 0

    except LayoutLensError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nCancelled", file=sys.stderr)
        return 130
    except Exception as e:
        print(f"Unexpected error: {e}", file=sys.stderr)
        return 1


def cli():
    """Entry point for the CLI."""
    sys.exit(asyncio.run(main()))


if __name__ == "__main__":
    cli()
