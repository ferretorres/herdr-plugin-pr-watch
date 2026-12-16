"""Offline checks of PR watch (no GitHub calls)."""
import fcntl
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from cache_store import locked_cache
from pr_watch import analyse, mark_new

ME, BOB = "me", "bob"


def pr(author=ME, commits=(), comments=(), reviews=(), threads=(), decision=None, mergeable="MERGEABLE",
       checks="SUCCESS", requested=()):
    return {
        "number": 1, "title": "t", "url": "u", "isDraft": False, "updatedAt": "2026-01-09", "mergeable": mergeable,
        "reviewDecision": decision, "headRefName": "b", "author": {"login": author},
        "statusCheckRollup": {"state": checks}, "viewerLatestReviewRequest": None,
        "reviewRequests": {"nodes": [{"requestedReviewer": {"login": r}} for r in requested]},
        "commits": {"nodes": [{"commit": {"oid": f"c{i}", "committedDate": d, "authoredDate": d, "messageHeadline": "m",
                                          "author": {"user": {"login": who}, "name": who}}}
                              for i, (who, d) in enumerate(commits)]},
        "comments": {"nodes": [{"author": {"login": w}, "createdAt": d, "body": "hi", "url": f"c{d}"} for w, d in comments]},
        "reviews": {"nodes": [{"author": {"login": w}, "state": s, "submittedAt": d, "body": b, "url": f"r{d}"}
                              for w, s, d, b in reviews]},
        "reviewThreads": {"nodes": [{"isResolved": res, "isOutdated": False, "path": "f.py",
                                     "comments": {"nodes": [{"author": {"login": w}, "createdAt": d, "body": "x",
                                                             "url": f"t{d}"} for w, d in cs]}}
                                    for res, cs in threads]},
    }


kinds = lambda p: [i.kind for i in p.items]

# A comment after my last commit counts; one before it does not. Only a question or request needs me.
p = analyse(pr(commits=[(ME, "2026-01-05")], comments=[(BOB, "2026-01-04"), (BOB, "2026-01-06")]), ME, False)
assert kinds(p) == ["comment"] and p.status == "WAITING"          # "hi": read, nothing to answer
q0 = pr(commits=[(ME, "2026-01-05")], comments=[(BOB, "2026-01-06")])
q0["comments"]["nodes"][0]["body"] = "could you rename it?"
assert analyse(q0, ME, False).status == "ACTION"

# An unresolved thread whose last word is Bob's needs me at any age; resolved or answered threads do not.
p = analyse(pr(commits=[(ME, "2026-01-05")], threads=[(False, [(BOB, "2026-01-01")]),
                                                       (True, [(BOB, "2026-01-02")]),
                                                       (False, [(BOB, "2026-01-02"), (ME, "2026-01-03")])]), ME, False)
assert kinds(p) == ["thread"]

# Changes requested after my last push; a commit someone else pushed; failing checks; a conflict.
p = analyse(pr(commits=[(ME, "2026-01-01"), (BOB, "2026-01-03")], reviews=[(BOB, "CHANGES_REQUESTED", "2026-01-02", "fix")],
               checks="FAILURE", mergeable="CONFLICTING"), ME, False)
assert kinds(p) == ["review", "commit", "checks", "conflict"]

# Approved, green and mergeable with nothing else pending: READY. An approval alone is not an action.
p = analyse(pr(commits=[(ME, "2026-01-01")], reviews=[(BOB, "APPROVED", "2026-01-02", "")], decision="APPROVED"), ME, False)
assert p.status == "READY", p

# Bot comments are ignored unless asked for.
bot = pr(commits=[(ME, "2026-01-01")], comments=[("ci-bot[bot]", "2026-01-02")])
assert analyse(bot, ME, False).items == [] and kinds(analyse(bot, ME, True)) == ["comment"]

# As reviewer: a pending request, and commits pushed after my last review.
p = analyse(pr(author=BOB, commits=[(BOB, "2026-01-03")], reviews=[(ME, "COMMENTED", "2026-01-02", "q")],
               requested=[ME]), ME, False)
assert p.role == "reviewer" and kinds(p) == ["re-review", "review-request"]

# Someone rebases my commit after asking me not to push: the request still shows, as a hold.
q = pr(commits=[(ME, "2026-01-01")], comments=[(BOB, "2026-01-02")])
q["comments"]["nodes"][0]["body"] = "please don't push to this branch"
q["commits"]["nodes"][0]["commit"]["committedDate"] = "2026-01-03"   # rebased later, authored before the comment
p2 = analyse(q, ME, False)
assert kinds(p2) == ["comment"] and p2.items[0].lane == "hold"

# Lanes: a question needs a reply, an acknowledgement only a resolve, a later "done" lifts a hold.
from pr_watch import Item, lane_of
t = lambda text: Item("thread", BOB, "2026-01-02", f"f.py: {text}", "u")
assert lane_of(t("thanks, looks good now"), []) == "resolve"
assert lane_of(t("thanks, but why is the cap 1.2M?"), []) == "reply"
assert lane_of(t("this breaks the worker limits"), []) == "reply"
hold = Item("comment", BOB, "2026-01-02", "please don't push until it's done", "u")
done = Item("comment", BOB, "2026-01-03", "rebased onto dev, done", "u")
assert lane_of(hold, [hold]) == "hold" and lane_of(hold, [hold, done]) == "info"
assert lane_of(Item("review", BOB, "d", "changes requested: x", "u"), []) == "code"
assert lane_of(Item("comment", BOB, "d", "rebased onto dev, CI green", "u"), []) == "read"
assert lane_of(Item("review", BOB, "d", "review: same changes i approved, so i'm still good with this", "u"), []) == "read"
assert lane_of(Item("review", BOB, "d", "review: the description still says 1.9M", "u"), []) == "reply"
assert lane_of(Item("review", BOB, "d", "review: looks good, three things left: the parser", "u"), []) == "reply"
from pr_watch import short_name
assert short_name("Lee, Ana (Example Corp, Inc.)") == "Ana" and short_name("Ann Lee") == "Ann"
assert lane_of(Item("conflict", "git", "d", "x", "u"), []) == "code"

# Whose turn: I spoke last, so the PR waits on the requested reviewers.
w = pr(commits=[(ME, "2026-01-01")], comments=[(BOB, "2026-01-02"), (ME, "2026-01-03")], requested=["ann"])
assert "you spoke last" in analyse(w, ME, False).turn and "ann" in analyse(w, ME, False).turn

# NEW only on the first sight of an item.
p.status = "ACTION"
seen = {}
assert mark_new([p], seen, 1000, 12) == 2 and all(i.new for i in p.items)            # first sight: NEW, counted
assert mark_new([p], seen, 1000 + 3600, 12) == 0 and all(i.new for i in p.items)     # an hour later: still NEW
mark_new([p], seen, 1000 + 13 * 3600, 12)
assert not any(i.new for i in p.items)                                               # after 12 h: not NEW
print("ok")

# Watch mode keeps the top (the summary) and says how much was cut.
from pr_watch import fit_height
assert fit_height("a\nb", 10, 80) == "a\nb"
assert fit_height("\n".join("abcdef"), 4, 80).splitlines() == ["a", "b", "… 4 more lines: enlarge the pane, or run without --watch"]
assert fit_height("\n".join("abcdef"), 4, 40).splitlines()[-1] == "… 4 more lines: enlarge the pane, or ru…"   # 40 wide
print("ok")

# Rebase notes are read from any PR: "I rebased #645 and I'm rebasing #652 and #654" posted on #645.
from pr_watch import plan, rebase_notes
note = pr(comments=[(BOB, "2026-01-05T10:00:00Z")])
note["number"] = 645
note["comments"]["nodes"][0]["body"] = "btw I rebased #645 onto dev and i'm rebasing #652 and #654 rn, so please pull"
here = pr(comments=[(BOB, "2026-01-04T10:00:00Z")])
here["number"] = 646
here["comments"]["nodes"][0]["body"] = "taking the rebase of this one, please don't push to this branch"
notes = rebase_notes([note, here], ME)
assert notes[645][2] == "rebased" and notes[652][2] == "rebasing" and notes[654][2] == "rebasing", notes
assert notes[646][2] == "rebasing"

# Plan: a conflict on a PR someone is rebasing is not yours; a reply is, with the question quoted.
busy = analyse(pr(commits=[(ME, "2026-01-01T00:00:00Z")], mergeable="CONFLICTING"), ME, False)
needs, text, ask = plan(busy, (BOB, "2026-01-05T10:00:00Z", "rebasing"), ME)
assert not needs and "is rebasing" in text, text
needs, text, _ = plan(busy, None, ME)
assert needs and "merge conflict" in text
rv = pr(commits=[(ME, "2026-01-01T00:00:00Z")], reviews=[(BOB, "COMMENTED", "2026-01-02T00:00:00Z", "three things left: x")])
from datetime import datetime, timezone, timedelta
recent = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
needs, text, ask = plan(analyse(rv, ME, False), (BOB, recent, "rebased"), ME)
assert needs and text.startswith("reply to bob's review") and "pull before you push" in text and ask.kind == "review"
_, old_text, _ = plan(analyse(rv, ME, False), (BOB, "2026-01-01T12:00:00Z", "rebased"), ME)
assert "pull" not in old_text                                   # the reminder expires after a day
print("ok")

# Titles lose the branch prefix and fit the space.
from pr_watch import short_title
assert short_title("fix/4922: round prices per line, not per order", 20) == "round prices per li…"
assert short_title("Add a README", 40) == "Add a README"

# An item is "first" only in the run that first sees it.
p.items[0].key  # noqa: existing PR from above
seen2 = {}
mark_new([p], seen2, 5000, 12)
assert all(i.first for i in p.items)
for i in p.items:
    i.first = False
mark_new([p], seen2, 5100, 12)
assert not any(i.first for i in p.items)
print("ok")

# Display settings: colours, column layout, flags over saved config over defaults.
import argparse
from pr_watch import DISPLAY, action_kind, display_settings, layout, sgr
assert sgr("bold+yellow") == "\033[1;33m" and sgr("208") == "\033[38;5;208m" and sgr("none") == ""
assert sgr("#89B4FA") == "\033[38;2;137;180;250m"
try:
    sgr("sparkly"); raise AssertionError("accepted a bad colour")
except ValueError:
    pass
assert layout(["pr", "title", "action"], {"title": 10}, 40) == [("pr", 0, 5), ("title", 6, 10), ("action", 17, 22)]
flags = argparse.Namespace(columns="pr,action", width=["action=30"], color=["reply=red"], group=None, quotes=False)
cfg = {"display": {"columns": ["pr", "title"], "group": "repo", "widths": {"title": 50}, "colours": {"fix": "blue"}}}
d = display_settings(flags, cfg)
assert d["columns"] == ["pr", "action"] and d["group"] == "repo" and d["quotes"] is False       # flag, saved, flag
assert d["widths"] == {"title": 50, "action": 30} and d["colours"]["reply"] == "red" and d["colours"]["fix"] == "blue"
assert d["colours"]["you"] == DISPLAY["colours"]["you"]                                          # default kept
assert [action_kind(t) for t in ("reply to Ana's review", "update from dev (merge conflict)", "review it",
                                 "don't push: Ana is rebasing it", "waiting on Ben")] == ["reply", "fix", "review", "hold", "waiting"]
assert lane_of(t("yes, sounds good"), []) == "resolve"
print("ok")

# Per-table widths: "you.action=60" sets one table, "action=40" both; the table value wins.
from pr_watch import widths_for
flags = argparse.Namespace(columns=None, width=["action=40", "you.action=60"], color=None, group=None, quotes=None)
d = display_settings(flags, {})
assert widths_for(d, "you")["action"] == 60 and widths_for(d, "notyou")["action"] == 40
print("ok")

# What "y" copies: title, link, the action, and the whole message with its link.
from pr_watch import PullRequest, copy_text
pr_ = PullRequest(7, "fix/1: t", "https://x/7", "author", "ACTION", "", False, [], names={"bob": "Bob"})
ask_ = Item("review", "bob", "2026-01-02T10:00:00Z", "review: two things left", "https://x/7#r1", lane="reply")
assert copy_text(pr_, "reply to Bob's review", ask_).splitlines()[:3] == ["#7 fix/1: t", "https://x/7", "reply to Bob's review"]
assert copy_text(pr_, "reply", ask_).splitlines()[-2:] == ["review: two things left", "https://x/7#r1"]
print("ok")

# Agent output: structured steps with stable kinds, and the pr-watch/1 report.
from pr_watch import plan_steps, report
rv2 = analyse(pr(commits=[(ME, "2026-01-01T00:00:00Z")], mergeable="CONFLICTING",
                 reviews=[(BOB, "COMMENTED", "2026-01-02T00:00:00Z", "could you rename it?")]), ME, False)
rv2.repo = "o/r"
steps, ask = plan_steps(rv2, None, ME)
assert [(st["kind"], st["you"]) for st in steps] == [("reply", True), ("update-base", True)] and ask.who == BOB
r = report([rv2], ME, {}, None)
assert r["schema"] == "pr-watch/1" and r["counts"] == {"you": 1, "notyou": 0}
row = r["prs"][0]
assert row["needs_you"] and row["ask"]["url"] and row["mergeable"] == "CONFLICTING" and row["steps"] == steps
assert report([rv2], ME, {}, "notyou")["prs"] == []
json.dumps(r)  # plain data only
print("ok")

# Snooze: hidden while nothing new arrives; one new item wakes it.
from pr_watch import apply_snoozes, plan_steps
s1 = analyse(pr(commits=[(ME, "2026-01-01T00:00:00Z")], comments=[(BOB, "2026-01-02T00:00:00Z")]), ME, False)
s1.items[0].text = "could you check this?"; s1.items[0].lane = "reply"
keep = apply_snoozes([s1], {1: {i.key for i in s1.items}})
assert s1.snoozed and 1 in keep and not plan(s1, None, ME)[0] and plan_steps(s1, None, ME)[0][0]["kind"] == "snoozed"
s2 = analyse(pr(commits=[(ME, "2026-01-01T00:00:00Z")], comments=[(BOB, "2026-01-02T00:00:00Z"), (BOB, "2026-01-03T00:00:00Z")]), ME, False)
assert apply_snoozes([s2], {1: {s1.items[0].key}}) == {} and not s2.snoozed            # new comment: awake

# Auto-snooze: a thread whose last word predates something you posted is not "answer" any more.
th = analyse(pr(commits=[(ME, "2026-01-05T00:00:00Z")], threads=[(False, [(BOB, "2026-01-02T00:00:00Z")])]), ME, False)
th.items[0].text = "f.py: why is this here?"
from pr_watch import lane_of as _lo
assert th.items[0].lane == "posted" and not plan(th, None, ME)[0]
print("ok")

# Plain text for copying: full message, links, YOU only when asked; buttons are where the bar says.
from pr_watch import button_bar, plain_report
rv3 = analyse(pr(commits=[(ME, "2026-01-01T00:00:00Z")], reviews=[(BOB, "COMMENTED", "2026-01-02T00:00:00Z", "could you rename it? " + "x" * 300)]), ME, False)
rv3.repo, rv3.title, rv3.url = "o/r", "fix/1: rename", "https://x/1"
txt = plain_report([rv3], ME, {}, "you")
assert txt.startswith("YOU (1)") and "#1 fix/1: rename" in txt and "x" * 300 in txt and "https://x/1" in txt
assert "NOT YOU" not in txt
bar, spans = button_bar(False)
assert [k for k, _, _ in spans] == ["you", "all", "row", "text"] and bar[spans[1][1]:spans[1][2]] == "[⧉ copy all]"
print("ok")

# Drag-to-copy: colours and links are stripped; a dragged table row copies the whole PR, not the cut cells.
from pr_watch import selection_text, strip_ansi
assert strip_ansi("\x1b[1;38;5;75m#652\x1b[0m \x1b]8;;https://x\x1b\\link\x1b]8;;\x1b\\") == "#652 link"
frame = ["[⧉ copy YOU]", "\x1b[1mYOU (1)\x1b[0m", "  ● #7  t…  reply…", "  “two things…”", "footer"]
meta = [None, ("row", pr_, True, "reply to Bob's review", ask_), None]  # body line 0 = screen line 1
got = selection_text(range(1, 4), frame, [None] + meta[:1] + [meta[1], None], 0, None)
assert "#7 fix/1: t" in got and "review: two things left" in got and "https://x/7" in got, got
print("ok")


# --- review fixes (2026-11-27) ---
from pr_watch import KEYS, UNFINISHED, clean, needs_you, selection_text
# Times with an offset compare as times: 11:00+01:00 is before 10:30Z.
data = clean({"a": {"createdAt": "2026-01-02T11:00:00+01:00"}, "b": {"committedDate": "2026-01-02T10:30:00Z"}})
assert data["a"]["createdAt"] == "2026-01-02T10:00:00Z" and data["a"]["createdAt"] < data["b"]["committedDate"]
# Text from GitHub can't carry terminal codes; newlines stay.
assert clean({"title": "fix\x1b]52;c;aGk=\x07 it\nnow"})["title"] == "fix]52;c;aGk= it\nnow"
# Bots are known by their account type.
assert clean({"author": {"__typename": "Bot", "login": "coderabbitai"}})["author"]["login"] == "coderabbitai[bot]"
# A commit with no author does not crash.
na = pr(commits=[(ME, "2026-01-01T00:00:00Z")])
na["commits"]["nodes"][0]["commit"]["author"] = None
analyse(na, ME, False)
# Approved and mergeable with a harmless comment: merge it. A draft: not.
ok = pr(commits=[(ME, "2026-01-01T00:00:00Z")], comments=[(BOB, "2026-01-02T00:00:00Z")], decision="APPROVED")
ok["comments"]["nodes"][0]["body"] = "nice work"
assert analyse(ok, ME, False).status == "READY"
ok["isDraft"] = True
assert analyse(ok, ME, False).status == "WAITING"
# The bell counts only new items that need you.
rs = analyse(pr(commits=[(ME, "2026-01-05T00:00:00Z")], threads=[(False, [(BOB, "2026-01-06T00:00:00Z")])]), ME, False)
rs.items[0].lane = "resolve"
assert mark_new([rs], {}, 1, 12) == 0 and not needs_you(rs.items[0])
# "I'm rebasing #652 and #654" posted on #645 is about #652 and #654 only; "don't push" in a thread counts.
r1 = pr(comments=[(BOB, "2026-01-05T10:00:00Z")]); r1["number"] = 645
r1["comments"]["nodes"][0]["body"] = "btw I rebased #645 onto dev and i'm rebasing #652 and #654 rn"
n1 = rebase_notes([r1], ME)
assert n1[645][2] == "rebased" and n1[652][2] == "rebasing", n1
r2 = pr(threads=[(False, [(BOB, "2026-01-05T10:00:00Z")])]); r2["number"] = 9
r2["reviewThreads"]["nodes"][0]["comments"]["nodes"][0]["body"] = "please don't push, I'm on it"
assert rebase_notes([r2], ME)[9][2] == "rebasing"
# Keys: Ctrl-Up is one token (not "A" = copy all); a mouse report cut by a read is kept for the next read.
assert KEYS.findall("\x1b[1;5A") == ["\x1b[1;5A"] and KEYS.findall("\x1b[A") == ["\x1b[A"]
assert UNFINISHED.search("x\x1b[<0;20;").start() == 1 and UNFINISHED.search("x") is None
# Dragging a selection below a short list does not crash.
selection_text(range(1, 30), ["a"] * 3, [None, None], 0, None)
# Config lives in herdr's folder for this plugin; a plugin pane's HERDR_PLUGIN_CONFIG_DIR wins over the default.
import os, subprocess, types
import pr_watch
for k in ("PR_WATCH_CONFIG", "HERDR_PLUGIN_CONFIG_DIR", "XDG_CONFIG_HOME"):
    os.environ.pop(k, None)
assert pr_watch.config_path().endswith("/.config/herdr/plugins/config/ferretorres.pr-watch/config.json")
os.environ["HERDR_PLUGIN_CONFIG_DIR"] = "/x/cfg"
assert pr_watch.config_path() == "/x/cfg/config.json"
os.environ["PR_WATCH_CONFIG"] = "/y.json"
assert pr_watch.config_path() == "/y.json"
# Toast: herdr first; a toast herdr did not show (toasts off, no client) falls back; outside herdr nothing is tried.
calls, real_run = [], subprocess.run
def fake(out):
    def run(cmd, **kw):
        calls.append(cmd)
        return types.SimpleNamespace(stdout=out, returncode=0)
    return run
os.environ.pop("HERDR_PANE_ID", None); os.environ.pop("HERDR_SOCKET_PATH", None)
subprocess.run = fake("")
assert pr_watch.herdr_toast("t", "b") is False and calls == []
os.environ["HERDR_PANE_ID"] = "p1"
subprocess.run = fake('{"result":{"shown":true}}')
assert pr_watch.herdr_toast("t", "b") is True and calls[-1][:3] == ["herdr", "notification", "show"]
subprocess.run = fake('{"result":{"shown":false,"reason":"disabled"}}')
assert pr_watch.herdr_toast("t", "b") is False
subprocess.run = fake("not json")
assert pr_watch.herdr_toast("t", "b") is False
subprocess.run = real_run
# With no config, a pane started in the plugin folder (a git clone) does not watch the plugin's own repo.
os.environ.pop("PR_WATCH_CONFIG", None)
old_cwd, old_gh = os.getcwd(), pr_watch.gh
pr_watch.gh = lambda *a, **k: (_ for _ in ()).throw(AssertionError("gh called"))
os.chdir(pr_watch.HERE)
try:
    pr_watch.repos_to_watch(types.SimpleNamespace(repo=None, repos_file=None, mine=False), {})
    raise AssertionError("expected exit")
except SystemExit as e:
    assert "No repository to watch" in str(e)
finally:
    os.chdir(old_cwd); pr_watch.gh = old_gh
# One repository that can't be read is reported; the others still show. All failing is an error.
def fake_run(target, args, errors, cache=None):
    if target.name == "o/gone":
        raise pr_watch.GitHubError("can't read o/gone: check the name and your access")
    return [], "me", 0, {}


with patch.object(pr_watch, "run", fake_run), patch.object(pr_watch, "agent_links"):
    args = types.SimpleNamespace(repos_file=None, mine=False, no_cache=True)
    got = pr_watch.fetch_all(["o/ok", "o/gone"], args)
    assert got.me == "me" and got.errors == ["o/gone: can't read o/gone: check the name and your access"], got
    assert got.repos == ["o/ok"]
    try:
        pr_watch.fetch_all(["o/gone"], args)
        raise AssertionError("expected GitHubError")
    except pr_watch.GitHubError as e:
        assert "o/gone" in str(e)
    assert pr_watch.report([], "me", {}, None, got.errors)["errors"] == got.errors
print("ok")

# A narrow pane: the widest columns shrink until the table fits, so no line is wider than the pane.
# The saved widths are not changed: a wider pane shows them again.
import copy
from pr_watch import build, render
ask1 = analyse(pr(commits=[(ME, "2026-01-01T00:00:00Z")],
                  reviews=[(BOB, "COMMENTED", "2026-01-02T00:00:00Z", "could you rename the helper and split it in two?")]),
               ME, False)
ask1.number, ask1.repo = 652, "o/r"
ask1.title = "fix/4922: round prices per line, not per order, and keep the totals in sync"
ask1.agents = [{"pane": "p1", "agent": "claude", "status": "working", "match": "branch",
                "where": "billing · fix/4922 round prices per line"}]
wait1 = analyse(pr(commits=[(ME, "2026-01-01T00:00:00Z")], requested=[BOB]), ME, False)
wait1.number, wait1.repo, wait1.title = 7, "o/r", "docs: say which widths are saved"
PANES = (40, 60, 80, 100, 120)
no_flags = {"columns": None, "width": None, "color": None, "group": None, "quotes": None}
for flags in (no_flags, {**no_flags, "width": ["title=66", "you.action=84"]}):
    d = display_settings(argparse.Namespace(**flags), {})
    saved = copy.deepcopy(d)
    for pane in PANES:
        for colour in (False, True):
            lines, _ = build([ask1, wait1], ME, {}, colour, pane, d, ("o/r", 652))
            widest = max(len(strip_ansi(line)) for line in lines)
            assert widest <= pane, f"pane {pane}: the widest line is {widest} ({flags['width'] or 'default widths'})"
    assert d == saved, "the layout changed the saved widths"
cols6 = ["new", "pr", "title", "action", "agent", "age"]
for pane in PANES:
    spec = layout(cols6, {"title": 66, "action": 84}, pane - 2)   # the tables are indented by 2
    assert spec[-1][1] + spec[-1][2] < pane - 2, (pane, spec)     # the pane's last column stays free
    assert min(w for n, _, w in spec if n != "new") >= 4, (pane, spec)   # still room for "#12…"
assert {n: w for n, _, w in layout(cols6, {}, 38)}["action"] == 8   # the column that fills keeps its minimum
# The widest columns give way first: at 60 the title and the agent shrink, the PR and age columns keep their width.
at60 = {n: w for n, _, w in layout(cols6, {}, 58)}
assert (at60["title"], at60["agent"], at60["pr"], at60["age"]) == (16, 18, 5, 4), at60
# No column is shrunk below 4, however narrow the pane: the table is then wider than the pane and its lines are cut.
at20 = {n: w for n, _, w in layout(cols6, {}, 18)}
assert at20 == {"new": 1, "pr": 4, "title": 4, "action": 8, "agent": 4, "age": 4}, at20
wide = {"title": 66, "action": 84}
as_saved = {n: w for n, _, w in layout(cols6, wide, 400)}
assert as_saved["title"] == 66 and as_saved["action"] == 84 and as_saved["agent"] == 32, as_saved
assert layout(cols6, wide, 38)[-1][1] < 38 and wide == {"title": 66, "action": 84}   # shrunk on screen only
# A line with colour and link codes is cut to the pane; the codes after the cut stay, so what was opened is closed.
from pr_watch import cut_visible, paint
line = "\x1b[1m" + "x" * 50 + "\x1b[0m \x1b]8;;https://a\x1b\\link\x1b]8;;\x1b\\"
cut = cut_visible(line, 20)
assert strip_ansi(cut) == "x" * 19 + "…" and cut.endswith("…\x1b[0m\x1b]8;;https://a\x1b\\\x1b]8;;\x1b\\"), cut
assert cut_visible("short", 20) == "short" and cut_visible("x" * 50, 20) == "x" * 19 + "…"   # … says it was cut
assert cut_visible("\x1b[1m" + "x" * 20 + "\x1b[0m", 20) == "\x1b[1m" + "x" * 20 + "\x1b[0m"   # it fits: as it is
# More columns than a 40-column pane can hold: the text report and the full-screen frame are still cut to fit.
d = display_settings(argparse.Namespace(**{**no_flags, "columns": "new,repo,pr,title,who,action,agent,age"}), {})
assert max(len(strip_ansi(line)) for line in render([ask1, wait1], ME, {}, True, 40, d).splitlines()) <= 40
frame = [button_bar(True)[0]] + build([ask1, wait1], ME, {}, True, 40, d, ("o/r", 652))[0] + ["\x1b[2mfooter\x1b[0m"]
assert max(len(strip_ansi(line)) for line in frame) > 40   # eight columns need more than 40
shown = paint(frame, 40)
assert shown.startswith("\x1b[H") and shown.endswith("\x1b[J") and len(shown.split("\n")) == len(frame)
assert max(len(strip_ansi(line)) for line in shown.split("\n")) <= 39
print("ok")

# --tui on a pseudo-terminal: the real loop, with the frames it paints kept instead of shown.
import pty, sys
copied = []   # every text --tui copied in run_tui, oldest first


def run_tui(cols, rows, keys, d, prs):
    """Runs tui() in a cols x rows terminal and types `keys`, one after each frame that shows the tables.
    Returns the frames it painted (each a list of lines) and every config it saved; what it copied is added
    to `copied`. Nothing reaches the real config or the clipboard."""
    master, slave = pty.openpty()
    frames, saved, todo = [], [], list(keys) + ["q"]

    class Screen:
        def write(self, text):
            if text.startswith("\x1b[H"):
                frames.append(text[3:].split("\n"))
                assert len(frames) < 200, "the tables never showed"
                # Before GitHub is read there are no tables yet: a key the loop ignores makes it paint again.
                os.write(master, (todo.pop(0) if "YOU (" in text else "\0").encode())

        def flush(self):
            pass

    real = sys.stdin, sys.stdout, pr_watch.save_config, pr_watch.copy_to_clipboard
    sys.stdin, sys.stdout = types.SimpleNamespace(fileno=lambda: slave), Screen()
    pr_watch.save_config = lambda cfg: saved.append(copy.deepcopy(cfg))
    pr_watch.copy_to_clipboard = lambda text: copied.append(text) or True
    os.environ.update(COLUMNS=str(cols), LINES=str(rows))
    try:
        with patch.object(pr_watch, "fetch_all", return_value=pr_watch.Refresh(prs=prs, me=ME)):
            pr_watch.tui(types.SimpleNamespace(watch=300, no_colour=False, no_notify=True), d, ["o/r"], {})
    finally:
        sys.stdin, sys.stdout, pr_watch.save_config, pr_watch.copy_to_clipboard = real
        del os.environ["COLUMNS"], os.environ["LINES"]
        os.close(master), os.close(slave)
    return frames, saved


def edge_of(col, table, cols, d):
    """Where --tui shows the right edge of a column in a table header (x and y as the mouse reports them),
    and the width the column is shown at."""
    meta = build([ask1, wait1], ME, {}, True, cols, d, ("o/r", 652))[1]
    line = next(i for i, m in enumerate(meta) if m and m[0] == "header" and m[1] == table)
    x, w = next((x, w) for name, x, w in meta[line][2] if name == col)
    return 2 + x + w + 1, line + 2, w


def drag(x, y, to):
    return [f"\x1b[<0;{x};{y}M", f"\x1b[<32;{to};{y}M", f"\x1b[<0;{to};{y}m"]   # press, move, release


def header_cells(frame):
    return next(strip_ansi(line) for line in frame if "TITLE" in line).split("│")   # the YOU table comes first


def title_cell(frame):
    return header_cells(frame)[2]


def fresh():
    return display_settings(argparse.Namespace(**no_flags), {})


def kept(saved):
    """The title width of the YOU table in the last config saved (34 when it says nothing)."""
    return saved[-1]["display"]["table_widths"]["you"].get("title", 34)


# Dragging a column edge. In a pane wide enough for the saved widths, the edge follows the pointer.
d = fresh()
x, y, shown = edge_of("title", "you", 100, d)
assert shown == 34
frames, saved = run_tui(100, 14, drag(x, y, x + 1), d, [ask1, wait1])
assert saved[-1]["display"]["table_widths"] == {"you": {"title": 35}}, saved
assert title_cell(frames[-1]) == "TITLE".ljust(35)
# In a narrow pane the title is shown at 16, not at its 34. One cell wider: the pane has no room for it,
# so nothing changes on screen and the 34 stays saved (it is not replaced by what the narrow pane shows).
d = fresh()
x, y, shown = edge_of("title", "you", 60, d)
assert shown == 16
frames, saved = run_tui(60, 14, drag(x, y, x + 1), d, [ask1, wait1])
assert saved[-1]["display"]["table_widths"]["you"] == {}, saved   # nor is the 34 written down for this table only
assert widths_for(d, "you").get("title", 34) == 34 and title_cell(frames[-1]) == "TITLE".ljust(16)
frames, saved = run_tui(60, 14, drag(x, y, x + 18), d, [ask1, wait1])   # nor does a long drag to the right
assert kept(saved) == 34 and title_cell(frames[-1]) == "TITLE".ljust(16)
# Narrower: the column follows the pointer, and what is on screen is what is saved.
frames, saved = run_tui(60, 14, drag(x, y, x - 3), d, [ask1, wait1])
assert saved[-1]["display"]["table_widths"]["you"] == {"title": 13}, saved
assert title_cell(frames[-1]) == "TITLE".ljust(13)
# Narrower and back in one drag: the saved widths are as they were. The table gets no width of its own from it,
# so a width given later for both tables still reaches it.
d = fresh()
frames, saved = run_tui(60, 14, drag(x, y, x - 3)[:2] + drag(x, y, x + 2)[1:], d, [ask1, wait1])
assert saved[-1]["display"]["table_widths"] == {"you": {}}, saved
assert title_cell(frames[-3]) == "TITLE".ljust(13) and title_cell(frames[-1]) == "TITLE".ljust(16)
# The same in a pane that shows the column at its saved width.
d = fresh()
x, y, shown = edge_of("title", "you", 100, d)
frames, saved = run_tui(100, 14, drag(x, y, x - 3)[:2] + drag(x, y, x)[1:], d, [ask1, wait1])
assert saved[-1]["display"]["table_widths"] == {"you": {}}, saved
assert title_cell(frames[-3]) == "TITLE".ljust(31) and title_cell(frames[-1]) == "TITLE".ljust(34)
# A table that had a width of its own keeps that one.
d = display_settings(argparse.Namespace(**{**no_flags, "width": ["you.title=30"]}), {})
x, y, shown = edge_of("title", "you", 60, d)
assert shown == 16
frames, saved = run_tui(60, 14, drag(x, y, x - 3)[:2] + drag(x, y, x + 2)[1:], d, [ask1, wait1])
assert saved[-1]["display"]["table_widths"] == {"you": {"title": 30}}, saved
# The header gives an edge three cells to press: the bar and the one on each side of it. Out and back to the
# cell of the press saves no width from any of them, and a table with a width of its own keeps that one.
for flags, before in ({}, {}), ({"width": ["you.title=30"]}, {"title": 30}):
    for off in (-1, 1):
        d = display_settings(argparse.Namespace(**{**no_flags, **flags}), {})
        x, y, shown = edge_of("title", "you", 100, d)
        frames, saved = run_tui(100, 14, drag(x + off, y, x - 3)[:2] + drag(x, y, x + off)[1:], d, [ask1, wait1])
        assert saved[-1]["display"]["table_widths"] == {"you": before}, (flags, off, saved)
        assert title_cell(frames[-3]) == "TITLE".ljust(shown - 3) and title_cell(frames[-1]) == "TITLE".ljust(shown)
# The column that fills has no saved width to keep: dragging its edge gives it one, as in a wide pane.
d = fresh()
x, y, shown = edge_of("action", "you", 60, d)
assert shown == 8
frames, saved = run_tui(60, 14, drag(x, y, x + 6), d, [ask1, wait1])
assert saved[-1]["display"]["table_widths"]["you"] == {"action": 14}, saved
# Out and back on that edge: the column still fills, in this pane and in a wider one. A width from the drag
# would be the one this pane happened to give it.
for pane in (60, 140):
    d = fresh()
    x, y, shown = edge_of("action", "you", pane, d)
    frames, saved = run_tui(pane, 14, drag(x, y, x - 3)[:2] + drag(x, y, x)[1:], d, [ask1, wait1])
    assert saved[-1]["display"]["table_widths"] == {"you": {}}, (pane, saved)
    assert [len(header_cells(frame)[3]) for frame in (frames[-3], frames[-1])] == [shown - 3, shown], pane
# No column can be dragged wider than the pane can show: the width saved is the one on screen, for a column
# shown at its saved width and for the one that fills too. A wider pane must not find a width nobody saw.
for pane in (60, 120):
    for col, cell in (("pr", 1), ("action", 3)):
        d = fresh()
        x, y, _ = edge_of(col, "you", pane, d)
        frames, saved = run_tui(pane, 14, drag(x, y, x + 30), d, [ask1, wait1])
        header = header_cells(frames[-1])
        assert saved[-1]["display"]["table_widths"]["you"] == {col: len(header[cell])}, (pane, saved, header)
# Every frame --tui paints fits the pane, with its last column free: here the button bar and the details
# panel are wider than a 40-column pane.
frames, _ = run_tui(40, 20, ["d"], fresh(), [ask1, wait1])
assert any("drag to resize" in line for line in frames[-1])   # the details panel is open
assert max(len(strip_ansi(line)) for frame in frames for line in frame) <= 39
print("ok")

# A quote longer than the pane ends in … on screen too: --tui cuts one column earlier than the quote was fitted to.
long1 = analyse(pr(commits=[(ME, "2026-01-01T00:00:00Z")],
                   reviews=[(BOB, "COMMENTED", "2026-01-02T00:00:00Z", "could you rename " + "the helper and " * 8 + "the test?")]), ME, False)
long1.number, long1.repo, long1.title = 9, "o/r", "a long question"
frames, _ = run_tui(100, 10, [], fresh(), [long1])
quoted = next(strip_ansi(line) for line in frames[-1] if "“" in line)
assert len(quoted) == 99 and quoted.endswith("…"), quoted
print("ok")

# The details panel is where everything is read in full: in a narrow pane the title, the agent and the link
# wrap as the action and the message do, so nothing is cut. In a pane wide enough they are single lines.
from pr_watch import detail_lines
ask2 = copy.copy(ask1)
ask2.url = "https://github.com/o/r/pull/652"
row2 = next(m for m in build([ask2], ME, {}, True, 40, fresh())[1] if m and m[0] == "row")
panel = detail_lines(row2, 40)[1:]   # without its top line, the grip to drag
assert max(map(len, panel)) <= 39, panel
said = " ".join(" ".join(panel).split())
agent2 = "agent: billing · fix/4922 round prices per line — claude, working (pane p1, matched by branch)"
keys2 = "(enter: open · g: go to agent · s: snooze · esc: close)"
for whole in (f"#652 {ask2.title}", agent2, ask2.url, keys2):
    assert whole in said, (whole, panel)
panel = detail_lines(row2, 200)
assert panel[1] == f"#652 {ask2.title}" and panel[-2:] == [f"  {agent2}", f"  {ask2.url}    {keys2}"], panel
# The link is never broken: where it does not fit beside the keys it has a line of its own, however long it is.
assert f"  {ask2.url}" in detail_lines(row2, 40)
ask2.url = "https://github.com/some-long-organisation/a-quite-long-repository-name/pull/12345"
for pane in (40, 60, 100):
    panel = detail_lines(next(m for m in build([ask2], ME, {}, True, pane, fresh())[1] if m and m[0] == "row"), pane)
    assert f"  {ask2.url}" in panel and keys2 in " ".join(" ".join(panel).split()), (pane, panel)
print("ok")

# Output that goes to a file or a pipe has no pane to fit: every column keeps the width asked for.
# On a terminal the same report is fitted to it.
import io
from pr_watch import full_width
assert full_width(fresh()) == 92   # with the default columns, the narrowest pane where nothing shrinks
assert [w for _, _, w in layout(cols6, {}, 92 - 2)] == [1, 5, 34, 8, 32, 4]
assert [w for _, _, w in layout(cols6, {}, 91 - 2)] == [1, 5, 33, 8, 32, 4]
d = display_settings(argparse.Namespace(**{**no_flags, "width": ["title=80", "notyou.action=100"]}), {})
assert full_width(d) == 2 + (1 + 5 + 80 + 100 + 32 + 4) + 6


class Terminal(io.StringIO):
    def isatty(self):
        return True


def printed(stream):
    real_stdout, sys.stdout = sys.stdout, stream
    os.environ.update(COLUMNS="120", LINES="40")
    try:
        return render([ask1, wait1], ME, {}, False, d=d).splitlines()
    finally:
        sys.stdout = real_stdout
        del os.environ["COLUMNS"], os.environ["LINES"]


piped = [line.split("│") for line in printed(io.StringIO()) if "│TITLE" in line]
assert [len(cell) for cell in piped[1][2:4]] == [80, 100], piped   # NOT YOU: the title and the action as asked
assert [len(cell) for cell in piped[0][2:4]] == [80, 100], piped   # YOU: its action fills up to the same width
assert max(map(len, printed(Terminal()))) <= 120
print("ok")

# A wide character (CJK, most emoji) takes two columns on screen, so it counts as two: the columns stay under
# their headers, a cut never splits one, and no line is wider than the pane.
from pr_watch import fit, shown_width
assert shown_width("修复 a🚀") == 8 and shown_width("plain · “text”…") == 15
assert fit("ab", 4) == "ab  " and fit("abcdef", 4) == "abc…" and fit("修复价格", 8) == "修复价格"
assert fit("修复价格", 7) == "修复价…" and fit("修复价格", 6) == "修复… " and fit("修复", 6) == "修复  "
assert cut_visible("\x1b[1m🚀🚀🚀🚀\x1b[0m", 5) == "\x1b[1m🚀🚀…\x1b[0m"
wide1, wide2 = copy.copy(ask1), copy.copy(wait1)
wide1.title = "修复价格按行四舍五入而不是按订单并保持总计同步的问题"
wide2.title = "🚀🚀🚀🚀🚀🚀🚀🚀 ship the rounding fix"
for pane in PANES:
    lines = render([wide1, wide2], ME, {}, False, pane, fresh()).splitlines()
    assert max(map(shown_width, lines)) <= pane, (pane, lines)
    at = next(line for line in lines if "│ACTION" in line).index("ACTION")
    for number, action in (("#652", "reply"), ("#7", "waiting")):
        row = next(line for line in lines if number in line)
        assert shown_width(row[:row.index(action)]) == at, (pane, row)
frames, _ = run_tui(60, 14, ["d"], fresh(), [wide1, wide2])
assert max(shown_width(strip_ansi(line)) for frame in frames for line in frame) <= 59
# The details panel wraps by columns as well: in a pane narrower than the title, all of it is there, on more
# lines. So is a message with wide characters, whether it has spaces to break at or not.
from pr_watch import wrap_shown
squeezed = lambda text: "".join(text.split())
assert wrap_shown("ab cd ef", 5) == ["ab cd", "ef"] and wrap_shown("", 5, "  ") == ["  "]
assert wrap_shown("修复价格 ab", 9, "  ") == ["  修复价", "  格 ab"]
assert squeezed("".join(wrap_shown("修复 ab", 0, "  "))) == "修复ab"   # a pane with no room at all still shows it
for text in (wide1.title, "🚀 ship 修复价格按行四舍五入 the rounding fix ✅✅ today"):
    for room in range(4, 70):
        lines = wrap_shown(text, room, "  ")
        assert max(map(shown_width, lines)) <= room and squeezed("".join(lines)) == squeezed(text), (room, lines)
frames, _ = run_tui(40, 20, ["d"], fresh(), [wide1, wide2])
assert max(shown_width(strip_ansi(line)) for frame in frames for line in frame) <= 39
assert squeezed(f"#652 {wide1.title}") in squeezed("".join(strip_ansi(line) for line in frames[-1])), frames[-1]
said1 = "请把这个辅助函数改名并拆成两个然后再合并不要忘记更新测试和文档谢谢 ✅ then rebase 🚀🚀 and push it again 🙏 ok?"
wide3 = analyse(pr(commits=[(ME, "2026-01-01T00:00:00Z")], reviews=[(BOB, "COMMENTED", "2026-01-02T00:00:00Z", said1)]),
                ME, False)
wide3.number, wide3.repo, wide3.title = 8, "o/r", wide2.title
for pane in PANES:
    row3 = next(m for m in build([wide3], ME, {}, True, pane, fresh())[1] if m and m[0] == "row")
    panel = detail_lines(row3, pane)[1:]   # without its top line, the grip to drag
    assert row3[4] and max(map(shown_width, panel)) <= pane - 1, (pane, panel)
    for whole in (f"#8 {wide3.title}", said1):
        assert squeezed(whole) in squeezed("".join(panel)), (pane, whole, panel)
# Lines selected by a drag are shown in reverse, padded to the pane: by columns too, so nothing of them is cut.
y = 2 + next(i for i, m in enumerate(build([wide1, wide2], ME, {}, True, 60, fresh())[1]) if m and m[0] == "row")
frames, _ = run_tui(60, 14, drag(5, y, 5)[:1] + [f"\x1b[<32;5;{y + 1}M", f"\x1b[<0;5;{y + 1}m"], fresh(), [wide1, wide2])
marked = [strip_ansi(line) for line in frames[-2] if line.startswith("\x1b[7m")]
assert len(marked) == 2 and "#652" in marked[0] and [shown_width(line) for line in marked] == [59, 59], marked
# The row ends in its age, which grows with the clock: the fixture's own age, as its 4-column cell shows it.
assert marked[0].endswith(" " + fit(pr_watch.age("2026-01-02T00:00:00Z"), 4)), marked
assert marked[1].rstrip().endswith("two?”"), marked
print("ok")

# Lines selected by a drag are copied whole, not as the pane shows them. The link in the details panel is longer
# than a 40-column pane here: the selection is shown cut, with a … at its end, and the clipboard gets all of it.
wait2 = copy.copy(wait1)
wait2.url = "https://github.com/some-long-organisation/a-quite-long-repository-name/pull/12345"
frames, _ = run_tui(40, 20, ["d"], fresh(), [wait2])
y = 1 + next(i for i, line in enumerate(frames[-1]) if "https://" in strip_ansi(line))   # as the mouse reports it
select2 = [f"\x1b[<0;5;{y}M", f"\x1b[<32;5;{y + 1}M", f"\x1b[<0;5;{y + 1}m"]   # press on it, one line down, release
frames, _ = run_tui(40, 20, ["d"] + select2, fresh(), [wait2])
marked = strip_ansi(frames[-2][y - 1])
assert frames[-2][y - 1].startswith("\x1b[7m") and marked.endswith("…") and shown_width(marked) == 39, marked
assert copied[-1].splitlines()[0] == wait2.url and "…" not in copied[-1], copied[-1]
print("ok")


def cached_cli(*flags):
    out, err = io.StringIO(), io.StringIO()
    with patch.object(sys, "argv", ["pr_watch.py", *flags]), redirect_stdout(out), redirect_stderr(err):
        pr_watch.main()
    return out.getvalue(), err.getvalue()


def repo_response(nodes):
    data = {"viewer": {"login": ME}, "repository": {"pullRequests": {"nodes": nodes}}}
    return types.SimpleNamespace(returncode=0, stdout=json.dumps({"data": data}))


class CacheGitHub:
    """Only the gh process is fake. Each refresh reads the same on-disk cache."""
    def __init__(self):
        self.login = ME
        self.nodes = {1: q0, 2: dict(pr(), number=2)}
        self.heads = {}
        self.authored = [1]
        self.requested = []
        self.calls = []
        self.batches = []
        self.fail = ""

    def __call__(self, *args):
        if args[:2] == ("auth", "token"):
            return types.SimpleNamespace(returncode=0, stdout=f"private-token-{self.login}\n")
        if args[:2] == ("api", "graphql"):
            query = args[3]
            assert "pullRequests(" not in query, "cache should only request changed PR numbers"
            batch = [int(n) for n in re.findall(r"pullRequest\(number: (\d+)\)", query)]
            assert 0 < len(batch) <= 50
            self.batches.append(batch)
            if self.fail == "graphql":
                return types.SimpleNamespace(returncode=1, stderr="details failed")
            data = {"viewer": {"login": self.login}, "repository": {
                f"pr{n}": dict(self.nodes[n], state="OPEN") for n in batch}}
            return types.SimpleNamespace(returncode=0, stdout=json.dumps({"data": data}))

        assert args[0] == "api" and "-i" in args
        path = next(a.lstrip("/") for a in args[1:] if a.lstrip("/").startswith(("user", "repos/", "search/")))
        params = parse_qs(urlsplit(path).query)
        page = int(params.get("page", ["1"])[0])
        more, validator = False, True
        if path == "user":
            data = {"login": self.login}
        elif path.startswith("repos/"):
            assert path.lower().startswith("repos/owner/repo/pulls?")
            assert params["state"] == ["open"] and params["per_page"] == ["100"]
            ordered = sorted(self.nodes.values(), key=lambda p: p["updatedAt"], reverse=True)
            data = [{"number": p["number"], "updated_at": p["updatedAt"], "head": {"sha": self.heads.get(p["number"], "a")}}
                    for p in ordered[100 * (page - 1):100 * page]]
            more = len(self.nodes) > 100 * page
        else:
            assert path.startswith("search/issues?") and params["per_page"] == ["100"]
            query = params["q"][0]
            validator = "author:@me" in query
            assert validator or "review-requested:@me" in query
            hits = self.authored if validator else self.requested
            more = len(hits) > 100 * page
            data = {"total_count": len(hits), "items": [
                {"repository_url": "https://api.github.com/repos/Owner/Repo", "number": n}
                for n in hits[100 * (page - 1):100 * page]]}

        tag = f'W/"{hash(json.dumps(data))}"'
        conditional = next((a for a in args if a.lower().startswith("if-none-match:")), "")
        unchanged = validator and conditional == f"If-None-Match: {tag}"
        self.calls.append((path, unchanged))
        if self.fail and self.fail in path:
            return types.SimpleNamespace(returncode=1, stdout="HTTP/2.0 403 Forbidden\n\n{}", stderr="no access")
        if unchanged:
            # gh api -i can exit nonzero and omit Link on a 304.
            return types.SimpleNamespace(returncode=1, stdout="HTTP/2.0 304 Not Modified\n\n", stderr="gh: HTTP 304")
        headers = f"eTaG: {tag}\n" if validator else ""
        if more:
            headers += f'Link: <https://api.github.com/{path}&page={page + 1}>; rel="next"\n'
        return types.SimpleNamespace(returncode=0, stdout=f"HTTP/2.0 200 OK\n{headers}\n{json.dumps(data)}")


def cached_report(*flags):
    # Stop a real watch after one iteration so two callers can share its cache.
    out = io.StringIO()
    with patch.object(sys, "argv", ["pr_watch.py", "--watch", "300", "--json", *flags]), redirect_stdout(out), \
            patch.object(pr_watch.time, "sleep", side_effect=StopIteration), suppress(StopIteration):
        pr_watch.main()
    return json.loads(out.getvalue())


watch = ("--repo", "owner/repo")
with TemporaryDirectory() as folder, patch.dict(os.environ, XDG_CACHE_HOME=folder), \
        patch.object(pr_watch, "STATE_DIR", folder), patch.object(pr_watch, "agent_links"), \
        patch.object(pr_watch, "load_config", return_value={}), patch.object(pr_watch, "gh", CacheGitHub()) as api, \
        patch.object(pr_watch.time, "time", return_value=1700000000) as now:
    first = cached_report(*watch)
    assert first["counts"] == {"you": 1, "notyou": 1} and sorted(api.batches[0]) == [1, 2]
    root = Path(folder) / "pr-watch"
    repo_files = list(root.glob("*/*+*.json"))
    assert len(repo_files) == 1 and repo_files[0].stat().st_mode & 0o077 == 0
    assert not any("private-token-" in f.read_text() for f in root.rglob("*.json"))

    # A second process sees the same details, but applies its own filters and snoozes.
    api.calls.clear()
    now.return_value += 299
    assert cached_report(*watch, "--only", "you")["prs"] == [first["prs"][0]]
    assert cached_report(*watch, "--snooze", "1")["prs"][0]["snoozed"]
    assert not api.calls and len(api.batches) == 1
    now.return_value += 1
    assert cached_report(*watch, "--unsnooze", "1")["prs"] == first["prs"]
    assert any(path.startswith("repos/") and hit for path, hit in api.calls) and len(api.batches) == 1

    # A changed timestamp, a head-only push, a closed PR and a new PR.
    api.nodes[1] = dict(q0, title="updated", updatedAt="2026-01-10")
    now.return_value += 300
    assert cached_report(*watch)["prs"][0]["title"] == "updated" and api.batches[-1] == [1]
    api.heads[2] = "b"
    del api.nodes[1]
    api.nodes[3] = dict(pr(), number=3)
    now.return_value += 300
    assert [p["number"] for p in cached_report(*watch)["prs"]] == [2, 3]
    assert sorted(api.batches[-1]) == [2, 3]

    # Failed revalidation must not make stale data fresh. Missing details retry even on 304.
    now.return_value += 300
    api.fail = "pulls"
    try:
        cached_cli(*watch, "--json")
        raise AssertionError("stale repo returned after failed revalidation")
    except SystemExit as e:
        assert "no access" in str(e)
    api.heads[2] = "c"
    api.fail = "graphql"
    partial = cached_report(*watch)
    assert partial["errors"] and [p["number"] for p in partial["prs"]] == [3]
    api.fail = ""
    assert len(cached_report(*watch)["prs"]) == 2 and api.batches[-2:] == [[2], [2]]

    repo_files[0].write_text("{")
    assert len(cached_report(*watch)["prs"]) == 2 and sorted(api.batches[-1]) == [2, 3]
    api.login = BOB
    assert cached_report(*watch)["viewer"] == BOB and not cached_report(*watch)["prs"]
    assert len(list(root.glob("*/*+*.json"))) == 2
    api.login = ME
    api.calls.clear()
    assert cached_report(*watch)["viewer"] == ME and not api.calls
print("ok")


with TemporaryDirectory() as folder, patch.dict(os.environ, XDG_CACHE_HOME=folder), \
        patch.object(pr_watch, "STATE_DIR", folder), patch.object(pr_watch, "agent_links"), \
        patch.object(pr_watch, "load_config", return_value={}), patch.object(pr_watch, "gh", CacheGitHub()) as api, \
        patch.object(pr_watch.time, "time", return_value=1700000000) as now:
    # A list 304 or another PR's change must not renew an older detail.
    api.nodes = {1: pr(), 2: dict(pr(), number=2)}
    cached_report(*watch)
    now.return_value += 300
    api.heads[2] = "new"
    cached_report(*watch)
    assert api.batches[-1] == [2]
    api.nodes[1]["mergeable"] = "CONFLICTING"
    now.return_value += 1499
    assert cached_report(*watch)["counts"]["you"] == 0 and len(api.batches) == 2
    now.return_value += 1
    expired = cached_report(*watch)
    assert expired["prs"][0]["mergeable"] == "CONFLICTING", "a 30-minute detail must expire independently"
    assert api.batches[-1] == [1]
    now.return_value += 300
    cached_report(*watch)
    assert api.batches[-1] == [2]

    # r and script reads must bypass fresh details as well as revalidating the list.
    args = types.SimpleNamespace(no_cache=False, watch=300, mine=False, repos_file=None, bots=False,
                                 new_hours=12, snooze=None, unsnooze=None)
    api.nodes[1]["mergeable"] = "MERGEABLE"
    api.batches.clear()
    forced = pr_watch.fetch_all(["owner/repo"], args, force=True)
    assert api.batches == [[1, 2]] and forced.prs[0].mergeable == "MERGEABLE"
    api.nodes[1]["mergeable"] = "CONFLICTING"
    assert json.loads(cached_cli(*watch, "--json")[0])["counts"]["you"] == 1
    api.nodes[1]["mergeable"] = "MERGEABLE"
    try:
        cached_cli(*watch, "--exit-code")
        raise AssertionError("expected the script's exit status")
    except SystemExit as e:
        assert e.code == 0
    cached_report(*watch, "--exit-code")
    assert api.batches == [[1, 2]] * 3

    api.nodes[1]["mergeable"] = "CONFLICTING"
    assert "update from the base" in cached_cli(*watch)[0], "plain one-shot output must be fresh"
    assert api.batches == [[1, 2]] * 4

    # A fresh script read for #1 must leave the other pane's fresh #2 alone.
    api.batches.clear()
    assert [p["number"] for p in json.loads(cached_cli("--mine", "--json")[0])["prs"]] == [1]
    assert len(cached_report(*watch)["prs"]) == 2
    assert api.batches == [[1]], "narrow reads must not evict other watches' details"
print("ok")


with TemporaryDirectory() as folder, patch.dict(os.environ, XDG_CACHE_HOME=folder), \
        patch.object(pr_watch, "STATE_DIR", folder), patch.object(pr_watch, "agent_links"), \
        patch.object(pr_watch, "load_config", return_value={}), patch.object(pr_watch, "gh", CacheGitHub()) as api, \
        patch.object(pr_watch.time, "time", return_value=1700000000) as now:
    api.nodes = {n: dict(pr(author=BOB), number=n, updatedAt="2026-01-01") for n in range(1, 103)}
    api.nodes[102] = dict(q0, number=102)
    api.authored = [1] * 100 + [80, 101]  # 101 falls outside the one watched page.
    api.requested = [90]
    mine = cached_report("--mine")
    assert [p["number"] for p in mine["prs"]] == [1, 80, 90, 101] and mine["prs"][2]["needs_you"]
    assert sorted(api.batches[0]) == [1, 80, 90, 101]
    assert not any(path.startswith("repos/") for path, _ in api.calls)
    api.calls.clear()
    # A push between a by-number read and the first list must invalidate the old detail.
    api.heads[1] = "pushed"
    api.nodes[1]["mergeable"] = "CONFLICTING"
    both = cached_report(*watch, "--mine")
    assert [p["number"] for p in both["prs"]] == [1, 80, 90, 101, 102]
    assert len(api.calls) == 1 and "sort=updated" in api.calls[0][0] and "direction=desc" in api.calls[0][0]
    assert both["prs"][0]["mergeable"] == "CONFLICTING", "first watched list must replace pre-push details"
    assert sorted(api.batches[1] + api.batches[2]) == [*range(1, 50), 80, 90, 102]
    again = cached_report("--mine")["prs"]
    assert again[0]["mergeable"] == "CONFLICTING" and again[1:] == mine["prs"][1:] and len(api.batches) == 3
    api.calls.clear()
    now.return_value += 300
    api.requested = []
    assert [p["number"] for p in cached_report("--mine")["prs"]] == [1, 80, 101]
    assert not any(path.startswith("repos/") for path, _ in api.calls)
    assert sum(hit for path, hit in api.calls if path.startswith("search/")) == 2
    assert api.batches[-1] == [1, 80, 101]
    api.authored = list(range(1, 103))
    now.return_value += 300
    assert len(cached_report("--mine")["prs"]) == 102
    assert list(map(len, api.batches[-3:])) == [50, 50, 2]
print("ok")


# No new commit or timestamp. One failure can mask another check that is still running.
with TemporaryDirectory() as folder, patch.dict(os.environ, XDG_CACHE_HOME=folder), \
        patch.object(pr_watch, "STATE_DIR", folder), patch.object(pr_watch, "agent_links"), \
        patch.object(pr_watch, "load_config", return_value={}), patch.object(pr_watch, "gh", CacheGitHub()) as api, \
        patch.object(pr_watch.time, "time", return_value=1700000000) as now:
    head = pr(commits=[(ME, "2026-01-01")], requested=[BOB])
    api.nodes = {
        1: dict(head, statusCheckRollup={"state": "PENDING"}),
        2: dict(head, number=2, mergeable="UNKNOWN"),
        3: dict(pr(author=BOB, requested=[ME]), number=3),
        4: dict(head, number=4),
        5: dict(pr(author=BOB), number=5, viewerLatestReviewRequest={"id": "review"}),
        6: dict(pr(author=BOB), number=6),
    }
    api.requested = [6]  # --mine can find a request outside the named reviewers.
    for n, state in enumerate(("QUEUED", "IN_PROGRESS", "PENDING"), 7):
        field = "statusContextCountsByState" if state == "PENDING" else "checkRunCountsByState"
        rollup = {"state": "FAILURE", "contexts": {field: [{"state": state, "count": 1}]}}
        api.nodes[n] = dict(head, number=n, statusCheckRollup=rollup)
    api.nodes[10] = dict(head, number=10, statusCheckRollup=None)
    api.nodes[11] = dict(head, number=11)
    del api.nodes[11]["statusCheckRollup"]
    api.nodes[12] = dict(head, number=12, statusCheckRollup={"state": "EXPECTED"})
    for n, state in ((13, "WAITING"), (14, "REQUESTED")):
        rollup = {"state": "FAILURE", "contexts": {"checkRunCountsByState": [{"state": state, "count": 1}]}}
        api.nodes[n] = dict(head, number=n, statusCheckRollup=rollup)
    flags = (*watch, "--mine")
    cached_report(*flags)
    api.batches.clear()
    api.calls.clear()
    now.return_value += 299
    cached_report(*flags)
    assert not api.calls and not api.batches
    now.return_value += 1
    cached_report(*flags)
    assert api.batches == [[1, 2, 3, *range(5, 15)]], "refresh only unsettled PRs even on a 304"
    assert any(url.startswith("repos/") and hit for url, hit in api.calls)
    cached_report(*flags)
    assert len(api.batches) == 1

    # A red check and a merge conflict must appear, a withdrawn request must disappear.
    api.nodes[1] = dict(head, statusCheckRollup={"state": "FAILURE"})
    api.nodes[2]["mergeable"] = "CONFLICTING"
    api.nodes[3] = dict(pr(author=BOB), number=3)
    api.nodes[5] = dict(pr(author=BOB), number=5)
    api.requested = []
    for n in range(7, 15):
        rollup = {"state": "SUCCESS", "contexts": {
            "checkRunCountsByState": [{"state": "PENDING", "count": 0}], "statusContextCountsByState": None}}
        api.nodes[n] = dict(head, number=n, statusCheckRollup=rollup)
    now.return_value += 300
    actions = cached_report(*flags, "--only", "you")["prs"]
    assert [(p["number"], p["steps"][0]["kind"]) for p in actions] == [(1, "fix-checks"), (2, "update-base")]
    assert len(api.batches) == 2
    now.return_value += 300
    assert cached_report(*flags, "--only", "you")["prs"] == actions and len(api.batches) == 2
print("ok")


# Two credentials for one login must have independent folders and locks.
with TemporaryDirectory() as folder, patch.dict(os.environ, XDG_CACHE_HOME=folder):
    api = CacheGitHub()
    scopes = set()
    for token in ("first", "second"):
        def credential(*args, token=token):
            if args[:2] == ("auth", "token"):
                return types.SimpleNamespace(returncode=0, stdout=token)
            return api(*args)

        with locked_cache(credential, 300) as cache, (cache.folder / ".lock").open("a") as lock:
            scopes.add(cache.folder)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                raise AssertionError("credential folder not locked")
            except BlockingIOError:
                pass
    assert len(scopes) == 2, "different credentials must not share a login folder"
    assert set((Path(folder) / "pr-watch").iterdir()) == scopes
print("ok")


# Two simultaneous readers of the same cold account must share the network work.
with TemporaryDirectory() as folder, patch.dict(os.environ, XDG_CACHE_HOME=folder), \
        patch.object(pr_watch, "STATE_DIR", folder), patch.object(pr_watch, "agent_links"), \
        patch.object(pr_watch, "gh", CacheGitHub()) as api:
    args = types.SimpleNamespace(no_cache=False, watch=5, mine=True, repos_file=None, bots=False,
                                 new_hours=12, snooze=None, unsnooze=None)
    start = threading.Barrier(2)

    def poll():
        start.wait(timeout=5)
        return pr_watch.fetch_all(["owner/repo"], args, initial=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        panes = [pool.submit(poll) for _ in range(2)]
        assert all(len(pane.result().prs) == 2 for pane in panes)
    assert len(api.calls) == 4 and len(api.batches) == 1
    files = (Path(folder) / "pr-watch").rglob("*.json")
    assert all("scope" not in json.loads(path.read_text()) for path in files)
    api.heads[1] = "changed"
    with patch.object(pr_watch.time, "time", return_value=pr_watch.time.time() + 6):
        pr_watch.fetch_all(["owner/repo"], args)
    assert api.batches[-1] == [1]
print("ok")


def cli(*flags):
    return cached_cli("--no-cache", *flags)


# A file replaces the saved list even while missing or empty. Explicit flags still apply.
with TemporaryDirectory() as folder, patch.object(pr_watch, "STATE_DIR", folder), \
        patch.object(pr_watch, "load_config", return_value={"repos": ["owner/saved"]}), \
        patch.object(pr_watch, "agent_links"), patch.object(pr_watch, "gh", return_value=repo_response([])) as github:
    path = Path(folder) / "repos"
    source = ["--repos-file", str(path)]
    for contents in (None, "", "  # comment\n\n"):
        if contents is not None:
            path.write_text(contents)
        output, warnings = cli(*source, "--json")
        result = json.loads(output)
        assert result["repos"] == [] and not warnings and not github.called
        if contents is None:
            assert len(result["errors"]) == 1 and str(path) in result["errors"][0]
            assert str(path) in cli(*source)[1]
        else:
            assert not result["errors"]

    path.write_text(" # projects\nowner/repo\n\nmissing-slash\n owner/other.repo \na/b/c\nOwner/Repo\n")
    output, warnings = cli(*source, "--repo", "owner/repo", "--repo", "owner/extra", "--json")
    result = json.loads(output)
    assert result["repos"] == ["owner/extra", "owner/other.repo", "owner/repo"] and github.call_count == 3
    assert len(result["errors"]) == 2 and ":4:" in result["errors"][0] and ":6:" in result["errors"][1]
    output, warnings = cli(*source)
    assert len(warnings.splitlines()) == 2 and "0 repos" in output

    # Run two iterations of the same watch. The first repo must disappear on the second refresh.
    path.write_text("owner/first\n")
    github.reset_mock()

    def next_refresh(seconds):
        if path.read_text() == "owner/second\n":
            raise KeyboardInterrupt
        path.write_text("owner/second\n")

    with patch.object(pr_watch.time, "sleep", next_refresh):
        try:
            cli(*source, "--watch", "300")
        except KeyboardInterrupt:
            pass
    assert [c.args[-1] for c in github.call_args_list] == ["name=first", "name=second"]
print("ok")


def search_result(*hits):
    rows = [{"repository": {"nameWithOwner": repo}, "number": n} for repo, n in hits]
    return types.SimpleNamespace(returncode=0, stdout=json.dumps(rows))


def matched_response(query, *nodes):
    assert "pullRequests(" not in query
    aliases = {f"pr{p['number']}": dict(p, state=p.get("state", "OPEN")) for p in nodes
               if f"pullRequest(number: {p['number']})" in query}
    assert aliases and len(aliases) == query.count("pullRequest(number:")
    data = {"viewer": {"login": ME}, "repository": aliases}
    return types.SimpleNamespace(returncode=0, stdout=json.dumps({"data": data}))


def mine_gh(*args):
    if args[:2] == ("search", "prs"):
        assert args[args.index("--state") + 1] == "open" and int(args[args.index("--limit") + 1]) == 1000
        assert set(args[args.index("--json") + 1].split(",")) == {"repository", "number"}
        if "--author" in args:
            assert args[args.index("--author") + 1] == "@me"
            return search_result(("Owner/Repo", 1), ("owner/other", 2), ("owner/other", 2))
        assert args[args.index("--review-requested") + 1] == "@me"
        return search_result(("owner/other", 1))
    assert args[:2] == ("api", "graphql")
    reviewed = dict(pr(author=BOB, reviews=[(ME, "APPROVED", "2026-01-01", "")]), number=3)
    if "name=repo" in args:
        assert "pullRequests(" in args[3]
        return repo_response([pr(), reviewed])
    if "name=Repo" in args:
        return matched_response(args[3], pr())
    if "name=other" in args:
        return matched_response(args[3], pr(author=BOB, requested=[ME]), dict(q0, number=2))
    if "name=gone" in args:
        return types.SimpleNamespace(returncode=1, stderr="no access")
    raise AssertionError(args)


with TemporaryDirectory() as folder, patch.object(pr_watch, "STATE_DIR", folder), \
        patch.object(pr_watch, "load_config", return_value={}) as config, patch.object(pr_watch, "agent_links"), \
        patch.object(pr_watch, "gh", side_effect=mine_gh) as github:
    # A bare --mine works in the plugin folder. An old review alone is outside the two searches.
    result = json.loads(cli("--mine", "--json")[0])
    assert github.call_count == 4 and result["viewer"] == ME
    assert [(p["repo"], p["number"]) for p in result["prs"]] == [
        ("Owner/Repo", 1), ("owner/other", 1), ("owner/other", 2)]

    # Saved repos keep their usual coverage. Each search runs once and each repo is read once.
    config.return_value = {"repos": ["owner/repo"]}
    github.reset_mock()
    result = json.loads(cli("--mine", "--json")[0])
    assert github.call_count == 4 and result["repos"] == ["owner/other", "owner/repo"]
    assert result["counts"] == {"you": 2, "notyou": 2} and result["errors"] == []
    assert [(p["repo"], p["number"], p["steps"][0]["kind"]) for p in result["prs"]] == [
        ("owner/other", 1, "review"), ("owner/other", 2, "reply"),
        ("owner/repo", 1, "waiting"), ("owner/repo", 3, "waiting")]
    path = Path(folder) / "repos"
    path.write_text("owner/repo\nowner/gone\n")
    output, warnings = cli("--mine", "--repos-file", str(path), "--no-colour")
    assert "owner/gone" in warnings and "2 repos" in output and "2 need you" in output
    assert output.count("owner/other\n") == output.count("owner/repo\n") == 1
    assert "\nYOU (2)\n" in output and "\nNOT YOU (2)\n" in output
    assert "review it" in output and "reply to bob" in output

    def failed_search(*args):
        if "--author" in args:
            return types.SimpleNamespace(returncode=1, stderr="search unavailable")
        return mine_gh(*args)

    github.side_effect = failed_search
    result = json.loads(cli("--mine", "--repos-file", str(path), "--json")[0])
    assert len(result["errors"]) == 2 and "search unavailable" in str(result["errors"]) and "gone" in str(result["errors"])
    assert result["repos"] == ["owner/other", "owner/repo"] and result["counts"] == {"you": 1, "notyou": 2}

    # Search can reach beyond the repository's first 50 and the 20 named reviewers.
    # A PR closed since the search must stay out. Keep snoozes on PRs outside this view.
    def older_matches(*args):
        if "--author" in args:
            return search_result(("owner/busy", 51), ("owner/busy", 52))
        if "--review-requested" in args:
            return search_result(("owner/busy", 53))
        query = args[3]
        if "pullRequests(" in query:
            return repo_response([dict(pr(author=BOB), number=n) for n in range(1, 51)])
        assert all(f"pullRequest(number: {n})" in query for n in (51, 52, 53))
        return matched_response(query, dict(pr(mergeable="CONFLICTING"), number=51),
                                dict(pr(), number=52, state="CLOSED"), dict(pr(author=BOB), number=53))

    github.side_effect = older_matches
    pr_watch.save_snoozes("owner/busy", {4: {"before"}})
    github.reset_mock()
    result = json.loads(cli("--mine", "--repos-file", str(Path(folder) / "missing"), "--json")[0])
    assert github.call_count == 3
    assert [(p["number"], p["steps"][0]["kind"]) for p in result["prs"]] == [(51, "update-base"), (53, "review")]
    assert pr_watch.load_snoozes("owner/busy") == {4: {"before"}}
    github.reset_mock()
    watched = json.loads(cli("--mine", "--repo", "owner/busy", "--json")[0])
    assert github.call_count == 4 and watched["prs"] == result["prs"]

    # Losing the extra page must not hide a repository's regular rows.
    def failed_details(*args):
        if "--author" in args:
            return search_result(("owner/repo", 51))
        if "--review-requested" in args:
            return search_result()
        if "pullRequest(number: 51)" in args[3]:
            return types.SimpleNamespace(returncode=1, stderr="details unavailable")
        return mine_gh(*args)

    github.side_effect = failed_details
    result = json.loads(cli("--mine", "--json")[0])
    assert [p["number"] for p in result["prs"]] == [1, 3]
    assert len(result["errors"]) == 1 and "details unavailable" in result["errors"][0]

    # No repo and two failed searches is a failed refresh, not an empty inbox.
    config.return_value = {}
    github.side_effect = subprocess.TimeoutExpired("gh search prs", 60)
    try:
        cli("--mine", "--json")
        raise AssertionError("expected a failed refresh")
    except SystemExit as e:
        assert "--author" in str(e) and "--review-requested" in str(e)
print("ok")


# The first refresh stays quiet even with saved history. A new repository on the next refresh must ring.
with TemporaryDirectory() as folder, patch.object(pr_watch, "STATE_DIR", folder), patch.object(pr_watch, "agent_links"):
    requests = [("owner/first", 1)]

    def review_requests(*args):
        if "--author" in args:
            return search_result()
        if "--review-requested" in args:
            return search_result(*requests)
        number = 1 if "name=first" in args else 2
        return matched_response(args[3], dict(pr(author=BOB, requested=[ME]), number=number))

    args = types.SimpleNamespace(no_cache=True, mine=True, repos_file=None, bots=False, new_hours=12, snooze=None, unsnooze=None)
    pr_watch.save_seen("owner/first", {"prior activity": pr_watch.time.time()})
    with patch.object(pr_watch, "gh", review_requests):
        first = pr_watch.fetch_all([], args, initial=True)
        assert first.fresh == 0 and not first.prs[0].items[0].first
        requests.append(("owner/second", 2))
        second = pr_watch.fetch_all([], args, initial=False)
        assert second.fresh == 1 and [p.repo for p in second.prs if any(i.first for i in p.items)] == ["owner/second"]
        assert pr_watch.fetch_all([], args, initial=False).fresh == 0
print("ok")


# Malformed payloads are read errors. Programming errors in the decision rules must propagate.
with TemporaryDirectory() as folder, patch.object(pr_watch, "STATE_DIR", folder), patch.object(pr_watch, "agent_links"):
    args = types.SimpleNamespace(no_cache=True, mine=False, repos_file=None, bots=False, new_hours=12, snooze=None, unsnooze=None)
    for malformed in ({}, None):
        data = {"viewer": malformed, "repository": {"pullRequests": {"nodes": []}}}
        broken = types.SimpleNamespace(returncode=0, stdout=json.dumps({"data": data}))
        with patch.object(pr_watch, "gh", side_effect=[broken, repo_response([pr()])]):
            result = pr_watch.fetch_all(["owner/bad", "owner/good"], args)
            assert result.repos == ["owner/good"] and len(result.errors) == 1 and "owner/bad" in result.errors[0]
        broken_search = types.SimpleNamespace(returncode=0, stdout=json.dumps([malformed]))
        with patch.object(pr_watch, "gh", side_effect=[broken_search, search_result()]):
            errors = []
            pr_watch.search_mine({}, errors)
            assert len(errors) == 1 and "--author" in errors[0]
    for bug in (KeyError("bug"), TypeError("bug")):
        with patch.object(pr_watch, "gh", return_value=repo_response([pr()])), \
                patch.object(pr_watch, "analyse", side_effect=bug):
            try:
                pr_watch.fetch_all(["owner/repo"], args)
                raise AssertionError("expected the original error")
            except (KeyError, TypeError) as e:
                assert e is bug
print("ok")
