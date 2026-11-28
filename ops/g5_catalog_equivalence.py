"""Narrow PG15 comparison of one class of partial-index predicates.

This is not a schema comparator or an authorization to deploy.  Each query
callback must execute the SQL on the corresponding live catalog and return
the single unaligned, tuples-only psql result as a string.
"""

import json
import re


_TOKEN = re.compile(r":[A-Za-z][A-Za-z0-9_]*|[{}()\[\]]|[^\s{}()\[\]]+")


class _Unsupported(ValueError):
    pass


def _literal(value):
    if not isinstance(value, str) or not value or "\x00" in value:
        raise _Unsupported("invalid identifier")
    # Hex encoding avoids SQL quoting and session-dependent string escaping.
    return "pg_catalog.convert_from(pg_catalog.decode('%s','hex'),'UTF8')" % value.encode("utf-8").hex()


def _query(schema, index_name):
    schema, index_name = _literal(schema), _literal(index_name)
    return f"""
SELECT pg_catalog.json_build_object(
 'version', pg_catalog.current_setting('server_version_num')::pg_catalog.int4,
 'encoding', pg_catalog.current_setting('server_encoding'),
 'builtin_owner', (SELECT pg_catalog.json_build_array(rolname, rolsuper)
                   FROM pg_catalog.pg_roles WHERE oid=10),
 'database_collation', (SELECT pg_catalog.json_build_array(encoding, datlocprovider, datcollate,
     datctype, daticulocale, datcollversion, pg_catalog.pg_database_collation_actual_version(oid))
     FROM pg_catalog.pg_database WHERE datname=pg_catalog.current_database()),
 'builtin_ok',
 ((pg_catalog.current_schemas(true))[1] OPERATOR(pg_catalog.=) 'pg_catalog'::pg_catalog.name)
 AND (SELECT count(*)=1 FROM pg_catalog.pg_namespace
      WHERE oid=11 AND nspname='pg_catalog' AND nspowner=10)
 AND (SELECT count(*)=1 FROM pg_catalog.pg_language
      WHERE oid=12 AND lanname='internal' AND lanowner=10
      AND NOT lanispl AND NOT lanpltrusted AND lanplcallfoid=0 AND laninline=0)
 AND (SELECT count(*)=5 AND bool_and(
   (oid,typnamespace,typname,typlen,typbyval,typtype,typcategory,typelem,typarray,typcollation,
    typalign,typstorage,typinput,typoutput,typreceive,typsend,typowner,typisdefined,
    typnotnull,typbasetype,typtypmod,typndims)
   IN ((16,11,'bool',1,true,'b','B',0,1000,0,'c','p',1242,1243,2436,2437,10,true,false,0,-1,0),
       (25,11,'text',-1,false,'b','S',0,1009,100,'i','x',46,47,2414,2415,10,true,false,0,-1,0),
       (1043,11,'varchar',-1,false,'b','S',0,1015,100,'i','x',1046,1047,2432,2433,10,true,false,0,-1,0),
       (1009,11,'_text',-1,false,'b','A',25,0,100,'i','x',750,751,2400,2401,10,true,false,0,-1,0),
       (1015,11,'_varchar',-1,false,'b','A',1043,0,100,'i','x',750,751,2400,2401,10,true,false,0,-1,0)))
   FROM pg_catalog.pg_type WHERE oid IN (16,25,1043,1009,1015))
 AND (SELECT count(*)=9 AND bool_and((oid,typnamespace,typname,typtype) IN
      ((17,11,'bytea','b'),(21,11,'int2','b'),(23,11,'int4','b'),
       (26,11,'oid','b'),(701,11,'float8','b'),(1000,11,'_bool','b'),
       (2275,11,'cstring','p'),(2277,11,'anyarray','p'),(2281,11,'internal','p')))
      FROM pg_catalog.pg_type WHERE oid IN (17,21,23,26,701,1000,2275,2277,2281))
 AND (SELECT count(*)=18 AND bool_and(
      pronamespace=11 AND proowner=10 AND prolang=12 AND prokind='f'
      AND proisstrict AND NOT prosecdef AND NOT proretset AND probin IS NULL
      AND proconfig IS NULL AND prosrc=proname
      AND (oid,proname,proargtypes::pg_catalog.text,prorettype,provolatile) IN
      ((46,'textin','2275',25,'i'),(47,'textout','25',2275,'i'),
       (101,'eqsel','2281 26 2281 23',701,'s'),(105,'eqjoinsel','2281 26 2281 21 2281',701,'s'),
       (750,'array_in','2275 26 23',2277,'s'),(751,'array_out','2277',2275,'s'),
       (1046,'varcharin','2275 26 23',1043,'i'),(1047,'varcharout','1043',2275,'i'),
       (1242,'boolin','2275',16,'i'),(1243,'boolout','16',2275,'i'),
       (2400,'array_recv','2281 26 23',2277,'s'),(2401,'array_send','2277',17,'s'),
       (2414,'textrecv','2281',25,'s'),(2415,'textsend','25',17,'s'),
       (2432,'varcharrecv','2281 26 23',1043,'s'),(2433,'varcharsend','1043',17,'s'),
       (2436,'boolrecv','2281',16,'i'),(2437,'boolsend','16',17,'i')))
      FROM pg_catalog.pg_proc WHERE oid IN
      (46,47,101,105,750,751,1046,1047,1242,1243,2400,2401,2414,2415,2432,2433,2436,2437))
 AND (SELECT count(*)=1 FROM pg_catalog.pg_cast WHERE castsource=1043 AND casttarget=25
      AND castmethod='b' AND castfunc=0 AND castcontext='i')
 AND (SELECT count(*)=1 FROM pg_catalog.pg_operator o JOIN pg_catalog.pg_proc p ON p.oid=o.oprcode
      JOIN pg_catalog.pg_language l ON l.oid=p.prolang
      WHERE o.oid=98 AND o.oprnamespace=11 AND o.oprowner=10 AND o.oprname='=' AND o.oprkind='b'
        AND o.oprleft=25 AND o.oprright=25 AND o.oprresult=16 AND o.oprcode=67
        AND o.oprcanmerge AND o.oprcanhash AND o.oprcom=98 AND o.oprnegate=531
        AND o.oprrest=101 AND o.oprjoin=105
        AND p.oid=67 AND p.pronamespace=11 AND p.proowner=10 AND p.proname='texteq'
        AND p.proargtypes='25 25'::pg_catalog.oidvector AND p.prorettype=16
        AND p.prokind='f' AND p.provolatile='i' AND p.proisstrict
        AND p.proleakproof AND p.proparallel='s' AND p.prosupport=0
        AND p.provariadic=0 AND p.pronargdefaults=0 AND p.procost=1 AND p.prorows=0
        AND NOT p.prosecdef AND NOT p.proretset
        AND l.lanname='internal' AND l.oid=12 AND p.prosrc='texteq'
        AND p.probin IS NULL AND p.proconfig IS NULL)
 AND (SELECT count(*)=1 FROM pg_catalog.pg_operator o JOIN pg_catalog.pg_proc p ON p.oid=o.oprcode
      WHERE o.oid=531 AND o.oprnamespace=11 AND o.oprowner=10 AND o.oprname='<>'
        AND o.oprkind='b' AND o.oprleft=25 AND o.oprright=25 AND o.oprresult=16
        AND o.oprcode=157 AND o.oprcom=531 AND o.oprnegate=98
        AND p.oid=157 AND p.pronamespace=11 AND p.proowner=10 AND p.prolang=12
        AND p.proname='textne' AND p.prosrc='textne' AND p.probin IS NULL
        AND p.proargtypes='25 25'::pg_catalog.oidvector AND p.prorettype=16
        AND p.prokind='f' AND p.provolatile='i' AND p.proisstrict AND p.proleakproof
        AND p.proparallel='s' AND NOT p.prosecdef AND NOT p.proretset
        AND p.prosupport=0 AND p.provariadic=0 AND p.pronargdefaults=0 AND p.proconfig IS NULL)
 AND (SELECT count(*)=1 FROM pg_catalog.pg_collation c WHERE c.oid=100
      AND c.collnamespace=11 AND c.collowner=10 AND c.collname='default' AND c.collprovider='d'
      AND c.collisdeterministic AND c.collencoding=-1 AND c.collcollate IS NULL
      AND c.collctype IS NULL AND c.colliculocale IS NULL AND c.collversion IS NULL),
 'index', (SELECT pg_catalog.json_build_object(
   'table_schema', tn.nspname, 'table_name', t.relname, 'predicate', i.indpred::text,
   'attributes', (SELECT pg_catalog.json_agg(pg_catalog.json_build_array(a.attnum,a.attname,a.atttypid,
         a.atttypmod,a.attcollation) ORDER BY a.attnum)
       FROM pg_catalog.pg_attribute a WHERE a.attrelid=t.oid AND a.attnum>0 AND NOT a.attisdropped))
   FROM pg_catalog.pg_class ix JOIN pg_catalog.pg_namespace n ON n.oid=ix.relnamespace
   JOIN pg_catalog.pg_index i ON i.indexrelid=ix.oid
   JOIN pg_catalog.pg_class t ON t.oid=i.indrelid JOIN pg_catalog.pg_namespace tn ON tn.oid=t.relnamespace
   WHERE n.nspname={schema} AND ix.relname={index_name} AND ix.relkind IN ('i','I'))
)::pg_catalog.text
""".strip()


def _parse(text):
    if not isinstance(text, str) or len(text) > 65536:
        raise _Unsupported("invalid tree")
    tokens = _TOKEN.findall(text)
    pos = 0

    def take():
        nonlocal pos
        if pos == len(tokens):
            raise _Unsupported("truncated tree")
        token = tokens[pos]
        pos += 1
        return token

    def value(depth=0):
        if depth > 30:
            raise _Unsupported("tree too deep")
        token = take()
        if token == "{":
            name = take()
            fields = {}
            while pos < len(tokens) and tokens[pos] != "}":
                key = take()
                if not key.startswith(":") or key in fields:
                    raise _Unsupported("invalid field")
                if key == ":constvalue":
                    size = take()
                    if take() != "[":
                        raise _Unsupported("invalid datum")
                    data = []
                    while pos < len(tokens) and tokens[pos] != "]":
                        data.append(take())
                    if take() != "]":
                        raise _Unsupported("invalid datum")
                    fields[key] = (size, data)
                else:
                    fields[key] = value(depth + 1)
            if take() != "}":
                raise _Unsupported("invalid node")
            return (name, fields)
        if token == "(":
            items = []
            while pos < len(tokens) and tokens[pos] != ")":
                items.append(value(depth + 1))
                if len(items) > 64:
                    raise _Unsupported("list too long")
            if take() != ")":
                raise _Unsupported("invalid list")
            return items
        if token in ("}", ")", "[", "]") or token.startswith(":"):
            raise _Unsupported("invalid token")
        return token

    result = value()
    if pos != len(tokens):
        raise _Unsupported("trailing tokens")
    return result


def _node(node, name, keys):
    if not isinstance(node, tuple) or len(node) != 2 or node[0] != name:
        raise _Unsupported("unsupported node")
    fields = node[1]
    if set(fields) != {":" + k for k in keys.split()}:
        raise _Unsupported("unsupported fields")
    return {k[1:]: v for k, v in fields.items()}


def _expect(fields, **expected):
    if any(fields.get(k) != str(v) for k, v in expected.items()):
        raise _Unsupported("unexpected field")
    if "location" in fields and not re.fullmatch(r"-?\d+", fields["location"]):
        raise _Unsupported("invalid location")


def _relabel(node, collation, fmt=None):
    f = _node(node, "RELABELTYPE", "arg resulttype resulttypmod resultcollid relabelformat location")
    _expect(f, resulttype=25, resulttypmod=-1, resultcollid=collation)
    if f["relabelformat"] not in (("2",) if fmt == "implicit" else ("1", "2")):
        raise _Unsupported("unexpected relabel")
    return f["arg"]


def _constant(node, collation):
    f = _node(node, "CONST", "consttype consttypmod constcollid constlen constbyval constisnull location constvalue")
    _expect(f, consttype=1043, consttypmod=-1, constcollid=collation,
            constlen=-1, constbyval="false", constisnull="false")
    size, data = f["constvalue"]
    try:
        n = int(size)
        numbers = tuple(int(v) for v in data)
    except (ValueError, TypeError):
        raise _Unsupported("invalid datum") from None
    if n < 4 or n != len(numbers) or n > 16384 or any(x < -128 or x > 127 for x in numbers):
        raise _Unsupported("invalid datum")
    return numbers


def _array(node, source, collation):
    if source:
        f = _node(node, "ARRAYCOERCEEXPR", "arg elemexpr resulttype resulttypmod resultcollid coerceformat location")
        _expect(f, resulttype=1009, resulttypmod=-1, resultcollid=collation, coerceformat=2)
        elem = _relabel(f["elemexpr"], collation, "implicit")
        c = _node(elem, "CASETESTEXPR", "typeId typeMod collation")
        _expect(c, typeId=1043, typeMod=-1, collation=0)
        node = f["arg"]
    f = _node(node, "ARRAYEXPR", "array_typeid array_collid element_typeid elements multidims location")
    _expect(f, array_typeid=1015 if source else 1009,
            element_typeid=1043 if source else 25, array_collid=collation, multidims="false")
    if not isinstance(f["elements"], list) or not f["elements"]:
        raise _Unsupported("empty or invalid array")
    return tuple(_constant(e if source else _relabel(e, collation), collation) for e in f["elements"])


def _canonical(tree, attributes, source):
    root = _node(_parse(tree), "BOOLEXPR", "boolop args location")
    _expect(root, boolop="and")
    if not isinstance(root["args"], list) or len(root["args"]) != 2:
        raise _Unsupported("unsupported conjunction")
    attrs = {str(a[0]): a for a in attributes if isinstance(a, list) and len(a) == 5}
    out = []
    for expr in root["args"]:
        f = _node(expr, "SCALARARRAYOPEXPR", "opno opfuncid hashfuncid negfuncid useOr inputcollid args location")
        _expect(f, opno=98, opfuncid=67, hashfuncid=0, negfuncid=0, useOr="true", inputcollid=100)
        if not isinstance(f["args"], list) or len(f["args"]) != 2:
            raise _Unsupported("unsupported scalar array arguments")
        var = _node(_relabel(f["args"][0], 100), "VAR",
                    "varno varattno vartype vartypmod varcollid varlevelsup varnosyn varattnosyn location")
        _expect(var, varno=1, vartype=1043, varcollid=100, varlevelsup=0, varnosyn=1)
        attr = attrs.get(var["varattno"])
        if not attr or var["varattnosyn"] != var["varattno"] or str(attr[2]) != "1043" or str(attr[3]) != var["vartypmod"] or str(attr[4]) != "100":
            raise _Unsupported("invalid attribute")
        out.append((attr[1], attr[3], _array(f["args"][1], source, 100)))
    if [v[0] for v in out] != ["status", "subject"]:
        raise _Unsupported("unsupported columns")
    return tuple(out)


def _valid_evidence(evidence):
    if not isinstance(evidence, dict) or evidence.get("builtin_ok") is not True:
        return False
    version = evidence.get("version")
    if type(version) is not int or version // 10000 != 15 or evidence.get("encoding") != "UTF8":
        return False
    owner = evidence.get("builtin_owner")
    if (not isinstance(owner, list) or len(owner) != 2 or not isinstance(owner[0], str)
            or not owner[0] or owner[1] is not True):
        return False
    collation = evidence.get("database_collation")
    if (not isinstance(collation, list) or len(collation) != 7 or type(collation[0]) is not int
            or collation[1] not in ("c", "i") or not isinstance(collation[2], str) or not collation[2]
            or not isinstance(collation[3], str) or not collation[3]
            or any(v is not None and (not isinstance(v, str) or not v) for v in collation[4:])):
        return False
    if collation[0] != 6 or (collation[1] == "i" and not collation[4]) or (collation[1] == "c" and collation[4] is not None):
        return False
    index = evidence.get("index")
    return (isinstance(index, dict)
            and all(isinstance(index.get(k), str) and index[k] for k in ("table_schema", "table_name", "predicate"))
            and isinstance(index.get("attributes"), list))


def compare_predicates(source_query, restored_query, *, schema, index_name):
    """Compare the supported source/restore shape using two live PG15 catalogs.

    Query failures propagate. Missing, malformed, incompatible, or unsupported
    catalog evidence returns False. Separate callbacks are not an atomic
    snapshot; callers must fence writes and independently recheck stability.
    """
    try:
        sql = _query(schema, index_name)
    except (ValueError, UnicodeError):
        return False
    source_result = source_query(sql)
    restored_result = restored_query(sql)
    try:
        source = json.loads(source_result)
        restored = json.loads(restored_result)
        if not _valid_evidence(source) or not _valid_evidence(restored):
            return False
        if (source["builtin_owner"] != restored["builtin_owner"]
                or source["encoding"] != restored["encoding"]
                or source["database_collation"] != restored["database_collation"]):
            return False
        si, ri = source["index"], restored["index"]
        if (si.get("table_schema"), si.get("table_name")) != (ri.get("table_schema"), ri.get("table_name")):
            return False
        return _canonical(si["predicate"], si["attributes"], True) == _canonical(ri["predicate"], ri["attributes"], False)
    except (ValueError, TypeError, KeyError, IndexError, RecursionError, UnicodeError):
        return False
