"""Static resource composition. A shape match is never runtime equivalence."""

import json
from collections import Counter, defaultdict

from .workspace import fingerprint, require


def documents(db, path):
    for row in db.execute(
        """SELECT path,info,lines,warning FROM files
         WHERE (kind IN ('prefab','scene') OR (path=? AND ?!=''))
         AND (?='' OR path=?) ORDER BY path""",
        (path, path, path, path),
    ):
        yield row, json.loads(row["info"])


def inventory(db, path, focus, shared=False):
    labels = defaultdict(Counter)
    rows = []
    require(not (shared and path), "shared compares multiple assets. Omit path")
    for f, obj in documents(db, path):
        src = f["path"]
        nodes = obj.get("objects", {})
        if shared:
            for n in nodes.values():
                name = n.get("name")
                if n.get("class") == "1" and name and focus.casefold() in name.casefold():
                    labels[name][src] += 1
            continue
        if focus.casefold() not in src.casefold():
            continue
        refs = obj.get("external", [])
        local = obj.get("local", [])
        rows.append(
            dict(
                path=src,
                lines=f["lines"],
                objects=sum(n["class"] == "1" for n in nodes.values()),
                components=sum(
                    field == "component" and nodes.get(a, {}).get("class") == "1"
                    for a, field, _, _ in local
                ),
                script_sites=sum(field == "m_Script" for _, field, *_ in refs),
                sources=sum(field == "m_SourcePrefab" for _, field, *_ in refs),
                local=len(local),
                missing=sum(target not in nodes for _, _, target, _ in local),
                warning=f["warning"] or ("" if nodes else "no readable objects"),
            )
        )
    if not shared:
        return sorted(rows, key=lambda x: (-x["components"], x["path"]))
    candidates = [
        dict(name=name, consumers=len(group), occurrences=sum(group.values()), example=min(group))
        for name, group in labels.items()
        if len(group) >= 2
    ]
    return sorted(candidates, key=lambda x: (-x["consumers"], x["name"]))


class Structure:
    def __init__(self, src, obj):
        self.src = src
        self.nodes = obj.get("objects", {})
        self.local = obj.get("local", [])
        self.external = obj.get("external", [])
        self.owners = {}
        self.components = defaultdict(list)
        self.scripts = {}
        self.order = defaultdict(list)
        self.parents = {}
        self.by_parent = defaultdict(list)
        self.transforms = {}
        self.problems = set()
        for owner, field, target, _ in self.local:
            cls = self.nodes.get(owner, {}).get("class")
            if field == "m_GameObject" and cls != "1":
                self.owners[owner] = target
            elif field == "component" and cls == "1":
                self.components[owner].append(target)
            elif field == "m_Father" and cls in ("4", "224"):
                self.parents[owner] = target
            elif field == "m_Children[]" and cls in ("4", "224"):
                self.order[owner].append(target)
        for obj_id, go in self.owners.items():
            if self.nodes.get(obj_id, {}).get("class") in {"4", "224"}:
                if go in self.transforms:
                    self.problems.add(go)
                self.transforms[go] = obj_id
            if obj_id not in self.components[go]:
                self.components[go].append(obj_id)
                self.problems.add(go)
        for child, parent in self.parents.items():
            self.by_parent[parent].append(child)
        for oid, key, guid, file_id, _ in self.external:
            if key == "m_Script":
                self.scripts[oid] = (guid, file_id)
        for parent, children in self.order.items():
            for child in children:
                if child in self.owners and self.parents.get(child) != parent:
                    self.problems.add(self.owners[child])
        for t, parent in self.parents.items():
            if self.order.get(parent, []).count(t) != 1 and t in self.owners:
                self.problems.add(self.owners[t])

    def name(self, node):
        return self.nodes.get(self.owners.get(node, node), {}).get("name", "")

    def walk(self, root):
        # Reconstruct order from the parent's list, cross-check reverse references.
        stack = [root]
        inside = set()
        sequence = []
        warnings = set()
        children = []
        while stack:
            node = stack.pop()
            if node in inside:
                warnings.add("cycle or duplicate child")
                continue
            inside.add(node)
            if node in self.problems:
                warnings.add("inconsistent component ownership or hierarchy")
            transform = self.transforms.get(node)
            if not transform:
                warnings.add("missing transform")
            listed = self.order.get(transform, [])
            reverse = self.by_parent.get(transform, [])
            if Counter(listed) != Counter(reverse):
                warnings.add("inconsistent child order or parent")
            ordered = list(dict.fromkeys([*listed, *reverse]))
            child_nodes = []
            for key in ordered:
                child = self.owners.get(key)
                if child:
                    child_nodes.append(child)
                else:
                    warnings.add("missing child object")
            if node == root:
                children = [self.name(x) for x in child_nodes]
            stack.extend(reversed(child_nodes))
            components = []
            if self.nodes.get(node, {}).get("missing_component"):
                warnings.add("null component")
                components.append(["null", None])
            if len(set(self.components[node])) != len(self.components[node]):
                warnings.add("duplicate component")
            if self.nodes.get(transform, {}).get("missing_child"):
                warnings.add("null child")
            for key in self.components.get(node, []):
                inside.add(key)
                component = self.nodes.get(key, {})
                if self.owners.get(key) != node:
                    warnings.add("missing or inconsistent component")
                if component.get("stripped"):
                    warnings.add("prefab override")
                script = self.scripts.get(key)
                if component.get("class") == "114" and (not script or script[1] in ("", "0")):
                    warnings.add("missing script")
                components.append([component.get("class"), script])
            if self.nodes.get(node, {}).get("stripped"):
                warnings.add("prefab override")
            sequence.append([self.name(node), components, len(child_nodes)])
        return inside, sequence, children, warnings

    def crossings(self, inside, targets, remote):
        def link(direction, a, field, b, line):
            script = self.scripts.get(a, (None, None))[0]
            return dict(
                direction=direction,
                owner=a,
                field=field,
                target=b,
                line=line,
                script=targets.get(script, script),
                object=self.name(b),
            )

        for a, f, b, line in self.local:
            if b in inside and a not in inside:
                yield link("in", a, f, b, line)
            elif a in inside and b not in inside:
                yield link("out" if b in self.nodes else "unknown", a, f, b, line)
        for a, f, guid, target, line in self.external:
            if a in inside:
                yield dict(
                    **link("asset", a, f, "", line),
                    guid=guid,
                    file_id=target,
                    path=targets.get(guid),
                )
        for origin, a, f, b, line, ambiguous in remote:
            if ambiguous:
                direction = "ambiguous_asset_in"
            elif f == "m_SourcePrefab" or b not in self.nodes:
                direction = "asset_in"
            elif b in inside:
                direction = "external_in"
            else:
                continue
            yield dict(
                direction=direction,
                source=origin,
                owner=a,
                field=f,
                target=b,
                object=self.name(b) if direction == "external_in" else "",
                line=line,
            )


def external_index(db):
    mapping = defaultdict(set)
    refs = defaultdict(list)
    for r in db.execute("SELECT path,info FROM files WHERE kind='meta'"):
        guid = json.loads(r["info"]).get("guid")
        if guid:
            mapping[guid].add(r["path"][:-5])
    names = {r[0] for r in db.execute("SELECT path FROM files")}
    targets = {k: next(iter(v)) for k, v in mapping.items() if len(v) == 1 and v <= names}
    for r in db.execute("""SELECT path,info FROM files WHERE json_type(info,'$.external')='array'
                         ORDER BY path"""):
        for a, field, guid, b, line in json.loads(r["info"])["external"]:
            for dest in mapping.get(guid, ()):
                if dest in names:
                    refs[dest].append((r["path"], a, field, b, line, guid not in targets))
    return targets, refs


def boundary(db, path, focus, detail=False):
    require(focus, "Use an exact object name, or #fileID with path")
    require(not focus.startswith("#") or path, "Object IDs require path")
    require(not detail or path, "Select one asset for boundary_links")
    targets, remote = external_index(db)
    rows = []
    for f, obj in documents(db, path):
        src = f["path"]
        matches = [
            oid
            for oid, n in obj.get("objects", {}).items()
            if n["class"] == "1"
            and (focus == "#" + oid if focus.startswith("#") else n.get("name") == focus)
        ]
        if not matches:
            continue
        if len(matches) > 1:
            require(not detail, "Ambiguous node. Choose #fileID")
            rows.append(
                dict(
                    path=src,
                    warning="ambiguous name",
                    matches=len(matches),
                    ids=matches[:8],
                    more_ids=len(matches) > 8,
                )
            )
            continue
        tree = Structure(src, obj)
        root = matches[0]
        inside, shape, children, warnings = tree.walk(root)
        links = list(tree.crossings(inside, targets, remote[src]))
        if f["warning"]:
            warnings.add(f["warning"])
        external = [x for x in links if x["direction"] == "asset"]
        if any(not x["path"] for x in external):
            warnings.add("unresolved asset")
        if any(x["direction"] == "unknown" for x in links):
            warnings.add("missing local target")
        transform = tree.transforms.get(root)
        parent = tree.parents.get(transform)
        if parent and parent not in tree.nodes:
            warnings.add("missing parent")
        file_in = sum(x["direction"] in ("asset_in", "ambiguous_asset_in") for x in links)
        if file_in:
            warnings.add("file-level consumers: verify overrides")
        if any(x["direction"] == "ambiguous_asset_in" for x in links):
            warnings.add("ambiguous GUID")
        if detail:
            return [
                dict(
                    direction="selection",
                    path=src,
                    id=root,
                    line=tree.nodes[root]["line"],
                    warning=sorted(warnings),
                    links=len(links),
                ),
                *links,
            ]
        incoming = [x for x in links if x["direction"] in ("in", "external_in")]
        fields = sorted({x["field"] for x in incoming})
        asset_fields = sorted({x["field"] for x in external})
        if max(len(fields), len(asset_fields), len(children)) > 12:
            warnings.add("summary clipped: inspect boundary_links and objects")
        rows.append(
            dict(
                path=src,
                id=root,
                line=tree.nodes[root]["line"],
                parent=tree.name(parent),
                objects=len(shape),
                components=len(inside) - len(shape),
                shape=fingerprint(shape)[:16],
                order=children[:12],
                children=len(children),
                incoming=len(incoming),
                in_fields=fields[:12],
                outgoing=sum(x["direction"] == "out" for x in links),
                external=len(external),
                asset_fields=asset_fields[:12],
                file_in=file_in,
                links=len(links),
                warning=sorted(warnings),
            )
        )
    if detail:
        raise ValueError("No matching node. Check file, ID and coverage")
    return rows
