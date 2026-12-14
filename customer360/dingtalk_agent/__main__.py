from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess

from .codex_runner import CodexRunner
from .config import AgentSettings
from .state import configured_event_state
from .stream_worker import run_stream_worker


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Customer360 DingTalk Codex worker")
    parser.add_argument(
        "command", choices=("stream", "health"), help="Run or validate the worker"
    )
    arguments = parser.parse_args(argv)
    logging.basicConfig(
        level=os.environ.get("CUSTOMER360_AGENT_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    settings = AgentSettings.from_env()
    runner = CodexRunner(
        runtime_dir=settings.runtime_dir,
        model=settings.model,
        operations_chat_model=settings.operations_chat_model,
        operations_chat_principal_ids=settings.operations_chat_principal_ids,
        reasoning_effort=settings.reasoning_effort,
        sandbox="workspace-write",
    )
    if arguments.command == "health":
        completed = subprocess.run(
            [*settings.codex_command, "--version"],
            text=True,
            capture_output=True,
            check=False,
            timeout=30,
        )
        if completed.returncode != 0:
            raise RuntimeError("Codex CLI is not available.")
        print(json.dumps({"status": "ok", "codex": completed.stdout.strip()}))
        return 0
    run_stream_worker(
        settings=settings,
        state=configured_event_state(settings.state_path),
        runner=runner,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
