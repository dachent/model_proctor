"""PROJ-758 spine: full-ticket Jira intake.

arguspilot source: dachent/argus-pilot@591a5e2873262a1f1e14dc4b31e4882d6aea9321
source path: src/jira_intake.py
adaptations: packages/arguspilot/README.md (the port record).

read_full / verify_intake / intake_all per the shared API contract: one live
`acli jira workitem view <key> --json --fields "*all"` read, a FULL-FIELD
canonical digest (not description-only), key/digest/source binding between
the live observation and the intake record, and controlled-dict refusals --
never exceptions, never fabricated digests. An injected reader callable is
admitted only while selftest_gate is active; production refuses it.

ADF flattening and the ticket-key shape are reused from jira_plan.

Round-L CLI rule (intake-all path ONLY; the Python intake_all(keys, ...) API
is unchanged): with no positional keys and no --keys the CLI defaults to the
derived sprint key set read from selected_set.json via the shared
selected_set module (owner directive 2026-11-10: the sprint set is the live
Jira "Selected for Development" set, never the PROJ-758 spine key list;
spine.json is historical provenance only), and an explicitly supplied key
set must equal that same set else the CLI refuses with
intake_keys_incomplete. Round-L write-root confinement: intake_all
validates its write root against the same case-insensitive, resolve()-based
allowlist as council_packet.validate_out_dir (scaffold root + OS temp dirs
only) BEFORE creating the directory or writing any record; a forbidden root
is a controlled refusal that reads and writes nothing.
"""
import argparse
import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import selftest_gate
from outbound_shape import OUT_DIR_DENY, _windows_short_path
from jira_plan import TICKET_KEY_RE, text_of

ROOT = Path(__file__).parent
SOURCE = "acli view --fields *all"


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def _live_reader(key):
    """The default reader: one live acli full-field view. No output is
    printed; a nonzero exit or unparseable stdout surfaces as read_failed."""
    p = subprocess.run(
        ["acli", "jira", "workitem", "view", key, "--json", "--fields", "*all"],
        capture_output=True, text=True, encoding="utf-8", timeout=120)
    if p.returncode != 0:
        raise RuntimeError(f"acli returncode {p.returncode}")
    return json.loads(p.stdout)


def _refusal(key, reason, **extra):
    return {"key": key, "verified": False, "reason": reason, **extra}


def _sprint_keys():
    """The derived sprint key set ("Selected for Development" tickets) read
    from selected_set.json via the shared selected_set module (owner
    directive 2026-11-10: the sprint set is derived from live Jira status,
    never the PROJ-758 spine key list), or None when the module or file
    is unreadable or invalid — callers fail closed on None. The CLI
    intake-all path defaults to this set and requires an explicitly supplied
    key set to equal it; the Python intake_all(keys, ...) API is unchanged."""
    try:
        import selected_set
    except ImportError:
        return None
    try:
        keys = selected_set.keys(path=ROOT / selected_set.FILENAME)
    except Exception:
        return None
    if not isinstance(keys, list) or not keys:
        return None
    if not all(isinstance(k, str) and TICKET_KEY_RE.fullmatch(k) for k in keys):
        return None
    if len(set(keys)) != len(keys):
        return None
    return list(keys)


def validate_intake_root(path):
    """The intake write root must sit under the scaffold root or an OS temp
    dir, with the SAME case-insensitive, resolve()-based allowlist as
    council_packet.validate_out_dir: shared OUT_DIR_DENY tokens (os.path.normcase
    folds casing and both slash styles), 8.3-short spellings of the allowed
    bases, and BOTH the lexical abspath and the fully resolved realpath --
    so a junction whose realpath escapes the allowed roots refuses, as does
    any '..' collapse that lands outside them."""
    raw = str(path)
    variants = [os.path.normcase(os.path.abspath(raw)),
                os.path.normcase(os.path.realpath(raw))]
    for v in variants:
        for tok in OUT_DIR_DENY:
            if tok in v:
                return False, f"forbidden_path_token:{tok}"
    allowed = set()
    for base in (ROOT, Path(tempfile.gettempdir())):
        for p in (str(base), os.path.realpath(str(base))):
            allowed.add(os.path.normcase(p))
            short = _windows_short_path(p)
            if short:
                allowed.add(os.path.normcase(short))
    for v in variants:
        if not any(v == a or v.startswith(a + os.sep) for a in allowed):
            return False, "outside_scaffold_or_os_temp"
    return True, "ok"


def read_full(key, live=True, reader=None):
    """One live full-field read of <key> with a full-ticket digest.

    Success: {key, status, summary, description_sha256, fields_sha256,
    digest, read_at, source, verified: True, reason: "ok"} where digest ==
    fields_sha256 == sha256(json.dumps(fields, sort_keys=True)) and
    description_sha256 covers only the flattened ADF description text.
    Every refusal is a controlled dict; live=False never carries a digest.
    """
    if not isinstance(key, str) or not TICKET_KEY_RE.fullmatch(key):
        return _refusal(key, "key_invalid")
    if not live:
        return _refusal(key, "live_required")
    if reader is not None and not selftest_gate.active():
        return _refusal(key, "injected_callback_not_permitted_in_production")
    try:
        d = (reader or _live_reader)(key)
    except Exception as e:  # controlled: transport failures are refusals
        return _refusal(key, "read_failed", detail=str(e)[:200])
    if not isinstance(d, dict) or not isinstance(d.get("fields"), dict):
        return _refusal(key, "read_failed", detail="malformed_ticket_object")
    if d.get("key") != key:
        return _refusal(key, "jira_key_mismatch", returned_key=d.get("key"))
    fields = d["fields"]
    digest = hashlib.sha256(
        json.dumps(fields, sort_keys=True).encode("utf-8")).hexdigest()
    desc = text_of(fields.get("description") or {})
    return {
        "key": key,
        "status": (fields.get("status") or {}).get("name"),
        "summary": fields.get("summary"),
        "description_sha256": hashlib.sha256(desc.encode("utf-8")).hexdigest(),
        "fields_sha256": digest,
        "digest": digest,
        "read_at": _utc_now(),
        "source": SOURCE,
        "verified": True,
        "reason": "ok",
    }


def _load_intake_record(key, root):
    """Validate <root>/<KEY>.json BEFORE any live read. Returns the record
    dict, or a (reason, record_digest) refusal pair."""
    path = root / f"{key}.json"
    if not path.exists():
        return ("intake_record_missing", None)
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ("intake_record_malformed", None)
    if not isinstance(rec, dict):
        return ("intake_record_malformed", None)
    if rec.get("key") != key:
        return ("intake_record_key_mismatch", None)
    if rec.get("source") != SOURCE:
        return ("intake_record_source_mismatch", None)
    d = rec.get("digest")
    if not isinstance(d, str) or len(d) != 64 or not rec.get("read_at"):
        return ("intake_record_malformed", None)
    return (None, rec)


def _resolved_status():
    """The live sprint status the resolved set is derived from
    (selected_set.STATUS), or None when the resolver is unimportable -- callers
    fail closed rather than accepting an unverifiable membership."""
    try:
        import selected_set
        return selected_set.STATUS
    except Exception:
        return None


def verify_intake(key, live=True, intake_root=None, reader=None):
    """Record-first, then change detection by re-reading live.

    A missing/malformed/wrong-key/wrong-source record refuses WITHOUT any
    live read. With live=True the ticket must STILL carry the resolved sprint
    status (a ticket that moved out of the sprint refuses
    `ticket_not_selected` -- membership is part of what is re-observed, not
    just the body digest) and the observed full-field digest must equal the
    recorded digest; live=False is a live_required refusal.
    """
    if not isinstance(key, str) or not TICKET_KEY_RE.fullmatch(key):
        return {"verified": False, "key": key, "reason": "key_invalid",
                "digest": None}
    root = Path(intake_root) if intake_root else ROOT / "intake"
    reason, rec = _load_intake_record(key, root)
    if reason:
        return {"verified": False, "key": key, "reason": reason, "digest": None}
    if not live:
        return {"verified": False, "key": key, "reason": "live_required",
                "digest": None}
    obs = read_full(key, live=True, reader=reader)
    if not obs.get("verified"):
        return {"verified": False, "key": key,
                "reason": obs.get("reason") or "read_failed", "digest": None}
    target_status = _resolved_status()
    if not target_status:
        return {"verified": False, "key": key,
                "reason": "sprint_set_unavailable", "digest": None}
    if obs.get("status") != target_status:
        return {"verified": False, "key": key, "reason": "ticket_not_selected",
                "digest": None, "observed_status": obs.get("status")}
    if obs["digest"] != rec["digest"]:
        return {"verified": False, "key": key, "reason": "digest_mismatch",
                "digest": None, "record_digest": rec["digest"],
                "observed_digest": obs["digest"]}
    return {"verified": True, "key": key, "reason": "ok",
            "digest": rec["digest"]}


def intake_all(keys, live=True, intake_root=None, reader=None):
    """Write exactly one intake record per successfully read key.

    Each record is {key, digest, source, read_at} at <root>/<KEY>.json. A
    failed read records a refusal and fabricates nothing; live=False refuses
    every key and writes nothing (not even the directory). The write root is
    confined BEFORE any read, directory creation or record write: only the
    scaffold root and OS temp dirs are permitted (validate_intake_root), so a
    forbidden root refuses every key without touching the transport.
    """
    root = Path(intake_root) if intake_root else ROOT / "intake"
    ok_root, why_root = validate_intake_root(root)
    if not ok_root:
        return {"written": [], "count": 0,
                "refusals": [{"key": k, "reason": "intake_root_not_permitted"}
                             for k in keys],
                "intake_root_not_permitted": why_root}
    if not live:
        return {"written": [], "count": 0,
                "refusals": [{"key": k, "reason": "live_required"}
                             for k in keys]}
    if root.exists() and not root.is_dir():
        return {"written": [], "count": 0,
                "refusals": [{"key": k, "reason": "intake_root_not_a_directory"}
                             for k in keys]}
    written, refusals = [], []
    for k in keys:
        r = read_full(k, live=True, reader=reader)
        if not r.get("verified"):
            refusals.append({"key": k, "reason": r.get("reason") or "read_failed"})
            continue
        try:
            root.mkdir(parents=True, exist_ok=True)
            (root / f"{k}.json").write_text(
                json.dumps({"key": k, "digest": r["digest"],
                            "source": r["source"], "read_at": r["read_at"]},
                           indent=2, sort_keys=True) + "\n",
                encoding="utf-8")
        except OSError as exc:
            refusals.append({"key": k,
                             "reason": f"intake_write_failed: {exc}"})
            continue
        written.append(k)
    return {"written": written, "count": len(written), "refusals": refusals}


def selftest():
    """Hermetic: injected readers under this module's selftest token, OS
    temp intake roots only, no network, no acli, no writes to ROOT/intake."""
    import contextlib
    import io
    import shutil
    tmp = Path(tempfile.mkdtemp(prefix="jira_intake_test_"))
    saved_marker = os.environ.get(selftest_gate.ENV)
    os.environ[selftest_gate.ENV] = selftest_gate.mint()
    try:
        base_fields = {
            "summary": "Spine bootstrap ticket",
            "status": {"name": _resolved_status()},
            "priority": {"name": "P2"},
            "description": {"type": "doc", "version": 1,
                            "content": [{"type": "paragraph",
                                         "content": [{"type": "text",
                                                      "text": "base body"}]}]},
        }

        def mk_reader(fields, key_override=None):
            def r(key):
                return {"key": key_override or key,
                        "fields": copy.deepcopy(fields)}
            return r

        K1, K2 = "PROJ-758", "PROJ-773"

        # Full-field digest: any field change moves it, description-only
        # hash does not (digest is NOT description-derived).
        r1 = read_full(K1, live=True, reader=mk_reader(base_fields))
        assert r1["verified"] is True and r1["reason"] == "ok", r1
        assert r1["digest"] == r1["fields_sha256"] and len(r1["digest"]) == 64
        assert r1["source"] == SOURCE and r1["read_at"]
        other_field = copy.deepcopy(base_fields)
        other_field["priority"]["name"] = "P1"
        r2 = read_full(K1, live=True, reader=mk_reader(other_field))
        assert r2["verified"] is True
        assert r2["digest"] != r1["digest"], "non-description field change must move the full digest"
        assert r2["description_sha256"] == r1["description_sha256"], \
            "description unchanged, description hash must be unchanged"

        # Key binding: a reader answering for a different ticket refuses.
        bad = read_full(K1, live=True, reader=mk_reader(base_fields, key_override=K2))
        assert bad["verified"] is False and bad["reason"] == "jira_key_mismatch", bad

        # Offline never fabricates a digest.
        off = read_full(K1, live=False)
        assert off["verified"] is False and off["reason"] == "live_required", off
        assert off.get("digest") is None, off

        # Invalid / path-like keys refuse before anything else.
        for bad_key in ("PROJ-758/escape", "../PROJ-758", "OTHER-1", "", None, 758):
            rk = read_full(bad_key, live=True, reader=mk_reader(base_fields))
            assert rk["verified"] is False and rk["reason"] == "key_invalid", rk
            vk = verify_intake(bad_key, live=False)
            assert vk["verified"] is False and vk["reason"] == "key_invalid", vk

        # Reader failures are controlled refusals, not exceptions.
        def boom(key):
            raise RuntimeError("transport down")
        rf = read_full(K1, live=True, reader=boom)
        assert rf["verified"] is False and rf["reason"] == "read_failed", rf
        malformed = read_full(K1, live=True, reader=lambda k: {"no": "fields"})
        assert malformed["verified"] is False and malformed["reason"] == "read_failed", malformed

        # A missing record refuses BEFORE any live read (reader must not run).
        def must_not_run(key):
            raise AssertionError("verify_intake must not read live when the record is absent")
        miss = verify_intake(K1, live=True, intake_root=tmp / "intake_a",
                             reader=must_not_run)
        assert miss["verified"] is False and miss["reason"] == "intake_record_missing", miss

        # intake_all: exactly one record per key; live=False writes nothing.
        fresh = tmp / "intake_b"
        allr = intake_all([K1, K2], live=True, intake_root=fresh,
                          reader=mk_reader(base_fields))
        assert allr["count"] == 2 and allr["written"] == [K1, K2] \
            and allr["refusals"] == [], allr
        assert sorted(p.name for p in fresh.iterdir()) == \
            [f"{K1}.json", f"{K2}.json"], "exactly one record per key"
        rec = json.loads((fresh / f"{K1}.json").read_text(encoding="utf-8"))
        assert set(rec) == {"key", "digest", "source", "read_at"} \
            and rec["key"] == K1 and rec["source"] == SOURCE \
            and rec["digest"] == r1["digest"], rec
        # Re-running the same keys still leaves exactly one record per key.
        intake_all([K1, K1, K2], live=True, intake_root=fresh,
                   reader=mk_reader(base_fields))
        assert sorted(p.name for p in fresh.iterdir()) == \
            [f"{K1}.json", f"{K2}.json"]
        no_live = tmp / "intake_c"
        nlr = intake_all([K1, K2], live=False, intake_root=no_live)
        assert nlr == {"written": [], "count": 0,
                       "refusals": [{"key": K1, "reason": "live_required"},
                                    {"key": K2, "reason": "live_required"}]}, nlr
        assert not no_live.exists(), "live=False must not even create the root"

        # Change detection: matching re-read verifies; stale mismatch refuses.
        ok = verify_intake(K1, live=True, intake_root=fresh,
                           reader=mk_reader(base_fields))
        assert ok["verified"] is True and ok["reason"] == "ok" \
            and ok["digest"] == r1["digest"], ok
        stale = verify_intake(K1, live=True, intake_root=fresh,
                              reader=mk_reader(other_field))
        assert stale["verified"] is False and stale["reason"] == "digest_mismatch", stale
        assert stale["record_digest"] == r1["digest"] \
            and stale["observed_digest"] == r2["digest"]
        # A ticket that moved OUT of the resolved sprint status refuses even
        # though its record exists: membership is part of the live re-read.
        moved = copy.deepcopy(base_fields)
        moved["status"]["name"] = "Backlog"
        not_selected = verify_intake(K1, live=True, intake_root=fresh,
                                     reader=mk_reader(moved))
        assert not_selected["verified"] is False \
            and not_selected["reason"] == "ticket_not_selected", not_selected
        assert not_selected["observed_status"] == "Backlog", not_selected
        read_fail = verify_intake(K1, live=True, intake_root=fresh, reader=boom)
        assert read_fail["verified"] is False and read_fail["reason"] == "read_failed", read_fail
        # live=False on a good record is still live_required, never verified.
        noverify = verify_intake(K1, live=False, intake_root=fresh)
        assert noverify["verified"] is False and noverify["reason"] == "live_required", noverify

        # Record-binding negatives: wrong key, wrong source, malformed body.
        wrong_key = tmp / "intake_d"
        wrong_key.mkdir()
        (wrong_key / f"{K1}.json").write_text(json.dumps(
            {"key": K2, "digest": r1["digest"], "source": SOURCE,
             "read_at": "2026-11-10T00:00:00+00:00"}), encoding="utf-8")
        wk = verify_intake(K1, live=True, intake_root=wrong_key,
                           reader=must_not_run)
        assert wk["verified"] is False and wk["reason"] == "intake_record_key_mismatch", wk
        wrong_src = tmp / "intake_e"
        wrong_src.mkdir()
        (wrong_src / f"{K1}.json").write_text(json.dumps(
            {"key": K1, "digest": r1["digest"], "source": "handwritten",
             "read_at": "2026-11-10T00:00:00+00:00"}), encoding="utf-8")
        ws = verify_intake(K1, live=True, intake_root=wrong_src,
                           reader=must_not_run)
        assert ws["verified"] is False and ws["reason"] == "intake_record_source_mismatch", ws
        for body in ("not json {", "[1, 2]",
                     json.dumps({"key": K1, "source": SOURCE,
                                 "read_at": "x"})):  # digest missing
            bad_rec = tmp / "intake_f"
            bad_rec.mkdir(exist_ok=True)
            (bad_rec / f"{K1}.json").write_text(body, encoding="utf-8")
            br = verify_intake(K1, live=True, intake_root=bad_rec,
                               reader=must_not_run)
            assert br["verified"] is False \
                and br["reason"] == "intake_record_malformed", (body, br)

        # Owner directive 2026-11-10: the sprint key set is DERIVED from live
        # Jira status ("Selected for Development") via the shared
        # selected_set module and selected_set.json — never the PROJ-758
        # spine key list, and never a fixed count. Round-L CLI rule
        # unchanged: bare intake-all defaults to the FULL derived set; an
        # explicitly supplied key set must equal it. The Python intake_all
        # API above is unchanged. Hermetic: the CLI-default cases run
        # against a TEMP selected_set.json built through the shared module
        # itself (temp roots only, under this module's selftest token); when
        # the shared module has not landed yet (parallel pod), every
        # default-set path must fail closed with sprint_set_unavailable.
        try:
            import selected_set as selset
        except ImportError:
            selset = None

        def run_cli(argv, cli_reader):
            with contextlib.redirect_stdout(io.StringIO()) as so, \
                    contextlib.redirect_stderr(io.StringIO()) as se:
                rc = main(argv, reader=cli_reader)
            return rc, so.getvalue(), se.getvalue()

        saved_root = globals()["ROOT"]
        try:
            if selset is None:
                # Shared module absent: the default set cannot be resolved,
                # so the CLI default path refuses before any read/write.
                globals()["ROOT"] = tmp  # no selected_set.json here either
                rc, so, se = run_cli(
                    ["intake-all", "--live",
                     "--intake-root", str(tmp / "intake_cli_nomodule")],
                    must_not_run)
                assert rc == 2 and "sprint_set_unavailable" in se, (rc, se)
                assert not (tmp / "intake_cli_nomodule").exists()
                assert _sprint_keys() is None
            else:
                # A non-Selected row drops out; the digest covers exactly
                # the surviving key set.
                sel_rows = [
                    {"key": k, "fields": {"status": {"name": st}}}
                    for k, st in (
                        ("PROJ-773", selset.STATUS),
                        ("PROJ-759", selset.STATUS),
                        ("PROJ-760", selset.STATUS),
                        ("PROJ-769", selset.STATUS),
                        ("PROJ-771", selset.STATUS),
                        ("PROJ-758", "In Progress"),
                    )]
                fixture = selset.from_rows(
                    sel_rows, origin="jira_intake selftest fixture")
                sprint = fixture["keys"]
                assert sprint == ["PROJ-759", "PROJ-760",
                                  "PROJ-769", "PROJ-771",
                                  "PROJ-773"], sprint
                assert "PROJ-758" not in sprint, \
                    "a ticket not in Selected for Development must drop out"
                assert fixture["digest"] == selset.digest_for(
                    selset.STATUS, sprint), fixture
                assert fixture["count"] == len(sprint)
                setroot = tmp / "sprint_root"
                setroot.mkdir()
                setfile = setroot / selset.FILENAME
                setfile.write_text(
                    json.dumps(fixture, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")
                assert selset.keys(path=setfile) == sprint

                # _sprint_keys reads the derived set from selected_set.json
                # at the module ROOT (patched to the temp scaffold here).
                globals()["ROOT"] = setroot
                sprint = _sprint_keys()
                assert sprint == fixture["keys"], sprint
                assert all(TICKET_KEY_RE.fullmatch(k) for k in sprint)

                # Bare intake-all defaults to the FULL derived set (the
                # count follows the file — here 5, never a fixed 21).
                cli_root = tmp / "intake_cli_default"
                rc, so, se = run_cli(["intake-all", "--live",
                                      "--intake-root", str(cli_root)],
                                     mk_reader(base_fields))
                assert rc == 0 and se == "", (rc, se)
                cli_out = json.loads(so)
                assert cli_out["count"] == len(sprint) \
                    and cli_out["refusals"] == [] \
                    and cli_out["written"] == sprint, cli_out
                assert sorted(p.name for p in cli_root.iterdir()) == \
                    sorted(f"{k}.json" for k in sprint), \
                    "bare intake-all must write exactly the derived records"
                rec = json.loads(
                    (cli_root / f"{sprint[0]}.json").read_text(encoding="utf-8"))
                assert set(rec) == {"key", "digest", "source", "read_at"} \
                    and rec["key"] == sprint[0] and rec["source"] == SOURCE, rec

                # A partial explicit key set (--keys or positional) refuses
                # and writes nothing.
                part_root = tmp / "intake_cli_partial"
                rc, so, se = run_cli(["intake-all", "--live", "--keys",
                                      ",".join(sprint[:2]),
                                      "--intake-root", str(part_root)],
                                     must_not_run)
                assert rc == 2 and "intake_keys_incomplete" in se, (rc, se)
                rc, so, se = run_cli(["intake-all", "--live", sprint[0],
                                      sprint[1],
                                      "--intake-root", str(part_root)],
                                     must_not_run)
                assert rc == 2 and "intake_keys_incomplete" in se, (rc, se)
                assert not part_root.exists(), \
                    "a refused key set must write nothing"

                # An explicit FULL set in a different order is accepted.
                full_root = tmp / "intake_cli_full"
                rc, so, se = run_cli(["intake-all", "--live", "--keys",
                                      ",".join(list(reversed(sprint))),
                                      "--intake-root", str(full_root)],
                                     mk_reader(base_fields))
                assert rc == 0 and se == "", (rc, se)
                assert sorted(p.name for p in full_root.iterdir()) == \
                    sorted(f"{k}.json" for k in sprint)

                # Bare intake-all without --live refuses every default key
                # and writes nothing (existing CLI shape, over the set).
                nl_root = tmp / "intake_cli_nolive"
                rc, so, se = run_cli(["intake-all",
                                      "--intake-root", str(nl_root)],
                                     must_not_run)
                assert rc == 1, rc
                cli_out = json.loads(so)
                assert cli_out["count"] == 0 \
                    and len(cli_out["refusals"]) == len(sprint) \
                    and all(r["reason"] == "live_required"
                            for r in cli_out["refusals"]), cli_out
                assert not nl_root.exists()

                # An unreachable selected_set.json refuses the CLI default
                # path.
                globals()["ROOT"] = tmp  # no selected_set.json here
                rc, so, se = run_cli(
                    ["intake-all", "--live",
                     "--intake-root", str(tmp / "intake_cli_noset")],
                    must_not_run)
                assert rc == 2 and "sprint_set_unavailable" in se, (rc, se)
                assert not (tmp / "intake_cli_noset").exists()
                assert _sprint_keys() is None

                # A tampered selected_set.json fails closed through
                # selected_set.load (or the local key guard): wrong digest,
                # wrong count, or a foreign key each refuse the CLI default
                # path before any read or write.
                for mutate in ("digest", "count", "foreign_key"):
                    bad = dict(fixture)
                    if mutate == "digest":
                        bad["digest"] = "0" * 64
                    elif mutate == "count":
                        bad["count"] = len(sprint) + 1
                    else:  # foreign key with a MATCHING digest+count: the
                        # only violation is the key syntax itself
                        bad["keys"] = sorted(["OTHER-9"] + sprint[:-1])
                        bad["count"] = len(bad["keys"])
                        bad["digest"] = selset.digest_for(selset.STATUS,
                                                          bad["keys"])
                    (tmp / selset.FILENAME).write_text(
                        json.dumps(bad), encoding="utf-8")
                    assert _sprint_keys() is None, mutate
                    rc, so, se = run_cli(
                        ["intake-all", "--live",
                         "--intake-root", str(tmp / "intake_cli_tampered")],
                        must_not_run)
                    assert rc == 2 and "sprint_set_unavailable" in se, \
                        (mutate, rc, se)
                    assert not (tmp / "intake_cli_tampered").exists()
        finally:
            globals()["ROOT"] = saved_root
        if selset is None:
            assert _sprint_keys() is None  # module absent: fail closed
        else:
            # The real scaffold selected_set.json resolves through the
            # shared module (count follows the file, never a fixed 21).
            real = _sprint_keys()
            assert real and all(TICKET_KEY_RE.fullmatch(k) for k in real), real
            assert "PROJ-758" not in real  # spine ticket, not sprint work

        # Round-L write-root confinement: a forbidden (OneDrive-shaped) root
        # refuses BEFORE any read or write; no directory is created.
        od_root = Path("C:/Users/example-user/OneDrive - example-org/Documents/intake_root_bad")
        odr = intake_all([K1], live=True, intake_root=od_root,
                         reader=must_not_run)
        assert odr["count"] == 0 and odr["refusals"] == \
            [{"key": K1, "reason": "intake_root_not_permitted"}], odr
        assert "forbidden_path_token:" in odr["intake_root_not_permitted"], odr
        assert not od_root.exists()

        # The production checkout and the other denied roots refuse too.
        for bad in (
            "C:/Users/example-user/example-org/example-documents/workflows/example-repo/intake_x",
            "Z:/example-finance-share/intake_x",
            "Z:/example-live-output/intake_x",
            "Z:/example-backups/intake_x",
            "C:/Dev/worktrees/intake_x",
            "C:/Dev/gitdirs/intake_x",
        ):
            br = intake_all([K1], live=True, intake_root=Path(bad),
                            reader=must_not_run)
            assert br["count"] == 0 and br["refusals"] == \
                [{"key": K1, "reason": "intake_root_not_permitted"}], (bad, br)
            assert not Path(bad).exists()

        # A '..' collapse out of the scaffold root refuses.
        esc = ROOT / ".." / "intake_no_such_escape_9f3"
        esr = intake_all([K1], live=True, intake_root=esc, reader=must_not_run)
        assert esr["count"] == 0 and esr["refusals"] == \
            [{"key": K1, "reason": "intake_root_not_permitted"}], esr
        assert esr["intake_root_not_permitted"] == "outside_scaffold_or_os_temp", esr
        assert not esc.exists()

        # A junction whose realpath escapes the allowed roots refuses even
        # though its lexical path sits inside the OS temp dir.
        if os.name == "nt":
            jdir = tmp / "junction"
            jdir.mkdir()
            jlink = jdir / "escape"
            mk = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(jlink), "C:\\Dev"],
                capture_output=True, text=True)
            assert mk.returncode == 0, mk.stderr
            try:
                jr = intake_all([K1], live=True, intake_root=jlink,
                                reader=must_not_run)
                assert jr["count"] == 0 and jr["refusals"] == \
                    [{"key": K1, "reason": "intake_root_not_permitted"}], jr
                assert jr["intake_root_not_permitted"] == \
                    "outside_scaffold_or_os_temp", jr
                assert not (Path("C:/Dev") / f"{K1}.json").exists()
                rc, so, se = run_cli(["intake-all", "--live",
                                      "--intake-root", str(jlink)],
                                     mk_reader(base_fields))
                if selset is None:
                    # module absent: the default set cannot resolve first
                    assert rc == 2 and "sprint_set_unavailable" in se, \
                        (rc, se)
                else:
                    assert rc == 1, rc
                    cli_out = json.loads(so)
                    assert cli_out["count"] == 0 \
                        and len(cli_out["refusals"]) == len(_sprint_keys()), \
                        cli_out
            finally:
                jlink.rmdir()  # removes the junction point only, never the target
                shutil.rmtree(jdir, ignore_errors=True)

        # Production gate: an injected reader outside selftest_mode refuses,
        # and the refusal precedes any transport call.
        def spy(key):
            raise AssertionError("injected reader must not run in production")
        os.environ[selftest_gate.ENV] = "1"
        inj = read_full(K1, live=True, reader=spy)
        assert inj["verified"] is False \
            and inj["reason"] == "injected_callback_not_permitted_in_production", inj
        inj_all = intake_all([K1], live=True, intake_root=tmp / "intake_g",
                             reader=spy)
        assert inj_all["count"] == 0 and inj_all["refusals"] == \
            [{"key": K1, "reason": "injected_callback_not_permitted_in_production"}], inj_all
        assert not (tmp / "intake_g").exists(), "refused intake-all must write nothing"
        # Same gate at the CLI surface, over the default sprint set: every
        # key refuses, nothing is written, exit is 1 (not a crash).
        inj_cli_root = tmp / "intake_cli_inj"
        rc, so, se = run_cli(["intake-all", "--live",
                              "--intake-root", str(inj_cli_root)], spy)
        if selset is None:
            # module absent: the default set cannot resolve first
            assert rc == 2 and "sprint_set_unavailable" in se, (rc, se)
        else:
            assert rc == 1, (rc, se)
            cli_out = json.loads(so)
            assert cli_out["count"] == 0 and cli_out["written"] == [] \
                and len(cli_out["refusals"]) == len(_sprint_keys()) \
                and all(r["reason"] == "injected_callback_not_permitted_in_production"
                        for r in cli_out["refusals"]), cli_out
        assert not inj_cli_root.exists()

        print("jira_intake selftest: PASS (selected_set module "
              + ("present: derived-set battery over temp selected_set.json"
                 if selset else
                 "ABSENT: fail-closed battery only — rerun once pod 1 "
                 "lands selected_set.py") + ")")
        return 0
    finally:
        if saved_marker is None:
            os.environ.pop(selftest_gate.ENV, None)
        else:
            os.environ[selftest_gate.ENV] = saved_marker
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv=None, reader=None):
    """CLI. The optional reader is an injection point for the hermetic module
    selftest ONLY; production never passes it, and read_full refuses an
    injected reader outside selftest mode (fail closed)."""
    ap = argparse.ArgumentParser(
        prog="jira_intake.py",
        description="Full-ticket Jira intake with full-field digests.")
    ap.add_argument("--selftest", action="store_true",
                    help="run the hermetic module selftest")
    sub = ap.add_subparsers(dest="command")
    for name in ("read", "verify"):
        p = sub.add_parser(name)
        p.add_argument("--key", required=True)
        p.add_argument("--live", action="store_true")
    p_all = sub.add_parser("intake-all")
    p_all.add_argument("--live", action="store_true")
    # Round-L: --keys needs its own dest -- the positional `keys` (nargs="*")
    # shares the default dest and always overwrites the option value, which
    # previously made a --keys-only invocation silently drop the option.
    p_all.add_argument("--keys", dest="keys_opt",
                       help="comma-separated ticket keys")
    p_all.add_argument("--intake-root", default=None,
                       help="intake record root (default: intake/ under the "
                            "scaffold; confined to the scaffold root or an "
                            "OS temp dir)")
    p_all.add_argument("keys", nargs="*", help="ticket keys")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    if args.command == "read":
        out = read_full(args.key, live=args.live)
        print(json.dumps(out, indent=2, sort_keys=True))
        return 0 if out.get("verified") else 1
    if args.command == "verify":
        out = verify_intake(args.key, live=args.live)
        print(json.dumps(out, indent=2, sort_keys=True))
        return 0 if out.get("verified") else 1
    if args.command == "intake-all":
        keys = list(args.keys)
        if args.keys_opt:
            keys.extend(k.strip() for k in args.keys_opt.split(",") if k.strip())
        sprint = _sprint_keys()
        if not sprint:
            print("sprint_set_unavailable: cannot read the derived sprint "
                  "key set (Selected for Development) from selected_set.json",
                  file=sys.stderr)
            return 2
        if not keys:
            # Round-L default: bare intake-all runs the FULL derived set.
            keys = list(sprint)
        elif set(keys) != set(sprint):
            sprint_set, key_set = set(sprint), set(keys)
            missing = [k for k in sprint if k not in key_set]
            unexpected = [k for k in dict.fromkeys(keys) if k not in sprint_set]
            print(f"intake_keys_incomplete: an explicitly supplied key set "
                  f"must equal the full {len(sprint)}-key derived sprint set "
                  f"from selected_set.json (missing={missing} "
                  f"unexpected={unexpected})", file=sys.stderr)
            return 2
        out = intake_all(keys, live=args.live,
                         intake_root=args.intake_root, reader=reader)
        print(json.dumps(out, indent=2, sort_keys=True))
        return 0 if not out["refusals"] else 1
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
