import argparse
import json
import logging
import os
import re
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .report import LABELS, event_url, fingerprint
from .store import Store
from .x_api import XClient

log = logging.getLogger("shaking_poster")
MAX_BODY = 1024 * 1024


def snapshot_signature(event: dict[str, Any], observed: dict[str, int]) -> str:
    return fingerprint(
        {
            "occurred_at": event["occurred_at"],
            "location": event.get("location"),
            "location_ja": event.get("location_ja"),
            "magnitude": event.get("magnitude"),
            "depth_km": event.get("depth_km"),
            "latitude": event.get("latitude"),
            "longitude": event.get("longitude"),
            "observations": observed,
        }
    )


def post_text(event: dict[str, Any], observed: dict[str, int]) -> str:
    location = " ".join(
        str(event.get("location") or event.get("location_ja") or "Unknown location").split()
    )[:65]
    if re.search(r"https?://|www\.|\b[\w-]+(?:\.[\w-]+)+\b", location, re.IGNORECASE):
        location = "Unknown location"
    magnitude = event.get("magnitude")
    maximum = LABELS.get(max(observed.values(), default=0), "unknown")
    return (
        f"Earthquake: {location}\nMagnitude {magnitude if magnitude is not None else 'unknown'} "
        f"| Max JMA intensity {maximum}\n"
        "Affected prefectures and intensities in the animation."
    )


def process_job(
    store: Store, job: dict[str, Any], base: str, data_dir: Path, client: XClient | None
) -> None:
    from .render import render

    try:
        report = json.loads(job["report"])
        gif, event, observed = render(base, job["eid"], report)
        signature = snapshot_signature(event, observed)
        if store.superseded(job):
            log.info("Job %s superseded before posting", job["id"])
            return
        if store.is_published(job["eid"], signature):
            store.set_state(job["id"], "duplicate")
            log.info("Job %s has no changes since the last post", job["id"])
            return
        if client is None:
            preview = data_dir / f"{job['eid']}-{job['id']}.gif"
            preview.write_bytes(gif)
            store.set_state(job["id"], "previewed")
            log.info("Job %s saved preview %s", job["id"], preview)
            return
        media_id = client.upload(gif)
        if not store.mark_posting(job, signature, event_url(base, job["eid"])):
            log.info("Job %s superseded during upload", job["id"])
            return
    except Exception as exc:
        log.exception("Job %s failed before post creation; will retry", job["id"])
        store.set_state(job["id"], "pending", str(exc)[:1000], delay=60)
        return
    try:
        post_id = client.post(post_text(event, observed), media_id)
        store.complete(job, signature, post_id)
        log.info("Job %s posted as %s", job["id"], post_id)
    except Exception as exc:
        # A timeout, malformed response or database error can follow a successful post.
        log.exception("Job %s may have been posted; manual resolution required", job["id"])
        store.set_state(job["id"], "uncertain", str(exc)[:1000])


def process_reply(store: Store, reply: dict[str, Any], client: XClient) -> None:
    try:
        reply_id = client.reply(reply["url"], reply["post_id"])
        store.finish_reply(reply["job_id"], reply_id)
        log.info("Job %s link reply posted as %s", reply["job_id"], reply_id)
    except Exception as exc:
        log.exception(
            "Job %s reply may have been posted; manual resolution required", reply["job_id"]
        )
        store.uncertain_reply(reply["job_id"], str(exc)[:1000])


def worker(store: Store, base: str, data_dir: Path, client: XClient | None) -> None:
    while True:
        try:
            reply = store.claim_reply() if client is not None else None
            if reply and client is not None:
                process_reply(store, reply, client)
                continue
            job = store.claim()
            if job:
                process_job(store, job, base, data_dir, client)
            else:
                time.sleep(2)
        except Exception:
            log.exception("Worker failed; retrying")
            time.sleep(2)
            try:
                store.recover()
            except Exception:
                log.exception("Unable to recover interrupted jobs")


def make_handler(store: Store) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(10)

        def respond(self, status: int, message: str | dict[str, str]) -> None:
            payload = {"message": message} if isinstance(message, str) else message
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == "/health":
                self.respond(200, {"status": "ok", "service": "shaking-poster"})
                return
            if self.path == "/ready":
                try:
                    with store.connect() as db:
                        db.execute("SELECT id FROM jobs LIMIT 1").fetchone()
                except sqlite3.Error:
                    log.exception("Readiness check failed")
                    self.respond(
                        503,
                        {
                            "status": "error",
                            "code": "not_ready",
                            "error": "Queue database unavailable",
                        },
                    )
                    return
                self.respond(200, {"status": "ok"})
                return
            self.respond(404, "Unknown endpoint")

        def do_POST(self) -> None:
            if self.path != "/earthquakes":
                self.respond(404, "Unknown endpoint")
                return
            try:
                if self.headers.get_content_type() != "application/json" or self.headers.get(
                    "Transfer-Encoding"
                ):
                    raise ValueError("Expected a JSON body with Content-Length")
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_BODY:
                    raise ValueError("Invalid content length")
                body = self.rfile.read(length)
                if len(body) != length:
                    raise ValueError("Incomplete request")
                report = json.loads(body)
                added = store.enqueue(report)
            except (ValueError, UnicodeDecodeError, OSError) as exc:
                log.warning("Rejected report: %s", exc)
                self.respond(400, "Invalid earthquake report")
                return
            except Exception:
                log.exception("Could not persist report")
                self.respond(500, "Could not persist report")
                return
            self.respond(200, "Report queued" if added else "Duplicate report")

        def log_message(self, format: str, *args: Any) -> None:
            log.info(format, *args)

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Receive earthquake reports and create Yure GIF posts"
    )
    resolution = parser.add_mutually_exclusive_group()
    resolution.add_argument(
        "--resolve", type=int, metavar="JOB_ID", help="Resolve an uncertain or previewed job"
    )
    resolution.add_argument(
        "--resolve-reply", type=int, metavar="JOB_ID", help="Resolve an uncertain link reply"
    )
    parser.add_argument(
        "--posted", metavar="POST_ID", help="Mark the post or reply as successfully sent"
    )
    parser.add_argument(
        "--retry", action="store_true", help="Explicitly retry the selected post or reply"
    )
    args = parser.parse_args()
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s"
    )
    data_dir = Path(os.getenv("DATA_DIR", "data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(data_dir / "jobs.sqlite3")
    if args.resolve is not None or args.resolve_reply is not None:
        if bool(args.posted) == args.retry:
            parser.error("Resolution requires exactly one of --posted or --retry")
        if args.resolve_reply is not None:
            store.resolve_reply(args.resolve_reply, args.posted)
        else:
            store.resolve(args.resolve, args.posted)
        return
    if args.posted or args.retry:
        parser.error("--posted and --retry require --resolve or --resolve-reply")
    store.recover()
    base = os.getenv("YURE_URL", "https://yure.fyi").rstrip("/")
    parsed = urlparse(base)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("YURE_URL must be an HTTP(S) origin without a path")
    enabled = os.getenv("POST_ENABLED", "false").lower()
    if enabled not in ("true", "false"):
        raise ValueError("POST_ENABLED must be true or false")
    client = None
    if enabled == "true":
        client = XClient(
            os.getenv("X_CLIENT_ID"),
            os.getenv("X_CLIENT_SECRET"),
            os.getenv("X_ACCESS_TOKEN"),
            os.getenv("X_REFRESH_TOKEN"),
            data_dir / "x_tokens.json",
        )
    port = int(os.getenv("PORT", "8081"))
    # Container peers require this bind; Compose publishes only to host loopback.
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(store))  # nosec B104
    threading.Thread(target=worker, args=(store, base, data_dir, client), daemon=True).start()
    log.warning("Receiver has no authentication; expose it only on a trusted private network")
    log.info(
        "Listening on port %s; posting %s", port, "enabled" if client else "disabled (preview mode)"
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
