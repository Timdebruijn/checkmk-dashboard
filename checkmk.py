import httpx2
import logging
import os
import re

logger = logging.getLogger(__name__)

CMK_URL    = os.getenv("CMK_URL")       # e.g. https://checkmk.example.com/sitename
CMK_USER   = os.getenv("CMK_USER")
CMK_SECRET = os.getenv("CMK_SECRET")    # automation secret
CMK_SITE   = os.getenv("CMK_SITE")      # filter on this site (optional)

TICKET_PATTERN = os.getenv("TICKET_PATTERN", "INC")  # prefix of ticket numbers in acknowledge comments

# Prefix as a whole token followed by digits, with or without a dash:
# INC-1234, INC0012345, .../browse/INC-1234 — but not "since" or "INCIDENT".
_TICKET_RE = re.compile(
    rf"(?<![A-Za-z0-9]){re.escape(TICKET_PATTERN)}-?\d+(?![A-Za-z0-9])",
    re.IGNORECASE,
)


# comments_with_extra_info entries are [id, author, comment, entry_type, entry_time];
# entry_type 4 is an acknowledgement (1 user, 2 downtime, 3 flapping).
_ACK_COMMENT_TYPE = 4


def validate_config() -> None:
    """Raise RuntimeError if required Checkmk env vars are missing."""
    missing = [name for name, val in [
        ("CMK_URL", CMK_URL),
        ("CMK_USER", CMK_USER),
        ("CMK_SECRET", CMK_SECRET),
    ] if not val]
    if missing:
        raise RuntimeError(
            f"Missing required environment variable(s): {', '.join(missing)}. "
            "Check your .env file."
        )


def _find_ticket(comment: str) -> str | None:
    """Return the first ticket number in the comment, uppercased, or None."""
    match = _TICKET_RE.search(comment)
    return match.group(0).upper() if match else None

async def get_problems(client: httpx2.AsyncClient) -> dict:
    resp = await client.get(
        f"{CMK_URL}/check_mk/api/1.0/domain-types/service/collections/all",
        headers={
            "Authorization": f"Bearer {CMK_USER} {CMK_SECRET}",
            "Accept": "application/json",
        },
        params={
            "query": '{"op": ">=", "left": "state", "right": "1"}',
            **({"sites": [CMK_SITE]} if CMK_SITE else {}),
            "columns": [
                "host_name",
                "description",
                "state",
                "plugin_output",
                "acknowledged",
                "comments_with_extra_info",
                "last_state_change",
            ],
        },
    )
    if not resp.is_success:
        logger.error("Checkmk API error %s: %s", resp.status_code, resp.text)
    resp.raise_for_status()

    services = resp.json().get("value", [])

    critical, warning, acknowledged = [], [], []

    for svc in services:
        ext = svc.get("extensions", {})
        # The acknowledgement text stays server-side: it can hold internal notes,
        # and this page is meant to be shown to clients. Only the ticket number goes out.
        ack_comment = " ".join(
            c[2] for c in ext.get("comments_with_extra_info", [])
            if len(c) > 3 and c[3] == _ACK_COMMENT_TYPE
        )
        item = {
            "host":        ext.get("host_name", ""),
            "service":     ext.get("description", ""),
            "output":      ext.get("plugin_output", ""),
            "state":       ext.get("state", -1),          # 1=WARN, 2=CRIT, 3=UNKNOWN
            "last_change": ext.get("last_state_change", ""),
            "ticket":      _find_ticket(ack_comment),
        }

        if ext.get("acknowledged") and item["ticket"]:
            acknowledged.append(item)
        elif item["state"] == 2:
            critical.append(item)
        else:
            warning.append(item)

    return {
        "critical":     critical,
        "warning":      warning,
        "acknowledged": acknowledged,
    }
