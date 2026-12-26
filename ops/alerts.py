#!/usr/bin/env python3
"""Phone/chat alert delivery for the outside watchdog (autonomy review, build step 3).

    HG_ALERT_WEBHOOK_URL=https://... python3 ops/alerts.py --title T --body B

The webhook URL is a secret stored in the GitHub repo secrets (``HG_ALERT_WEBHOOK_URL``) and is
never printed or written to receipts. Optional ``HG_ALERT_WEBHOOK_TOKEN`` is sent as a Bearer token.
Requests are JSON POSTs: ``{"title": ..., "text": ..., "priority": "high"}`` (generic; works with
ntfy/Pushover-style relays and custom webhooks). Delivery failures are hard failures.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any


class AlertError(RuntimeError):
    """Webhook delivery failed (network/HTTP); the caller must surface the failure."""


def redacted(url: str) -> str:
    """Never log a webhook URL: show only scheme + host."""
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}/…"


def send_alert(url: str, title: str, text: str, token: str | None = None,
               timeout: float = 15.0,
               transport: Callable[[dict[str, Any], str, dict[str, Any]], dict[str, Any]] | None = None
               ) -> dict[str, Any]:
    """POST a JSON alert. Raises AlertError if the URL is empty or delivery fails."""
    if not url or not url.strip().startswith(("https://", "http://")):
        raise AlertError("HG_ALERT_WEBHOOK_URL is not a valid http(s) URL")
    payload = {"title": title, "text": text[:4000], "priority": "high"}
    if transport is not None:
        try:
            return transport({"url": url}, token or "", payload)
        except Exception as exc:  # noqa: BLE001 - transport failure becomes AlertError
            raise AlertError(f"webhook transport failed for {redacted(url)}: {exc}") from None
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json", "Title": title[:200], "Priority": "high"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(resp.status)
            if not 200 <= status < 300:
                raise AlertError(f"webhook returned HTTP {status} for {redacted(url)}")
            return {"ok": True, "status": status, "target": redacted(url)}
    except urllib.error.HTTPError as exc:
        raise AlertError(f"webhook returned HTTP {exc.code} for {redacted(url)}") from None
    except Exception as exc:  # noqa: BLE001 - network errors become AlertError
        raise AlertError(f"webhook delivery failed for {redacted(url)}: {exc.__class__.__name__}") from None


def alert_from_env(title: str, text: str, env: dict[str, str] | None = None) -> dict[str, Any]:
    env = os.environ if env is None else env
    return send_alert(env.get("HG_ALERT_WEBHOOK_URL", ""), title, text, token=env.get("HG_ALERT_WEBHOOK_TOKEN"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--title", required=True)
    ap.add_argument("--body", required=True)
    args = ap.parse_args(argv)
    try:
        result = alert_from_env(args.title, args.body)
    except AlertError as exc:
        print(f"alert error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
