"""Logical source owners. Never infer a partial type solely from a short name."""

import json
from collections import Counter, defaultdict


def declared_partial(info, start):
    return start in info["partial"]


def grouped_declarations(db):
    meta = {}
    groups = defaultdict(list)
    for row in db.execute("SELECT path,module,info,warning FROM files WHERE kind='source'"):
        info = json.loads(row["info"])
        for attr in ("partial", "local_types"):
            info[attr] = set(info.get(attr, ()))
        meta[row["path"]] = (row, info)
    for d in db.execute("SELECT * FROM symbols WHERE kind='type' ORDER BY path,start"):
        path = d["path"]
        file, info = meta[path]
        local = d["start"] in info.get("local_types", [])
        unit = "file:" + path if local else info.get("unit", "file:" + path)
        groups[(unit, d["owner"])].append(d)
    invalid = set()
    for (unit, owner), decls in sorted(groups.items()):
        kinds = {meta[d["path"]][1].get("declaration_kind", {}).get(str(d["start"])) for d in decls}
        partial = all(declared_partial(meta[d["path"]][1], d["start"]) for d in decls)
        ambiguous = (len(decls) > 1 and (not partial or len(kinds) > 1)) or unit.startswith(
            "unknown:"
        )
        prefix = owner
        while "." in prefix:
            prefix = prefix.rsplit(".", 1)[0]
            if (unit, prefix) in invalid:
                ambiguous = True
        if ambiguous:
            invalid.add((unit, owner))
        module = meta[decls[0]["path"]][0]["module"]
        yield module, owner, decls, partial, ambiguous, unit


def collect(db, path="", focus="", parts=False):
    meta = {}
    for file in db.execute("SELECT path,module,lines,info,warning FROM files WHERE kind='source'"):
        serialized = Counter()
        for cls, _ in json.loads(file["info"]).get("serialized_fields", []):
            while cls:
                serialized[cls] += 1
                cls = cls.rpartition(".")[0]
        meta[file["path"]] = (file, serialized)
    counts = defaultdict(Counter)
    nested = defaultdict(set)
    for row in db.execute("SELECT path,owner,kind FROM symbols WHERE owner!=''"):
        src, owner = row["path"], row["owner"]
        if row["kind"] == "type":
            prefix = owner
            while "." in prefix:
                prefix = prefix.rsplit(".", 1)[0]
                nested[(src, prefix)].add(owner)
        else:
            counts[src, owner][row["kind"]] += 1
    selected = []
    for module, owner, decls, partial, uncertain, unit in grouped_declarations(db):
        paths = sorted({d["path"] for d in decls})
        if path and path not in paths:
            continue
        if focus and not any(focus.casefold() in s.casefold() for s in [module, owner, *paths]):
            continue
        if parts:
            selected.extend(
                dict(
                    module=module,
                    unit=unit,
                    owner=owner,
                    path=d["path"],
                    line=d["line"],
                    last=d["last"],
                    start=d["start"],
                    stop=d["stop"],
                    signature=d["signature"],
                    ambiguous=uncertain,
                )
                for d in decls
            )
            continue
        stats = Counter()
        children = set()
        serial = 0
        for src in paths:
            stats.update(counts[src, owner])
            children.update(nested[src, owner])
            serial += meta[src][1][owner]
        selected.append(
            dict(
                module=module,
                unit=unit,
                owner=owner,
                files=len(paths),
                declarations=len(decls),
                declaration_lines=sum(d["last"] - d["line"] + 1 for d in decls),
                file_lines=sum(meta[s][0]["lines"] for s in paths),
                methods=stats["method"] + stats["function"],
                fields=stats["field"] + stats["field_part"],
                nested=len(children),
                serialized=serial,
                ambiguous=uncertain,
                incomplete=any(meta[s][0]["warning"] for s in paths),
                first=paths[0],
                partial=partial,
            )
        )
    if parts:
        return sorted(selected, key=lambda r: (r["module"], r["owner"], r["path"], r["start"]))
    return sorted(
        selected, key=lambda r: (-r["declaration_lines"], r["module"], r["owner"], r["first"])
    )
