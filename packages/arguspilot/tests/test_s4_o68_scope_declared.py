#!/usr/bin/env python3
"""gov/scope_gate.py: what a declaration may refuse (AUT-4#2, lane F-50).

The rule this file guards is `check_declared`: an item whose accepted plan
declares paths outside the owner's ruled scope is not started (AUT-4 R11). The
outside reader (`read-x-14b.md`) refused the round that introduced it, because
the same call also refused work nobody had shown outside: a plan that *quotes*
the owner's hold or Go words, an in-scope pattern the shared matcher could not
read, and a comma inside a brace expression. Every node here runs the **shipped
tick** (`tick.Governor.run_tick()` over `gov_kit`'s temporary root and the fake
adapter family) and the governor's own report:

  * `Prose` -- the plan's text is never an owner instruction: a quoted "do not
    start" and a quoted Go example start the item they declare a path for, while
    a hold in the ticket's own text still refuses it;
  * `Patterns` -- a declaration is refused only when it can be shown outside:
    a single-level declaration under a single-level ruling starts, a recursive
    one under a single-level ruling does not, and syntax the matcher does not
    know is named (`scope_unreadable_pattern`) and starts;
  * `Protected` -- a pattern whose fixed front sits in a place a wildcard may
    not reach (J-4) is refused unless the ruling names it, and a wide pattern
    that merely contains protected files starts and is named;
  * `Nothing` -- an item that declares nothing starts, as it did before the rule.

Run: python -m unittest test_s4_o68_scope_declared -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import closure_scope  # noqa: E402
import interfaces as ifc  # noqa: E402

TICKET = adapter_doubles.TICKET
TARGET = "t-1"
UNDECLARED = "scope_undeclared"
UNREADABLE = "scope_unreadable_pattern"
CONTAINED = "scope_protected_contained"
#: The label the item declares its paths with: the owner's own `SCOPE:` line.
PLAN = ("## Implementation Plan\n"
        "Status: APPROVED\n"
        "%s"
        "1. Read the fixture.\n"
        "2. Answer with the refusal the fixture gives.\n")


def plan_text(declared=None, extra=""):
    """An accepted plan: one `SCOPE:` line when the item declares a path."""
    line = ("SCOPE: %s\n" % declared) if declared else ""
    return PLAN % (line + extra,)


class Base(GovCase):
    """One governor per root, built lazily so a test may declare before a tick."""

    def setUp(self):
        super().setUp()
        self._gov = None

    @property
    def governor(self):
        if self._gov is None:
            self._gov = GovCase.governor(self)
        return self._gov

    # -- the owner's ruling, through the register's own writer --------------
    def ruling(self, text, ruling_id="SCOPE-1", source="jira:comment:1001",
               at="2026-12-20T09:00:00"):
        return self.governor.register().record_ruling(ifc.Ruling(
            ruling_id=ruling_id, kind="scope", text=text, text_hash="",
            source_id=source, author_kind="owner", created_at=at))

    def ruled(self, *paths):
        """The owner's ruling for this ticket, naming its paths (the gate's idiom)."""
        return self.ruling("SCOPE %s: %s\n" % (TICKET, ", ".join(paths)))

    def narrow(self, *paths):
        """A newer ruling over the first one: the owner narrowed the scope."""
        return self.ruling("SCOPE %s: %s\n" % (TICKET, ", ".join(paths)),
                           ruling_id="SCOPE-2", source="jira:comment:1002",
                           at="2026-12-21T09:00:00")

    def declared(self, declared, extra=""):
        """The owner's accepted plan for the ticket, declaring these paths."""
        return self.publish(plan_text(declared, extra))

    def publish(self, text):
        """One plan text: the tracker's row and the ledger's current, agreed."""
        import ledger as ledger_module
        import plan_home
        self.plan = text
        digest = plan_home.digest_of(text)
        self.governor._raw_tracker.plans[TICKET] = ifc.PlanView(
            "comment:1", digest, "v1", text)
        store = ledger_module.Ledger(conn=self.conn)
        if self.conn.execute("SELECT 1 FROM tickets WHERE key=?",
                             (TICKET,)).fetchone() is None:
            store.create_ticket(self.conn, TICKET, "the kit's ticket", at="")
        store.record_plan(self.conn, "plan-declared", TICKET, "comment:1",
                          digest, state="VERIFIED", digest_source="owner_plan",
                          owner_source_id="acct-owner",
                          at="2026-12-24T01:00:00")
        plan_home.record_current(
            store, self.conn, TICKET, digest=digest, locator="comment:1",
            version="v1", author_source="acct-owner",
            cause="owner_plan_consumed", at="2026-12-24T01:00:00")
        return digest

    def ticket_text(self, body, title="the seeded ticket"):
        """The ticket's own text: what the owner wrote on the board."""
        self.governor._raw_tracker.tickets[TICKET] = ifc.TicketView(
            TICKET, "In Progress", 0, title=title, body=body)

    # -- the tick's own answers --------------------------------------------
    def answer(self, report):
        """(started targets, refused rows for the kit's one target)."""
        refused = [one for one in report.dispatch["refused"]
                   if one.get("target") == TARGET]
        return ([one["target"] for one in report.dispatch["started"]], refused)

    def pages(self, report, code):
        return [one for one in report.pages if one.get("code") == code]

    def named(self, report, code):
        return [one for one in report.named if one.get("code") == code]

    def sessions(self):
        return len(self.governor.host.fake.sessions)


class Prose(Base):
    """The plan's text is never an owner instruction (the reader's fault 1)."""

    def test_a_plan_that_quotes_a_hold_does_not_stop_its_item(self):
        """`do not start` in the plan's own words is prose, not the owner's hold.

        The declaration is `docs/note.md`, inside the ruling, and the plan quotes
        the sentence the owner would write on the ticket. The gate handed the
        plan's body to the shared dispatch call as the ticket's text, so the
        quotation refused the item (`go_held`) and paged the owner about words
        nobody ruled on.
        """
        self.ruled("docs/**")
        self.declared("docs/note.md",
                      "The lead's message, quoted: \"do not start %s\"\n"
                      % TICKET)
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(refused, [], report.dispatch)
        self.assertEqual(started, [TARGET], (report.dispatch, report.pages))
        self.assertEqual(self.pages(report, "go_held"), [], report.pages)
        self.assertEqual(self.sessions(), 1, "an in-scope item did not start")

    def test_a_plan_that_quotes_a_go_example_does_not_stop_its_item(self):
        """A quoted `GO` in the plan is an example, not the ticket's Go line."""
        self.ruled("docs/**")
        self.declared("docs/note.md",
                      "An example owner message: \"GO %s\"\n" % TICKET)
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(refused, [], report.dispatch)
        self.assertEqual(started, [TARGET], (report.dispatch, report.pages))
        self.assertEqual(self.pages(report, "go_untracked"), [], report.pages)
        self.assertEqual(self.sessions(), 1, "an in-scope item did not start")

    def test_a_hold_in_the_ticket_still_stops_the_item(self):
        """The same words on the ticket are the owner's hold, and still refuse.

        The gate asks the Go and hold lines where they belong — `check`, on the
        ticket's own text — so reading paths only is not reading nothing.
        """
        self.ruled("docs/**")
        self.declared("docs/note.md")
        self.ticket_text("the body\nplease do not start %s\n" % TICKET)
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused], ["go_held"],
                         report.dispatch)
        self.assertEqual(len(self.pages(report, "go_held")), 1, report.pages)
        self.assertEqual(self.sessions(), 0, "a held item opened a session")


class Patterns(Base):
    """A declaration is refused only when it can be shown outside (fault 2)."""

    def test_a_single_level_declaration_under_a_single_level_ruling_starts(self):
        """`docs/a*.md` names one level of `docs`; so does the ruling `docs/*.md`.

        Every member of the declaration is admitted by the ruling — the same
        folder, and a suffix the ruling's own suffix ends with — but coverage was
        asked only as "the same pattern, or a ruled `<folder>/**` above it", so
        an in-scope declaration was refused.
        """
        self.ruled("docs/*.md")
        self.declared("docs/a*.md")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(refused, [], report.dispatch)
        self.assertEqual(started, [TARGET], (report.dispatch, report.pages))
        self.assertEqual(self.sessions(), 1, "an in-scope pattern did not start")

    def test_a_recursive_declaration_under_a_single_level_ruling_is_not_started(self):
        """The other side of it: `docs/*` names one level, `docs/**` all below."""
        self.ruled("docs/*")
        self.declared("docs/**")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_OUTSIDE], report.dispatch)
        self.assertEqual(self.sessions(), 0, "a refused item opened a session")

    def test_a_bracket_pattern_is_named_and_starts(self):
        """`docs/[ab]*.md` is syntax the tree's matcher does not know.

        Its members all stay in `docs` and end `.md` whether the brackets are a
        character class or two literal characters, so nothing is shown outside.
        The gate does not guess at what it cannot read: it names the declaration
        once in the tick's report and the item starts, as it did at the base.
        """
        self.ruled("docs/*.md")
        self.declared("docs/[ab]*.md")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(refused, [], report.dispatch)
        self.assertEqual(started, [TARGET], (report.dispatch, report.pages))
        facts = self.named(report, UNREADABLE)
        self.assertEqual(len(facts), 1, report.named)
        self.assertIn("docs/[ab]*.md", facts[0]["detail"], facts[0])
        self.assertEqual(self.pages(report, UNREADABLE), [], report.pages)
        self.assertEqual(self.named(report, UNDECLARED), [], report.named)

    def test_a_brace_declaration_is_not_split_into_a_false_name(self):
        """`docs/{a,b}.md` under `docs/**`: two unreadable names, not an outside one.

        The declaration reader splits a `SCOPE:` line at its commas, so the brace
        expression arrives as `docs/{a` and `b}.md`. The second is no path the
        owner wrote, and refusing on it refused the item by a name nobody ruled
        about.
        """
        self.ruled("docs/**")
        self.declared("docs/{a,b}.md")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(refused, [], report.dispatch)
        self.assertEqual(started, [TARGET], (report.dispatch, report.pages))
        self.assertEqual(self.sessions(), 1,
                         "an unreadable declaration did not start")
        self.assertEqual(len(self.named(report, UNREADABLE)), 1, report.named)
        self.assertEqual(self.pages(report, UNREADABLE), [], report.pages)

    def test_an_outside_path_beside_an_unreadable_pattern_still_refuses(self):
        """Not reading syntax is not reading nothing: the path still refuses."""
        self.ruled("docs/**")
        self.declared("vendor/x.py, docs/{a,b}.md")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_OUTSIDE], report.dispatch)
        self.assertIn("vendor/x.py", refused[0]["detail"], refused[0])
        self.assertEqual(self.sessions(), 0, "a refused item opened a session")


    def test_a_ruling_that_letters_its_names_does_not_cover_a_wider_one(self):
        """`docs/a*.md` names the `a` files; a `docs/*.md` declaration names all.

        The coverage arm compared the two patterns' endings only, so a ruling
        that constrains the name itself (`a`) was read as covering every name
        with the same ending -- and `docs/b.md`, which the ruling does not admit,
        would have started. A ruling proves a declaration only when its last
        segment is one `*` and a literal ending.
        """
        self.ruled("docs/a*.md")
        self.declared("docs/*.md")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_OUTSIDE], report.dispatch)
        self.assertEqual(self.sessions(), 0, "a refused item opened a session")

    def test_a_ruling_of_single_characters_does_not_cover_longer_names(self):
        """`docs/?.md` names one character; `docs/long*.md` names long ones."""
        self.ruled("docs/?.md")
        self.declared("docs/long*.md")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_OUTSIDE], report.dispatch)
        self.assertEqual(self.sessions(), 0, "a refused item opened a session")

    def test_a_three_member_brace_expression_is_one_declaration(self):
        """`docs/{a,b,c}.md` is one unreadable declaration, not three names.

        The splitter took the expression at both commas, and the middle member
        (`b`) carries no brace: it was judged as a plain path, found outside, and
        refused the item by a name the owner never wrote.
        """
        self.ruled("docs/**")
        self.declared("docs/{a,b,c}.md")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(refused, [], report.dispatch)
        self.assertEqual(started, [TARGET], (report.dispatch, report.pages))
        self.assertEqual(self.sessions(), 1,
                         "an unreadable declaration did not start")
        facts = self.named(report, UNREADABLE)
        self.assertEqual(len(facts), 1, report.named)
        self.assertIn("docs/{a,b,c}.md", facts[0]["detail"], facts[0])
        self.assertEqual(self.pages(report, UNREADABLE), [], report.pages)


class Exact(Base):
    """Containment is answered exactly, not guessed from the spelling (r2)."""

    def test_a_trailing_slash_ruling_does_not_cover_a_declaration(self):
        """`docs/*/` is everything below one level; `docs/*.md` is files in it."""
        self.ruled("docs/*/")
        self.declared("docs/*.md")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_OUTSIDE], report.dispatch)
        self.assertEqual(self.sessions(), 0, "a refused item opened a session")

    def test_a_trailing_slash_declaration_is_not_covered_by_a_single_level_ruling(self):
        """The reverse: `docs/*` names files, `docs/*/` names what lies below."""
        self.ruled("docs/*")
        self.declared("docs/*/")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_OUTSIDE], report.dispatch)
        self.assertEqual(self.sessions(), 0, "a refused item opened a session")

    def test_a_ruling_of_question_marks_covers_a_narrower_one(self):
        """`docs/??.md` is every two-character name; `docs/q?.md` is a subset."""
        self.ruled("docs/??.md")
        self.declared("docs/q?.md")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(refused, [], report.dispatch)
        self.assertEqual(started, [TARGET], (report.dispatch, report.pages))
        self.assertEqual(self.sessions(), 1, "a covered item did not start")

    def test_a_question_mark_in_the_folder_covers_a_named_one(self):
        """`docs` matches `doc?`, and both name files ending `.md`."""
        self.ruled("doc?/*.md")
        self.declared("docs/a*.md")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(refused, [], report.dispatch)
        self.assertEqual(started, [TARGET], (report.dispatch, report.pages))
        self.assertEqual(self.sessions(), 1, "a covered item did not start")

    def test_a_declaration_two_rulings_cover_only_together_starts(self):
        """Neither `docs/*` nor `docs/*/**` covers `docs/**`; their union does."""
        self.ruled("docs/*", "docs/*/**")
        self.declared("docs/**")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(refused, [], report.dispatch)
        self.assertEqual(started, [TARGET], (report.dispatch, report.pages))
        self.assertEqual(self.sessions(), 1, "a covered item did not start")

    def test_a_wider_declaration_is_refused_by_its_own_outside_example(self):
        """The page names a path the declaration names and the ruling does not.

        `docs/a*.md` does not name `docs/b.md`, a member of the `docs/*.md`
        declaration, so the refusal carries that example -- and the shared
        matcher is asked about it, so the page never names a path it does not
        itself confirm.
        """
        import decisions
        self.ruled("docs/a*.md")
        self.declared("docs/*.md")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_OUTSIDE], report.dispatch)
        detail = refused[0]["detail"]
        self.assertIn("is outside the ruled scope of %s" % TICKET, detail)
        example = detail.split("the scope gate refused it: ")[1].split(" is outside")[0]
        self.assertTrue(decisions.in_scope(example, ["docs/*.md"]),
                        "%r is not in the declaration: %s" % (example, detail))
        self.assertFalse(decisions.in_scope(example, ["docs/a*.md"]),
                         "%r is inside the ruling: %s" % (example, detail))
        self.assertEqual(self.sessions(), 0, "a refused item opened a session")

    def test_a_root_wide_ruling_covers_a_declaration(self):
        """`**` is every path, so a declaration under it is covered."""
        self.ruled("**")
        self.declared("docs/*.md")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(refused, [], report.dispatch)
        self.assertEqual(started, [TARGET], (report.dispatch, report.pages))
        self.assertEqual(self.named(report, CONTAINED), [], report.named)

    def test_a_root_wide_ruling_starts_protected_patterns_and_names_them(self):
        """`core/**` and `.github/**` reach protected files and are not them."""
        self.ruled("**")
        self.declared("core/**, .github/**, core/state_*.py")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(refused, [], report.dispatch)
        self.assertEqual(started, [TARGET], (report.dispatch, report.pages))
        facts = self.named(report, CONTAINED)
        self.assertEqual(len(facts), 1, report.named)
        for one in ("core/**", ".github/**", "core/state_*.py"):
            self.assertIn(one, facts[0]["detail"], facts[0])
        self.assertEqual(self.pages(report, CONTAINED), [], report.pages)

    def test_a_leading_recursive_glob_keeps_its_stars(self):
        """`SCOPE: **/*.yml` is not `/*.yml`: the value's own stars survive."""
        self.ruled("**")
        self.declared("**/*.yml")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(refused, [], report.dispatch)
        self.assertEqual(started, [TARGET], (report.dispatch, report.pages))
        said = " ".join(str(one.get("detail")) for one in report.named)
        self.assertNotIn("/*.yml", said.replace("**/*.yml", ""), said)
        self.assertEqual(self.sessions(), 1, "a covered item did not start")

    def test_a_file_in_a_folder_spelled_as_ruled_starts(self):
        """A single file goes to the matcher in its own letters."""
        self.ruled("docs/\u0131\u015f\u0131k")
        self.declared("docs/\u0131\u015f\u0131k/report.md")
        started, refused = self.answer(self.tick(self.governor))
        self.assertEqual((started, refused), ([TARGET], []))

    def dotted_capital(self, ruled):
        self.ruled(ruled)
        self.declared(".\\docs\\\u0130.md")
        return self.answer(self.tick(self.governor))[0]

    def test_a_single_file_keeps_its_dotted_capital(self):
        """The bar reads the name on disk, so the start does too."""
        self.assertEqual(self.dotted_capital("docs/\u0130.md"), [TARGET])

    def test_a_single_file_is_not_its_lowered_twin(self):
        self.assertEqual(self.dotted_capital("docs/i\u0307*.md"), [])


class Containment(unittest.TestCase):
    """The containment answer is exact: one property over small globs and paths."""

    #: The letters the sample is built from: one name character, two, and the
    #: two glob characters whose meaning the walk must read.
    GLOB_LETTERS = ("a", "b", "/", "*", "?")
    PATH_LETTERS = ("a", "b", "/")
    LONGEST = 4
    SAMPLE = 200
    SEED = 20270101

    def words(self, letters, longest):
        out, level = [], [""]
        for _ in range(longest):
            level = [one + char for one in level for char in letters]
            out.extend(level)
        return out

    def answer(self, declared, *ruled):
        import scope_gate
        return scope_gate._uncovered(
            scope_gate._glob_machine(declared, beneath=False), list(ruled))

    def test_a_folder_is_outside_a_single_level_ruling(self):
        """`*` and `**` differ by the separator, which neither spells."""
        example, _decided = self.answer("**", "*")
        self.assertIn("/", example or "", "`**` was read as inside `*`")

    def test_a_name_no_file_can_have_refuses_nothing(self):
        """An empty segment or a closing dot is no file's name."""
        self.assertEqual(self.answer("docs/release.*", "docs/release.?*"),
                         (None, True))
        self.assertEqual(self.answer("docs/*", "docs/?*"), (None, True))
        self.assertEqual(self.answer("docs/*/*.md", "docs/?*/*.md"),
                         (None, True))

    def test_many_overlapping_rulings_are_decided(self):
        """Thirty overlapping globs: inside by one of them, outside by a name."""
        import scope_gate
        topics = ("api schema review build test auth cache queue store lease "
                  "train page plan scope stop turn host gate bar model route "
                  "retry watch hook merge diff note risk log").split()
        ruled = ["docs/**/*%s*.md" % one for one in topics]
        example, decided = self.answer("docs/**/*.md", *ruled)
        self.assertTrue(decided and example, (example, decided))
        self.assertEqual(self.answer("docs/**/*.md", *ruled, "docs/*.md",
                                     "docs/*/**/*.md"), (None, True))

    def gate(self, declared, *ruled):
        """The refusal `_outside` answers for one declared name, or None."""
        import types
        from unittest import mock
        import scope_gate
        register = types.SimpleNamespace()
        with mock.patch("closure_scope.ruled_scope",
                        return_value=(list(ruled), None)):
            return scope_gate._outside(register, "T-1", [declared])[0]

    def test_a_letter_with_two_case_rules_goes_by_its_spelling(self):
        """The Turkish i: inside where the ruling spells it so, never guessed."""
        folder = "docs/\u0131\u015f\u0131k"
        for declared, ruled, starts in (
                ("docs/\u0130?.md", "docs/???.md", False),
                ("docs/I\u015eIK/*.md", folder, False),
                ("docs/\u0130*.md", "docs/i\u0307*.md", False),
                ("docs/i\u0307*.md", "docs/\u0130*.md", False),
                ("\u212a*", "k*", False),
                ("docs/\u039f\u03a3/*.md", "docs/\u03bf\u03c3", False),
                ("docs/\u039f\u03a3/*.md", "docs/\u039f\u03a3", True),
                ("k*", "\u212a*", False),
                (folder + "/*.md", "docs/*/**", False),
                (folder + "/*.md", "**", True),
                (folder + "/*.md", folder, True),
                (folder + "/*.md", "docs/**", True),
                (folder + "*.md", folder + "*.md", True),
                ("docs/caf\u00e9*.md", "docs/CAF\u00c9*.md", True),
                ("docs/stra\u00dfe*.md", "docs/*.md", True)):
            self.assertEqual(self.gate(declared, ruled) is None, starts,
                             (declared, ruled))

    def test_a_ruling_the_matcher_does_not_read_covers_no_pattern(self):
        """`./docs/*.md` refuses `docs/a.md` at the bar: so its pattern too."""
        self.assertIsNotNone(self.gate("docs/*.md", "./docs/*.md"))

    def test_an_ordinary_dated_name_is_decided(self):
        """Fourteen question marks are one timestamp, not a hard question."""
        dated = "exports/*_" + "?" * 14 + ".csv"
        for ruled in ("exports/**", "exports/*.csv", dated):
            self.assertIsNone(self.gate(dated, ruled), ruled)
        self.assertIsNone(self.gate("exports/a*_????????.csv",
                                    "exports/*_????????.csv"))

    def test_a_pattern_too_large_to_decide_does_not_start(self):
        """Nothing was shown inside, so it is not started on a guess."""
        import types
        from unittest import mock
        import scope_gate
        with mock.patch("closure_scope.ruled_scope",
                        return_value=(["docs/**"], None)), \
                mock.patch.object(scope_gate, "_WALK_BOUND", 2):
            refusal, _contained = scope_gate._outside(
                types.SimpleNamespace(), "T-1", ["docs/*.md"])
        self.assertIn("more plainly", (refusal or ("", ""))[1], refusal)

    def test_the_answer_is_exact_on_a_seeded_sample(self):
        """Every short path the declaration has and the ruling has not: outside.

        Beside the shipped matcher (`decisions.in_scope`, the bar's own reading):
        where a short path is in the declaration and not in the ruled patterns,
        the answer must be that outside example; and every example the walk names
        must really be in the one and not in the other. Nothing is claimed about
        a declaration whose counterexample is longer than the paths sampled.
        """
        import random
        import decisions
        import scope_gate
        rng = random.Random(self.SEED)
        globs = self.words(self.GLOB_LETTERS, self.LONGEST)
        declarations = [one for one in globs if "*" in one or "?" in one]
        paths = [one for one in self.words(self.PATH_LETTERS, self.LONGEST)
                 if all(one.split("/"))]          # a file's name: no empty segment
        outside_seen = inside_seen = 0
        for _ in range(self.SAMPLE):
            declared = rng.choice(declarations)
            ruled = [rng.choice(globs) for _ in range(rng.randint(1, 3))]
            mine = scope_gate._glob_machine(scope_gate._spelling(declared),
                                            beneath=False)
            union = scope_gate._glob_machine(
                [scope_gate._spelling(one) for one in ruled])
            example, _met, decided = scope_gate._outside_example(mine, union)
            self.assertTrue(decided, (declared, ruled))
            here = [one for one in paths
                    if decisions.in_scope(one, [scope_gate._spelling(declared)])
                    and not any(decisions.in_scope(
                        one, [scope_gate._spelling(rule)]) for rule in ruled)]
            if here:
                outside_seen += 1
                self.assertIsNotNone(example, (declared, ruled, here[0]))
            else:
                inside_seen += 1
            if example is not None:
                self.assertTrue(
                    decisions.in_scope(example, [scope_gate._spelling(declared)]),
                    "%r is not in %r" % (example, declared))
                for rule in ruled:
                    self.assertFalse(
                        decisions.in_scope(example, [scope_gate._spelling(rule)]),
                        "%r is inside %r (declaration %r, rulings %r)"
                        % (example, rule, declared, ruled))
        self.assertGreater(outside_seen, 0, "the sample found no outside case")
        self.assertGreater(inside_seen, 0, "the sample found no inside case")


class Protected(Base):
    """J-4: a wildcard never reaches workflows, verification or a frozen file."""

    def test_a_declared_pattern_in_the_workflows_folder_is_not_started(self):
        """`.github/workflows/*` stays inside a place a wildcard may not reach.

        The ruling `.github/**` covers every path there, so coverage alone admits
        the declaration. J-4 is the owner's separate word: no wildcard reaches a
        workflow, and only a scope entry that names it does.
        """
        self.ruled(".github/**")
        self.declared(".github/workflows/*")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_OUTSIDE], report.dispatch)
        self.assertIn(".github/workflows", refused[0]["detail"], refused[0])
        self.assertEqual(
            len(self.pages(report, closure_scope.SCOPE_OUTSIDE)), 1, report.pages)
        self.assertEqual(self.sessions(), 0, "a refused item opened a session")

    def test_a_pattern_the_ruling_names_literally_starts(self):
        """The exception: the owner named this declaration in the ruling itself."""
        self.ruled(".github/workflows/*")
        self.declared(".github/workflows/*")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(refused, [], report.dispatch)
        self.assertEqual(started, [TARGET], (report.dispatch, report.pages))

    def test_a_plain_protected_name_is_refused_as_before(self):
        """The rule a pattern is now judged by, on the name it was written for."""
        self.ruled(".github/**")
        self.declared(".github/workflows/ci.yml")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_OUTSIDE], report.dispatch)
        self.assertIn(".github/workflows/ci.yml", refused[0]["detail"],
                      refused[0])

    def test_a_wide_pattern_that_contains_protected_files_starts_and_is_named(self):
        """`core/**` under `core/**` cannot be shown outside; the report says why.

        The frozen files live under `core/`, so the pattern's reach holds them,
        but its fixed front (`core`) is not inside a protected place: nothing is
        refused, and the tick names the declaration's reach instead.
        """
        self.ruled("core/**")
        self.declared("core/**")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(refused, [], report.dispatch)
        self.assertEqual(started, [TARGET], (report.dispatch, report.pages))
        facts = self.named(report, CONTAINED)
        self.assertEqual(len(facts), 1, report.named)
        self.assertIn("core/state_schema.py", facts[0]["detail"], facts[0])
        self.assertEqual(self.pages(report, CONTAINED), [], report.pages)


class Wake(Base):
    """A started lane is asked again at its next wake (the lead's decision)."""

    def start_lane(self):
        self.ruled("docs/**")
        self.declared("docs/note.md")
        first = self.tick(self.governor)
        self.assertEqual(self.answer(first)[0], [TARGET], first.dispatch)
        sid = list(self.governor.host.fake.sessions)[0]
        self.governor.host.fake.finish(sid, "completed")
        return sid

    def test_a_ruling_narrowed_before_the_wake_stops_the_next_turn(self):
        """The lane was started, the owner narrowed the scope, and the wake is due.

        The declaration is inside the ruling the item started under and outside
        the one the owner wrote since. The gate asks again: the turn does not
        start, the owner is paged once, and the session stays where it is — a
        narrowing the gate did not apply to work already running would let the
        run go on claiming a scope the owner had withdrawn.
        """
        import pages as pages_module
        self.start_lane()
        self.narrow("docs/never.md")
        second = self.tick(self.governor)
        started, refused = self.answer(second)
        self.assertEqual(started, [], second.dispatch)
        self.assertEqual(second.dispatch["woken"], [], second.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_OUTSIDE], second.dispatch)
        self.assertEqual(
            len(self.pages(second, closure_scope.SCOPE_OUTSIDE)), 1, second.pages)
        self.assertEqual(self.sessions(), 1, "the refused wake opened a session")
        # a third tick neither wakes it nor opens a second condition
        third = self.tick(self.governor)
        self.assertEqual(self.answer(third)[0], [], third.dispatch)
        self.assertEqual(third.dispatch["woken"], [], third.dispatch)
        self.assertEqual(len(pages_module.open_conditions(
            self.conn, code=closure_scope.SCOPE_OUTSIDE)), 1, "a second condition")

    def test_the_same_wake_under_the_same_ruling_wakes(self):
        """The control: nothing narrowed, so the lane's next turn is prompted."""
        self.start_lane()
        second = self.tick(self.governor)
        self.assertEqual(self.answer(second)[1], [], second.dispatch)
        self.assertEqual([one["target"] for one in second.dispatch["woken"]],
                         [TARGET], second.dispatch)
        self.assertEqual(self.pages(second, closure_scope.SCOPE_OUTSIDE), [],
                         second.pages)


class Nothing(Base):
    """An item that declares nothing starts, as it did before the rule."""

    def test_an_item_that_declares_nothing_starts_and_the_report_names_it(self):
        self.ruled("docs/**")
        report = self.tick(self.governor)
        self.assertEqual(self.answer(report)[0], [TARGET], report.dispatch)
        facts = self.named(report, UNDECLARED)
        self.assertEqual(len(facts), 1, report.named)
        self.assertEqual(facts[0]["target"], TARGET, facts[0])
        self.assertEqual(facts[0]["subject"], TICKET, facts[0])
        self.assertEqual(self.pages(report, UNDECLARED), [], report.pages)
        self.assertEqual(self.named(report, UNREADABLE), [], report.named)
        self.assertEqual(self.named(report, CONTAINED), [], report.named)


if __name__ == "__main__":
    unittest.main()
