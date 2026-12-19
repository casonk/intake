"""Capture employer and application-portal mail in the private career workspace.

Each message becomes one gitignored record in ``private/intake-email/`` with a
``Kind:`` line (confirmation, request, screening, interview, offer, rejection),
following career's ``docs/intake-email-contract.md``. Verification codes that
portals email before accepting a submission (Greenhouse's "security code") are
written to ``private/verification-codes/`` instead, for career's filler, and are
never printed. Job-alert digests from senders listed in ``[career.alerts]`` ("new jobs for you")
become ``private/job-alerts/<id>.json`` with the posting links they carry, for career's
``mail-leads``; they are labelled but stay in Inbox.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from email import message_from_bytes
from email.policy import default as default_policy
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from intake.email_provider import load_shock_relay, select_mailbox
from intake.email_text import html_to_text

_ACTION = re.compile(
    r"\b(?:update your profile|complete (?:a |the |your )?(?:short )?(?:form|profile)|"
    r"additional (?:information|profile)|schedule (?:an? |your )?interview|"
    r"select (?:a |your )?(?:time|slot)|respond to (?:this|our) (?:email|request))\b",
    re.I,
)
_CAREER = re.compile(
    r"\b(?:career|talent community|application|applicant|candidate|interview|recruiter)\b", re.I
)
_REQUISITION = re.compile(r"\bJR-\d{5,}\b", re.I)

# Application portals send on behalf of many employers; the employer is in the subject.
PORTAL_SENDERS = (
    "greenhouse-mail.io",
    "greenhouse.io",
    "myworkday.com",
    "hire.lever.co",
    "ashbyhq.com",
)
_SUBJECT_EMPLOYER = re.compile(
    r"\b(?:application to|applying to|interest in(?: joining)?|position at|role at|at|with|to)\s+"
    r"(?P<org>[A-Z0-9][\w&.,'’ -]{0,60}?)\s*(?:[!.:|]|$)",
    re.I,
)
_GENERIC_PORTAL_LOCAL = re.compile(
    r"^(?:no[-_.]?reply|do[-_.]?not[-_.]?reply|donotreply|notification|notifications|"
    r"recruiting|careers?|jobs?|talent|noreply)$",
    re.I,
)
_CODE_SUBJECT = re.compile(r"\b(?:security|verification|one-time|confirmation) code\b", re.I)
_CODE_VALUE = re.compile(r"(?:code|application)\b[^:\n]{0,80}:\s*([A-Za-z0-9]{6,12})\b")
# A sentence that only says what may happen.
_CONDITIONAL = re.compile(r"[^.!?\n]*\bif\b[^.!?\n]*\binterview\b[^.!?\n]*", re.I)
# Sentences that only describe what could happen ("If you are not selected, ...").
_HYPOTHETICAL = re.compile(
    r"[^.!?\n]*\b(?:if|should|in the event|in case|whether)\b[^.!?\n]*[.!?]?", re.I
)
# Order matters: the first kind that matches wins.
_KINDS = (
    (
        "rejection",
        re.compile(
            r"(?:move|moving|proceed|proceeding|go|going|continue|continuing|advance|advancing)"
            r"(?: forward| ahead| on)? with (?:other|another|different|a different) "
            r"(?:candidates?|applicants?|applications?|individuals?|profiles?)|"
            r"(?:pursu\w+|select\w*|chos\w+|hir\w+) (?:other|another|a different) "
            r"(?:candidates?|applicants?|individuals?)|"
            r"(?:not|n['’]t) (?:be )?(?:to )?(?:move|moving|proceed|proceeding|advance|advancing|"
            r"continue|continuing|progress\w*|taking)(?: forward| ahead| further| on|\b)|"
            r"(?:will|would|can|could|are|were|have|has) not (?:be )?(?:selected|chosen|"
            r"able to (?:offer|move|proceed|advance|continue))|"
            r"(?:won|can|couldn)['’]t (?:be )?(?:moving|proceeding|advancing|continuing|"
            r"able to (?:offer|move|proceed|advance|continue))|"
            r"decided (?:not to|to (?:pursue|proceed|go|continue|close))(?! with your)|"
            r"no longer (?:under consideration|being considered|moving|pursuing)|"
            r"regret to (?:inform|let you know|advise|tell)|sorry to (?:inform|tell|let you know)|"
            r"unfortunately,? (?:we|our|the|after|at this|your|you)\b|"
            r"(?:have|has|had) not been (?:selected|shortlisted|successful)|"
            r"(?:was|were|is|are) not (?:selected|successful|chosen|shortlisted)|"
            r"(?:position|role|job|vacancy|opening|requisition) (?:has been|was|is|had been) "
            r"(?:filled|closed|cancel+ed)|"
            r"(?:unable|not able) to (?:offer|move forward|proceed|advance|extend|continue|invite)|"
            r"(?:application|candidacy) (?:was|has been|is) (?:unsuccessful|declined|rejected)|"
            r"will not be (?:moving|proceeding|advancing|continuing|considered)|"
            r"(?:don['’]t|do not|doesn['’]t|does not|didn['’]t|did not) (?:currently )?"
            r"(?:see|find|think) (?:an? |you as an? )?(?:ideal |good |strong |right |great |best )?"
            r"(?:fit|match)|"
            r"(?:not|n['’]t) (?:the|an?) (?:ideal |right |best |good )?(?:fit|match) (?:for|at)|"
            r"this decision (?:is|was) (?:specific|not|based)|"
            r"(?:not|n['’]t) the (?:decision|news|outcome|result) you (?:were|had been) hoping|"
            r"unable to offer you",
            re.I,
        ),
    ),
    ("offer", re.compile(r"pleased to offer|offer letter|extend (?:you )?an offer", re.I)),
    (
        "interview",
        re.compile(
            r"schedule (?:an? |your )?interview|interview invitation|invite you to (?:an )?interview|"
            r"onsite interview|technical interview",
            re.I,
        ),
    ),
    (
        "screening",
        re.compile(
            r"phone screen|recruiter (?:call|screen)|introductory call|"
            r"(?:speak|chat|connect) with you (?:about|regarding)",
            re.I,
        ),
    ),
    ("request", _ACTION),
    (
        "confirmation",
        re.compile(
            r"thank(?:s| you)(?: so much)? for (?:applying|your application|your interest)|"
            r"application (?:was |has been )?received|received your (?:job )?application|"
            r"we(?:'ve| have)? got your application",
            re.I,
        ),
    ),
)
# Kinds that ask something of the applicant: their record carries an open action box.
_OPEN_KINDS = {"request", "screening", "interview", "offer"}
# Gmail labels under [career].label_prefix (<prefix>/Rejection, ...).
LABEL_NAMES = {
    "confirmation": "Confirmation",
    "request": "Request",
    "screening": "Screening",
    "interview": "Interview",
    "offer": "Offer",
    "rejection": "Rejection",
    "code": "Security code",
    "alert": "Job alerts",
}


def file_career_mail(sr, conn, items: list[tuple[int, str]], prefix: str = "Career") -> int:
    """Label each message; keep ones that need a reply in Inbox, starred; archive the rest.

    Read state is never changed. Returns how many messages were filed.
    """
    archived = False
    for uid, item in items:
        kind, _, done = item.partition(":")  # "request:done" once its action box is ticked
        label = f"{prefix}/{LABEL_NAMES.get(kind, kind.title())}"
        if kind == "alert":  # a digest: label it, leave it in Inbox and unread
            conn.create(label)
            conn.uid("copy", str(uid), label)
        elif kind in _OPEN_KINDS and not done:
            conn.create(label)
            conn.uid("copy", str(uid), label)
            conn.uid("store", str(uid), "+FLAGS", r"(\Flagged)")
        else:
            sr.move_message(conn, uid, label)  # copy to the label, then leave Inbox
            archived = True
    if archived:
        conn.expunge()
    return len(items)


class _ActionLinks(HTMLParser):
    def __init__(self, sender_domain: str) -> None:
        super().__init__()
        self.sender_domain = sender_domain
        self.links: list[tuple[str, str]] = []
        self._href = ""
        self._label = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self._href = dict(attrs).get("href") or ""
            self._label = ""

    def handle_data(self, data: str) -> None:
        if self._href:
            self._label += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._href:
            parsed = urlsplit(self._href)
            host = (parsed.hostname or "").lower()
            trusted_http = parsed.scheme == "http" and (
                host == self.sender_domain or host.endswith("." + self.sender_domain)
            )
            if (parsed.scheme == "https" or trusted_http) and _ACTION.search(self._label):
                self.links.append((self._label.strip(), self._href))
            self._href = ""


@dataclass(frozen=True)
class CareerMessage:
    message_id: str
    subject: str
    sender: str
    received: date
    body: str
    html: str
    organization: str
    uid: int
    kind: str = "request"


def _is_portal(sender: str) -> bool:
    domain = parseaddr(sender)[1].lower().rpartition("@")[2]
    return any(domain == p or domain.endswith("." + p) for p in PORTAL_SENDERS)


def _configured_employer(sender: str, employers: dict[str, str]) -> str:
    """The employer a configured exact-address or domain key names for this sender; "" if none."""
    address = parseaddr(sender)[1].lower()
    domain = address.rpartition("@")[2]
    for key, organization in employers.items():
        if "@" in key.strip("@") and key.lower() == address:
            return str(organization)
    for suffix, organization in employers.items():
        suffix = suffix.lower().lstrip("@.")
        if "@" in suffix:
            continue
        if domain == suffix or domain.endswith("." + suffix):
            return str(organization)
    return ""


# Subjects an application answers with, searched across every sender: many employers write from
# their own domain or a service no list names.
APPLICATION_SUBJECTS = ("applying", "application", "your interest", "interview")
# What mail from a sender that is neither configured nor a portal may be filed as.
_ANSWER_KINDS = {"confirmation", "rejection", "screening", "interview", "offer"}


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def known_organizations(root: Path) -> list[str]:
    """The organizations career has applications for, longest name first."""
    names = set()
    for path in (root / "applications").glob("*/**/application.md"):
        if found := re.search(
            r"(?m)^organization:[ \t]*(\S.*?)[ \t]*$", path.read_text(encoding="utf-8")
        ):
            names.add(found.group(1).strip("\"'"))
    return sorted(names, key=lambda name: (-len(name), name))


def _known_employer(sender: str, subject: str, known: list[str]) -> str:
    """The applied-to organization a message names: in its subject, or as its sender."""
    for name in known:  # "(Venmo)" and the like are not part of how an employer signs
        short = re.sub(r"\s*\(.*?\)", "", name).strip()
        if len(_squash(short)) >= 3 and re.search(
            rf"(?<![A-Za-z0-9]){re.escape(short)}(?![A-Za-z0-9])", subject, re.I
        ):
            return name
    display, address = parseaddr(sender)
    local, _, domain = address.lower().partition("@")
    labels = {_squash(local), *(_squash(part) for part in domain.split(".")[:-1])}
    signed = _squash(display)
    for name in known:
        key = _squash(re.sub(r"\s*\(.*?\)", "", name))
        if len(key) >= 3 and (key in labels or (len(key) >= 5 and signed.startswith(key))):
            return name
    return ""


def _employer_for_sender(
    sender: str, employers: dict[str, str], subject: str = "", known: list[str] | None = None
) -> str:
    """The employer a message is from: configured sender, an applied-to organization, or, for an
    application portal, its subject line or sender name."""
    if configured := _configured_employer(sender, employers):
        return configured
    if named := _known_employer(sender, subject, known or []):
        return named
    if not _is_portal(sender):
        return ""
    found = _SUBJECT_EMPLOYER.search(subject)
    if found:
        name = found.group("org").strip(" .,-")
        known = {str(v).lower(): str(v) for v in employers.values()}
        return known.get(name.lower(), name)
    if _is_portal(sender):
        local = parseaddr(sender)[1].partition("@")[0].split("+", 1)[0]
        if not local or _GENERIC_PORTAL_LOCAL.fullmatch(local):
            return ""
        words = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", local)
        words = re.sub(r"[-_.]+", " ", words)
        return " ".join(part.capitalize() for part in words.split())
    return ""


def classify(subject: str, body: str) -> str:
    """confirmation, request, screening, interview, offer, or rejection; "" for unrelated mail."""
    text = f"{subject}\n{body[:6000]}"
    unconditional = _CONDITIONAL.sub("", text)
    factual = _HYPOTHETICAL.sub("", text)
    for kind, pattern in _KINDS:
        # "we'll contact you if we need to schedule an interview" invites nobody
        if kind == "rejection":
            scope = factual
        elif kind in {"interview", "screening", "request"}:
            scope = unconditional
        else:
            scope = text
        if pattern.search(scope):
            return kind
    return ""


def verification_code(subject: str, body: str) -> str:
    """The one-time code a portal emailed, when the message is one."""
    if not _CODE_SUBJECT.search(subject):
        return ""
    found = _CODE_VALUE.search(body)
    return found.group(1) if found else ""


CODE_FRESH_SECONDS = 1800  # portals' codes expire within minutes; older ones are never written


def save_code(
    root: Path,
    message_id: str,
    organization: str,
    code: str,
    received: datetime,
    sender: str,
    now: datetime | None = None,
) -> Path | None:
    """Write a fresh code for career's filler (owner-only, once per message); never print it."""
    now = now or datetime.now(UTC)
    if (now - received.astimezone(UTC)).total_seconds() > CODE_FRESH_SECONDS:
        return None
    token = hashlib.sha256(message_id.encode("utf-8")).hexdigest()[:20]
    path = root / "private" / "verification-codes" / f"{token}.json"
    if path.exists():
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    payload = {
        "organization": organization,
        "code": code,
        "received": received.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "sender": parseaddr(sender)[1],
    }
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(payload, stream)
    return path


def _is_actionable(subject: str, body: str) -> bool:
    text = f"{subject}\n{body[:6000]}"
    return bool(_ACTION.search(text) and _CAREER.search(text))


def _related_applications(root: Path, organization: str, text: str) -> list[str]:
    matches: list[tuple[str, str]] = []
    requisitions = {value.upper() for value in _REQUISITION.findall(text)}
    for path in (root / "applications").glob("*/**/application.md"):
        content = path.read_text(encoding="utf-8")
        if not re.search(rf"(?im)^organization:\s*{re.escape(organization)}\s*$", content):
            continue
        requisition = _REQUISITION.search(content)
        if requisitions and requisition and requisition.group().upper() not in requisitions:
            continue
        role = re.search(r"(?m)^role:[ \t]*(\S.*?)[ \t]*$", content)
        matches.append((str(path.parent.relative_to(root)), _squash(role.group(1)) if role else ""))
    return sorted(_named_roles(matches, _squash(text)))


def _named_roles(matches: list[tuple[str, str]], text: str) -> list[str]:
    """The applications whose role the message names, or all of the employer's when it names none:
    a rejection for one role must not count against the others."""
    named = [(folder, role) for folder, role in matches if len(role) >= 12 and role in text]
    # "Software Engineer" inside "Software Engineer, Platform" is the longer role, not both.
    longest = [
        f for f, role in named if not any(role != other and role in other for _, other in named)
    ]
    return longest or [folder for folder, _ in matches]


def reclassify_records(root: Path, *, dry_run: bool = False) -> list[tuple[Path, str, str, str]]:
    """Re-run classify() on saved records; rewrite any whose kind changed.

    Returns (path, message_id, old_kind, new_kind). A record already acted on is left alone.
    """
    changed = []
    for path in sorted((root / "private" / "intake-email").glob("*.md")):
        text = path.read_text(encoding="utf-8")
        old = re.search(r"(?m)^- Kind: (\S+)[ \t]*$", text)
        message_id = re.search(r"(?m)^- Message-ID: (.+?)[ \t]*$", text)
        if not old or not message_id or old.group(1) not in _ANSWER_KINDS | {"request"}:
            continue
        subject = text.split("\n", 1)[0].removeprefix("# ")
        new = classify(subject, text.partition("## Email excerpt")[2])
        if (
            not new
            or new == old.group(1)
            or "- [x]" in text.lower()
            and old.group(1) in _OPEN_KINDS
        ):
            continue
        if new not in _ANSWER_KINDS:
            continue
        if not dry_run:
            action = (
                "- [ ] Review and complete the requested career follow-up"
                if new in _OPEN_KINDS
                else f"- [x] Nothing to do ({new})"
            )
            text = re.sub(r"(?m)^- Kind: \S+[ \t]*$", f"- Kind: {new}", text, count=1)
            text = re.sub(
                r"(?m)^- \[[ x]\] (?:Nothing to do \(\w+\)|Review and complete.*)$",
                action,
                text,
                count=1,
            )
            path.write_text(text, encoding="utf-8")
        changed.append((path, message_id.group(1), old.group(1), new))
    return changed


def relabel_changed(sr, conn, changed, prefix: str) -> int:
    """Move each reclassified message from its old Career label to the new one."""
    moved = 0
    for _, message_id, old, new in changed:
        source = f"{prefix}/{LABEL_NAMES[old]}"
        if conn.select(f'"{source}"')[0] != "OK":
            continue
        status, data = conn.uid("search", None, "HEADER", "Message-ID", f'"{message_id}"')
        for uid in sr.parse_int_uid_list(data) if status == "OK" else []:
            sr.move_message(conn, uid, f"{prefix}/{LABEL_NAMES[new]}")
            moved += 1
        conn.expunge()
    return moved


def _record_path(root: Path, message_id: str) -> Path:
    token = hashlib.sha256(message_id.encode("utf-8")).hexdigest()[:20]
    return root / "private" / "intake-email" / f"{token}.md"


def save_action(root: Path, message: CareerMessage) -> Path | None:
    """Write one gitignored action per Message-ID; leave application statuses alone."""
    path = _record_path(root, message.message_id)
    sender_domain = parseaddr(message.sender)[1].lower().rpartition("@")[2]
    links = _ActionLinks(sender_domain)
    links.feed(message.html)
    if path.exists():
        existing = path.read_text(encoding="utf-8")
        if links.links and "- Action link:" not in existing:
            link_lines = "\n".join(
                f"- Action link: [{label}]({url})" for label, url in links.links[:3]
            )
            path.write_text(existing.rstrip() + "\n" + link_lines + "\n", encoding="utf-8")
        return None
    related = _related_applications(
        root, message.organization, message.subject + "\n" + message.body
    )
    action = (
        "- [ ] Review and complete the requested career follow-up"
        if message.kind in _OPEN_KINDS
        else f"- [x] Nothing to do ({message.kind})"
    )
    lines = [
        f"# {message.subject}",
        "",
        action,
        f"- Organization: {message.organization}",
        f"- Received: {message.received.isoformat()}",
        f"- From: {message.sender}",
        f"- Message-ID: {message.message_id}",
    ]
    if related:
        lines += ["- Related applications: " + ", ".join(related)]
    lines += [f"- Kind: {message.kind}"]
    if links.links:
        lines += [f"- Action link: [{label}]({url})" for label, url in links.links[:3]]
    lines += ["", "## Email excerpt", "", message.body[:5000].strip(), ""]
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as stream:
            stream.write("\n".join(lines))
    except FileExistsError:
        return None
    return path


# A link to one posting: a job/requisition/posting segment followed by something with a digit in it.
# Unsubscribe, profile, and "see all jobs" links do not match.
_POSTING_PATH = re.compile(
    r"/(?:jobs?|job-details|requisitions?|postings?|positions?|openings?|opportunit(?:y|ies))/[^?#]*\d",
    re.I,
)
MAX_ALERT_LINKS = 40


class _PostingLinks(HTMLParser):
    """Posting links in a digest with a best-effort title: the link text, else the text just before it."""

    def __init__(self, allowed_domain: str) -> None:
        super().__init__()
        self.allowed = allowed_domain
        self.links: list[tuple[str, str]] = []
        self._href = ""
        self._label = ""
        self._before = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self._href = dict(attrs).get("href") or ""
            self._label = ""

    def handle_data(self, data: str) -> None:
        text = " ".join(data.split())
        if self._href:
            self._label += data
        elif text:
            self._before = text

    def handle_endtag(self, tag: str) -> None:
        if tag != "a" or not self._href:
            return
        url = _clean_posting_url(self._href)
        host = (urlsplit(url).hostname or "").lower()
        if (
            url
            and (host == self.allowed or host.endswith("." + self.allowed))
            and _POSTING_PATH.search(url)
        ):
            title = " ".join(self._label.split()) or self._before
            self.links.append((title[:160], url))
        self._href = ""


def _clean_posting_url(href: str) -> str:
    """The https link without utm_* tracking and without a fragment; "" for anything else."""
    parts = urlsplit(href.strip())
    if parts.scheme != "https" or not parts.hostname:
        return ""
    query = urlencode(
        [(k, v) for k, v in parse_qsl(parts.query) if not k.lower().startswith("utm_")]
    )
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _registrable(sender: str) -> str:
    """oracle.com for noreply@oracle.com or careers@mail.oracle.com: links on the employer's own domain."""
    domain = parseaddr(sender)[1].lower().rpartition("@")[2]
    return ".".join(domain.split(".")[-2:])


def alert_links(sender: str, html: str) -> list[tuple[str, str]]:
    """(title, url) for each distinct posting link in a job-alert digest, in order."""
    parser = _PostingLinks(_registrable(sender))
    parser.feed(html)
    seen: dict[str, str] = {}
    for title, url in parser.links:
        seen.setdefault(url, title)
    return [(title, url) for url, title in seen.items()][:MAX_ALERT_LINKS]


def _alert_path(root: Path, message_id: str) -> Path:
    token = hashlib.sha256(message_id.encode("utf-8")).hexdigest()[:20]
    return root / "private" / "job-alerts" / f"{token}.json"


def save_alert(
    root: Path,
    message_id: str,
    organization: str,
    subject: str,
    sender: str,
    received: date,
    links: list[tuple[str, str]],
) -> Path | None:
    """Write one owner-only record per Message-ID for career's mail-leads; None if already saved."""
    path = _alert_path(root, message_id)
    record = {
        "organization": organization,
        "received": received.isoformat(),
        "sender": parseaddr(sender)[1],
        "message_id": message_id,
        "subject": subject,
        "links": [{"title": title, "url": url} for title, url in links],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return None
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(record, stream, indent=1)
        stream.write("\n")
    return path


def reclassify_saved(settings: dict, *, dry_run: bool = False, verbose: bool = True) -> int:
    """Reclassify saved career records and, with [career].file_mail, move their Gmail labels."""
    career = settings.get("career", {})
    root = Path(str(career.get("repo_root") or "")).expanduser()
    if not (root / "private").is_dir():
        raise RuntimeError(f"Career repo is missing private/: {root}")
    changed = reclassify_records(root, dry_run=dry_run)
    for path, _, old, new in changed:
        if verbose:
            print(f"  {old} -> {new}: {path.name}")
    if dry_run or not changed or not career.get("file_mail"):
        return len(changed)
    config_path = str(settings.get("email", {}).get("shock_relay_config") or "").strip()
    sr = load_shock_relay(config_path)
    config = sr.load_config(config_path)
    sr.validate_imap(config)
    with sr.open_imap_connection(config) as conn:
        moved = relabel_changed(sr, conn, changed, str(career.get("label_prefix") or "Career"))
    if verbose:
        print(f"  Gmail messages relabelled: {moved}")
    return len(changed)


def fetch_actions(
    settings: dict, *, dry_run: bool = False, verbose: bool = True, refile: bool = False
) -> list[Path]:
    """Save career mail to the career repo; with [career].file_mail, label it in Gmail too.

    Filing applies <label_prefix>/<Kind> labels, keeps messages that need a reply in Inbox
    (starred), archives the rest, and never changes read state. Only newly saved
    messages are filed, or every matching one with ``refile``.
    """
    career = settings.get("career", {})
    root_value = str(career.get("repo_root") or "").strip()
    employers = career.get("employers") or {}
    alerts = career.get("alerts") or {}
    if not root_value or not (employers or alerts):
        return []
    root = Path(root_value).expanduser()
    if not (root / "applications").is_dir() or not (root / "private").is_dir():
        raise RuntimeError(f"Career repo is missing applications/ or private/: {root}")
    config_path = str(settings.get("email", {}).get("shock_relay_config") or "").strip()
    if not config_path:
        raise RuntimeError("[email].shock_relay_config is required for career mail")
    sr = load_shock_relay(config_path)
    config = sr.load_config(config_path)
    sr.validate_imap(config)
    mailbox = config.imap.mailboxes[0] if config.imap.mailboxes else "INBOX"
    saved: list[Path] = []
    filing: list[tuple[int, str]] = []
    file_mail = bool(career.get("file_mail")) and not dry_run
    with sr.open_imap_connection(config) as conn:
        status, _ = select_mailbox(conn, mailbox, readonly=not file_mail)
        if status != "OK":
            raise RuntimeError(f"Cannot select mailbox {mailbox!r}")
        known = known_organizations(root)
        since = int(career.get("since_days", 30))
        searches = [{"from_contains": domain} for domain in [*employers, *alerts, *PORTAL_SENDERS]]
        if known:
            searches += [{"from_contains": "", "subject_contains": s} for s in APPLICATION_SUBJECTS]
        uids: set[int] = set()
        for search in searches:
            terms = sr.build_search_terms(**search, since_days=since)
            status, data = conn.uid("search", config.imap.search_charset, *terms)
            if status == "OK":
                uids.update(sr.parse_int_uid_list(data))
        for uid in sorted(uids, reverse=True)[: int(career.get("limit", 200))]:
            status, fetched = conn.uid("fetch", str(uid), "(BODY.PEEK[])")
            payload = sr.extract_fetch_payload(fetched)
            if status != "OK" or not payload:
                continue
            email = message_from_bytes(payload, policy=default_policy)
            sender = sr.decode_mime_header(email.get("From"))
            subject = sr.decode_mime_header(email.get("Subject"))
            organization = _employer_for_sender(sender, employers, subject, known)
            alert_org = _configured_employer(sender, alerts)
            if not organization and not alert_org:
                continue
            plain, html = sr.extract_message_bodies(email)
            body = plain or html_to_text(html)
            message_id = str(email.get("Message-ID") or f"{mailbox}:{uid}")
            try:
                stamp = parsedate_to_datetime(str(email.get("Date")))
            except (TypeError, ValueError):
                stamp = datetime.now(UTC)
            # A digest from an alert sender; mail from the same sender that answers an application
            # (a confirmation, a request) is still an action, not an alert.
            if alert_org and not (organization and classify(subject, body)):
                links = alert_links(sender, html)
                if not links:
                    continue
                path = _alert_path(root, message_id)
                if refile and path.exists():
                    filing.append((uid, "alert"))
                if verbose:
                    print(
                        f"  Career job alert: {alert_org}: {subject} -> {len(links)} posting link(s)"
                    )
                if not dry_run and (
                    created := save_alert(
                        root, message_id, alert_org, subject, sender, stamp.date(), links
                    )
                ):
                    saved.append(created)
                    filing.append((uid, "alert"))
                continue
            if code := verification_code(subject, body):
                fresh = (
                    datetime.now(UTC) - stamp.astimezone(UTC)
                ).total_seconds() <= CODE_FRESH_SECONDS
                if verbose and fresh:
                    print(f"  Career verification code: {organization} (saved for career fill)")
                created = None
                if not dry_run and (
                    created := save_code(root, message_id, organization, code, stamp, sender)
                ):
                    saved.append(created)
                if created or refile:
                    filing.append((uid, "code"))
                continue
            kind = classify(subject, body)
            if not kind or not (_CAREER.search(f"{subject} {body[:6000]}") or _is_portal(sender)):
                continue
            listed = _configured_employer(sender, employers) or _is_portal(sender)
            if not listed and kind not in _ANSWER_KINDS:
                continue  # a shop or bank that is also an employer asks things of customers too
            path = _record_path(root, message_id)
            if refile and path.exists():
                ticked = "- [x]" in path.read_text(encoding="utf-8").lower()
                filing.append((uid, f"{kind}:done" if ticked else kind))
            if path.exists() and "- Action link:" in path.read_text(encoding="utf-8"):
                continue
            received = stamp.date()
            message = CareerMessage(
                message_id, subject, sender, received, body, html, organization, uid, kind
            )
            if verbose:
                print(f"  Career {kind}: {organization}: {subject} -> {path}")
            if not dry_run and (created := save_action(root, message)):
                saved.append(created)
                filing.append((uid, kind))
        if file_mail and filing:
            filed = file_career_mail(
                sr, conn, list(dict.fromkeys(filing)), str(career.get("label_prefix") or "Career")
            )
            if verbose:
                print(
                    f"  Career mail filed: {filed} message(s) labelled under {career.get('label_prefix') or 'Career'}/"
                )
    return saved
