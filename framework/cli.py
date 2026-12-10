"""`agent run` — the entrypoint contract (issue #1).

Single invocation, single pass, exits 0 (success) / nonzero (failure). Safe to
double-run because the framework dedupes via SeenStore. No daemon, no loop:
cron/launchd owns the clock.

`agent run --workspace <dir>` is the whole interface (issue #43): the workspace
holds `config.json`, and dedupe state defaults to `<dir>/state/seen.json`.
`--config` is gone rather than deprecated. There is one caller per agent and it
is a plist line, so a deprecation shim would only hide the plist that was never
updated. Passing it exits 2 with a message that names `--workspace`.

`agent approvals --workspace <dir>` is the second entrypoint (issue #21): same
contract, its own clock, executes proposals a trusted human has replied to.
With `--listen` it is instead the one long-running entrypoint (issue #74): a
Socket Mode client acting on approval button clicks until it is killed.

`agent install-schedule` / `uninstall-schedule` (issue #10) write and remove the
launchd jobs that invoke those two; see `framework/schedule.py`.
"""
from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path

from framework.approval_buttons import ListenerError, run_listener
from framework.approvals import load_approvals_config, run_approvals
from framework.config import STATE_DIRNAME, ConfigError, load_workspace
from framework.plugins import PluginImportFailure
from framework.registry import (
    PluginImportError,
    UnknownPluginError,
    build_destination,
    build_scorer,
    build_source,
    load_plugins,
)
from framework.runlog import timestamped
from framework.runner import run
from framework.schedule import ScheduleError, install_schedule, uninstall_schedule
from framework.state import SeenStore


class _RemovedConfigOption(argparse.Action):
    """Reject `--config` with a message that says what replaced it."""

    def __call__(self, parser, namespace, values, option_string=None):
        parser.error(
            "--config was removed; pass --workspace <dir> "
            "and put the agent's config.json in that directory"
        )


def _report_failed_plugins(failures: dict[str, PluginImportFailure]) -> None:
    """Say on stderr which plugins are unavailable, before anything uses them.

    A plugin that could not be imported is tolerated (issue #39) but never
    silent: if the run later succeeds, this line is the only evidence that the
    fleet is running on an incomplete venv, and if it dies at build time the
    line sits directly above the error that names the same plugin.

    Keyed by `type:` name, so one module maps to several entries; report each
    module once.
    """
    by_module = {failure.module: failure for failure in failures.values()}
    for module in sorted(by_module):
        failure = by_module[module]
        types = ", ".join(failure.types)
        print(
            f"agent: warning: plugin module {module!r} unavailable "
            f"(types: {types}): {failure.error}",
            file=sys.stderr,
        )


# The exceptions `main()` turns into a one-line message and its own exit code.
# `_cmd_run` lets these through untouched: they mean no run happened, so there
# is no run log for them to belong to.
_MAIN_FORMATS = (ConfigError, ListenerError, UnknownPluginError, PluginImportError)


def _cmd_run(args: argparse.Namespace) -> int:
    """Timestamp the whole run's output, then run (issue #139).

    The wrapper goes around everything, not just `run()`, because a plugin that
    failed to import is a fact about this run and lands in the same log as the
    summary line.

    A traceback needs printing from in here rather than being left to the
    interpreter. The interpreter prints it only once the exception has left this
    function, which is after the wrapper put the real streams back, so an
    escaping exception would write the one part of a failed run that explains it
    as the only untimed lines in the file. Printing it inside and exiting with
    `SystemExit` keeps it timestamped and stops the interpreter printing it a
    second time.

    `Exception`, not `BaseException`: a `KeyboardInterrupt` or a `SystemExit`
    says the run was ended on purpose, and reporting that as a failed run with
    a traceback and exit 1 would lose the interrupt's own exit status and could
    have a scheduler retry something a person had just stopped. Those two keep
    their normal semantics, and the timestamped-traceback guarantee is for the
    unexpected failures it was written for.
    """
    with timestamped():
        try:
            retval = _run_workspace(args)
        except _MAIN_FORMATS:
            raise
        except Exception:
            traceback.print_exc()
            raise SystemExit(1)
    return retval


def _run_workspace(args: argparse.Namespace) -> int:
    cfg = load_workspace(args.workspace)

    _report_failed_plugins(load_plugins())
    # A source that keeps its own state (github-releases' fetch window) keeps
    # it beside the dedupe state, so configs need not name the directory. The
    # registry hands a factory only its own block, hence the injection.
    cfg.source.setdefault("state_dir", str(cfg.workspace / STATE_DIRNAME))
    source = build_source(cfg.source)
    # The registry hands a factory only its own block (docs/PLUGIN-CONTRACT.md),
    # so run-level paths are injected here: the approval destination keeps its
    # proposals store in the workspace, and anything built on `framework.llm`
    # needs the workspace (parked-vendor state) and the workspaces root (the
    # shared `_shared/llm.json` waterfall).
    for block in (cfg.scorer, cfg.destination):
        block["_workspace"] = str(cfg.workspace)
        block["_root"] = str(cfg.root)
    scorer = build_scorer(cfg.scorer)
    destination = build_destination(cfg.destination)

    state_path = Path(args.state) if args.state else cfg.default_state_path
    seen = SeenStore(state_path, cfg.reraise_after_hours)

    retval = run(source, scorer, destination, seen, cfg.agent)
    return retval


def _cmd_approvals(args: argparse.Namespace) -> int:
    cfg = load_approvals_config(args.workspace)
    _report_failed_plugins(load_plugins())
    if args.listen:
        retval = run_listener(cfg)
        return retval
    retval = run_approvals(cfg)
    return retval


def _cmd_install_schedule(args: argparse.Namespace) -> int:
    retval = install_schedule(args.workspace, args.label, args.venv, args.force, args.dry_run)
    return retval


def _cmd_uninstall_schedule(args: argparse.Namespace) -> int:
    retval = uninstall_schedule(args.workspace, args.label, args.force)
    return retval


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent", description="Run a single-purpose signal agent.")
    sub = parser.add_subparsers(dest="command", required=True)

    run_parser = sub.add_parser("run", help="Run one pass of an agent and exit.")
    run_parser.add_argument(
        "--workspace",
        required=True,
        help="The agent's workspace directory; <dir>/config.json is loaded.",
    )
    run_parser.add_argument("--config", action=_RemovedConfigOption, help=argparse.SUPPRESS)
    run_parser.add_argument(
        "--state",
        default=None,
        help="Path to the dedupe state file (default: <workspace>/state/seen.json).",
    )
    run_parser.set_defaults(func=_cmd_run)

    approvals_parser = sub.add_parser(
        "approvals",
        help="Execute proposals a trusted user has replied 'do <id>' to, and exit.",
    )
    approvals_parser.add_argument(
        "--workspace",
        required=True,
        help="The agent's workspace directory; <dir>/config.json and <dir>/state/proposals.json.",
    )
    approvals_parser.add_argument(
        "--listen",
        action="store_true",
        help=(
            "Hold a Socket Mode connection and act on approval button clicks until killed "
            "(long-running; needs approvals.app_token_env). Without it, one polling pass."
        ),
    )
    approvals_parser.set_defaults(func=_cmd_approvals)

    install_parser = sub.add_parser(
        "install-schedule",
        help="Write and load the workspace's launchd plist(s) (macOS).",
    )
    install_parser.add_argument(
        "--workspace",
        required=True,
        help="The agent's workspace directory; its config.json supplies 'agent' and 'schedule'.",
    )
    install_parser.add_argument(
        "--label",
        default=None,
        help=(
            "launchd label (default: com.agents.<agent>); the approvals job is "
            "<label>.approvals and the button listener <label>.approvals.listen."
        ),
    )
    install_parser.add_argument(
        "--venv",
        default=None,
        help="Venv whose bin/agent the job runs (default: the venv running this command).",
    )
    install_parser.add_argument(
        "--force",
        action="store_true",
        help="Replace a job at the label that this workspace's install-schedule did not write.",
    )
    install_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the plist(s) and do nothing else.",
    )
    install_parser.set_defaults(func=_cmd_install_schedule)

    uninstall_parser = sub.add_parser(
        "uninstall-schedule",
        help="Unload and delete the workspace's launchd plist(s) (macOS).",
    )
    uninstall_parser.add_argument(
        "--workspace",
        required=True,
        help="The agent's workspace directory; config.json is read only for the default label.",
    )
    uninstall_parser.add_argument(
        "--label",
        default=None,
        help="launchd label the install used (default: com.agents.<agent>).",
    )
    uninstall_parser.add_argument(
        "--force",
        action="store_true",
        help="Remove a job at the label that this workspace's install-schedule did not write.",
    )
    uninstall_parser.set_defaults(func=_cmd_uninstall_schedule)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        retval = args.func(args)
    except _MAIN_FORMATS as exc:
        print(f"agent: {exc}", file=sys.stderr)
        return 2
    except ScheduleError as exc:
        print(f"agent: {exc}", file=sys.stderr)
        retval = 1
    return retval


if __name__ == "__main__":
    sys.exit(main())
