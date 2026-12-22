"""Locks the contract that no personal data reaches Sentry."""

import json

from app.common.sentry import before_send

NEEDLES = [
    "33612345678",
    "+33 6 12 34 56 78",
    "jean.dupont@example.com",
    "seven square metres",
    "Jean Dupont",
    "secret-token",
]


def test_personal_data_is_removed_everywhere() -> None:
    event = {
        "message": "failed for +33 6 12 34 56 78",
        "request": {
            "url": "https://example.com/webhook",
            "data": {"entry": [{"from": "33612345678", "text": {"body": "seven square metres"}}]},
            "headers": {"Authorization": "Bearer secret-token", "X-Request-Id": "abc"},
            "query_string": "hub.verify_token=secret-token",
        },
        "exception": {
            "values": [
                {
                    "type": "PermanentError",
                    "value": "whatsapp: cannot send to 33612345678 (jean.dupont@example.com)",
                    "stacktrace": {
                        "frames": [{"function": "send", "vars": {"body": "seven square metres"}}]
                    },
                }
            ]
        },
        "extra": {"customer_phone": "33612345678", "profile": {"name": "Jean Dupont"}},
        "breadcrumbs": {"values": [{"message": "sending to 33612345678"}]},
    }

    scrubbed = json.dumps(before_send(event, {}))

    for needle in NEEDLES:
        assert needle not in scrubbed, needle
    # What triage needs survives.
    assert "PermanentError" in scrubbed
    assert "X-Request-Id" in scrubbed
