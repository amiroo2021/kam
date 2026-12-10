"""Version-specific Git checkout; never resets/pulls the operator's clone."""

import json
import re
import subprocess

from installer.light_discovery import need


def git(repo, *args):
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-C", str(repo), *map(str, args)], text=True
    ).strip()


def metadata(repo):
    record = json.loads((repo / "RELEASE.json").read_text())
    need(record["product"] in ("kam", "unitrade"), "unknown product")
    version(record["release_series"])
    return record


def version(value):
    m = re.fullmatch(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:a([1-9]\d*))?", value)
    need(m, "invalid release version: " + value)
    return tuple(map(int, m.groups()[:3])) + ((1, 0) if m[4] is None else (0, int(m[4])))


def select(repo, installed, requested):
    baseline = version(installed["version"])
    refs = {}
    for line in git(repo, "ls-remote", "--tags", "origin", "v*").splitlines():
        digest, ref = line.split()
        name = ref.removeprefix("refs/tags/")
        refs[name] = digest
    candidates = {}
    for tag in refs:
        if not re.fullmatch(r"v\d+\.\d+\.\d+(?:a\d+)?", tag):
            continue
        v = version(tag[1:])
        if v[:3] == baseline[:3] and v >= baseline:
            candidates[tag] = v
    if requested:
        need(requested in candidates, "requested tag absent, older or incompatible")
        tag = requested
    else:
        need(candidates, "no compatible release tag on origin")
        tag = max(candidates, key=candidates.get)
    sha = refs.get(tag + "^{}", refs[tag])
    need(re.fullmatch("[a-f0-9]{40}", sha), "invalid advertised revision")
    need(
        version(tag[1:]) != baseline or sha == installed["revision"],
        "installed tag moved on origin",
    )
    return sha, tag


def checkout(repo, source, sha, tag):
    source.mkdir()
    git(source, "init", "-q")
    upstream = git(repo, "remote", "get-url", "origin")
    git(source, "remote", "add", "origin", upstream)
    git(
        source,
        "fetch",
        "-q",
        "--no-tags",
        upstream if tag else str(repo),
        "refs/tags/" + tag if tag else sha,
    )
    need(git(source, "rev-parse", "FETCH_HEAD^{commit}") == sha, "tag moved during fetch")
    git(source, "-c", "advice.detachedHead=false", "checkout", "-q", "--detach", sha)
    with (source / ".git/info/exclude").open("a") as handle:
        handle.write("\n__pycache__/\n*.py[co]\n")


def verify_source(ctx):
    need(git(ctx.source, "rev-parse", "HEAD") == ctx.revision, "installed source revision changed")
    need(
        not git(ctx.source, "status", "--porcelain", "--untracked-files=normal"),
        "installed source differs from exact Git release",
    )
