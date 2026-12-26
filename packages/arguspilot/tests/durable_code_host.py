#!/usr/bin/env python3
"""durable_code_host — the strict code host on one file, so it outlives a process.

`adapter_doubles.StrictCodeHost` keeps refs, pull requests, runs and approvals in
its own memory, and it has no `changed_paths`, `commit_message`, `pr_text`,
`approvals_at` or `check_authors`: a bar driven through it cannot read the
decision surface at all. This is the same host with its state in one JSON file
that every process reads, plus the reads the merge bar takes.

The file is the world's one remote:

* **one lock** (`<state>.lock`, a Windows byte lock) around every
  read-modify-write, so two processes cannot lose each other's approvals; a save
  is a temporary file and `os.replace`, so a kill during a write leaves the old
  file whole;
* **a reply delay** in a side file beside the state (`<state>.delay`), so a
  smoke can kill a reader after a write landed and before its reply was read;
* **the decision surface** the bar reads: refs and heads, trees, blobs, runs per
  commit with their jobs, required checks per ref, the settings each ref states,
  approvals per PR and head, and the texts the bar scans.

The seed is the S7a kit's own (`tests/gov_kit.py`'s base branch and one
descendant), plus whatever the caller adds. A config names this double by its
path under the key `fake_code_host`, the same way `fake_tracker` names the
tracker file; the `fake` family in `gov/adapters.py` needs that one line to load
it (this module does not edit the governor).

Stdlib only, Python 3.10.
"""
import contextlib
import hashlib
import json
import os
import time
from dataclasses import asdict
from pathlib import Path

import interfaces as ifc

DELAY_SUFFIX = ".delay"
LOCK_SUFFIX = ".lock"
OPEN = ("open", "opened")


def delay_path(path):
    return Path(str(path) + DELAY_SUFFIX)


def _sha(text):
    return hashlib.sha256(str(text or "").encode("utf-8", "surrogatepass")
                          ).hexdigest()


def _pr(row):
    return ifc.PrView(
        repo=row.get("repo") or "example/mission",
        number=int(row["number"]), head_ref=row["head_ref"],
        head_sha=row["head_sha"], base_ref=row["base_ref"],
        base_sha=row.get("base_sha") or "",
        author_id=row.get("author_id") or "agent-bot",
        state=row.get("state") or "open",
        mergeable=bool(row.get("mergeable", True)),
        merge_sha=row.get("merge_sha"), approvals=tuple(row.get("approvals") or ()),
        checks=tuple(row.get("checks") or ()))


class JsonCodeHost:
    """The strict host, its state in one JSON file (one writer at a time)."""

    def __init__(self, path):
        self.path = Path(os.path.abspath(str(path)))
        if self.path.is_file():
            self._load()
        else:
            self._blank()
            self._save()

    # -- persistence -------------------------------------------------------
    def _blank(self):
        self.refs = {}
        self.shas = set()
        self.parents = {}
        self.trees = {}
        self.blobs = {}
        self.messages = {}
        self.prs = {}
        self.runs = {}
        self.settings = {}
        self.required = {}
        self.approvals = {}
        self.keys = {}
        self.comments = {}
        self.changed = {}
        self.check_authors_map = {}
        self.writes = []

    def _dump(self):
        return {"refs": dict(self.refs), "shas": sorted(self.shas),
                "parents": {key: list(value) for key, value in self.parents.items()},
                "trees": dict(self.trees),
                "blobs": {"%s\u001f%s" % pair: value.decode("utf-8", "replace")
                          for pair, value in self.blobs.items()},
                "messages": dict(self.messages),
                "prs": {str(key): dict(value) for key, value in self.prs.items()},
                "runs": {key: [asdict(one) for one in value]
                         for key, value in self.runs.items()},
                "settings": {key: [asdict(one) for one in value]
                             for key, value in self.settings.items()},
                "required": {key: list(value) for key, value in self.required.items()},
                "approvals": {key: [list(one) for one in value]
                              for key, value in self.approvals.items()},
                "keys": {key: asdict(value) for key, value in self.keys.items()},
                "comments": {str(key): [dict(one) for one in value]
                             for key, value in self.comments.items()},
                "changed": {"%s\u001f%s" % pair: list(value)
                            for pair, value in self.changed.items()},
                "check_authors": dict(self.check_authors_map),
                "writes": list(self.writes)}

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        aside = self.path.with_name(self.path.name + ".tmp")
        for attempt in range(6):
            try:
                aside.write_text(json.dumps(self._dump(), indent=1, sort_keys=True),
                                 encoding="utf-8")
                os.replace(str(aside), str(self.path))
                return str(self.path)
            except OSError:
                if attempt == 5:
                    raise
                time.sleep(0.05 * (attempt + 1))

    def _load(self):
        body = json.loads(self.path.read_text(encoding="utf-8"))
        self.refs = dict(body.get("refs") or {})
        self.shas = set(body.get("shas") or ())
        self.parents = {key: tuple(value) for key, value
                        in (body.get("parents") or {}).items()}
        self.trees = dict(body.get("trees") or {})
        self.blobs = {}
        for pair, value in (body.get("blobs") or {}).items():
            sha, path = pair.split("\u001f", 1)
            self.blobs[(sha, path)] = value.encode("utf-8")
        self.messages = dict(body.get("messages") or {})
        self.prs = {int(key): dict(value) for key, value
                    in (body.get("prs") or {}).items()}
        self.runs = {key: [ifc.RunView(**one) for one in value]
                     for key, value in (body.get("runs") or {}).items()}
        self.settings = {key: [ifc.SettingView(**one) for one in value]
                         for key, value in (body.get("settings") or {}).items()}
        self.required = {key: tuple(value) for key, value
                         in (body.get("required") or {}).items()}
        self.approvals = {int(key): [tuple(one) for one in value] for key, value
                          in (body.get("approvals") or {}).items()}
        self.keys = {key: ifc.Found(**one) for key, one
                     in (body.get("keys") or {}).items()}
        self.comments = {int(key): [dict(one) for one in value] for key, value
                         in (body.get("comments") or {}).items()}
        self.changed = {}
        for pair, value in (body.get("changed") or {}).items():
            base, head = pair.split("\u001f", 1)
            self.changed[(base, head)] = tuple(value)
        self.check_authors_map = dict(body.get("check_authors") or {})
        self.writes = list(body.get("writes") or ())

    def reload(self):
        if self.path.is_file():
            self._load()
        return self

    @contextlib.contextmanager
    def _locked(self):
        lock = self.path.with_name(self.path.name + LOCK_SUFFIX)
        lock.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock, "a+b")
        held = False
        try:
            if os.name == "nt":
                import msvcrt
                for _attempt in range(1200):
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        held = True
                        break
                    except OSError:
                        time.sleep(0.02)
                if not held:
                    raise OSError("the code host's lock is held elsewhere")
            yield
        finally:
            if held:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            handle.close()

    # -- the seed ----------------------------------------------------------
    def seed(self, base_ref="integration/s3", base_sha="b" * 40,
             head_sha="a" * 40, second_sha="c" * 40, tree=None):
        """The S7a kit's base branch plus two descendants the bar can decide on."""
        with self._locked():
            self.reload()
            self.refs[base_ref] = base_sha
            for sha, parent in ((head_sha, base_sha), (second_sha, head_sha)):
                self.shas.add(sha)
                self.shas.add(parent)
                self.parents[sha] = (parent,)
                self.trees[sha] = "tree-" + sha[:12]
                self.messages[sha] = "a change"
                self.changed[(base_sha, sha)] = ("README.md",)
            self.trees[base_sha] = "tree-" + base_sha[:12]
            self.parents.setdefault(base_sha, ())
            self.blobs[(base_sha, "AGENTS.md")] = b"the base blob"
            self.blobs[(base_sha, "docs/ab/manifest.json")] = (
                b'{"schema": "bvh.ab.manifest/1", "workflows": ["suites"]}')
            self.blobs[(base_sha, ".github/workflows/suites.yml")] = (
                b"name: suites\njobs:\n  suites:\n    runs-on: fixture\n")
            self.blobs[(base_ref, "docs/ab/manifest.json")] = (
                b'{"schema": "bvh.ab.manifest/1", "workflows": ["suites"]}')
            self.blobs[(base_ref, ".github/workflows/suites.yml")] = (
                b"name: suites\njobs:\n  suites:\n    runs-on: fixture\n")
            self.blobs[(base_ref, "AGENTS.md")] = b"the base blob"
            prepush = (b'{"schema": "bvh.prepush/1", "python": "3.10", '
                       b'"workflows": {"suites": [".github/workflows/suites.yml"]}, '
                       b'"jobs": []}')
            for ref in (base_sha, base_ref):
                self.blobs[(ref, ".bvh/prepush.json")] = prepush
            self.required[base_ref] = ("suites",)
            self.settings[base_ref] = (
                ifc.SettingView("pr_only", "present", "pull request required"),
                ifc.SettingView("required_checks", "present", "suites"),
                ifc.SettingView("no_force_push", "present", "on"),
                ifc.SettingView("no_deletion", "present", "on"),
                ifc.SettingView("governor_approval", "present", "required"),
                ifc.SettingView("required_approvals", "present", "required: 1"))
            self._save()
        return self

    def add_pr(self, number, head_sha, base_ref="integration/s3",
               base_sha="b" * 40, state="open", author_id="agent-bot"):
        with self._locked():
            self.reload()
            self.prs[int(number)] = {
                "repo": "example/mission", "number": int(number),
                "head_ref": "step/%d" % int(number), "head_sha": head_sha,
                "base_ref": base_ref, "base_sha": base_sha,
                "author_id": author_id, "state": state, "mergeable": True,
                "merge_sha": None, "approvals": [], "checks": []}
            self._save()
        return self.pr_state(number)

    def add_run(self, run_id, sha, status, jobs=("suites:success",),
                started_at="2026-01-01T09:00:00Z"):
        with self._locked():
            self.reload()
            self.runs.setdefault(sha, []).append(
                ifc.RunView(run_id, sha, status, jobs=tuple(jobs),
                            started_at=started_at))
            self._save()
        return run_id

    def move_head(self, number, head_sha):
        with self._locked():
            self.reload()
            row = self.prs[int(number)]
            row["head_sha"] = head_sha
            self._save()
        return self.pr_state(number)

    # -- reads -------------------------------------------------------------
    def read_head(self, ref):
        self.reload()
        if not ref:
            raise ifc.InterfaceRefused("CodeHost", "read_head",
                                       ifc.ARGUMENT_MISSING)
        if ref not in self.refs:
            raise ifc.InterfaceRefused("CodeHost", "read_head",
                                       ifc.ADAPTER_UNKNOWN, ref)
        return self.refs[ref]

    def tree_of(self, rev):
        self.reload()
        return self.trees.get(str(rev or ""))

    def _resolve(self, rev):
        rev = str(rev or "")
        return self.refs.get(rev, rev)

    def read_blob(self, rev, path):
        self.reload()
        value = self.blobs.get((self._resolve(rev), str(path)))
        if value is None:
            raise ifc.InterfaceRefused("CodeHost", "read_blob",
                                       ifc.ADAPTER_UNKNOWN, path)
        return value

    def compare(self, base_ref, head_ref):
        self.reload()
        base, head = self._resolve(base_ref), self._resolve(head_ref)
        if not base or not head or (base not in self.shas
                                    and base not in self.refs.values()):
            raise ifc.InterfaceRefused("CodeHost", "compare",
                                       ifc.ADAPTER_UNKNOWN)
        return ifc.Compare(base_ref, head_ref, up_to_date=self._ancestor(base, head),
                           ahead=0, behind=0)

    def _ancestor(self, older, newer):
        if older == newer:
            return True
        return any(self._ancestor(older, parent)
                   for parent in self.parents.get(newer, ()))

    def changed_paths(self, base, head):
        self.reload()
        return tuple(self.changed.get((str(base), str(head)), ()))

    def commit_message(self, sha):
        self.reload()
        return self.messages.get(str(sha), "a change")

    def pr_text(self, number):
        self.reload()
        row = self.prs[int(number)]
        return (self.messages.get(row["head_sha"], "a change"), "")

    def pr_state(self, number):
        self.reload()
        row = self.prs.get(int(number))
        if row is None:
            raise ifc.InterfaceRefused("CodeHost", "pr_state",
                                       ifc.ADAPTER_UNKNOWN, number)
        view = _pr(dict(row))
        view = ifc.PrView(**dict(view.__dict__,
                                 approvals=tuple(account for account, head in
                                                 self.approvals.get(int(number), ())
                                                 if head == row["head_sha"])))
        return view

    def list_prs(self, base_ref):
        self.reload()
        return [_pr(row) for row in self.prs.values()
                if row.get("base_ref") == base_ref
                and str(row.get("state", "")).lower() in OPEN]

    def runs_for_commit(self, repo, sha):
        self.reload()
        return tuple(self.runs.get(str(sha), ()))

    def read_run(self, run_id):
        self.reload()
        for listed in self.runs.values():
            for one in listed:
                if one.run_id == run_id:
                    return one
        raise ifc.InterfaceRefused("CodeHost", "read_run", ifc.ADAPTER_UNKNOWN,
                                   run_id)

    def required_checks(self, ref):
        self.reload()
        return tuple(self.required.get(ref, ()))

    def read_settings(self, ref):
        self.reload()
        return tuple(self.settings.get(ref, ()))

    def read_pr_comments(self, number):
        self.reload()
        return tuple(self.comments.get(int(number), ()))

    def approvals_at(self, number, head):
        self.reload()
        return tuple((type("A", (), {"id": account})(), approved_head)
                     for account, approved_head in
                     self.approvals.get(int(number), ()))

    def check_authors(self, value=None, *args):
        self.reload()
        return dict(self.check_authors_map)

    def lookup_by_key(self, intent_key):
        """The answer the real hosts give: a search hit on the PR, kind `pull`.

        `GitHubHost.lookup_by_key` and `BitbucketHost.lookup_by_key` return the
        issue or pull request whose text carries the key, and never a kind named
        `approval`. The double answers the same way, so what it shows about an
        approval is what the real hosts show (see `test_bar_approval_settle.py`).
        """
        self.reload()
        if intent_key not in self.keys:
            raise ifc.InterfaceRefused("CodeHost", "lookup_by_key",
                                       ifc.KEY_LOOKUP_MISSING, intent_key)
        return ifc.Found(key=intent_key, remote_id="7", kind="pull")

    def validate_delivery(self, repo, number, expected):
        return expected

    # -- writes (the platform's own acts and the bar's approval) -----------
    def approve(self, number, expected_head, intent_key):
        with self._locked():
            self.reload()
            row = self.prs[int(number)]
            if row["head_sha"] != expected_head:
                raise ifc.InterfaceRefused("CodeHost", "approve",
                                           ifc.VERSION_CONFLICT, expected_head)
            self.approvals.setdefault(int(number), []).append(
                ["gov-bot", expected_head])
            row["approvals"] = [{"account": "gov-bot", "head": expected_head}]
            self.keys[intent_key] = ifc.Found(intent_key, "approval-%s" % number,
                                              "approval",
                                              body_hash=_sha(""))  # the approval write carries no body
            self.writes.append(["approve", int(number), expected_head, intent_key])
            self._save()
        self._delay()
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id="approval-%s" % number,
                            read_back=expected_head)

    def revoke_approval(self, number, intent_key):
        with self._locked():
            self.reload()
            self.approvals[int(number)] = [
                one for one in self.approvals.get(int(number), [])
                if one[0] != "gov-bot"]
            if int(number) in self.prs:
                self.prs[int(number)]["approvals"] = []
            self.writes.append(["revoke", int(number), intent_key])
            self._save()
        self._delay()
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id="revoke-%s" % number)

    def post_check(self, sha, name, state, summary, intent_key):
        with self._locked():
            self.reload()
            self.keys[intent_key] = ifc.Found(intent_key, name, "check")
            self.writes.append(["post_check", str(sha), name])
            self._save()
        return ifc.Delivery("posted", key=intent_key, remote_id=name)

    def _delay(self):
        try:
            raw = delay_path(self.path).read_text(encoding="utf-8").strip()
            seconds = float(json.loads(raw).get("seconds")
                            if raw.startswith("{") else raw)
        except (OSError, ValueError, AttributeError):
            return
        if seconds:
            time.sleep(max(0.0, seconds))

    def approval_rows(self):
        self.reload()
        return [{"number": number, "account": account, "head": head}
                for number, rows in self.approvals.items()
                for account, head in rows]

    def write_rows(self):
        self.reload()
        return list(self.writes)
