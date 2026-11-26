#!/usr/bin/env python3
"""Small SQLite-backed short-link server for the Linkdrop frontend."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import string
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, unquote


ROOT = Path(__file__).resolve().parent
DATABASE_PATH = Path(os.environ.get("LINKDROP_DATABASE", ROOT / "linkdrop.sqlite3"))
HOST = os.environ.get("LINKDROP_HOST", "127.0.0.1")
PORT = int(os.environ.get("LINKDROP_PORT", "8000"))
MAX_BODY_SIZE = 16_384
CODE_PATTERN = re.compile(r"LD-[A-F0-9]{12}\Z")
SLUG_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
EXTENSION_PATTERN = re.compile(r"[a-z0-9]{1,10}\Z")
HOSTNAME_PATTERN = re.compile(
    r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z"
)


class RequestError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def configured_public_url() -> str | None:
    value = os.environ.get("LINKDROP_PUBLIC_URL", "").strip()
    if not value:
        return None

    try:
        parsed = urlsplit(value)
    except ValueError as error:
        raise RuntimeError("LINKDROP_PUBLIC_URL is not a valid URL origin.") from error
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeError(
            "LINKDROP_PUBLIC_URL must be an origin such as https://links.example.com"
        )
    return f"{parsed.scheme}://{parsed.netloc}"


PUBLIC_URL = configured_public_url()


def connect_database() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    return connection


def initialize_database() -> None:
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect_database() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS links (
                code TEXT PRIMARY KEY,
                edit_token_hash TEXT NOT NULL,
                destination TEXT NOT NULL,
                domain TEXT NOT NULL,
                slug TEXT NOT NULL,
                extension TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE (domain, slug, extension)
            )
            """
        )


def normalize_domain(value: object, fallback: str) -> str:
    if not isinstance(value, str):
        raise RequestError(400, "Domain must be text.")
    value = value.strip()
    if not value:
        return fallback

    candidate = value if "://" in value else f"https://{value}"
    try:
        parsed = urlsplit(candidate)
    except ValueError as error:
        raise RequestError(400, "Enter a valid domain.") from error
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise RequestError(400, "Enter a domain only, such as links.example.com.")

    hostname = parsed.hostname.lower()
    try:
        hostname = hostname.encode("idna").decode("ascii")
        port = parsed.port
    except (UnicodeError, ValueError) as error:
        raise RequestError(400, "Enter a valid domain.") from error

    local_hosts = {"localhost", "127.0.0.1", "::1"}
    if port is not None and hostname not in local_hosts:
        raise RequestError(400, "Custom domains must not include a port.")
    if not HOSTNAME_PATTERN.fullmatch(hostname) and hostname not in local_hosts:
        raise RequestError(400, "Enter a valid domain.")

    if port is not None:
        if ":" in hostname:
            return f"[{hostname}]:{port}"
        return f"{hostname}:{port}"
    return hostname


def request_host(handler: BaseHTTPRequestHandler) -> str:
    host_header = handler.headers.get("Host", "").strip()
    if not host_header:
        raise RequestError(400, "A valid Host header is required.")
    return normalize_domain(host_header, "")


def link_origin(domain: str) -> str:
    if PUBLIC_URL:
        configured = urlsplit(PUBLIC_URL)
        configured_host = configured.netloc.lower()
        if domain.lower() == configured_host:
            return PUBLIC_URL

    is_local = domain.startswith(("localhost", "127.0.0.1", "[::1]", "::1"))
    return f"{'http' if is_local else 'https'}://{domain}"


def validate_destination(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RequestError(400, "Enter a destination URL.")
    raw = value.strip()
    candidate = raw if re.match(r"^[a-zA-Z][a-zA-Z\d+.-]*:", raw) else f"https://{raw}"
    try:
        parsed = urlsplit(candidate)
    except ValueError as error:
        raise RequestError(400, "Destination must be a valid HTTP or HTTPS URL.") from error
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise RequestError(400, "Destination must be a valid HTTP or HTTPS URL.")
    try:
        parsed.port
    except ValueError as error:
        raise RequestError(400, "Destination URL contains an invalid port.") from error
    return candidate


def validate_slug(value: object) -> str:
    if not isinstance(value, str):
        raise RequestError(400, "Custom link must be text.")
    slug = value.strip().lower()
    if not SLUG_PATTERN.fullmatch(slug):
        raise RequestError(400, "Use lowercase letters, numbers, and single hyphens.")
    if len(slug) > 48:
        raise RequestError(400, "Custom link must be 48 characters or fewer.")
    return slug


def validate_extension(value: object) -> str:
    if not isinstance(value, str):
        raise RequestError(400, "File extension must be text.")
    extension = value.strip().removeprefix(".").lower()
    if extension and not EXTENSION_PATTERN.fullmatch(extension):
        raise RequestError(400, "Use 1–10 letters or numbers for the file extension.")
    return extension


def validate_json_body(handler: BaseHTTPRequestHandler) -> dict[str, object]:
    try:
        content_length = int(handler.headers.get("Content-Length", "0"))
    except ValueError as error:
        raise RequestError(400, "Invalid content length.") from error
    if content_length < 0 or content_length > MAX_BODY_SIZE:
        raise RequestError(413, "Request body is too large.")
    try:
        body = json.loads(handler.rfile.read(content_length))
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise RequestError(400, "Request body must be valid JSON.") from error
    if not isinstance(body, dict):
        raise RequestError(400, "Request body must be a JSON object.")
    return body


def public_link(row: sqlite3.Row) -> dict[str, str]:
    path = f"/{row['slug']}"
    if row["extension"]:
        path += f".{row['extension']}"
    return {
        "code": row["code"],
        "tracking_code": row["code"],
        "destination": row["destination"],
        "domain": row["domain"],
        "slug": row["slug"],
        "extension": row["extension"],
        "access_url": f"{link_origin(row['domain'])}{path}",
        "created_at": row["created_at"],
    }


class LinkdropHandler(BaseHTTPRequestHandler):
    server_version = "Linkdrop/1.0"

    def log_message(self, format_string: str, *args: object) -> None:
        super().log_message(format_string, *args)

    def send_json(self, status: int, payload: dict[str, object]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def handle_error(self, error: RequestError) -> None:
        self.send_json(error.status, {"error": error.message})

    def do_GET(self) -> None:
        try:
            path = urlsplit(self.path).path
            if path == "/healthz":
                self.send_json(200, {"ok": True})
                return
            if path.startswith("/api/links/"):
                self.get_link(path.rsplit("/", 1)[-1])
                return
            if path == "/":
                self.serve_index()
                return
            self.redirect_short_link(path)
        except RequestError as error:
            self.handle_error(error)
        except sqlite3.Error:
            self.log_error("Database error while handling GET request")
            self.send_json(500, {"error": "The link service could not read its data."})

    def do_POST(self) -> None:
        try:
            if urlsplit(self.path).path != "/api/links":
                raise RequestError(404, "Endpoint not found.")
            body = validate_json_body(self)
            destination = validate_destination(body.get("destination"))
            fallback_domain = (
                urlsplit(PUBLIC_URL).netloc if PUBLIC_URL else request_host(self)
            )
            domain = normalize_domain(body.get("domain", ""), fallback_domain)
            slug = body.get("slug")
            extension = validate_extension(body.get("extension", ""))
            edit_token = secrets.token_urlsafe(32)
            edit_token_hash = hashlib.sha256(edit_token.encode()).hexdigest()

            if slug is None:
                slug = self.generate_slug(domain, extension)
            else:
                slug = validate_slug(slug)

            code = f"LD-{secrets.token_hex(6).upper()}"
            created_at = datetime.now(timezone.utc).isoformat()
            with connect_database() as connection:
                try:
                    connection.execute(
                        """
                        INSERT INTO links
                            (code, edit_token_hash, destination, domain, slug, extension, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (code, edit_token_hash, destination, domain, slug, extension, created_at),
                    )
                except sqlite3.IntegrityError as error:
                    raise RequestError(409, "That custom link is already in use.") from error
                row = connection.execute("SELECT * FROM links WHERE code = ?", (code,)).fetchone()

            payload = public_link(row)
            payload["edit_token"] = edit_token
            self.send_json(201, payload)
        except RequestError as error:
            self.handle_error(error)
        except sqlite3.Error:
            self.log_error("Database error while creating link")
            self.send_json(500, {"error": "The link could not be saved."})

    def do_PATCH(self) -> None:
        try:
            path = urlsplit(self.path).path
            if not path.startswith("/api/links/"):
                raise RequestError(404, "Endpoint not found.")
            code = path.rsplit("/", 1)[-1]
            row = self.authorized_link(code)
            body = validate_json_body(self)
            destination = validate_destination(body.get("destination", row["destination"]))
            slug = validate_slug(body.get("slug", row["slug"]))
            extension = validate_extension(body.get("extension", row["extension"]))
            fallback_domain = PUBLIC_URL and urlsplit(PUBLIC_URL).netloc or request_host(self)
            domain = normalize_domain(body.get("domain", row["domain"]), fallback_domain)

            with connect_database() as connection:
                try:
                    connection.execute(
                        """
                        UPDATE links
                        SET destination = ?, domain = ?, slug = ?, extension = ?
                        WHERE code = ?
                        """,
                        (destination, domain, slug, extension, code),
                    )
                except sqlite3.IntegrityError as error:
                    raise RequestError(409, "That custom link is already in use on this domain.") from error
                updated = connection.execute("SELECT * FROM links WHERE code = ?", (code,)).fetchone()
            self.send_json(200, public_link(updated))
        except RequestError as error:
            self.handle_error(error)
        except sqlite3.Error:
            self.log_error("Database error while updating link")
            self.send_json(500, {"error": "The link settings could not be saved."})

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Allow", "GET, POST, PATCH, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def serve_index(self) -> None:
        try:
            body = (ROOT / "index.html").read_bytes()
        except OSError:
            self.send_error(500, "The frontend could not be loaded.")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def generate_slug(self, domain: str, extension: str) -> str:
        alphabet = string.ascii_lowercase + string.digits
        for _ in range(10):
            candidate = "".join(secrets.choice(alphabet) for _ in range(7))
            with connect_database() as connection:
                exists = connection.execute(
                    "SELECT 1 FROM links WHERE domain = ? AND slug = ? AND extension = ?",
                    (domain, candidate, extension),
                ).fetchone()
            if not exists:
                return candidate
        raise RequestError(503, "Could not generate an available short link. Try again.")

    def authorized_link(self, code: str) -> sqlite3.Row:
        if not CODE_PATTERN.fullmatch(code):
            raise RequestError(404, "Link not found.")
        authorization = self.headers.get("Authorization", "")
        scheme, _, supplied_token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not supplied_token:
            raise RequestError(401, "Link edit token is required.")
        with connect_database() as connection:
            row = connection.execute("SELECT * FROM links WHERE code = ?", (code,)).fetchone()
        if not row:
            raise RequestError(404, "Link not found.")
        supplied_hash = hashlib.sha256(supplied_token.encode()).hexdigest()
        if not secrets.compare_digest(supplied_hash, row["edit_token_hash"]):
            raise RequestError(403, "Link edit token is invalid.")
        return row

    def get_link(self, code: str) -> None:
        row = self.authorized_link(code)
        self.send_json(200, public_link(row))

    def redirect_short_link(self, path: str) -> None:
        if path.count("/") != 1 or not path.startswith("/"):
            self.send_error(404, "Short link not found.")
            return
        segment = unquote(path[1:])
        if "." in segment:
            slug, extension = segment.rsplit(".", 1)
        else:
            slug, extension = segment, ""
        if not SLUG_PATTERN.fullmatch(slug) or (
            extension and not EXTENSION_PATTERN.fullmatch(extension)
        ):
            self.send_error(404, "Short link not found.")
            return

        domain = request_host(self)
        with connect_database() as connection:
            row = connection.execute(
                """
                SELECT destination FROM links
                WHERE domain = ? AND slug = ? AND extension = ?
                """,
                (domain, slug, extension),
            ).fetchone()
        if not row:
            self.send_error(404, "Short link not found.")
            return
        self.send_response(302)
        self.send_header("Location", row["destination"])
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()


def main() -> None:
    initialize_database()
    server = ThreadingHTTPServer((HOST, PORT), LinkdropHandler)
    print(f"Linkdrop listening at http://{HOST}:{PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Linkdrop server.", flush=True)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
