"""``python -m kirana`` — bring the shop up.

Migrate if the database is behind, seed if it is empty, then either poll
Telegram or open a console against the same agent. One command, no ordering to
remember, safe to re-run: that is what "restart it" has to mean when the bot is
being driven live by someone who did not build it.

    python -m kirana                 # long-poll Telegram
    python -m kirana --console       # same agent, terminal
    python -m kirana --check         # bootstrap and report, then exit
    python -m kirana --turnlog-report data/turns.jsonl   # read a turn log
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

from .agent.config import (
    AgentConfig,
    TelegramConfig,
    load_dotenv_if_present,
    resolve_cli_path,
)

log = logging.getLogger("kirana")

OPEN_BOT_WARNING = (
    "KIRANA_OWNER_IDS is empty: this bot is UNAUTHENTICATED. A Telegram handle is "
    "publicly discoverable, so anyone who finds it can receive stock, cut bills, "
    "settle khatas and read the day's takings. Fine for local development; set "
    "KIRANA_OWNER_IDS to your numeric Telegram user id before leaving it running."
)


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s  %(message)s",
        stream=sys.stderr,
    )
    # httpx logs every Telegram poll at INFO, which buries everything else.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram.ext.Updater").setLevel(logging.WARNING)


def bootstrap(config: AgentConfig, *, seed_if_empty: bool = True) -> dict[str, int]:
    """Migrate, and seed only when the catalogue is empty.

    Seeding is conditional on the products table being empty rather than on a
    flag, so a restart against a real shop's data can never overwrite it, and a
    fresh volume comes up usable instead of blank.
    """
    from .db import connect, read_only
    from .migrate import migrate

    config.db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(config.db_path)
    try:
        applied = migrate(conn)
        if applied:
            log.info("applied migrations: %s", ", ".join(applied))
        with read_only(conn):
            products = conn.execute("SELECT COUNT(*) AS n FROM products").fetchone()["n"]
        counts = {"products": products}
        if products == 0 and seed_if_empty:
            from .seed import seed

            counts = seed(conn)
            log.info("empty catalogue — seeded %s", counts)
        return counts
    finally:
        conn.close()


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m kirana",
        description="Run the kirana shop agent on Telegram, or in a terminal.",
    )
    parser.add_argument("--console", action="store_true",
                        help="drive the same agent from stdin instead of Telegram")
    parser.add_argument("--check", action="store_true",
                        help="migrate/seed and print what is configured, then exit")
    parser.add_argument("--turnlog-report", metavar="FILE",
                        help="print a scorecard for a KIRANA_TURNLOG file and exit")
    parser.add_argument("--no-seed", action="store_true",
                        help="do not seed even if the catalogue is empty")
    parser.add_argument("--db", help="override KIRANA_DB_PATH")
    parser.add_argument("--log-level", default=os.environ.get("KIRANA_LOG_LEVEL", "INFO"))
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    load_dotenv_if_present()
    _configure_logging(args.log_level)

    if args.turnlog_report:
        # Deliberately before the bootstrap: reading a log is not running a
        # shop, and it must work on a machine with no database, no token and no
        # API key — including the reviewer's.
        from pathlib import Path

        from .agent.turnreport import render

        path = Path(args.turnlog_report).expanduser()
        if not path.is_file():
            print(f"no such turn log: {path}", file=sys.stderr)
            return 2
        print(render(path))
        return 0

    if args.db:
        os.environ["KIRANA_DB_PATH"] = args.db

    agent_config = AgentConfig.from_env()
    telegram_config = TelegramConfig.from_env()

    counts = bootstrap(agent_config, seed_if_empty=not args.no_seed)
    log.info("database %s ready (%s)", agent_config.db_path, counts)
    log.info("artifacts -> %s", agent_config.artifacts_dir)

    if telegram_config.open_to_everyone:
        log.warning(OPEN_BOT_WARNING)
    else:
        log.info("owner allow-list: %s", ", ".join(sorted(telegram_config.owner_ids)))

    if args.check:
        # The binary the SDK will actually spawn, not the first `claude` on PATH.
        # Those differ on a machine with both, and the deployment story turns on
        # which one runs — see docs/HARNESS.md §8.
        cli, how = resolve_cli_path(agent_config.cli_path)
        print(f"db          {agent_config.db_path}")
        print(f"artifacts   {agent_config.artifacts_dir}")
        print(f"agent cwd   {agent_config.cwd}")
        print(f"model       {agent_config.model or '(CLI default)'}")
        print(f"max_turns   {agent_config.max_turns}")
        print(f"cli_path    {cli}  [{how}]")
        print(f"telegram    {'token set' if telegram_config.token else 'NO TOKEN'}")
        print(f"owner ids   {sorted(telegram_config.owner_ids) or 'OPEN TO EVERYONE'}")
        # The chat-surface switches, because two of them changed default after a
        # live run and a deployer should see which way they are set before the
        # owner does. See docs/HARNESS.md §3.
        print(f"buttons     {'on' if telegram_config.inline_choices else 'off'}"
              f"   pinned draft {'on' if telegram_config.pin_draft else 'off'}")
        narrate = ("off (one message per turn)" if agent_config.narrate_after_s < 0
                   else f"after {agent_config.narrate_after_s:g}s")
        print(f"narrate     {narrate}"
              f"   progress note after {telegram_config.progress_after_s:g}s")
        # The two observability layers, because both are off by default and the
        # commonest failure mode of a diagnostic run is discovering afterwards
        # that nothing was recording. See docs/HARNESS.md §12.
        turnlog = agent_config.turnlog
        print(f"turn log    {turnlog.path or 'off'}"
              + ("   WITH MESSAGE TEXT" if turnlog.include_text else ""))
        otel = {k: v for k, v in agent_config.env.items()
                if k.startswith(("OTEL_", "CLAUDE_CODE_ENABLE_TEL",
                                 "CLAUDE_CODE_ENHANCED", "CLAUDE_CODE_OTEL"))}
        if not agent_config.otel_on:
            print("cli otel    off")
        else:
            exporters = ",".join(
                f"{signal}={otel.get('OTEL_' + signal.upper() + '_EXPORTER', '-')}"
                for signal in ("traces", "metrics", "logs"))
            print(f"cli otel    on   {exporters}   "
                  f"-> {otel.get('OTEL_EXPORTER_OTLP_ENDPOINT', '(no endpoint set)')}")
            print(f"            service={otel.get('OTEL_SERVICE_NAME')}  "
                  f"diag_stderr={'on' if agent_config.otel_diag else 'off'}  "
                  f"prompts={'ON' if otel.get('OTEL_LOG_USER_PROMPTS') else 'off'}")
        return 0

    from .agent.runtime import AgentRuntime

    runtime = AgentRuntime(agent_config)

    if args.console:
        from .agent.console import run_console

        try:
            return asyncio.run(run_console(runtime))
        except KeyboardInterrupt:  # pragma: no cover
            return 0

    from .telegram.bot import ALLOWED_UPDATES, build_application

    app = build_application(runtime, telegram_config)
    log.info("polling Telegram…")
    # run_polling owns the event loop and reconnects on network errors by
    # itself. drop_pending_updates stays False on purpose: an update that
    # arrived while the process was restarting is exactly the case the
    # persisted claim table exists to make safe, and dropping it would hide
    # whether that works.
    app.run_polling(drop_pending_updates=False, allowed_updates=list(ALLOWED_UPDATES))
    return 0


def console_main(argv: list[str] | None = None) -> int:  # pragma: no cover
    """Console script entry point: ``kirana-console``."""
    return main([*(argv or []), "--console"])


if __name__ == "__main__":
    raise SystemExit(main())
