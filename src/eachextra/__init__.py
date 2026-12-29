"""Check every combination of extras and dependency groups in a pylock.toml, without trying them all.

If each marker is an "or" of features and no package is listed twice, checking no features and each
feature alone decides every combination. The tool tests that condition and says so when it fails.
Nothing is installed and no package code is run.
"""

import argparse
import hashlib
import io
import itertools
import json
import re
import sys
import tomllib
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from email.parser import BytesParser
from email.policy import compat32
from pathlib import Path
from urllib.parse import urlsplit

from packaging.markers import Marker, Variable, default_environment
from packaging.pylock import PackageWheel, Pylock, PylockSelectError, PylockValidationError
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.tags import sys_tags
from packaging.utils import canonicalize_name as canon
from packaging.utils import parse_wheel_filename

__version__ = "0.1.0"
VALID, INVALID, UNKNOWN = "valid", "invalid", "unknown"


class ComplexMarker(Exception):
    """The marker is not an "or" of positive feature tests on this target."""


class NoEvidence(Exception):
    """The metadata of a locked file could not be obtained or trusted."""


# --- markers -----------------------------------------------------------------


def features_of(marker, env, kind="lock"):
    """Return True, False, or the set of features of which any one makes the marker true."""
    if marker is None:
        return True
    names = {"extras": "extra", "dependency_groups": "group"} if kind == "lock" else {"extra": "extra"}

    def atom(left, op, right):
        for value, var in ((left, right), (right, left)):
            if isinstance(var, Variable) and var.value in names:
                if op.value != ("in" if kind == "lock" else "==") or (kind == "lock" and var is not right):
                    raise ComplexMarker(str(marker))
                return frozenset({(names[var.value], canon(value.value))})
        return Marker(f"{left.serialize()} {op.serialize()} {right.serialize()}").evaluate(env)

    def either(a, b):
        if a is True or b is True:
            return True
        return b if a is False else a if b is False else a | b

    def both(a, b):
        if a is False or b is False:
            return False
        if a is True or b is True:
            return b if a is True else a
        if a <= b or b <= a:
            return min(a, b, key=len)
        raise ComplexMarker(str(marker))

    def walk(node):
        if isinstance(node, tuple):
            return atom(*node)
        result, term = False, True
        for part in node:
            if part == "or":
                result, term = either(result, term), True
            elif part != "and":
                term = both(term, walk(part))
        return either(result, term)

    return walk(marker._markers)


# --- requirements of the project ----------------------------------------------


def project_requirements(project, raw):
    """Map each feature of the lock to the requirements the project gives it. Also return notes."""
    table = project.get("project", {})
    me = canon(table.get("name", ""))
    extras = {canon(k): v for k, v in table.get("optional-dependencies", {}).items()}
    groups = {canon(k): v for k, v in project.get("dependency-groups", {}).items()}
    for k, v in project.get("tool", {}).get("pdm", {}).get("dev-dependencies", {}).items():
        groups.setdefault(canon(k), v)
    notes = [f"the project computes its {x} at build time" for x in table.get("dynamic", []) if "dependencies" in x]

    def expand(lines, seen=()):
        for line in lines:
            if line.startswith("-e") or " -e" in line:
                notes.append(f"editable requirement not supported: {line}")
                continue
            req = Requirement(line)
            if canon(req.name) != me or req.url:
                yield req
                continue
            yield from expand(table.get("dependencies", []), seen) if "" not in seen else ()
            for x in map(canon, req.extras):
                if x not in seen:
                    yield from expand(extras.get(x, []), (*seen, x))

    def group(name, seen=()):
        for item in groups.get(name, []):
            if isinstance(item, str):
                yield item
            elif canon(item["include-group"]) not in seen:
                yield from group(canon(item["include-group"]), (*seen, name))

    defaults = {canon(x) for x in raw.get("default-groups", [])}
    roots = {None: []}
    for x in map(canon, raw.get("extras", [])):
        if x not in extras:
            notes.append(f"extra {x!r} is in the lock but not in the project")
        roots["extra", x] = list(expand(extras.get(x, [])))
    for g in dict.fromkeys(map(canon, [*raw.get("dependency-groups", []), *raw.get("default-groups", [])])):
        if g in groups:
            lines = group(g)
        elif g in defaults:
            lines = table.get("dependencies", [])
        elif g == "build":
            lines = project.get("build-system", {}).get("requires", [])
        else:
            lines = []
            notes.append(f"group {g!r} is in the lock but not in the project")
        roots["group", g] = list(expand(lines))
    if not (defaults - set(groups)):  # no group stands for the project's own dependencies
        roots[None] = list(expand(table.get("dependencies", [])))
    return roots, notes


# --- metadata of the locked files -----------------------------------------------


def http_get(url, accept="*/*"):
    if urlsplit(url).scheme != "https":
        raise NoEvidence(f"not an https address: {url}")
    request = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": f"eachextra/{__version__}"})
    for last in (False, False, True):
        try:
            with urllib.request.urlopen(request, timeout=30) as reply:
                return reply.read()
        except OSError as error:
            if last or getattr(error, "code", 500) in (403, 404, 410):
                raise NoEvidence(f"cannot fetch {url}: {error}") from None


def right_hash(data, hashes):
    known = {a: h for a, h in hashes.items() if a in ("sha256", "sha384", "sha512")}
    if not known:
        raise NoEvidence("the lock gives no sha256, sha384 or sha512 hash")
    return all(hashlib.new(a, data).hexdigest() == h.lower() for a, h in known.items())


def from_index(name, wheel):
    """Small metadata file from PyPI, tied to the lock by the wheel's sha256 in PyPI's index."""
    if "sha256" not in wheel.hashes:
        return None
    page = json.loads(http_get(f"https://pypi.org/simple/{name}/", "application/vnd.pypi.simple.v1+json"))
    for file in page["files"]:
        if file["filename"] == wheel.filename:
            if file["hashes"].get("sha256") != wheel.hashes["sha256"].lower():
                if urlsplit(wheel.url or "").netloc != "files.pythonhosted.org":
                    return None  # another index may hold another build
                raise ValueError("the hash in the lock differs from the hash on PyPI")
            meta = file.get("core-metadata")
            if isinstance(meta, dict) and "sha256" in meta:
                data = http_get(file["url"] + ".metadata")
                return data if right_hash(data, meta) else None
    return None


def from_wheel(wheel, base):
    data = (base / wheel.path).read_bytes() if wheel.path else http_get(wheel.url or "")
    if not right_hash(data, wheel.hashes):
        raise ValueError("the file does not match the hash in the lock")
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = [n for n in z.namelist() if n.count("/") == 1 and n.endswith(".dist-info/METADATA")]
        if len(names) != 1:
            raise ValueError("the wheel does not hold exactly one METADATA file")
        return z.read(names[0])


def read_metadata(package, wheel, base):
    """Return (requirements, declared extras, Requires-Python). ValueError means the file is wrong."""
    if urlsplit(wheel.url or "").netloc == "files.pythonhosted.org":
        data = from_index(package.name, wheel) or from_wheel(wheel, base)
    else:
        try:
            data = from_wheel(wheel, base)
        except NoEvidence:  # an unreachable mirror; PyPI may hold the same file, by hash
            data = from_index(package.name, wheel)
            if data is None:
                raise
    message = BytesParser(policy=compat32).parsebytes(data)
    name, version, *_ = parse_wheel_filename(wheel.filename)
    if name != package.name or canon(message["Name"] or "") != name:
        raise ValueError("the file belongs to another package")
    if package.version is not None and version != package.version:
        raise ValueError(f"the file has version {version}, the lock says {package.version}")
    return (
        [Requirement(x) for x in message.get_all("Requires-Dist", [])],
        {canon(x) for x in message.get_all("Provides-Extra", [])},
        SpecifierSet(message.get("Requires-Python") or ""),
        version,
    )


# --- the check --------------------------------------------------------------------


def label(profile):
    return " + ".join(f"{kind} {name}" for kind, name in sorted(profile)) or "no features"


class Checker:
    def __init__(self, raw, project, base=Path(), env=None, tags=None, fetch=read_metadata):
        raw = {**raw}
        for key in ("extras", "dependency-groups"):
            raw[key] = [canon(x) for x in raw.get(key, [])]
        groups = [*raw["dependency-groups"], *map(canon, raw.get("default-groups", []))]
        raw["dependency-groups"] = list(dict.fromkeys(groups))
        self.raw, self.lock = raw, Pylock.from_dict(raw)
        self.env, self.tags = env or dict(default_environment()), list(tags or sys_tags())
        self.features = [("extra", x) for x in raw["extras"]] + [("group", g) for g in raw["dependency-groups"]]
        self.roots, self.notes = project_requirements(project, raw)
        self.base, self.fetch, self.metadata = base, fetch, {}
        lock, python = self.lock, self.env["python_full_version"]
        if lock.requires_python and not lock.requires_python.contains(python, prereleases=True):
            raise SystemExit(f"eachextra: the lock is for Python {lock.requires_python}, this is {python}")
        if lock.environments and not any(m.evaluate(self.env) for m in lock.environments):
            raise SystemExit("eachextra: the lock does not support this Python or platform")

    def select(self, profile):
        of = {k: {n for kind, n in profile if kind == k} for k in ("extra", "group")}
        chosen = self.lock.select(
            environment=self.env, tags=self.tags, extras=of["extra"], dependency_groups=of["group"]
        )
        return list(chosen)

    def shape(self):
        """Which profiles must be checked, and do they settle all others?"""
        names, repeated, complex_ = set(), False, []
        for package in self.lock.packages:
            try:
                present = features_of(package.marker, self.env)
            except ComplexMarker as marker:
                complex_.append(f"{package.name}: {marker}")
                continue
            if present is not False:
                repeated |= package.name in names
                names.add(package.name)
        profiles = [frozenset(), *(frozenset({f}) for f in self.features)]
        if repeated or complex_:
            profiles += map(frozenset, itertools.combinations(self.features, 2))
        return profiles, complex_

    def load(self, chosen):
        new = {}
        for package, file in chosen:
            if isinstance(file, PackageWheel) and (package.name, file.filename) not in self.metadata:
                new[package.name, file.filename] = (package, file)

        def get(item):
            try:
                return self.fetch(*item, self.base)
            except (NoEvidence, OSError) as error:
                return NoEvidence(str(error))
            except (ValueError, zipfile.BadZipFile) as error:
                return ValueError(str(error))

        with ThreadPoolExecutor(16) as pool:
            self.metadata.update(zip(new, pool.map(get, new.values())))

    def check(self, profile):
        """Return (problems, unknowns) for one choice of features."""
        problems, unknowns = {}, {}
        try:
            chosen = self.select(profile)
        except PylockSelectError as error:
            return [re.sub(r" at packages\[\d+\]", "", str(error))], []
        self.load(chosen)
        selected = {p.name: (p, self.metadata.get((p.name, getattr(f, "filename", None)))) for p, f in chosen}
        todo = []

        def need(req, why):
            if req.marker and features_of(req.marker, self.env, "wheel") is False:
                return
            name = canon(req.name)
            if req.url:
                unknowns[f"{why} needs {req}, a direct link"] = 1
            elif name not in selected:
                problems[f"{why} needs {req.name}{req.specifier}, but the lock leaves it out"] = 1
            else:
                package, data = selected[name]
                version = package.version or (data[3] if isinstance(data, tuple) else None)
                if version is None:
                    unknowns[f"{name}: version not known"] = 1
                elif not req.specifier.contains(version, prereleases=True):
                    problems[f"{why} needs {req.name}{req.specifier}, but the lock has {version}"] = 1
                todo.extend((name, canon(x)) for x in req.extras)

        def active(req, extra):
            state = features_of(req.marker, self.env, "wheel")
            return state is True if extra is None else state not in (True, False) and ("extra", extra) in state

        for feature in (None, *sorted(profile)):
            for req in self.roots[feature]:
                if not req.marker or req.marker.evaluate({**self.env, "extra": ""}):
                    need(req, "the project" if feature is None else " ".join(feature))
        for name, (package, data) in selected.items():
            if data is None:
                unknowns[f"{name}: only wheels can be checked"] = 1
            elif isinstance(data, NoEvidence):
                unknowns[f"{name}: {data}"] = 1
            elif isinstance(data, ValueError):
                problems[f"{name}: {data}"] = 1
            else:
                if not data[2].contains(self.env["python_full_version"], prereleases=True):
                    problems[f"{name} needs Python {data[2]}"] = 1
                todo.append((name, None))
        seen = set()
        while todo:
            name, extra = item = todo.pop()
            data = selected[name][1]
            if item in seen or not isinstance(data, tuple):
                continue
            seen.add(item)
            if extra is not None and extra not in data[1]:
                unknowns[f"{name} does not declare the extra {extra!r}"] = 1
                continue
            for req in data[0]:
                try:
                    if active(req, extra):
                        need(req, name if extra is None else f"{name}[{extra}]")
                except ComplexMarker as marker:
                    unknowns[f"{name}: unusual marker {marker}"] = 1
        return list(problems), list(unknowns)

    def run(self):
        profiles, complex_ = self.shape()
        results = []
        for profile in profiles:
            problems, unknowns = self.check(profile)
            results.append({"features": label(profile), "problems": problems, "unknown": unknowns})
        bad = any(r["problems"] for r in results)
        unsure = bool(self.notes or complex_ or any(r["unknown"] for r in results))
        return {
            "verdict": INVALID if bad else UNKNOWN if unsure else VALID,
            "features": len(self.features),
            "combinations": 2 ** len(self.features),
            "checked": len(profiles),
            "settles_all_combinations": not complex_,
            "complex_markers": complex_,
            "notes": self.notes,
            "results": [r for r in results if r["problems"] or r["unknown"]],
        }


def report(result):
    n, total, checked = result["features"], result["combinations"], result["checked"]
    out, seen = [], set()
    for kind, mark in (("problems", "FAIL"), ("unknown", "????")):
        for r in result["results"]:
            lines = [x for x in r[kind] if x not in seen]  # a fault of the base shows once
            seen.update(lines)
            if lines:
                out += [f"{mark}  {r['features']}", *(f"        {x}" for x in lines)]
    out += [f"note  {x}" for x in result["notes"]]
    if result["complex_markers"]:
        out.append(f"note  {len(result['complex_markers'])} markers are more than a plain 'or' of features,")
        out.append("      so these checks do not settle every combination")
    if out:
        out.append("")
    did = f"{n} features, {total:,} combinations, {checked} checks"
    out.append(
        {
            VALID: f"OK: every combination works ({did})",
            INVALID: f"BROKEN: at least one combination does not work ({did})",
            UNKNOWN: f"NOT SETTLED: no fault found, but not everything could be checked ({did})",
        }[result["verdict"]]
    )
    return "\n".join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="eachextra",
        description="Check that every combination of extras and groups in a pylock.toml has what it needs, "
        "for this Python and platform. Installs nothing.",
        epilog="exit status: 0 every combination works, 1 broken, 2 not settled, 3 cannot run",
    )
    parser.add_argument("lock", nargs="?", default="pylock.toml", type=Path)
    parser.add_argument("--project", type=Path, help="default: pyproject.toml next to the lock")
    parser.add_argument("--json", action="store_true", help="print the full result as JSON")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)
    project = args.project or args.lock.with_name("pyproject.toml")
    try:
        raw, table = (tomllib.loads(p.read_text(encoding="utf-8")) for p in (args.lock, project))
        result = Checker(raw, table, args.lock.parent).run()
    except (OSError, ValueError, PylockValidationError) as error:  # bad TOML and requirements are ValueErrors
        print(f"eachextra: {error}", file=sys.stderr)
        return 3
    except SystemExit as error:
        print(error, file=sys.stderr)
        return 3
    print(json.dumps(result, indent=1) if args.json else report(result))
    return {VALID: 0, INVALID: 1, UNKNOWN: 2}[result["verdict"]]
