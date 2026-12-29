import hashlib
import itertools
import random
import zipfile

import pytest
from packaging.markers import Marker, default_environment
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.version import Version

import eachextra as ee

ENV = dict(default_environment())


def lock(packages, extras=(), **more):
    entries = []
    for name, marker, *version in packages:
        v = version[0] if version else "1"
        wheel = {"name": f"{name}-{v}-py3-none-any.whl", "url": f"https://example.org/{name}-{v}-py3-none-any.whl",
                 "hashes": {"sha256": "0" * 64}}
        entries.append({"name": name, "version": v, "wheels": [wheel]} | ({"marker": marker} if marker else {}))
    return {"lock-version": "1.0", "created-by": "test", "extras": list(extras), "packages": entries, **more}


def project(base=(), **extras):
    return {"project": {"name": "me", "dependencies": list(base), "optional-dependencies": extras}}


def run(raw, table, **metadata):
    def fetch(package, wheel, base):
        requires, provides = metadata.get(package.name, ((), ()))
        return [Requirement(x) for x in requires], set(provides), SpecifierSet(), package.version

    return ee.Checker(raw, table, fetch=fetch).run()


@pytest.mark.parametrize(
    "marker, expected",
    [
        ('"a" in extras', {("extra", "a")}),
        ('"a" in extras or "g" in dependency_groups', {("extra", "a"), ("group", "g")}),
        ('"A_b" in extras', {("extra", "a-b")}),
        ('"a" in extras and python_version >= "3"', {("extra", "a")}),
        ('"a" in extras and python_version < "3"', False),
        ('"a" in extras or python_version >= "3"', True),
        ('"a" in extras and ("a" in extras or "b" in extras)', {("extra", "a")}),
    ],
)
def test_simple_markers(marker, expected):
    assert ee.features_of(Marker(marker), ENV) == expected


@pytest.mark.parametrize("marker", ['"a" not in extras', '"a" in extras and "b" in extras'])
def test_complex_markers(marker):
    with pytest.raises(ee.ComplexMarker):
        ee.features_of(Marker(marker), ENV)


def test_enabling_everything_hides_the_fault():
    result = run(lock([("leaf", '"b" in extras')], "ab"), project(a=["leaf"], b=["leaf"]))
    assert result["verdict"] == ee.INVALID
    assert [r["features"] for r in result["results"]] == ["extra a"]


def test_extra_of_a_dependency():
    meta = {"host": (['leaf; extra == "speed"'], ["speed"])}
    table = project(["host[speed]"])
    assert run(lock([("host", None), ("leaf", None)]), table, **meta)["verdict"] == ee.VALID
    broken = run(lock([("host", None)]), table, **meta)
    assert broken["verdict"] == ee.INVALID
    assert "host[speed] needs leaf" in broken["results"][0]["problems"][0]


def test_wrong_version():
    assert run(lock([("x", None)]), project(["x>=2"]))["verdict"] == ee.INVALID


def test_self_reference_and_groups():
    table = project(all=["me[a,b]"], a=["x"], b=["y"]) | {"dependency-groups": {"t": [{"include-group": "u"}], "u": ["z"]}}
    packages = [("x", '"a" in extras or "all" in extras'), ("y", '"b" in extras or "all" in extras'),
                ("z", '"t" in dependency_groups')]
    raw = lock(packages, ["a", "all", "b"], **{"dependency-groups": ["t"]})
    assert run(raw, table)["verdict"] == ee.VALID
    raw["packages"][1]["marker"] = '"b" in extras'
    assert run(raw, table)["results"][0]["features"] == "extra all"


def test_default_group_stands_for_the_project():
    raw = lock([("x", '"default" in dependency_groups')], **{"default-groups": ["default"]})
    assert run(raw, project(["x"]))["verdict"] == ee.VALID


def test_repeated_name_needs_pairs():
    raw = lock([("x", '"a" in extras', "1"), ("x", '"b" in extras', "2")], "ab")
    result = run(raw, project(a=["x"], b=["x"]))
    assert result["verdict"] == ee.INVALID
    assert result["results"][0]["features"] == "extra a + extra b"


def test_complex_lock_is_never_called_valid():
    raw = lock([("x", '"a" in extras and "b" not in extras'), ("y", '"b" in extras')], "ab")
    assert run(raw, project(a=[], b=[]))["verdict"] == ee.UNKNOWN


def test_missing_evidence_is_never_called_valid():
    def fetch(*_):
        raise ee.NoEvidence("offline")

    assert ee.Checker(lock([("x", None)]), project(["x"]), fetch=fetch).run()["verdict"] == ee.UNKNOWN


def test_agrees_with_every_combination():
    """Compare the verdict with a check of all combinations on random locks."""
    rnd, seen = random.Random(1), set()
    for _ in range(400):
        extras, names = "abcd"[: rnd.randint(1, 4)], ["p", "q", "r"]
        packages = []
        for n in names:
            on = [e for e in extras if rnd.random() < 0.6]
            packages.append((n, " or ".join(f'"{e}" in extras' for e in on) if on and rnd.random() < 0.8 else None))
        meta = {n: ([f'{m}; extra == "x"' if rnd.random() < 0.5 else m for m in names if m != n and rnd.random() < 0.25],
                    ["x"]) for n in names}
        table = project(**{e: [n + rnd.choice(["", "[x]"]) for n in names if rnd.random() < 0.4] for e in extras})
        raw = lock(packages, extras)
        result = run(raw, table, **meta)

        def fetch(package, wheel, base, meta=meta):
            return [Requirement(x) for x in meta[package.name][0]], {"x"}, SpecifierSet(), Version("1")

        checker = ee.Checker(raw, table, fetch=fetch)
        everything = [frozenset(("extra", e) for e in s) for k in range(len(extras) + 1) for s in itertools.combinations(extras, k)]
        broken = any(checker.check(p)[0] for p in everything)
        assert result["verdict"] == (ee.INVALID if broken else ee.VALID)
        seen.add(broken)
    assert seen == {True, False}


def test_command_line(tmp_path, capsys):
    name = "x-1-py3-none-any.whl"
    with zipfile.ZipFile(tmp_path / name, "w") as z:
        z.writestr("x-1.dist-info/METADATA", "Metadata-Version: 2.1\nName: x\nVersion: 1\nRequires-Dist: gone\n")
    digest = hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
    text = f'''lock-version = "1.0"\ncreated-by = "test"\n[[packages]]\nname = "x"\nversion = "1"
wheels = [{{ name = "{name}", path = "{name}", hashes = {{ sha256 = "HASH" }} }}]\n'''
    path = tmp_path / "pylock.toml"
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "me"\ndependencies = ["x"]\n')
    path.write_text(text.replace("HASH", digest))
    assert ee.main([str(path)]) == 1
    assert "x needs gone" in capsys.readouterr().out
    path.write_text(text.replace("HASH", "0" * 64))
    assert ee.main([str(path)]) == 1
    assert "does not match the hash" in capsys.readouterr().out
    path.write_text("not toml")
    assert ee.main([str(path)]) == 3
