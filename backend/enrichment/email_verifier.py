"""
Checks on an email address found on a website.

validate(email)          format only: VALID / INVALID / UNKNOWN (empty)
domain_accepts_mail(...) public DNS: False only when DNS clearly says the
                         domain can't receive mail; None when not known.

Neither proves that the mailbox exists; only a delivered message does.
"""

import re
import threading
import time

import requests

from config.settings import settings

R = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
_RESERVED = (".test", ".example", ".invalid", ".localhost", ".local")
_CACHE_SECONDS = 24 * 3600
_cache = {}
_lock = threading.Lock()


def validate(email):
    return 'UNKNOWN' if not email else ('VALID' if R.match(email.strip()) else 'INVALID')


def _dns(name, kind):
    r = requests.get("https://dns.google/resolve", params={"name": name, "type": kind}, timeout=6)
    r.raise_for_status()
    return r.json()


def domain_accepts_mail(email):
    """True / False / None (check switched off, reserved domain, or DNS not reachable)."""
    domain = str(email or "").rpartition("@")[2].strip().lower().rstrip(".")
    if not domain or not settings.email_mx_check or domain.endswith(_RESERVED):
        return None
    with _lock:
        hit = _cache.get(domain)
    if hit and hit[0] > time.time():
        return hit[1]
    try:
        data = _dns(domain, "MX")
        if data.get("Status") == 3:  # NXDOMAIN
            answer = False
        elif data.get("Status") != 0:
            return None
        else:
            hosts = [str(a.get("data", "")).split()[-1:] for a in data.get("Answer", []) if a.get("type") == 15]
            if hosts:
                answer = any(h and h[0] != "." for h in hosts)  # "0 ." = accepts no mail (RFC 7505)
            else:
                # Without MX records mail goes to the domain's own address (RFC 5321).
                answer = any(any(a.get("type") == t for a in _dns(domain, k).get("Answer", [])) for k, t in (("A", 1), ("AAAA", 28)))
    except (requests.RequestException, ValueError):
        return None
    with _lock:
        _cache[domain] = (time.time() + _CACHE_SECONDS, answer)
    return answer


def check(email):
    """Status stored with a website-found address: VALID, INVALID, NO_MAIL_SERVER or UNKNOWN."""
    status = validate(email)
    return "NO_MAIL_SERVER" if status == "VALID" and domain_accepts_mail(email) is False else status
