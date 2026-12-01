"""Send an operator alert e-mail from the scheduler wrapper (run_pipeline.ps1).

Needs no arcpy/arcgis, so it still works when ArcGIS Pro is what broke. SMTP settings
come from the ``notifications`` section of the pipeline settings (PIPELINE_SETTINGS);
if the settings loader itself fails, the YAML is read directly.

Exit codes: 0 sent, 3 notifications disabled / not configured, 4 SMTP error.
"""

from __future__ import annotations

import argparse
import html
import os
import socket
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import List, Optional

REPO_ROOT = Path(os.environ.get("PIPELINE_REPO_ROOT") or Path(__file__).resolve().parents[2])
sys.path.insert(0, str(REPO_ROOT / "src"))

from utils.emailer import send_mail  # noqa: E402


def load_smtp() -> SimpleNamespace:
    try:
        from config.config import get_settings

        n = get_settings().notifications
        sender, password = n.resolve_sender()
        return SimpleNamespace(enabled=n.enabled, server=n.smtp_server, port=int(n.smtp_port), sender=sender,
                               password=password, to=list(n.recipients), cc=list(n.cc), prefix=n.subject_prefix or "")
    except Exception as exc:
        print(f"notify: settings loader failed ({exc}); reading the YAML directly", file=sys.stderr)
    import yaml

    try:
        from dotenv import load_dotenv

        load_dotenv(REPO_ROOT / ".env")
    except ImportError:
        pass
    path = os.environ.get("PIPELINE_SETTINGS") or REPO_ROOT / "src/config/settings.yaml"
    raw = (yaml.safe_load(Path(path).read_text(encoding="utf-8-sig")) or {}).get("notifications") or {}
    password = os.environ.get(raw.get("sender_password_env") or "SMTP_PASSWORD") or raw.get("sender_password")
    return SimpleNamespace(enabled=bool(raw.get("enabled")), server=raw.get("smtp_server", "smtp.office365.com"),
                           port=int(raw.get("smtp_port", 587)), sender=raw.get("sender_email"), password=password,
                           to=list(raw.get("recipients") or []), cc=list(raw.get("cc") or []),
                           prefix=raw.get("subject_prefix") or "")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--subject", required=True)
    body = parser.add_mutually_exclusive_group(required=True)
    body.add_argument("--body")
    body.add_argument("--body-file", type=Path)
    parser.add_argument("--attach", type=Path, action="append", default=[])
    parser.add_argument("--to", action="append", help="override the configured recipients (repeatable)")
    parser.add_argument("--dry-run", action="store_true", help="print instead of sending")
    args = parser.parse_args(argv)

    text = args.body if args.body is not None else args.body_file.read_text(encoding="utf-8-sig", errors="replace")
    text += f"\n\n--\nSent by scripts/scheduler/notify.py on {socket.gethostname()}"
    cfg = load_smtp()
    to, cc = (list(args.to), []) if args.to else (cfg.to, cfg.cc)
    if not (cfg.enabled and to and cfg.sender and cfg.password):
        print("notify: notifications disabled or SMTP not configured; nothing sent", file=sys.stderr)
        return 3
    subject = f"{cfg.prefix} {args.subject}".strip()
    if args.dry_run:
        print(subject, text, sep="\n")
        return 0
    try:
        send_mail(server=cfg.server, port=cfg.port, sender=cfg.sender, password=cfg.password, to=to, cc=cc,
                  subject=subject, plain=text, attachments=args.attach,
                  html=f"<pre style='font:13px Consolas,monospace;white-space:pre-wrap'>{html.escape(text)}</pre>")
    except Exception as exc:
        print(f"notify: SMTP error: {exc}", file=sys.stderr)
        return 4
    print(f"notify: sent to {', '.join(to + cc)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
