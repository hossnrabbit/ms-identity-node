import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import agents
import updater as u


def bump(version, step=1):
    major, minor, patch_level = u.stable(version)
    return f"{major}.{minor}.{patch_level + step}"


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        self.manifest, self.lock, self.current = u.base()

    def upgraded(self):
        manifest, lock = copy.deepcopy(self.manifest), copy.deepcopy(self.lock)
        target = {"version": bump(self.current), "integrity": "sha512-new"}
        manifest["dependencies"][u.PACKAGE] = "^" + target["version"]
        lock["packages"][""]["dependencies"] = manifest["dependencies"]
        lock["packages"]["node_modules/" + u.PACKAGE].update(target)
        common = lock["packages"]["node_modules/" + u.COMMON]
        target["common"] = {"version": common["version"], "integrity": common["integrity"]}
        return target, manifest, lock

    def test_inventory_covers_both_families_and_ignores_lookalikes(self):
        found = u.inventory({
            "a/package.json": '{"dependencies":{"@azure/msal-browser":"1","@azure/identity":"1"}}',
            "b/b.csproj": '<PackageReference Include="Microsoft.Identity.Web.UI" />',
            "c/pom.xml": "<artifactId>msal4j</artifactId>",
            "d/requirements.txt": "flask\nmsal==1.0\nmsal-extensions-lookalike",
            "e/go.mod": "require example.com/other v1.0.0"})
        self.assertEqual(found, {"a/package.json": ["@azure/msal-browser"], "b/b.csproj": ["Microsoft.Identity.Web.UI"],
                                 "c/pom.xml": ["msal4j"], "d/requirements.txt": ["msal"]})

    def test_discover_rejects_drift_and_open_ranges(self):
        for spec in ("*", "^0.0.1"):
            manifest, lock = copy.deepcopy(self.manifest), copy.deepcopy(self.lock)
            manifest["dependencies"][u.PACKAGE] = spec
            lock["packages"][""]["dependencies"] = manifest["dependencies"]
            with self.subTest(spec), self.assertRaises(ValueError):
                u.discover(manifest, lock)

    def test_support_needs_engine_floor_and_every_tested_runtime(self):
        table = "| 7.x | Active development | 20, 22, 24 |"
        self.assertTrue(u.supports("7.2.4", ">=20", table))
        self.assertFalse(u.supports("7.2.4", ">=22", table))
        self.assertFalse(u.supports("7.2.4", ">=20", table.replace("20, ", "")))
        self.assertFalse(u.supports("8.0.0", ">=20", table))

    def test_candidates_pass_over_unreleased_and_keep_one_earlier_upgrade(self):
        versions = ["1.0.0", "2.0.0", "2.1.0", "2.2.0", "2.2.1", "2.3.0-beta.1", "2.3.0", "3.0.0"]
        def npm(*args, **_):
            value = {"latest": "2.3.0"} if "dist-tags" in args else versions
            return unittest.mock.Mock(stdout=json.dumps(value))
        def release(name, version):
            if version == "2.2.1":
                raise u.Unverified("disagree")
            return None if version == "2.3.0" else {"version": version, "engines": ">=20", "commit": version, "dependencies": {u.COMMON: "1.0.0"}}
        # Only the newest release documents the support policy.
        readme = lambda path, commit: "| 2.x.x | Active | 20, 22, 24 |" if commit == "2.2.0" else ""
        with patch.object(u, "npm", npm), patch.object(u, "release", release), patch.object(u, "source_file", readme):
            verified, skipped = u.candidates("2.0.0")
            self.assertEqual([v["version"] for v in verified], ["2.2.0", "2.1.0"])
            self.assertEqual(list(skipped), ["2.3.0", "2.2.1"])
            self.assertEqual(u.candidates("2.3.0"), ([], {}))

    def test_release_source_is_the_tag_or_its_direct_child(self):
        meta = {"name": u.PACKAGE, "version": "7.0.1", "engines": {"node": ">=20"}, "dependencies": {},
                "dist": {"integrity": "sha512-" + "A" * 86 + "=="}}
        published = {"tag_name": "msal-node-v7.0.1", "draft": False, "prerelease": False, "published_at": "t", "html_url": "r"}
        def run(parents):
            api = lambda path, *_: {"sha": "tag"} if path.endswith("-v7.0.1") else [{"sha": "stamp", "parents": parents}]
            source = lambda path, ref: json.dumps({**meta, "version": "7.0.1" if ref == "stamp" else "7.0.0"})
            with patch.object(u, "npm", return_value=unittest.mock.Mock(stdout=json.dumps(meta))), \
                    patch.object(u.subprocess, "run", return_value=unittest.mock.Mock(returncode=0, stdout=json.dumps(published))), \
                    patch.object(u, "api", api), patch.object(u, "source_file", source):
                return u.release(u.PACKAGE, "7.0.1")
        self.assertEqual(run([{"sha": "tag"}])["commit"], "stamp")
        with self.assertRaisesRegex(ValueError, "disagree"):
            run([{"sha": "tag"}, {"sha": "unrelated"}])

    def test_only_prs_that_raise_msal_overlap(self):
        self.assertFalse(u.raises_msal(self.lock, self.manifest, self.lock))
        _, manifest, lock = self.upgraded()
        self.assertTrue(u.raises_msal(self.lock, manifest, lock))
        transitive = copy.deepcopy(self.lock)
        common = transitive["packages"]["node_modules/" + u.COMMON]
        common["version"] = bump(common["version"])
        self.assertTrue(u.raises_msal(self.lock, self.manifest, transitive))

    def test_audit_blocks_new_worsened_and_missing_evidence(self):
        before = {"a: 1": 2, "b: 2": 3}
        self.assertEqual(u.worsened(before, {"a: 1": 2}), [])
        self.assertEqual(u.worsened(before, {"a: 1": 3, "c: 3": 0}), ["a: 1", "c: 3"])
        for raw in ('{"error":{"code":"ENOAUDIT"}}', '{"auditReportVersion":2}'):
            with self.assertRaises((ValueError, KeyError)):
                u.findings(raw, 1)

    def test_candidate_is_limited_to_the_msal_closure(self):
        target, manifest, lock = self.upgraded()
        before = (self.manifest, self.lock)
        u.validate(target, before, manifest, lock)
        with self.assertRaisesRegex(ValueError, "not an upgrade"):
            u.validate({**target, "version": self.current}, before, manifest, lock)
        for change in (lambda m, l: l["packages"]["node_modules/express"].update(version="9.9.9"),
                       lambda m, l: m["scripts"].update(test="true"),
                       lambda m, l: l["packages"]["node_modules/" + u.PACKAGE].update(integrity="sha512-other"),
                       lambda m, l: l["packages"]["node_modules/" + u.PACKAGE].update(resolved="https://example.com/x.tgz")):
            bad = copy.deepcopy(manifest), copy.deepcopy(lock)
            change(*bad)
            with self.assertRaises(ValueError):
                u.validate(target, before, *bad)

    def test_edits_stay_inside_the_plan_and_sample_source(self):
        sources = {"App/app.js": "one two two", "App/fetch.js": "x"}
        def run(path, before, planned=None):
            return u.edited({"changes": [{"path": planned or path, "reason": "r"}],
                             "edits": [{"path": path, "before": before, "after": "new"}]}, sources)
        self.assertEqual(run("App/app.js", "one"), {"App/app.js": "new two two"})
        for args in (("App/app.js", "two"), ("App/app.js", "absent"), ("App/fetch.js", "x", "App/app.js"),
                     ("App/test/session.js", "x"), ("App/../maintenance/updater.py", "x")):
            with self.subTest(args), self.assertRaises(ValueError):
                run(*args)

    def test_ai_prose_keeps_ranges_but_cannot_link_or_mention(self):
        self.assertEqual(u.plain("Node >=20 <25 and ^9.0.0; ask @team, see [x](https://evil.test) #1"),
                         "Node >=20 &lt;25 and ^9.0.0; ask team, see x(evil.test) 1")

    def test_repair_keeps_passing_edits_and_may_only_drop_edits_the_upgrade_did_not_need(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            (folder / "evidence").mkdir()
            (folder / "plan.json").write_text('{"base": "b"}')
            previous = folder / "previous.json"
            previous.write_text('{"upgradeOnly": "pass"}')
            status, out = folder / "evidence" / "status.txt", folder / "out.json"
            status.write_text("pass")
            agents.repair(folder, folder / "evidence", out, previous)
            self.assertEqual(out.read_text(), previous.read_text())
            status.write_text("fail")
            def ask(cli, context, role, task, accept):
                answer = {"changes": []}
                accept(answer)
                return answer
            with patch.object(agents, "install"), patch.object(agents, "ask", ask):
                agents.repair(folder, folder / "evidence", out, previous)
                self.assertEqual(json.loads(out.read_text())["edits"], [])
                previous.write_text('{"upgradeOnly": "fail"}')
                for args in ((), (previous,)):
                    with self.assertRaisesRegex(ValueError, "must change"):
                        agents.repair(folder, folder / "evidence", out, *args)


if __name__ == "__main__":
    unittest.main()
