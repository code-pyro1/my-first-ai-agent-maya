"""Local command-line interface.

Commands are intentionally boring and safe to re-run. Nothing here deletes
user data except ``reset-demo`` (implemented with the full data model in a
later slice) and nothing here prints a secret.
"""

from __future__ import annotations

import argparse
import getpass
import os
import secrets
import socket
import sqlite3
import stat
import sys
import uuid

from . import clock
from .auth import ADMIN_PASSWORD_MIN, hash_password, validate_password_strength
from .bootstrap import bootstrap, ollama_status, storage_status
from .config import ConfigError, Settings, ensure_data_dir, load_secret
from .database import connect, current_version, transaction
from .migrations import SCHEMA_VERSION
from .services.enquiries import purge_expired


def _settings() -> Settings:
    return Settings.from_env()


def _ask_password(prompt: str = "Password: ") -> str:
    first = getpass.getpass(prompt)
    second = getpass.getpass("Repeat password: ")
    if first != second:
        raise SystemExit("Passwords did not match. Nothing was changed.")
    try:
        validate_password_strength(first)
    except ValueError as exc:
        raise SystemExit(str(exc))
    return first


def _admin_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) AS n FROM administrators").fetchone()["n"])


def cmd_bootstrap(args: argparse.Namespace) -> int:
    settings = _settings()
    report = bootstrap(settings)
    print("StudioGuide bootstrap complete.")
    print(f"  data directory : {report.data_dir}")
    print(f"  schema version : {report.schema_version}")
    print(f"  secret created : {'yes' if report.secret_created else 'already present'}")
    print(f"  app_state      : {'created' if report.state_created else 'already present'}")
    print("Next: python -m app.cli create-admin")
    return 0


def cmd_create_admin(args: argparse.Namespace) -> int:
    settings = _settings()
    if not settings.database_path.exists():
        raise SystemExit("Database missing. Run: python -m app.cli bootstrap")
    conn = connect(settings)
    try:
        if _admin_count(conn) > 0:
            raise SystemExit(
                "An administrator already exists. Use reset-admin-password, or reset-demo for a fresh demo."
            )
        username = args.username or input(f"Administrator username [{args.default_username}]: ").strip()
        username = username or args.default_username
        if not 1 <= len(username) <= 64:
            raise SystemExit("Username must be between 1 and 64 characters.")
        print(f"Choose a password of at least {ADMIN_PASSWORD_MIN} characters.")
        password = _ask_password()
        with transaction(conn):
            conn.execute(
                """
                INSERT INTO administrators (id, username, password_hash, created_at, credentials_version)
                VALUES (?, ?, ?, ?, 1)
                """,
                (str(uuid.uuid4()), username, hash_password(password), clock.iso_now()),
            )
    finally:
        conn.close()
    print(f"Administrator {username!r} created. Sign in at /admin/login")
    return 0


def cmd_reset_admin_password(args: argparse.Namespace) -> int:
    settings = _settings()
    conn = connect(settings)
    try:
        if _admin_count(conn) != 1:
            raise SystemExit("Expected exactly one administrator. Run bootstrap or check the database.")
        row = conn.execute("SELECT id, username FROM administrators").fetchone()
        print(f"Resetting password for {row['username']!r}.")
        password = _ask_password("New password: ")
        with transaction(conn):
            conn.execute(
                """
                UPDATE administrators
                SET password_hash = ?, credentials_version = credentials_version + 1
                WHERE id = ?
                """,
                (hash_password(password), row["id"]),
            )
            conn.execute("DELETE FROM admin_sessions WHERE administrator_id = ?", (row["id"],))
    finally:
        conn.close()
    print("Password changed and all administrator sessions revoked.")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    settings = _settings()
    problems: list[str] = []
    print("StudioGuide readiness check")
    print(f"  mode         : {settings.mode}")
    print(f"  origin       : {settings.origin}")
    print(f"  data dir     : {settings.data_dir}")

    if not settings.data_dir.exists():
        problems.append("data directory missing: run bootstrap")
    else:
        print(f"  permissions  : {oct(stat.S_IMODE(settings.data_dir.stat().st_mode))}")

    if settings.secret_path.exists():
        try:
            load_secret(settings)
            print("  secret       : present")
        except ConfigError as exc:
            problems.append(str(exc))
    else:
        problems.append("application secret missing: run bootstrap")

    storage = storage_status(settings)
    print(f"  storage      : {'writable' if storage['writable'] else 'NOT WRITABLE'}")
    print(f"  database     : {storage['database']}")
    if not storage["writable"]:
        problems.append("data directory is not writable")

    if settings.database_path.exists():
        conn = connect(settings)
        try:
            version = current_version(conn)
            if version != SCHEMA_VERSION:
                problems.append(f"schema version {version} does not match {SCHEMA_VERSION}")
            if _admin_count(conn) != 1:
                problems.append("exactly one administrator should exist: run create-admin")
        finally:
            conn.close()

    models = ollama_status(settings)
    print(f"  ollama       : {models['detail']}")
    if not models["reachable"]:
        print("                 (AI features are out of scope for this slice; enquiry path is unaffected)")
    if models["reachable"]:
        print(f"  {settings.generation_model}   : {'present' if models['generation_present'] else 'missing'}")
        print(f"  {settings.embedding_model} : {'present' if models['embedding_present'] else 'missing'}")

    if problems:
        print("\nBlocking problems:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print("\nCore readiness: OK (documents and chat are not part of this slice).")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    settings = _settings()
    if not settings.host in {"127.0.0.1", "localhost", "::1"}:
        raise SystemExit("Refusing to bind a non-loopback host in this release.")

    if settings.maintenance_lock_path.exists():
        raise SystemExit(
            f"Maintenance lock present at {settings.maintenance_lock_path}. "
            "Finish or remove the maintenance command before starting the server."
        )

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        # SO_REUSEADDR: a just-stopped server can leave the port in TIME_WAIT
        # for ~a minute; without this the probe wrongly reports "in use"
        # even though nothing is listening (uvicorn sets reuse itself).
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind((settings.host, settings.port))
    except OSError as exc:
        raise SystemExit(
            f"Port {settings.port} is already in use ({exc.strerror}). "
            "Stop the other process or set APP_PORT."
        )
    finally:
        probe.close()

    try:
        from .main import create_app
    except ConfigError as exc:
        raise SystemExit(str(exc))

    print(f"StudioGuide starting at {settings.origin} (single worker, loopback only)")
    try:
        uvicorn.run(create_app(settings), host=settings.host, port=settings.port, workers=1, log_level="info")
    except KeyboardInterrupt:  # pragma: no cover
        pass
    return 0


def cmd_purge_expired(args: argparse.Namespace) -> int:
    settings = _settings()
    conn = connect(settings)
    try:
        counts = purge_expired(conn)
    finally:
        conn.close()
    print(
        "Purged expired data: "
        f"{counts['enquiries']} enquiries, {counts['submissions']} submission records, "
        f"{counts['visitor_sessions']} visitor sessions, {counts['admin_sessions']} admin sessions."
    )
    return 0


def _not_in_this_slice(name: str, slice_name: str) -> int:
    print(f"{name} is not available in this build slice. It arrives with {slice_name}.")
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="StudioGuide local operations")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("bootstrap", help="create data dir, secret, schema and app_state").set_defaults(func=cmd_bootstrap)

    create = sub.add_parser("create-admin", help="create the single administrator")
    create.add_argument("--username", help="administrator username")
    create.set_defaults(func=cmd_create_admin, default_username="admin")

    reset = sub.add_parser("reset-admin-password", help="change the password and revoke sessions")
    reset.set_defaults(func=cmd_reset_admin_password)

    sub.add_parser("check", help="report readiness").set_defaults(func=cmd_check)
    sub.add_parser("serve", help="start the loopback web server").set_defaults(func=cmd_serve)
    sub.add_parser("purge-expired", help="remove expired enquiries and sessions").set_defaults(
        func=cmd_purge_expired
    )

    reindex = sub.add_parser("reindex", help="rebuild embeddings (later slice)")
    reindex.set_defaults(func=lambda a: _not_in_this_slice("reindex", "slice B5"))

    reset_demo = sub.add_parser("reset-demo", help="reset application-owned demo data (later slice)")
    reset_demo.set_defaults(func=lambda a: _not_in_this_slice("reset-demo", "slice B5"))

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1
    except sqlite3.Error as exc:
        print(f"Storage error: {exc.__class__.__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
