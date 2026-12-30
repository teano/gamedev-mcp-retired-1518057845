"""D3 regressions: isolated, generated fixtures. Never require a running game or editor."""

import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from test_pipeline_mcp import Fixture

from pipeline_mcp import results
from pipeline_mcp.tools import operations
from pipeline_mcp.workspace import Workspace, encode


class Owners(Fixture):
    def types(self):
        self.op["refresh_index"](True)
        return self.op["repo_map"]("types", limit=60)["items"]

    def test_partial_arity_and_serialized_data(self):
        self.write(
            "a.cs",
            """namespace N . X;
            partial class Box</*note*/T> {
                [UnityEngine.SerializeField] int a,b;
                [Tooltip("SerializeField")] int other;
                [field: SerializeField] int Prop { get; set; }
                partial class Settings { [SerializeReference] object value; }
            }""",
        )
        self.write(
            "b.cs",
            "namespace @N.X { partial class Box<T>{ partial class Settings{} void Play(){} } class Box<T,U> {} }",
        )
        rows = self.types()
        item = next(z for z in rows if z["owner"] == "N.X.Box~1")
        self.assertEqual(
            (item["files"], item["fields"], item["methods"], item["nested"], item["serialized"]),
            (2, 3, 1, 1, 4),
        )
        self.assertEqual(len(rows), 3)
        self.assertFalse(item["ambiguous"])
        parts = self.op["repo_map"]("parts", focus="N.X.Box~1", path="a.cs")["items"]
        self.assertEqual({q["path"] for q in parts}, {"a.cs", "b.cs"})

    def test_editor_and_assemblies(self):
        for p in ["Assets/a.cs", "Assets/b.cs", "Assets/Editor/c.cs", "Assets/feature/d.cs"]:
            self.write(p, "partial class X {}")
        self.write("Assets/feature/main.asmdef", '{"name":"Assets"}')
        for f in ["Assembly-CSharp.csproj", "Assembly-CSharp-Editor.csproj"]:
            self.write(f, "<Project/>")
        rows = self.types()
        self.assertEqual(sorted(r["files"] for r in rows), [1, 1, 2])
        self.assertEqual(len(set(x["unit"] for x in rows)), 3)
        self.assertEqual(
            [
                x["dst"]
                for x in self.op["repo_map"]("links", path="Assets/a.cs")["items"]
                if x["src"] == "Assets/a.cs"
            ],
            ["Assets/b.cs"],
        )

    def test_generated_csproj_and_file_shadowing(self):
        self.write("Assembly-CSharp.csproj", "<Project/>")
        self.write("Assets/X.cs", "partial class T {} file class W { W other; }")
        self.write("Packages/Embedded/X.cs", "partial class T {} class W {}")
        rows = self.types()
        self.assertEqual(len([r for r in rows if r["owner"] == "T"]), 2)
        self.assertFalse(self.op["repo_map"]("links", path="Assets/X.cs")["items"])

    def test_mixed_assemblies_and_names(self):
        for n in ("A", "B"):
            self.write(f"Packages/{n}/package.json", "{}")
            self.write(f"Packages/{n}/code.asmdef", json.dumps({"name": n}))
            self.write(f"Packages/{n}/foo.cs", "partial class F {}")
        self.write(
            "a.cs", "partial class Shared{} namespace N { class P {} } partial record class Bad {}"
        )
        self.write(
            "b.cs", "partial class Shared{} namespace M { class P {} } partial record struct Bad {}"
        )
        self.write("c.cs", "class Uses { N.P item; Bad record; }")
        q = self.types()
        self.assertEqual(len([v for v in q if v["owner"] == "F"]), 2)
        self.assertTrue(next(v for v in q if v["owner"] == "Bad")["ambiguous"])
        refs = self.op["repo_map"]("neighbors", path="c.cs")["items"]
        self.assertTrue(any(x["kind"] == "ambiguous_type_hint" for x in refs))
        self.assertFalse(any(x["kind"] == "type_hint" for x in refs))

    def test_local_partial_and_language_scope(self):
        self.write("a.cs", "file partial class P { P p; } file partial class P {}")
        self.write("b.cs", "class P {}")
        self.write("a.ts", "class Q { run(){ function nested(){} } }")
        rows = self.types()
        local = next(r for r in rows if r["first"] == "a.cs")
        self.assertTrue(local["partial"])
        self.assertFalse(local["ambiguous"])
        self.assertEqual(next(r for r in rows if r["owner"] == "Q")["methods"], 1)
        self.assertFalse(self.op["repo_map"]("links", path="a.cs")["items"])

    def test_file_local_and_conditional(self):
        for n in "ab":
            self.write(
                f"{n}.cs", "file partial class P { partial class Q{} } file partial class P {}"
            )
        self.write("c.cs", "class Caller { P p; }")
        self.write("flags.cs", "#if TEST\nclass One{}\n#else\nclass Other{}\n#endif")
        q = self.types()
        self.assertEqual(sum(r["owner"] == "P.Q" for r in q), 2)
        self.assertTrue(all(not r["ambiguous"] for r in q if r["owner"] == "P"))
        self.assertTrue(any(r["incomplete"] for r in q))
        self.assertFalse(self.op["repo_map"]("links", path="c.cs")["items"])

    def test_other_languages(self):
        self.write(
            "a.ts", "namespace A { export class V { n: number; work(){ function inner(){} } } }"
        )
        self.write("b.js", "class V { counter = 0; run(){} }")
        self.write("c.py", "class V:\n    def go(self):\n        def inner():pass\n")
        rows = self.types()
        self.assertEqual(len(rows), 3)
        self.assertEqual(sorted(r["fields"] for r in rows), [0, 1, 1])
        self.assertTrue(all(r["methods"] == 1 for r in rows))


def node(i, name, children=(), parent=0, components=()):
    refs = "".join(f"  - component: {{fileID: {n}}}\n" for n in (i + 1, *components))
    kids = "".join(f"  - {{fileID: {n}}}\n" for n in children)
    return (
        f"--- !u!1 &{i}\nGameObject:\n  m_Component:\n{refs}  m_Name: {name}\n"
        f"--- !u!224 &{i + 1}\nRectTransform:\n  m_GameObject: {{fileID: {i}}}\n"
        f"  m_Children:\n{kids}  m_Father: {{fileID: {parent}}}\n"
    )


def script(i, go, guid="a", fid=1, field=""):
    return (
        f"--- !u!114 &{i}\nMonoBehaviour:\n  m_GameObject: {{fileID: {go}}}\n"
        f"  m_Script: {{fileID: {fid}, guid: {guid * 32}, type: 3}}\n" + field
    )


class Boundaries(Fixture):
    def query(self, name="Header", detail=False):
        self.op["refresh_index"](True)
        return self.op["repo_map"](
            "boundary_links" if detail else "boundary", path="x.prefab", focus=name
        )["items"]

    def test_order_and_named_links(self):
        rest = node(20, "icon", parent=11) + node(30, "label", parent=11)
        first = node(10, "Header", [21, 31])
        self.write("x.prefab", first + rest)
        row = self.query()[0]
        self.assertEqual(row["order"], ["icon", "label"])
        self.assertEqual(
            len(self.op["repo_map"]("objects", path="x.prefab", focus="[]")["items"]), 2
        )
        self.write("x.prefab", node(10, "Header", [31, 21]) + rest)
        self.assertNotEqual(row["shape"], self.query()[0]["shape"])
        self.write("x.prefab", first + node(20, "icon") + node(30, "label", parent=11))
        self.assertTrue(self.query("icon", True)[0]["warning"])

    def test_duplicate_and_escaped_names(self):
        title = "я" * 96
        self.write(
            "x.prefab", node(10, json.dumps(title)) + node(20, "'Header'") + node(30, "Header")
        )
        self.write("y.prefab", node(10, "Header"))
        self.assertEqual(self.query(title)[0]["id"], "10")
        self.assertFalse(self.query(title[:80]))
        self.assertEqual(self.query()[0]["matches"], 2)
        with self.assertRaises(ValueError):
            self.query(detail=True)
        with self.assertRaises(ValueError):
            self.query("not found", True)
        self.assertEqual(self.query("#20", True)[0]["direction"], "selection")
        self.assertEqual(self.op["repo_map"]("shared")["items"][0]["occurrences"], 3)

    def test_hierarchy_and_custom_fields(self):
        asset = node(10, "Header", components=[12]) + script(
            12, 10, field="  <Target>k__BackingField: {fileID: 21}\n"
        )
        asset += node(20, "Body", components=[22]) + script(
            22, 20, field="  m_Father: {fileID: 11}\n  component: {fileID: 11}\n"
        )
        self.write("x.prefab", asset)
        row = self.query()[0]
        self.assertEqual((row["incoming"], row["outgoing"], row["objects"]), (2, 1, 1))
        self.assertEqual(self.op["repo_map"]("prefabs")["items"][0]["components"], 4)
        self.assertIn("<Target>k__BackingField", [z.get("field") for z in self.query(detail=True)])

    def test_consumer_attribution(self):
        self.write("x.prefab", node(10, "Header"))
        self.write("x.prefab.meta", "guid: " + "a" * 32)
        guid = "a" * 32
        self.write(
            "s.unity",
            f'--- !u!1001 &1\nPrefabInstance:\n  m_SourcePrefab: {{fileID: 100100000, guid: {guid}, type: 3}}\n  note: "literal {{fileID: 10, guid: {guid}, type: 3}}"\n  <X>k__BackingField: {{fileID: 11, guid: {guid}, type: 3}}',
        )
        row = self.query()[0]
        self.assertEqual((row["incoming"], row["file_in"]), (1, 1))
        self.write("z.prefab", node(10, "Other"))
        self.write("z.prefab.meta", "guid: " + guid)
        row = self.query()[0]
        self.assertIn("ambiguous GUID", row["warning"])
        self.assertEqual(row["incoming"], 0)

    def test_missing_parent_and_backing_reference(self):
        self.write(
            "x.prefab",
            node(10, "Header", parent=21)
            + node(20, "Root", components=[22])
            + script(22, 20, field="  <Target>k__BackingField: {fileID: 11}\n"),
        )
        selected = self.query()[0]
        self.assertTrue(selected["warning"])
        self.assertIn("<Target>k__BackingField", selected["in_fields"])

    def test_script_identity_and_missing_components(self):
        base = node(10, "Header", components=[12, 13])
        self.write("x.prefab", base + script(12, 10, fid=1) + script(13, 10, fid=2))
        a = self.query()[0]
        self.write("x.prefab", base + script(12, 10, fid=2) + script(13, 10, fid=1))
        self.assertNotEqual(a["shape"], self.query()[0]["shape"])
        self.write("x.prefab", node(10, "Header", components=[0, 12, 12]) + script(12, 10, fid=0))
        bad = self.query()[0]
        self.assertTrue(
            {"missing script", "null component", "duplicate component"} <= set(bad["warning"])
        )


class Results(Fixture):
    def setUp(self):
        super().setUp()
        self.f = self.write("code.py", "class One:pass\n")
        self.batch = self.op["map_batch"]
        self.query = {"view": "types"}

    def fetch(self, q, **kw):
        return self.batch("alpha", "engineer", q, **kw)["results"][0]

    def test_full_and_compact(self):
        items = self.batch("alpha", "engineer", [self.query, self.query])["results"]
        self.assertEqual([z["cached"] for z in items], [False, True])
        self.assertEqual(items[0]["ticket"], items[1]["ticket"])
        ticket = items[0]["ticket"]
        detail = operations(Workspace(self.root, self.cache))["map_batch"](
            "alpha", "engineer", {"ticket": ticket}
        )
        original = self.op["repo_map"]("types")
        original.pop("age_s")
        self.assertEqual(original, detail["results"][0]["full"])
        self.assertNotEqual(ticket, self.fetch(dict(self.query, offset=1))["ticket"])
        for role, run in [("engineer", "beta"), ("reviewer", "alpha")]:
            with self.assertRaises(ValueError):
                self.batch(run, role, {"ticket": ticket})

    def test_budget_and_pagination(self):
        self.write("many.py", "\n".join(f"class C{i}:pass" for i in range(50)))
        r = self.fetch(dict(view="types", path="many.py", limit=20), budget=512)
        self.assertLessEqual(len(encode(r)), 512)
        self.assertTrue(r["truncated"])
        self.assertEqual(r["next"], 20)
        self.assertEqual(len(self.fetch({"ticket": r["ticket"]})["full"]["items"]), 20)

    def test_generation(self):
        change = self.op["plan_update_step"]
        change(
            "alpha",
            "open",
            "owner",
            "open",
            steps=[dict(id="one", goal="demo", checks=["ok"])],
            note="OK",
        )
        t = self.fetch(self.query, task="one")["ticket"]
        change("alpha", "recover", "owner", "recover", "one", note="stopped")
        with self.assertRaises(ValueError):
            self.fetch({"ticket": t}, task="one")

    def test_mutation_and_membership(self):
        t = self.fetch(self.query)["ticket"]
        before = self.f.stat()
        self.f.write_bytes(b"class Two:pass\n")
        os.utime(self.f, ns=(before.st_atime_ns, before.st_mtime_ns))
        with self.assertRaises(ValueError):
            self.fetch(dict(ticket=t))
        t = self.fetch(self.query)["ticket"]
        self.write("extra.py", "pass")
        with self.assertRaises(ValueError):
            self.fetch(dict(ticket=t))
        self.assertFalse(self.fetch(self.query)["cached"])

    def test_refuse_mutable_and_partial_batch(self):
        for name in (
            "plan_get_active",
            "workspace_status",
            "review",
            "patch_byte_range",
            "evidence_summary",
        ):
            with self.assertRaises(ValueError):
                self.fetch([self.query, dict(view=name)])
        with self.ws.connect() as db:
            self.assertEqual(db.execute("select count(*) from map_results").fetchone()[0], 0)

    def test_clock_expiration_and_role_isolation(self):
        ticket = self.fetch(self.query)["ticket"]
        with self.ws.connect(True) as db:
            db.execute("UPDATE map_results SET written=0")
        with self.assertRaises(ValueError):
            self.fetch({"ticket": ticket})
        self.assertFalse(self.fetch(self.query)["cached"])
        for w in [
            Workspace(self.root, self.cache, edits=True),
            Workspace(self.root, self.cache, ["Docs"]),
        ]:
            with self.assertRaises(ValueError):
                operations(w)["map_batch"]("alpha", "engineer", {"ticket": ticket})

    def test_cache_integrity(self):
        ticket = self.fetch(self.query)["ticket"]
        for col in ("payload", "written", "size", "checksum"):
            with self.ws.connect(True) as db:
                db.execute("UPDATE map_results SET " + col + "='damaged'")
            with self.assertRaises(ValueError):
                self.fetch(dict(ticket=ticket))
            self.assertFalse(self.fetch(self.query)["cached"])

    def test_eviction(self):
        with patch.object(results, "MAX_PAGES", 2):
            t = self.fetch(self.query)["ticket"]
            self.fetch(dict(view="symbols"))
            self.batch("alpha", "engineer", [self.query, dict(view="modules")])
            self.assertEqual(t, self.fetch(dict(ticket=t))["ticket"])

    def test_hot_read_reserves_writer_during_final_check(self):
        import sqlite3

        self.fetch(self.query)
        validate = results.validate_tree

        def verify(ws, connection):
            other = sqlite3.connect(ws.store / "pipeline.sqlite3", timeout=0)
            try:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    other.execute("BEGIN IMMEDIATE")
            finally:
                other.close()
            validate(ws, connection)

        with patch.object(results, "validate_tree", side_effect=verify) as handler:
            self.assertTrue(self.fetch(self.query)["cached"])
            self.assertEqual(handler.call_count, 1)

    def test_parallel(self):
        def read(i):
            w = Workspace(self.root, self.cache)
            return operations(w)["map_batch"]("alpha", "engineer", self.query)["results"][0][
                "ticket"
            ]

        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(len(set(pool.map(read, range(8)))), 1)


if __name__ == "__main__":
    unittest.main()
