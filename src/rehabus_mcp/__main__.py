"""Run the server.

Local agent (Claude Code, Claude Desktop):  rehabus-mcp --user wang-family
Networked, bearer tokens per user:          rehabus-mcp --transport http --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys

from .observe import AuditLog
from .server import create_server
from .world import StateFile, build_service, load_data


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="rehabus-mcp", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--public-url", default=os.environ.get("REHABUS_MCP_PUBLIC_URL"),
                        help="the /mcp URL clients reach; default http://HOST:PORT/mcp")
    parser.add_argument("--data", default=os.environ.get("REHABUS_MCP_DATA"),
                        help="JSON with passengers, users and the booking line; default: the built-in demo")
    parser.add_argument("--user", default=os.environ.get("REHABUS_MCP_USER"),
                        help="stdio: the user every call acts as")
    parser.add_argument("--state", default=os.environ.get("REHABUS_MCP_STATE"),
                        help="JSON file that keeps bookings across restarts")
    parser.add_argument("--audit-log", default=os.environ.get("REHABUS_MCP_AUDIT_LOG"),
                        help="JSON-lines audit log file, or - for stderr")
    args = parser.parse_args(argv)

    secret = os.environ.get("REHABUS_MCP_SECRET")
    if not secret:
        # Fine for one process; replicas sharing drafts need the same secret.
        secret = secrets.token_hex(32)
    state = StateFile(args.state) if args.state else None
    service = build_service(load_data(args.data), secret=secret.encode(),
                            on_change=state.save if state else None)
    if state is not None:
        service.restore(state.load())
    audit = AuditLog(args.audit_log)

    if args.transport == "stdio":
        if not args.user:
            parser.error("--user (or REHABUS_MCP_USER) is required with the stdio transport")
        service.principal(args.user)
        create_server(service, default_user=args.user, audit=audit).run("stdio")
        return

    url = args.public_url or f"http://{args.host}:{args.port}/mcp"
    print(f"rehabus-mcp listening on {url}", file=sys.stderr)
    create_server(service, audit=audit, http_auth_url=url).run("streamable-http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
