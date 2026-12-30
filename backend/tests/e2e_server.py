"""
Start the real backend with external services faked, for browser E2E tests.

    python tests/e2e_server.py <port> <db_path>

Optional environment variables: E2E_ORIGIN (extra frontend origin),
E2E_AI_DELAY (seconds each fake AI answer takes, to watch progress).

Prints the SMTP sink port; GET /__sink on the API port is NOT added —
captured messages are written to <db_path>.smtp.json after each change.
"""

import json
import os
import sys
import threading
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from tests import fakes  # noqa: E402

fakes.ensure_genai_importable()

port = int(sys.argv[1])
db_path = sys.argv[2]
sink = fakes.SMTPSink()
saved_sites = Path(db_path + ".sites.json")
if saved_sites.is_file():  # restarted on the same database: keep the websites' addresses
    ports = iter([int(u.rsplit(":", 1)[1]) for u in json.loads(saved_sites.read_text()).values()])
    fakes.free_port, _free_port = (lambda: next(ports)), fakes.free_port
    _, sites = fakes.start_sites()
    fakes.free_port = _free_port
else:
    _, sites = fakes.start_sites()

os.environ.update(
    {
        "DATABASE_PATH": db_path,
        "EXPORT_DIR": str(Path(db_path).parent / "exports"),
        "FOURSQUARE_API_KEY": "e2e-key",
        "GEMINI_API_KEY": "e2e-key",
        "SMTP_HOST": "127.0.0.1",
        "SMTP_PORT": str(sink.port),
        "SMTP_USERNAME": "sender@cubix.test",
        "SMTP_PASSWORD": "pw",
        "SMTP_USE_TLS": "false",
        "SENDER_NAME": os.environ.get("SENDER_NAME", "Jordan Reed"),
        # Discovery: Foursquare fake only, and no network boundary lookups.
        "DISCOVERY_DEFAULT_SOURCES": "foursquare",
        "GEOCODER_ENABLED": "false",
        "DRY_RUN": "true",
        # Test-only sign-in for this throwaway server (never used by the real app).
        "BOOTSTRAP_ADMIN_USERNAME": "e2e-admin",
        "BOOTSTRAP_ADMIN_PASSWORD": "e2e-only-Password1",
        "CORS_ORIGINS": ",".join(filter(None, ["http://127.0.0.1:3000", "http://localhost:3000",
                                               "https://onexacrm.fineestimating.com", os.environ.get("E2E_ORIGIN", "")])),
        # Website discovery: a fake Google Places answer, no DNS lookups for .test addresses.
        "GOOGLE_PLACES_API_KEY": "e2e-key",
        "SERPER_API_KEY": "",
        "EMAIL_MX_CHECK": "false",
    }
)

import uvicorn  # noqa: E402
from api.main import app  # noqa: E402

fakes.patch_foursquare(sites)
fakes.patch_gemini()

# Website-Based Smart Outreach: the fake prospect websites run on 127.0.0.1.
import scraper.website_analyzer as website_analyzer  # noqa: E402

website_analyzer.ALLOW_PRIVATE_HOSTS = True

import discovery.web_discovery as web_discovery  # noqa: E402


def _place(name, url, kind, address="Austin, Texas"):
    return {"displayName": {"text": name}, "websiteUri": url, "primaryTypeDisplayName": {"text": kind},
            "formattedAddress": address, "businessStatus": "OPERATIONAL"}


def fake_places(name, url, headers, body):
    """Two result pages with the usual noise: a social page, a repeat, a dead site, no website."""
    if not body.get("pageToken"):
        return {"nextPageToken": "p2", "places": [
            _place("Northwind Architects", sites["northwind"] + "/?utm_source=google", "Architect"),
            _place("Summit Builders", sites["summit"], "General contractor"),
            _place("Facebook Only Builders", "https://www.facebook.com/onlybuilders", "Contractor"),
            _place("No Website Builders", "", "Contractor")]}
    return {"places": [
        _place("Sweet Crumb Bakery", sites["bakery"], "Bakery"),
        _place("Northwind (second branch)", sites["northwind"] + "/contact", "Architect"),
        _place("Closed Server Homes", "http://127.0.0.1:9", "Home builder"),
        _place("Coming Soon Homes", sites["sparse"], "Home builder")]}


web_discovery._post = fake_places

_answer = fakes.FakeGemini.generate


def slow_answer(self, prompt):
    time.sleep(float(os.environ.get("E2E_AI_DELAY", "0") or 0))
    return _answer(self, prompt)


fakes.FakeGemini.generate = slow_answer
Path(db_path + ".sites.json").write_text(json.dumps(sites))


def dump():
    last = -1
    while True:
        if len(sink.messages) != last:
            last = len(sink.messages)
            Path(db_path + ".smtp.json").write_text(json.dumps(sink.messages))
        time.sleep(0.2)


threading.Thread(target=dump, daemon=True).start()
uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
