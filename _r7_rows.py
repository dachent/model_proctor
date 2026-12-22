import pathlib

p = pathlib.Path("core/traceability_report.py")
s = p.read_text(encoding="utf-8")


def swap(old, new):
    global s
    assert old in s, old[:70]
    s = s.replace(old, new, 1)


# duplicate row labels accumulate their sentences
swap('''    row_texts: Dict[str, str] = {}
    for row in section5:
        row_texts.setdefault(str(row["key"]), row["at"])
    for row in section51:
        row_texts.setdefault(str(row["key"]), row["at"])''',
'''    row_texts: Dict[str, str] = {}
    for row in section5 + section51:
        key = str(row["key"])
        row_texts[key] = (row_texts[key] + " " + row["at"]
                          if key in row_texts else row["at"])''')

# a caller that supplies no row map is judged on the plan text alone
swap('''    rows = entry.get("rows") or []
    if not isinstance(rows, list) or not rows:
        gaps.append("%s is built but names no plan row to quote" % at_id)
        row.state = GAP
        return row
    own = " ".join(_folded((row_texts or {}).get(str(one), "")) for one in rows)
    if not own.strip():
        gaps.append("%s names row(s) %s, which the plan does not hold"
                    % (at_id, ", ".join(str(one) for one in rows)))
        row.state = GAP
        return row''',
'''    if row_texts is None:
        own = plan_folded
    else:
        rows = entry.get("rows") or []
        if not isinstance(rows, list) or not rows:
            gaps.append("%s is built but names no plan row to quote" % at_id)
            row.state = GAP
            return row
        own = " ".join(_folded(row_texts.get(str(one), "")) for one in rows)
        if not own.strip():
            gaps.append("%s names row(s) %s, which the plan does not hold"
                        % (at_id, ", ".join(str(one) for one in rows)))
            row.state = GAP
            return row''')

p.write_text(s, encoding="utf-8")
print("row map wired")

t = pathlib.Path("core/tests/test_traceability_report.py")
s = t.read_text(encoding="utf-8")


def swap_t(old, new):
    global s
    assert old in s, old[:70]
    s = s.replace(old, new, 1)


swap_t('''def built(step, text, test, checked=True, **overrides):
    entry = {"step": step, "status": "built",
             "parts": [part(text, test=test, checked=checked)]}
    entry.update(overrides)
    return entry''',
'''def built(step, text, test, checked=True, rows=("2",), **overrides):
    entry = {"step": step, "status": "built", "rows": list(rows),
             "parts": [part(text, test=test, checked=checked)]}
    entry.update(overrides)
    return entry''')

swap_t('''        "STO-1": built("S-IMP", "probe recorded", "core/tests/test_paths.py"),''',
'''        "STO-1": built("S-IMP", "probe recorded", "core/tests/test_paths.py",
                       rows=("R9",)),''')

swap_t('''            entries[name] = built("S6", "broken seed not live",
                                  "core/tests/test_paths.py")''',
'''            entries[name] = built("S6", "broken seed not live",
                                  "core/tests/test_paths.py", rows=("14",))''')

swap_t('''        entries["CLO-1"] = built("S6", "broken seed not live",
                                 "core/tests/test_paths.py", checked=False)''',
'''        entries["CLO-1"] = built("S6", "broken seed not live",
                                 "core/tests/test_paths.py", checked=False,
                                 rows=("14",))''')

# PartStates and the other round-5 fixtures: two rows hold their sentences
s = s.replace('''        body = {"step": "S6", "status": "built", "parts": list(parts)}''',
              '''        body = {"step": "S6", "status": "built", "rows": ["2", "9"],
                "parts": list(parts)}''')
s = s.replace('''            "S11-inc", "every id",
            "core/tests/test_traceability_report.py::Issue121."
            "test_every_id_has_exactly_one_disposition")''',
              '''            "S11-inc", "every id",
            "core/tests/test_traceability_report.py::Issue121."
            "test_every_id_has_exactly_one_disposition")''')
s = s.replace('''        entries["per-id table"] = built(''',
              '''        entries["per-id table"] = built(''')

# WasIds: RUN-5 quotes the row the test rewrites
s = s.replace('''        entries["RUN-5"] = built("S1b", "lock mismatch refuses launch",
                                 "core/tests/test_paths.py")''',
'''        entries["RUN-5"] = built("S1b", "lock mismatch refuses launch",
                                 "core/tests/test_paths.py",
                                 rows=("row / RUN-1 (was RUN-5)",))''')

# the per-id table fixture needs its row
s = s.replace('''        entries["per-id table"] = built(
            "S11-inc", "every id",
            "core/tests/test_traceability_report.py::Issue121."
            "test_every_id_has_exactly_one_disposition")''',
'''        entries["per-id table"] = built(
            "S11-inc", "every id",
            "core/tests/test_traceability_report.py::Issue121."
            "test_every_id_has_exactly_one_disposition",
            rows=("R001-R116, AC01-AC27 / per-id table",))''')

t.write_text(s, encoding="utf-8")
print("fixtures carry rows")
