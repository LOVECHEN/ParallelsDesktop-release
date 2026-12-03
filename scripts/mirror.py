#!/usr/bin/env python3
"""Archive official builds to GitHub Releases.

Every source-specific value (hosts, path templates, version patterns, asset
naming, product label, which major lines to watch) is supplied at run time as
JSON through the ``PARALLELSDESKTOP_MIRROR_CONFIG`` environment variable (a
GitHub Actions secret in CI) or a ``--config`` file. Nothing source-specific is
baked into this repository, and every URL the script touches is validated
against the configured host and asset layout so a tampered feed cannot redirect
a download to an unexpected place.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

USER_AGENT = "release-mirror/1.0"
CONFIG_ENV = "PARALLELSDESKTOP_MIRROR_CONFIG"
MAX_ASSET_BYTES = 4_000_000_000  # installers are ~150-650 MB; generous ceiling


@dataclass(frozen=True)
class Config:
    feed_host: str
    feed_path_template: str            # contains {major}
    files_host: str
    files_url_template: str            # contains {vmajor} and {version}
    asset_template: str                # contains {version}
    product_label: str
    version_re: str
    feed_version_patterns: tuple[str, ...]  # each has one capture group = version
    majors: tuple[int, ...]
    probe_ahead: int

    def feed_url(self, major: int) -> str:
        return f"https://{self.feed_host}{self.feed_path_template.format(major=major)}"

    def asset_name(self, version: str) -> str:
        return self.asset_template.format(version=version)

    def file_url(self, version: str) -> str:
        vmajor = version.split(".", 1)[0]
        return self.files_url_template.format(vmajor=vmajor, version=version)

    def secrets(self) -> list[str]:
        values = [
            self.feed_host, self.files_host, self.feed_path_template,
            self.files_url_template, self.asset_template, self.version_re,
            *self.feed_version_patterns,
            *(self.feed_url(m) for m in self.scan_majors()),
        ]
        return [v for v in values if v]

    def scan_majors(self) -> list[int]:
        top = max(self.majors)
        extra = {top + i for i in range(1, self.probe_ahead + 1)}
        return sorted(set(self.majors) | extra)


def load_config(source: dict) -> Config:
    try:
        config = Config(
            feed_host=str(source["feed_host"]),
            feed_path_template=str(source["feed_path_template"]),
            files_host=str(source["files_host"]),
            files_url_template=str(source["files_url_template"]),
            asset_template=str(source["asset_template"]),
            product_label=str(source["product_label"]),
            version_re=str(source["version_re"]),
            feed_version_patterns=tuple(str(p) for p in source["feed_version_patterns"]),
            majors=tuple(int(m) for m in source["majors"]),
            probe_ahead=int(source.get("probe_ahead", 0)),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid mirror config: {exc}") from exc
    if not config.feed_path_template.startswith("/"):
        raise ValueError("feed_path_template must start with '/'")
    if "{major}" not in config.feed_path_template:
        raise ValueError("feed_path_template must contain '{major}'")
    if "{version}" not in config.files_url_template:
        raise ValueError("files_url_template must contain '{version}'")
    if "{version}" not in config.asset_template:
        raise ValueError("asset_template must contain '{version}'")
    if not config.feed_version_patterns:
        raise ValueError("feed_version_patterns must be non-empty")
    if not config.majors:
        raise ValueError("majors must be non-empty")
    if not 0 <= config.probe_ahead <= 16:
        raise ValueError("probe_ahead must be between 0 and 16")
    re.compile(config.version_re)
    for pattern in config.feed_version_patterns:
        if re.compile(pattern).groups < 1:
            raise ValueError("each feed_version_pattern needs a capture group")
    return config


def load_config_from_env(config_path: str | None) -> Config:
    if config_path:
        text = Path(config_path).read_text(encoding="utf-8")
    else:
        text = os.environ.get(CONFIG_ENV, "").strip()
        if not text:
            raise ValueError(
                f"No mirror config: set the {CONFIG_ENV} environment variable "
                "(a GitHub Actions secret in CI) or pass --config <file.json>."
            )
    return load_config(json.loads(text))


def version_key(version: str) -> tuple[int, ...]:
    head, _, build = version.partition("-")
    parts = [int(part) for part in head.split(".")]
    parts.append(int(build) if build.isdigit() else 0)
    return tuple(parts)


@dataclass(frozen=True)
class Build:
    version: str
    url: str
    asset_name: str
    title: str

    @property
    def tag(self) -> str:
        return f"v{self.version}"

    @property
    def sort_key(self) -> tuple[int, ...]:
        return version_key(self.version)


def validate_file_url(config: Config, url: str, asset_name: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != config.files_host
        or parsed.port is not None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Unexpected download URL")
    if Path(parsed.path).name != asset_name:
        raise ValueError("Download URL file name does not match the expected asset")


def fetch_feed(config: Config, major: int) -> str | None:
    url = config.feed_url(major)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            if urllib.parse.urlparse(response.geturl()).hostname != config.feed_host:
                raise ValueError("Feed redirected off the configured host")
            return response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def collect_versions(config: Config) -> set[str]:
    patterns = [re.compile(pattern) for pattern in config.feed_version_patterns]
    version_re = re.compile(config.version_re)
    versions: set[str] = set()
    reachable = 0
    for major in config.scan_majors():
        text = fetch_feed(config, major)
        if text is None:
            continue
        reachable += 1
        for pattern in patterns:
            for match in pattern.findall(text):
                candidate = match if isinstance(match, str) else match[0]
                if version_re.fullmatch(candidate):
                    versions.add(candidate)
    if reachable == 0:
        raise ValueError("No feeds were reachable")
    return versions


def url_exists(url: str) -> bool:
    request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=30):
            return True
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise


def discover(config: Config) -> list[Build]:
    builds: list[Build] = []
    for version in collect_versions(config):
        url = config.file_url(version)
        asset_name = config.asset_name(version)
        try:
            validate_file_url(config, url, asset_name)
        except ValueError:
            continue
        builds.append(Build(
            version=version, url=url, asset_name=asset_name,
            title=f"{config.product_label} {version}",
        ))
    return builds


def list_release_tags(repo: str) -> set[str]:
    tags: set[str] = set()
    page = 1
    while True:
        result = subprocess.check_output(
            ["gh", "api", f"repos/{repo}/releases?per_page=100&page={page}"], text=True
        )
        batch = json.loads(result)
        tags.update(release["tag_name"] for release in batch)
        if len(batch) < 100:
            return tags
        page += 1


def release_is_incomplete(repo: str, build: Build) -> bool:
    expected = {build.asset_name, "SHA256SUMS.txt"}
    result = subprocess.check_output(
        ["gh", "api", f"repos/{repo}/releases/tags/{urllib.parse.quote(build.tag, safe='')}",
         "--jq", '[.assets[] | select(.state == "uploaded") | .name]'],
        text=True,
    )
    return not expected.issubset(set(json.loads(result)))


def download(config: Config, build: Build, destination: Path) -> str:
    validate_file_url(config, build.url, build.asset_name)
    request = urllib.request.Request(build.url, headers={"User-Agent": USER_AGENT})
    digest = hashlib.sha256()
    size = 0
    with urllib.request.urlopen(request, timeout=300) as response:
        if response.geturl() != build.url:
            validate_file_url(config, response.geturl(), build.asset_name)
        with destination.open("wb") as output:
            while chunk := response.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_ASSET_BYTES:
                    raise ValueError(f"{build.asset_name} exceeds {MAX_ASSET_BYTES} bytes")
                output.write(chunk)
                digest.update(chunk)
    if size == 0:
        raise ValueError(f"{build.asset_name} is empty")
    return digest.hexdigest()


def publish(repo: str, config: Config, build: Build, is_latest: bool, repair: bool) -> None:
    with tempfile.TemporaryDirectory(prefix="release-") as temporary:
        directory = Path(temporary)
        asset = directory / build.asset_name
        checksum = download(config, build, asset)
        line = f"{checksum}  {build.asset_name}"
        checksums = directory / "SHA256SUMS.txt"
        checksums.write_text(line + "\n", encoding="utf-8")
        if repair:
            subprocess.run(["gh", "release", "upload", build.tag, str(asset), str(checksums),
                            "--repo", repo, "--clobber"], check=True)
            return
        notes = directory / "RELEASE_NOTES.md"
        notes.write_text(
            f"{build.title}\n\n"
            "Mirrored byte-for-byte for version archival / offline use.\n\n"
            f"**SHA-256**\n```\n{line}\n```\n",
            encoding="utf-8",
        )
        subprocess.run([
            "gh", "release", "create", build.tag,
            "--repo", repo,
            "--title", build.title,
            "--notes-file", str(notes),
            "--latest" if is_latest else "--latest=false",
            str(asset), str(checksums),
        ], check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config")
    parser.add_argument("--include-prereleases", action="store_true",
                        help="accepted for interface parity; the stable feeds carry no pre-releases")
    parser.add_argument("--max-per-run", type=int, default=16)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.max_per_run <= 128:
        parser.error("--max-per-run must be between 1 and 128")

    try:
        config = load_config_from_env(args.config)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 1

    # On GitHub Actions, mask the source strings so no accidental print can leak
    # the source layout into the public run log.
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for secret in config.secrets():
            print(f"::add-mask::{secret}", flush=True)

    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not repo and not args.dry_run:
        print("Config error: GITHUB_REPOSITORY is not set", file=sys.stderr)
        return 1

    try:
        builds = discover(config)
    except Exception as exc:  # noqa: BLE001
        print(f"Discovery failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if not builds:
        print("No builds discovered.")
        return 0

    latest_version = max(builds, key=lambda b: b.sort_key).version

    try:
        mirrored = set() if args.dry_run else list_release_tags(repo)
    except Exception as exc:  # noqa: BLE001
        print(f"Listing releases failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    pending: list[Build] = []
    for build in sorted(builds, key=lambda b: b.sort_key):
        if build.tag in mirrored:
            if not args.dry_run and release_is_incomplete(repo, build):
                pending.append(build)
        elif args.dry_run or url_exists(build.url):
            pending.append(build)

    # Publish the newest build first so GitHub's "Latest" / the `releases/latest`
    # endpoint point at the true current version even mid-backfill; the rest
    # follow oldest-first so their created_at order matches version order.
    pending.sort(key=lambda b: (b.version != latest_version, b.sort_key))

    print(f"Discovered {len(builds)} builds; {len(pending)} not mirrored", flush=True)
    if args.dry_run:
        for build in pending[:args.max_per_run]:
            flag = " [Latest]" if build.version == latest_version else ""
            print(f"{build.tag}  ({build.title}){flag}")
        return 0

    failures = published = 0
    for build in pending:
        if published >= args.max_per_run:
            break
        try:
            publish(repo, config, build, is_latest=build.version == latest_version,
                    repair=build.tag in mirrored)
            published += 1
            print(f"Published {build.tag} ({published}/{args.max_per_run})", flush=True)
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"Failed {build.tag}: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)

    print(f"Published {published}; remaining {len(pending) - published}; failures {failures}", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
