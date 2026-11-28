import copy
import json
import os

import pytest

from ops.g5_catalog_equivalence import _query, compare_predicates


def _const(word):
    raw = word.encode()
    n = len(raw) + 4
    header = (n << 2).to_bytes(4, "little")
    signed = [v if v < 128 else v - 256 for v in header + raw]
    return (
        "{CONST :consttype 1043 :consttypmod -1 :constcollid 100 :constlen -1 "
        ":constbyval false :constisnull false :location 9 :constvalue "
        f"{n} [ {' '.join(map(str, signed))} ]" + "}"
    )


def _relabel(arg, fmt=1):
    return (f"{{RELABELTYPE :arg {arg} :resulttype 25 :resulttypmod -1 "
            f":resultcollid 100 :relabelformat {fmt} :location -1}}")


def _array(words, source):
    elements = [_const(word) for word in words]
    if source:
        array = ("{ARRAYEXPR :array_typeid 1015 :array_collid 100 :element_typeid 1043 "
                 f":elements ({' '.join(elements)}) :multidims false :location -1" + "}")
        case = "{CASETESTEXPR :typeId 1043 :typeMod -1 :collation 0}"
        return (f"{{ARRAYCOERCEEXPR :arg {array} :elemexpr {_relabel(case, 2)} "
                ":resulttype 1009 :resulttypmod -1 :resultcollid 100 "
                ":coerceformat 2 :location -1}")
    elements = [_relabel(e) for e in elements]
    return ("{ARRAYEXPR :array_typeid 1009 :array_collid 100 :element_typeid 25 "
            f":elements ({' '.join(elements)}) :multidims false :location 10" + "}")


def _tree(source):
    clauses = []
    for attnum, typmod, words in ((7, 28, ["open", "in_progress"]), (4, 259, ["á", "other"])):
        var = (f"{{VAR :varno 1 :varattno {attnum} :vartype 1043 :vartypmod {typmod} "
               f":varcollid 100 :varlevelsup 0 :varnosyn 1 :varattnosyn {attnum} :location 1}}")
        clauses.append(
            "{SCALARARRAYOPEXPR :opno 98 :opfuncid 67 :hashfuncid 0 :negfuncid 0 "
            f":useOr true :inputcollid 100 :args ({_relabel(var, 2 if source else 1)} "
            f"{_array(words, source)}) :location 5" + "}"
        )
    return f"{{BOOLEXPR :boolop and :args ({' '.join(clauses)}) :location -1}}"


def _evidence(source):
    return {
        "version": 150020,
        "encoding": "UTF8",
        "builtin_owner": ["postgres", True],
        "database_collation": [6, "c", "en_US.utf8", "en_US.utf8", None, None, None],
        "builtin_ok": True,
        "index": {
            "table_schema": "public",
            "table_name": "support_cases",
            "predicate": _tree(source),
            "attributes": [[4, "subject", "1043", 259, "100"], [7, "status", "1043", 28, "100"]],
        },
    }


def _compare(source, restored):
    return compare_predicates(lambda sql: json.dumps(source), lambda sql: json.dumps(restored),
                              schema="public", index_name="ix")


def test_source_and_restored_tree_are_equivalent():
    assert _compare(_evidence(True), _evidence(False)) is True


@pytest.mark.parametrize("old,new", [
    (":opno 98", ":opno 99"),
    (":opfuncid 67", ":opfuncid 68"),
    (":hashfuncid 0", ":hashfuncid 1"),
    (":negfuncid 0", ":negfuncid 1"),
    (":useOr true", ":useOr false"),
    (":inputcollid 100", ":inputcollid 950"),
    (":varlevelsup 0", ":varlevelsup 1"),
    (":varnosyn 1", ":varnosyn 2"),
    (":varattnosyn 7", ":varattnosyn 4"),
    (":vartype 1043", ":vartype 25"),
    (":vartypmod 28", ":vartypmod -1"),
    (":array_typeid 1015", ":array_typeid 1009"),
    (":array_collid 100", ":array_collid 950"),
    (":element_typeid 1043", ":element_typeid 25"),
    (":multidims false", ":multidims true"),
    (":consttypmod -1", ":consttypmod 24"),
    (":constcollid 100", ":constcollid 0"),
    (":constlen -1", ":constlen 4"),
    (":constbyval false", ":constbyval true"),
    (":constisnull false", ":constisnull true"),
    (":coerceformat 2", ":coerceformat 0"),
    (":typeId 1043", ":typeId 25"),
    (":typeMod -1", ":typeMod 1"),
    (":collation 0", ":collation 100"),
    (":resulttype 1009", ":resulttype 1015"),
    (":resultcollid 100", ":resultcollid 950"),
    (" :location -1}", " :unknown 1 :location -1}"),
    ("BOOLEXPR", "FUNCTIONEXPR"),
    (":boolop and", ":boolop or"),
    ("111 112 101 110", "111 112 101 111"),
])
def test_source_tree_mutations_fail_closed(old, new):
    source, restored = _evidence(True), _evidence(False)
    tree = source["index"]["predicate"]
    assert old in tree
    source["index"]["predicate"] = tree.replace(old, new, 1)
    assert _compare(source, restored) is False


@pytest.mark.parametrize("old,new", [
    (":relabelformat 1", ":relabelformat 0"),
    (":element_typeid 25", ":element_typeid 1043"),
    (":array_typeid 1009", ":array_typeid 1015"),
    (":constvalue 8 [", ":constvalue 9 ["),
    ("111 112 101 110", "111 112 101 999"),
    ("RELABELTYPE", "FUNCEXPR"),
])
def test_restored_tree_mutations_fail_closed(old, new):
    source, restored = _evidence(True), _evidence(False)
    restored["index"]["predicate"] = restored["index"]["predicate"].replace(old, new, 1)
    assert _compare(source, restored) is False


@pytest.mark.parametrize("field,value", [
    ("version", 160000), ("builtin_ok", False), ("builtin_ok", None),
    ("encoding", "LATIN1"), ("database_collation", [6, "c", "C", "C", None, None, None]),
    ("builtin_owner", ["other", True]), ("builtin_owner", ["postgres", False]),
    ("index", None),
])
def test_catalog_drift_is_rejected(field, value):
    source, restored = _evidence(True), _evidence(False)
    restored[field] = value
    assert _compare(source, restored) is False


@pytest.mark.parametrize("change", [
    lambda e: e.pop("encoding"),
    lambda e: e.pop("builtin_owner"),
    lambda e: e["index"].pop("table_name"),
    lambda e: e["index"].pop("table_schema"),
    lambda e: e.update(database_collation=[]),
    lambda e: e.update(database_collation=[6, "c", "en_US.utf8"]),
    lambda e: e["database_collation"].__setitem__(2, None),
    lambda e: e["database_collation"].__setitem__(0, True),
])
def test_identically_malformed_evidence_is_rejected(change):
    source, restored = _evidence(True), _evidence(False)
    change(source)
    change(restored)
    assert _compare(source, restored) is False


def test_oid_alias_catalog_check_is_required_on_both_connections():
    source, restored = _evidence(True), _evidence(False)
    source["builtin_ok"] = False
    assert _compare(source, restored) is False
    source["builtin_ok"], restored["builtin_ok"] = True, False
    assert _compare(source, restored) is False
    sql = _query("public", "ix")
    for check in ("o.oid=98", "o.oprnamespace=11", "o.oprname='='",
                  "o.oprleft=25", "o.oprright=25", "o.oprresult=16",
                  "o.oprcode=67", "p.proname='texteq'", "p.prosrc='texteq'",
                  "castmethod='b'", "castsource=1043", "casttarget=25",
                  "c.collname='default'", "typname", "typnamespace"):
        assert check in sql


@pytest.mark.parametrize("required", [
    "oid=11 AND nspname='pg_catalog' AND nspowner=10",
    "oid=12 AND lanname='internal' AND lanowner=10",
    "(46,'textin','2275',25,'i')",
    "(750,'array_in','2275 26 23',2277,'s')",
    "(23,11,'int4','b')",
    "o.oid=531 AND o.oprnamespace=11 AND o.oprowner=10 AND o.oprname='<>'",
    "p.proname='textne' AND p.prosrc='textne'",
])
def test_referenced_oid_aliases_have_named_catalog_checks(required):
    assert required in _query("public", "ix")


def test_attribute_and_relation_identity_must_match():
    source, restored = _evidence(True), _evidence(False)
    for mutation in (
        lambda r: r["index"].update(table_name="another"),
        lambda r: r["index"]["attributes"][0].__setitem__(1, "other"),
        lambda r: r["index"]["attributes"][1].__setitem__(2, 25),
        lambda r: r["index"]["attributes"][1].__setitem__(4, 950),
    ):
        changed = copy.deepcopy(restored)
        mutation(changed)
        assert _compare(source, changed) is False


def test_malformed_trees_and_json_are_rejected():
    source, restored = _evidence(True), _evidence(False)
    for tree in ("", source["index"]["predicate"][:-1], source["index"]["predicate"] + " extra",
                 source["index"]["predicate"].replace(":boolop and", ":boolop and :boolop and")):
        changed = copy.deepcopy(source)
        changed["index"]["predicate"] = tree
        assert _compare(changed, restored) is False
    assert not compare_predicates(lambda sql: "{", lambda sql: "{}", schema="public", index_name="ix")


def test_queries_are_separate_and_names_are_not_sql_interpolated():
    seen = []
    def query(evidence):
        def run(sql):
            seen.append(sql)
            return json.dumps(evidence)
        return run
    assert compare_predicates(query(_evidence(True)), query(_evidence(False)),
                              schema="public'; select 1;--", index_name="ix") is True
    assert len(seen) == 2 and seen[0] == seen[1]
    assert "public'; select 1;--" not in seen[0]
    assert "7075626c6963273b2073656c65637420313b2d2d" in seen[0]


def test_query_errors_propagate():
    def fail(_sql):
        raise RuntimeError("unavailable")
    with pytest.raises(RuntimeError, match="unavailable"):
        compare_predicates(fail, fail, schema="public", index_name="ix")


@pytest.mark.skipif(
    not os.environ.get("G5_PREDICATE_SOURCE_JSON") or not os.environ.get("G5_PREDICATE_RESTORED_JSON"),
    reason="requires independently queried live PG15 fixture evidence",
)
def test_real_pg15_catalog_node_trees():
    source = os.environ["G5_PREDICATE_SOURCE_JSON"]
    restored = os.environ["G5_PREDICATE_RESTORED_JSON"]
    assert "ARRAYCOERCEEXPR" in json.loads(source)["index"]["predicate"]
    assert "ARRAYCOERCEEXPR" not in json.loads(restored)["index"]["predicate"]
    assert compare_predicates(lambda sql: source, lambda sql: restored, schema="public",
                              index_name="uq_support_privacy_active_user_subject") is True


@pytest.mark.skipif(
    not os.environ.get("G5_PREDICATE_ALIAS_RESULTS"),
    reason="requires independently queried live PG15 alias checks",
)
def test_real_pg15_identity_checks_reject_nonmatching_catalog_names():
    results = json.loads(os.environ["G5_PREDICATE_ALIAS_RESULTS"])
    assert set(results) == {"namespace", "language", "input_proc", "argument_type", "negator"}
    assert all(result["builtin_ok"] is False for result in results.values())
