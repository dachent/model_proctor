"""P10: one ordinary run of the step, end to end, on the real stores.

The launcher gates the run, takes the lease before the first process, writes the
brief and starts the child; the child is the producer of the four replay
outputs, which writes them into the arm's outputs folder; the lease comes back
when the child is done; and the two readers a sprint's closing steps ask answer
on what the run produced.

Steps 7 to 10 of the step's section D -- the join, the collect, the gate and the
publish gate -- are not part of this test: they need a sprint's collected record
and a git tree, and they are covered by the packages that own them (`join` by
`sprint_ab`'s acceptance suite, `ab_verdict.gate` by `test_ab_verdict.py`, the
publish gate by `test_publish_gate.py`). The step document records this as PARTIAL.

Everything here is the shipped command or the shipped function: a real
`control.db` in a temp folder, the repository's own versions lock, the shipped
corpus and the shipped policy. The lock's readings are the repository's own
(`versions.lock.json`) because this machine pins no toolset; that is the one
thing CI supplies and a laptop does not.
"""
import json
import os
import sys
import tempfile
import subprocess
import unittest
from pathlib import Path

from _support import PKG, REPO_ROOT, import_package

import_package()
sys.path.insert(0, str(REPO_ROOT / "core"))
import lease_store  # noqa: E402
import replay_outputs  # noqa: E402
import run_lease  # noqa: E402

CORPUS = REPO_ROOT / "packages" / "arguspilot" / "replay_corpus" / "fixtures"
MANIFEST = REPO_ROOT / "docs" / "ab" / "manifest.json"
LOCK = REPO_ROOT / "versions.lock.json"
PERF = Path(__file__).resolve().parent / "fixtures" / "perf" / "claim_ok.json"


def proven(tree, state):
    """A repository whose shipped hook has a passing record (22c/22e, r41).

    The launch gates a run on the hook it installs: a plain folder is refused
    (22e) and only the harness's own hook counts (r41). The tree becomes a
    repository with `.githooks/pre-push`, one commit, and the record made here,
    so the gate reads it instead of probing inside the run.

    Returns the `BVH_PATH_STATE` the caller found, so it can put it back.
    """
    import shutil
    import hooks_check
    state.mkdir(parents=True, exist_ok=True)
    previous = os.environ.get("BVH_PATH_STATE")
    os.environ["BVH_PATH_STATE"] = str(state)
    (tree / ".githooks").mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / ".githooks" / "pre-push",
                 tree / ".githooks" / "pre-push")
    (tree / "README.md").write_text("a fixture" + chr(10), encoding="utf-8")

    def git(*argv):
        done = subprocess.run(["git", *argv], cwd=str(tree),
                              capture_output=True, text=True, timeout=300)
        assert done.returncode == 0, done.stderr
    git("init", "-q")
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit",
        "-qm", "the base")
    git("config", "core.hooksPath", ".githooks")
    git("config", "bvh.harness", str(REPO_ROOT))
    body = hooks_check.record(str(tree))
    assert body.get("code") is None, body
    return previous


def _restore_state(previous):
    """Put `BVH_PATH_STATE` back: a test's env never leaks into the next one."""
    if previous is None:
        os.environ.pop("BVH_PATH_STATE", None)
    else:
        os.environ["BVH_PATH_STATE"] = previous


def readings():
    """The lock's own readings: what CI installs, supplied here as a fixture."""
    lock = json.loads(LOCK.read_text(encoding="utf-8"))
    return {name: {"version": entry["version"], "sha256": entry.get("sha256")}
            for name, entry in lock["components"].items()}


def sha256(path):
    import hashlib
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def tree_hash(directory):
    """The lock's whole-tree hash, computed here independently of the module."""
    import hashlib
    digest = hashlib.sha256()
    entries = []
    for dirpath, _dirs, names in os.walk(str(directory)):
        for name in names:
            path = Path(dirpath) / name
            entries.append((str(path.relative_to(directory)).replace(os.sep, "/"),
                            sha256(path)))
    for rel, sha in sorted(entries):
        digest.update(rel.encode("utf-8"))
        digest.update(bytes([0]))
        digest.update(sha.encode("utf-8"))
        digest.update(bytes([10]))
    return digest.hexdigest()


def pinned(root):
    """`(lock_path, environ)` for a run whose skills source is this fixture.

    RUN-4 pins every child's skills; the test brings an invented skills tree and
    a lock that states its hashes (the repository's own lock, its pins replaced),
    so nothing here reads the plugin installed on the machine.
    """
    skills_root = root / "kimi" / "skills"
    source = (skills_root.parent / "plugins" / "managed" / "superpowers"
              / "skills")
    lock = json.loads(LOCK.read_text(encoding="utf-8"))
    skills = {}
    for name in sorted(lock["pins"]["skills"]):
        folder = source / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text(
            "---\nname: %s\ndescription: a fixture skill\n---\n\n# %s\n\n"
            "An invented body: no workstation's plugin is read.\n"
            % (name, name), encoding="utf-8", newline="\n")
        skills[name] = {"sha256": sha256(folder / "SKILL.md"),
                        "tree_sha256": tree_hash(folder)}
    lock["pins"] = {"roles": lock["pins"]["roles"], "skills": skills}
    path = root / "versions.fixture.json"
    path.write_text(json.dumps(lock, indent=2, sort_keys=True),
                    encoding="utf-8", newline="\n")
    return path, dict(os.environ, PYTHONIOENCODING="utf-8",
                      BVH_PATH_SKILLS=str(skills_root))


def run(args, cwd):
    return subprocess.run([sys.executable, "-B", str(PKG / args[0]), *args[1:]],
                          cwd=str(cwd), capture_output=True, text=True, timeout=600,
                          env=dict(os.environ, PYTHONIOENCODING="utf-8"))


class OrdinaryRun(unittest.TestCase):
    def test_the_ordinary_run(self):
        """One run: gate, lease, brief, child, the four files, release, two readers."""
        with tempfile.TemporaryDirectory(prefix="s10-run-") as folder:
            root = Path(folder)
            tree = root / "tree"
            tree.mkdir()
            out = root / "out"
            database = root / "control.db"
            previous = proven(tree, root / "state")
            self.addCleanup(_restore_state, previous)
            lock, environ = pinned(root)
            report = run_lease.start(
                [sys.executable, str(PKG / "replay_outputs.py"), "produce",
                 "--corpus", str(CORPUS), "--out", str(out)],
                kind="suite", owner="lane-s10", db=database, tree=tree,
                ttl_seconds=600, observed=readings(), lock=lock,
                environ=environ)
            self.assertTrue(report["ok"], report)
            self.assertTrue(report["released"], report)

            # the four files, at the paths the manifest names, by what is in them
            named = json.loads(MANIFEST.read_text(encoding="utf-8"))["outputs"]
            written = sorted(path.relative_to(out).as_posix()
                             for path in (out / "replay").glob("*.json"))
            self.assertEqual(written, sorted(named))
            digest = replay_outputs.corpus_digest(CORPUS)
            steps = {"r1": "S2", "r3": "S6", "r4": "S7a", "r12": "S7a"}
            for path in written:
                document = json.loads((out / path).read_text(encoding="utf-8"))
                family = document["family"]
                self.assertEqual(document["corpus_sha256"], digest,
                                 "%s does not name the corpus it was run on" % path)
                self.assertEqual(document["verdict"], "not_measured", path)
                self.assertEqual(document["owner_step"], steps[path[7:-5]], path)
                self.assertIn("no detector", document["reason"], path)
                self.assertEqual(document["cases"][0]["status"], "not_measured")
                self.assertNotIn('"text"', (out / path).read_text(encoding="utf-8"))
            self.assertTrue((out / "run.json").is_file())

            # the lease is back, and nothing is waiting for a page
            store = lease_store.LeaseStore(database)
            try:
                self.assertEqual(store.held(), [])
                self.assertEqual(store.overdue(), [])
            finally:
                store.close()
            status = run(["run_lease.py", "status", "--db", str(database),
                          "--json"], tree)
            self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
            page = json.loads(status.stdout)
            self.assertEqual(page["held"], [], page)
            self.assertEqual(page["overdue"], [], page)

        # the A/B may be measured, and a claim that rests on a pair stands
        with tempfile.TemporaryDirectory(prefix="s10-ask-") as folder:
            policy = subprocess.run(
                [sys.executable, "-B", str(PKG / "ab_spec.py"), "--check-policy",
                 str(PKG / "ab_policy.json")],
                capture_output=True, text=True, timeout=600)
            self.assertEqual(policy.returncode, 0, policy.stdout + policy.stderr)
            self.assertTrue(json.loads(policy.stdout)["ok"])
            claim = run(["perf_claim.py", "check", "--claim", str(PERF),
                         "--store", str(Path(folder) / "no-store-here.db")],
                        folder)
            # a claim is about a measurement the store holds, and this run made
            # none: the reader says so by name rather than passing
            self.assertEqual(claim.returncode, 1, claim.stdout + claim.stderr)
            self.assertEqual(json.loads(claim.stdout)["code"], "perf_unpaired")


if __name__ == "__main__":
    unittest.main()
