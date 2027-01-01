"""Deterministic evidence and checks for MSAL updates to the Express sample. Run from the repo root.

Nothing here trusts an AI answer: versions, edits, locks and audits are all checked against the exact base."""
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

PACKAGE, COMMON = "@azure/msal-node", "@azure/msal-common"
SOURCE = "AzureAD/microsoft-authentication-library-for-js"
REPOSITORIES = ("Azure-Samples/ms-identity-node", "hossnrabbit/ms-identity-node")
MANIFEST, LOCK = "App/package.json", "App/package-lock.json"
FILES = [LOCK, MANIFEST]
RUNTIMES = {20, 22, 24}
EDITABLE = re.compile(r"App/(?:(?:app|authConfig|fetch)\.js|(?:auth|routes)/[\w-]+\.js)")
PROJECTS = re.compile(r"(?:^|/)(?:package\.json|pom\.xml|go\.mod|pyproject\.toml|requirements[^/]*\.txt|"
                      r"packages\.config|build\.gradle(?:\.kts)?|[^/]+\.(?:cs|fs|vb)proj|Directory\.(?:Packages|Build)\.props)$")
IDENTITY = re.compile(r"@azure/msal-[\w-]+|Microsoft\.Identity\.(?:Client|Web)\b[\w.]*|msal4j[\w-]*|"
                      r"microsoft-authentication-library-for-go|(?m:^\s*[\"']?msal\b)")
SEVERITIES = ["info", "low", "moderate", "high", "critical"]


class Unverified(ValueError):
    """A release whose own evidence is inconsistent. It is passed over, never proposed."""


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def cmd(*args, **options):
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, encoding="utf-8", **options).stdout


def api(endpoint, *args):
    return json.loads(cmd("gh", "api", *args, endpoint))


def npm(*args, **options):
    env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
    return subprocess.run(("npm", *args, "--registry=https://registry.npmjs.org"), env=env,
                          stdout=subprocess.PIPE, encoding="utf-8", timeout=300, **options)


def show(path):
    return cmd("git", "show", "HEAD:" + path)


def stable(version):
    require(isinstance(version, str) and re.fullmatch(r"(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}", version),
            "expected stable npm version")
    return tuple(map(int, version.split(".")))


def locked(lock, name=PACKAGE):
    return lock["packages"]["node_modules/" + name]["version"]


def inventory(projects):
    """MSAL and Microsoft.Identity.Web packages declared by any project file, whatever the ecosystem."""
    return {path: names for path, text in projects.items() if (names := sorted(set(IDENTITY.findall(text))))}


def discover(manifest, lock):
    deps = manifest["dependencies"]
    require(lock["packages"][""]["dependencies"] == deps, "manifest and lock disagree")
    current = locked(lock)
    stable(current)
    require(deps[PACKAGE] in (current, "^" + current), "unsupported specification or baseline drift")
    return current


def base():
    projects = {p: show(p) for p in cmd("git", "ls-tree", "-r", "--name-only", "HEAD").splitlines() if PROJECTS.search(p)}
    found = inventory(projects)
    require(found == {MANIFEST: [PACKAGE]}, f"identity inventory changed; extend the updater first: {found}")
    manifest, lock = json.loads(projects[MANIFEST]), json.loads(show(LOCK))
    return manifest, lock, discover(manifest, lock)


def source_file(path, ref):
    return base64.b64decode(api(f"repos/{SOURCE}/contents/{path}?ref={ref}")["content"]).decode("utf-8")


def release(name, version):
    """Tie an npm version to its published GitHub release and source, or return None if it has no release."""
    meta = json.loads(npm("view", f"{name}@{version}", "--json", check=True).stdout)
    slug = name.split("/")[1]
    require(meta["name"] == name and meta["version"] == version and not meta.get("deprecated"), "invalid registry metadata")
    require(not {"preinstall", "install", "postinstall"} & meta.get("scripts", {}).keys(), "package has install scripts")
    require(re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", meta["dist"]["integrity"]), "invalid integrity")
    tag = f"{slug}-v{version}"
    probe = subprocess.run(["gh", "api", f"repos/{SOURCE}/releases/tags/{tag}"], capture_output=True, encoding="utf-8")
    if probe.returncode:
        require("HTTP 404" in probe.stderr, f"cannot read release evidence for {tag}")
        return None
    published = json.loads(probe.stdout)
    require(published["tag_name"] == tag and not published["draft"] and not published["prerelease"], "not a stable release")
    tagged = api(f"repos/{SOURCE}/commits/{tag}")["sha"]
    # MSAL normally tags the build input; its direct child on dev then stamps the released version.
    path = f"lib/{slug}/package.json"
    children = api(f"repos/{SOURCE}/commits?sha=dev&path={path}&since={published['published_at']}&per_page=100")
    for sha in [tagged] + [c["sha"] for c in children if [p["sha"] for p in c["parents"]] == [tagged]]:
        manifest = json.loads(source_file(path, sha))
        if all(manifest.get(k) == meta.get(k) for k in ("name", "version", "engines", "dependencies")):
            return dict(version=version, integrity=meta["dist"]["integrity"], engines=meta["engines"]["node"],
                        dependencies=meta.get("dependencies", {}), release=published["html_url"], commit=sha,
                        source=f"https://github.com/{SOURCE}/blob/{sha}/{path}")
    raise Unverified(f"release, source and registry disagree for {tag}")


def supports(version, engines, table):
    """The engine floor and the SDK's published support table must both cover every tested runtime."""
    floor = re.fullmatch(r">=\s*(\d+)(?:\.0(?:\.0)?)?", engines)
    row = re.search(rf"(?m)^[>\s]*\|\s*{stable(version)[0]}\.x(?:\.x)?\s*\|[^|\n]*\|([\d,\s]+)\|", table)
    return bool(floor and row) and int(floor[1]) <= min(RUNTIMES) and RUNTIMES <= {int(v) for v in row[1].split(",")}


def candidates(current):
    """Newest verified stable upgrade plus one earlier verified upgrade, and why others were passed over."""
    latest = json.loads(npm("view", PACKAGE, "dist-tags", "--json", check=True).stdout)["latest"]
    versions = json.loads(npm("view", PACKAGE, "versions", "--json", check=True).stdout)
    newer = sorted((v for v in versions if re.fullmatch(r"\d+\.\d+\.\d+", v) and
                    stable(current) < stable(v) <= stable(latest)), key=stable, reverse=True)
    verified, skipped, policy = [], {}, None
    for version in newer[:30]:
        try:
            found = release(PACKAGE, version)
            if not found:
                raise Unverified("no published GitHub release")
            # The newest release carries the current support policy for every major version.
            policy = policy or source_file("lib/msal-node/README.md", found["commit"])
            if not supports(version, found["engines"], policy):
                raise Unverified(f"does not support every tested Node version {sorted(RUNTIMES)}")
            found["common"] = release(COMMON, found["dependencies"][COMMON])
            if not found["common"]:
                raise Unverified(f"no release for the {COMMON} version it requires")
            verified.append(found)
        except Unverified as reason:
            skipped[version] = str(reason)
        if len(verified) == 2:
            break
    return verified, skipped


def migration_guides(current, target):
    wanted = [f"v{n}-migration.md" for n in range(stable(current)[0] + 1, stable(target["version"])[0] + 1)]
    listing = api(f"repos/{SOURCE}/contents/lib/msal-node/docs?ref={target['commit']}")
    return {f["name"]: source_file(f["path"], target["commit"]) for f in listing if f["name"] in wanted}


def raises_msal(current_lock, manifest, lock):
    """Whether another PR's files move an MSAL package past the base; unrelated dependency PRs do not count."""
    try:
        declared = manifest["dependencies"][PACKAGE].lstrip("~^")
        return stable(declared) > stable(locked(current_lock)) or any(
            stable(locked(lock, name)) > stable(locked(current_lock, name)) for name in (PACKAGE, COMMON))
    except (KeyError, ValueError):
        return True  # MSAL was removed or restructured: leave it to a person


def overlap(repo, lock):
    """Return the first open PR that already upgrades MSAL. Inspect contents, not titles or branch names."""
    for page in api(f"repos/{repo}/pulls?state=open&per_page=100", "--paginate", "--slurp"):
        for pr in page:
            pages = api(f"repos/{repo}/pulls/{pr['number']}/files?per_page=100", "--paginate", "--slurp")
            files = [f for batch in pages for f in batch]
            require(len(files) < 3000, "PR diff exceeds GitHub file limit")
            if any(f.get("previous_filename") in FILES or f["filename"] in FILES and f["status"] == "removed" for f in files):
                return pr["number"]
            if any(f["filename"] in FILES for f in files):
                head = [json.loads(base64.b64decode(api(f"repos/{repo}/contents/{p}?ref=refs/pull/{pr['number']}/head")["content"]))
                        for p in (MANIFEST, LOCK)]
                if raises_msal(lock, *head):
                    return pr["number"]
    return None


def blocker(repo, lock, version=None):
    number = overlap(repo, lock)
    if number:
        return f"open PR #{number} already upgrades MSAL"
    if version and any(r["ref"] == "refs/heads/" + branch(version)
                       for r in api(f"repos/{repo}/git/matching-refs/heads/{branch(version)}")):
        return f"branch {branch(version)} already exists; delete it to propose this version again"
    return None


def branch(version):
    return "maintenance/msal-node-" + version


def check_base(repo):
    require(repo in REPOSITORIES, "repository not allowed")
    head = cmd("git", "rev-parse", "HEAD").strip()
    default = api("repos/" + repo)["default_branch"]
    require(os.environ["GITHUB_REF"] == "refs/heads/" + default and
            api(f"repos/{repo}/commits/{default}")["sha"] == head, "stale or untrusted base")
    return head


def resolve(version, target):
    """Let npm produce the dependency-only change from the exact base. Nothing from the package is executed."""
    target = Path(target)
    for path in FILES:
        (target / Path(path).name).write_text(show(path), encoding="utf-8", newline="\n")
    exact = not json.loads(show(MANIFEST))["dependencies"][PACKAGE].startswith("^")
    npm("install", "--package-lock-only", "--ignore-scripts", "--strict-peer-deps", "--no-audit", "--no-fund",
        "--save-exact" if exact else "--save-prefix=^", f"{PACKAGE}@{version}", cwd=target, check=True)


def findings(raw, code):
    report = json.loads(raw)
    entries = report.get("vulnerabilities")
    require(report.get("auditReportVersion") == 2 and "error" not in report and isinstance(entries, dict)
            and report["metadata"]["vulnerabilities"]["total"] == len(entries) and code == bool(entries), "invalid npm audit evidence")
    result = {}
    for name, entry in entries.items():
        for via in entry["via"]:
            advisory, severity = (via, entry["severity"]) if isinstance(via, str) else (via["url"], via["severity"])
            result[f"{name}: {advisory}"] = max(SEVERITIES.index(severity), SEVERITIES.index(entry["severity"]))
    return result


def audit(folder):
    run = npm("audit", "--omit=dev", "--package-lock-only", "--json", cwd=folder)
    return findings(run.stdout, run.returncode)


def worsened(before, after):
    return sorted(key for key, severity in after.items() if severity > before.get(key, -1))


def audit_delta(folder):
    with tempfile.TemporaryDirectory() as original:
        for path in FILES:
            (Path(original) / Path(path).name).write_text(show(path), encoding="utf-8")
        before, after = audit(original), audit(folder)
    return dict(before=len(before), after=len(after), worsened=worsened(before, after))


def validate(target, before, manifest, lock):
    """Only the MSAL requirement and its own dependency closure may differ from the base."""
    old_manifest, old_lock = before
    version, prefix = target["version"], "^" if old_manifest["dependencies"][PACKAGE].startswith("^") else ""
    require(stable(version) > stable(discover(old_manifest, old_lock)), "not an upgrade")
    expected = json.loads(json.dumps(old_manifest))
    expected["dependencies"][PACKAGE] = prefix + version
    require(manifest == expected and discover(manifest, lock) == version, "unexpected manifest or lock")
    old, packages = old_lock["packages"], lock["packages"]
    for name, evidence in ((PACKAGE, target), (COMMON, target["common"])):
        entry = packages["node_modules/" + name]
        require((entry["version"], entry["integrity"]) == (evidence["version"], evidence["integrity"]), "registry integrity mismatch")

    def closure(entries):
        seen = set()
        def visit(key):
            if key in seen:
                return
            seen.add(key)
            for name in entries[key].get("dependencies", {}):
                parent = key
                while True:
                    child = (parent + "/" if parent else "") + "node_modules/" + name
                    if child in entries:
                        visit(child)
                        break
                    require(parent, "unresolved locked dependency")
                    parent = parent.rpartition("node_modules/")[0].rstrip("/")
        visit("node_modules/" + PACKAGE)
        return seen

    allowed = closure(old) | closure(packages)
    for key in (old.keys() | packages.keys()) - allowed - {""}:
        require(old.get(key) == packages.get(key), "unrelated lock change: " + key)
    require(packages[""] == {**old[""], "dependencies": expected["dependencies"]} and
            {**old_lock, "packages": None} == {**lock, "packages": None}, "unexpected lock metadata")
    for key in allowed & packages.keys():
        require(packages[key]["resolved"].startswith("https://registry.npmjs.org/") and packages[key]["integrity"],
                "non-registry dependency")


def planned(changes, sources):
    require(isinstance(changes, list) and len(changes) <= 8, "invalid change plan")
    paths = [c["path"] for c in changes]
    require(len(set(paths)) == len(paths) and all(EDITABLE.fullmatch(p) and p in sources for p in paths),
            "plan names a file outside the editable sample source")
    require(all(isinstance(c["reason"], str) and 0 < len(c["reason"].strip()) <= 1000 for c in changes), "missing rationale")
    return set(paths)


def edited(record, sources):
    """Apply exact, unique replacements to base source and return only the changed files."""
    paths, result = planned(record["changes"], sources), {}
    require(isinstance(record["edits"], list) and len(record["edits"]) <= 30, "invalid edits")
    for edit in record["edits"]:
        path, before, after = edit["path"], edit["before"], edit["after"]
        text = result.get(path, sources.get(path, ""))
        require(path in paths and isinstance(before, str) and before.strip() and isinstance(after, str) and
                len(before) + len(after) <= 20000 and text.count(before) == 1, f"edit must match one exact span: {path}")
        result[path] = text.replace(before, after)
    require(result.keys() == paths and all(result[p] != sources[p] for p in paths), "planned file left unchanged")
    return result


def sources():
    return {p: show(p) for p in cmd("git", "ls-tree", "-r", "--name-only", "HEAD").splitlines() if EDITABLE.fullmatch(p)}


def apply(folder, edits=None):
    """Recreate the candidate in a clean checkout and return the Git tree identifying its exact content."""
    folder = Path(folder)
    plan = json.loads((folder / "plan.json").read_text(encoding="utf-8"))
    require(plan["status"] == "update" and plan["base"] == cmd("git", "rev-parse", "HEAD").strip(), "wrong base")
    require(not cmd("git", "status", "--porcelain"), "expected a clean checkout")
    texts = {p: (folder / Path(p).name).read_text(encoding="utf-8") for p in FILES}
    validate(plan["target"], [json.loads(show(p)) for p in (MANIFEST, LOCK)], *(json.loads(texts[p]) for p in (MANIFEST, LOCK)))
    if edits:
        record = json.loads(Path(edits).read_text(encoding="utf-8"))
        require(record["base"] == plan["base"], "edits target another base")
        texts.update(edited(record, sources()))
    for path, text in texts.items():
        require(not Path(path).is_symlink(), "symlink in candidate path")
        Path(path).write_text(text, encoding="utf-8", newline="\n")
    cmd("git", "add", "--", *texts)
    require(set(cmd("git", "diff", "--cached", "--name-only", "HEAD").splitlines()) == set(texts), "unexpected diff")
    return cmd("git", "write-tree").strip()


def plain(text):
    """AI-written prose goes into a PR body; strip anything that could mention, link or format, but keep version ranges."""
    text = re.sub(r"\w*://|www\.", "", " ".join(text.split()))
    return re.sub(r"[^\w .,;:()'/=<>^~-]", "", text)[:1000].replace("<", "&lt;")


def describe(plan, record, run):
    target, checks = plan["target"], plan["audit"]
    changes = "\n".join(f"- `{c['path']}`: {plain(c['reason'])}" for c in record["changes"]) or \
        "- None. The dependency-only change passed and the AI review found no affected API."
    passed_over = "".join(f"\n- `{v}` passed over: {why}" for v, why in plan["skipped"].items())
    return f"""Upgrades `{PACKAGE}` {plan['current']} to {target['version']} and the packages it requires.

**Evidence**
- [Release]({target['release']}), [source]({target['source']}), required `{COMMON}` [{target['common']['version']}]({target['common']['release']})
- SDK Node requirement: `{plan['engines']}` before, `{target['engines']}` after{passed_over}
- AI planner: {plain(plan['reason'])}

**Source changes**
{changes}

**Checks on this exact tree** ([run]({run}))
- Locked install, sign-in, callback, consent redirect, delegated Graph and logout on Node {', '.join(map(str, sorted(RUNTIMES)))} (MSAL is real; the network is mocked)
- Production advisories: {checks['before']} before, {checks['after']} after, none new or worsened

Live Entra sign-in was not run. This PR is never merged automatically.
"""


def main(args):
    repo = os.environ["GITHUB_REPOSITORY"]
    if args[0] == "apply" and len(args) in (2, 3):
        print(apply(*args[1:]))
    elif args[0] == "verify" and len(args) == 2:
        folder = Path(args[1])
        plan = json.loads((folder / "plan.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as fresh:
            resolve(plan["target"]["version"], fresh)
            for path in FILES:
                name = Path(path).name
                require((Path(fresh) / name).read_bytes() == (folder / name).read_bytes(), "npm no longer reproduces " + name)
            delta = audit_delta(fresh)
        require(not delta["worsened"], f"new or worsened advisories: {delta['worsened']}")
        print(json.dumps(delta))
    elif args[0] == "recheck" and len(args) == 2:
        plan = json.loads((Path(args[1]) / "plan.json").read_text(encoding="utf-8"))
        require(check_base(repo) == plan["base"], "base moved")
        print(blocker(repo, json.loads(show(LOCK)), plan["target"]["version"]) or "clear")
    elif args[0] == "describe" and len(args) == 3:
        plan, record = (json.loads(Path(p).read_text(encoding="utf-8")) for p in (Path(args[1]) / "plan.json", args[2]))
        print(describe(plan, record, f"https://github.com/{repo}/actions/runs/{os.environ['GITHUB_RUN_ID']}"))
    else:
        sys.exit("usage: updater.py apply DIR [EDITS] | verify DIR | recheck DIR | describe DIR EDITS")


if __name__ == "__main__":
    main(sys.argv[1:] or [""])
