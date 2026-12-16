"""Shared, private GitHub response cache. The lock covers the read, refresh and atomic replacement."""

import fcntl
import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from email.parser import Parser
from pathlib import Path
from urllib.parse import quote_plus

REPO = re.compile(r"[\w-]+/(?!\.{1,2}$)[\w.-]+", re.ASCII)


class GitHubError(RuntimeError):
    pass


def _read(path, scope):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("scope") == scope:
            return data
    except (FileNotFoundError, ValueError):
        pass
    return {}


def _write(path, scope, **data):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(dict(data, scope=scope), f)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _fresh(record, interval):
    checked = record.get("checked")
    return isinstance(checked, (int, float)) and 0 <= time.time() - checked < interval


def _get(gh, url, previous, extract):
    etag = previous.get("etag")
    headers = ["-H", f"If-None-Match: {etag}"] if etag else []
    out = gh("api", "-i", url, *headers)
    head, _, body = out.stdout.replace("\r\n", "\n").partition("\n\n")
    status, _, fields = head.partition("\n")
    # gh exits nonzero on a 304. There is no body and Link may be absent.
    if etag and re.match(r"HTTP/\S+ 304\b", status):
        return previous
    if out.returncode or not re.match(r"HTTP/\S+ 200\b", status):
        reason = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", out.stderr).strip()
        raise GitHubError(f"gh api {url}: {reason[:300] or status}")
    response = Parser().parsestr(fields)
    try:
        rows = extract(json.loads(body))
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        raise GitHubError(f"invalid REST response for {url}: {e}") from e
    return {
        "etag": response.get("etag"),
        "more": 'rel="next"' in response.get("link", ""),
        "rows": rows,
    }


def _login(data):
    login = data["login"]
    if not re.fullmatch(r"[\w-]+", login, re.ASCII):
        raise GitHubError("invalid login from gh api user")
    return login


def _hits(data):
    if data.get("incomplete_results"):
        raise GitHubError("incomplete GitHub search results")
    hits = []
    for item in data["items"]:
        repo = item["repository_url"].rsplit("/repos/", 1)[-1]
        if not REPO.fullmatch(repo):
            raise GitHubError("expected owner/name in search results")
        hits.append([repo, int(item["number"])])
    return hits


def _versions(data):
    if not isinstance(data, list):
        raise GitHubError("expected a list of open PRs")
    return [[int(pr["number"]), pr["updated_at"], pr["head"]["sha"]] for pr in data]


def _index(pages):
    return {n: (updated, sha) for page in pages for n, updated, sha in page["rows"]}


def head_checks(pr):
    if "statusCheckRollup" in pr:
        return pr["statusCheckRollup"] or {}
    # Earlier cache entries stored the rollup on each commit.
    commits = pr["commits"]["nodes"]
    return (commits[-1]["commit"].get("statusCheckRollup") or {}) if commits else {}


def viewer_requested(pr, viewer):
    return bool(pr.get("viewerLatestReviewRequest")) or any(
        (request["requestedReviewer"] or {}).get("login") == viewer
        for request in pr["reviewRequests"]["nodes"]
    )


def unsettled(pr, viewer):
    if pr["mergeable"] == "UNKNOWN" or viewer_requested(pr, viewer):
        return True
    checks = head_checks(pr)
    active = {"PENDING", "QUEUED", "IN_PROGRESS"}
    # A failed rollup may still have a queued check or a pending commit status.
    return checks.get("state") in active or any(
        group["count"] and group["state"] in active
        for groups in (checks.get("contexts") or {}).values()
        for group in groups or []
    )


@dataclass
class Cache:
    gh: Callable
    scope: str
    folder: Path
    login: str
    interval: int

    def pages(self, url, old, extract, limit=None):
        pages = []
        while True:
            i = len(pages)
            previous = old[i] if i < len(old) else {}
            endpoint = f"{url}&page={i + 1}" if i else url
            page = _get(self.gh, endpoint, previous, extract)
            pages.append(page)
            if not page["more"] or len(pages) == limit:
                return pages

    def search(self, qualifier):
        path = self.folder / f"search-{qualifier}.json"
        record = _read(path, self.scope)
        pages = record.get("pages", [])
        if not _fresh(record, self.interval):
            q = quote_plus(f"{qualifier}:@me state:open type:pr")
            url = f"search/issues?advanced_search=true&per_page=100&q={q}"
            pages = self.pages(url, pages, _hits, limit=10)
            _write(path, self.scope, checked=time.time(), pages=pages)
        return [hit for page in pages for hit in page["rows"]]

    @contextmanager
    def pulls(self, target):
        repo = target.name
        path = self.folder / (repo.lower().replace("/", "+") + ".json")
        record = _read(path, self.scope)
        old = record.get("pages", [])
        refresh = not _fresh(record, self.interval)
        url = f"repos/{repo}/pulls?state=open&per_page=100"
        pages = self.pages(url, old, _versions) if refresh else old
        checked = time.time() if refresh else record["checked"]
        versions = _index(pages)
        before = _index(old) if refresh else versions
        # Keep the updated-first window of OPEN_PRS. None marks a detail we need to fetch.
        nodes = dict.fromkeys(
            sorted(versions, key=lambda n: versions[n][0], reverse=True)
        )
        details = record.get("details", [])
        for pr in details:
            n = pr["number"]
            if n not in versions or versions[n] != before.get(n):
                continue
            if refresh and (n in target.requested or unsettled(pr, self.login)):
                continue
            nodes[n] = pr
        yield nodes
        kept = [pr for pr in nodes.values() if pr is not None]
        if refresh or len(kept) != len(details):
            _write(path, self.scope, checked=checked, pages=pages, details=kept)


@contextmanager
def locked_cache(gh, interval):
    # gh auth token is local. A login switch, host change or narrower token must miss even a fresh entry.
    auth = gh("auth", "token")
    if auth.returncode or not auth.stdout.strip():
        raise GitHubError(
            "cannot identify the active gh credential; check gh auth status or use --no-cache"
        )
    host = os.environ.get("GH_HOST") or "github.com"
    scope = hashlib.sha256(f"v1:{host}:{auth.stdout.strip()}".encode()).hexdigest()
    root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "pr-watch"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / f"{scope}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = root / f"{scope}.json"
        user = _read(path, scope)
        if _fresh(user, interval):
            login = _login({"login": user["page"]["rows"]})
        else:
            page = _get(gh, "user", user.get("page", {}), _login)
            login = page["rows"]
            _write(path, scope, checked=time.time(), page=page)
        folder = root / login
        folder.mkdir(mode=0o700, exist_ok=True)
        yield Cache(gh, scope, folder, login, interval)
