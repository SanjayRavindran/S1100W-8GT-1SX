#!/usr/bin/env python3
"""Resolve upstream logicog/RTLPlayground main/ref state, compatibility, and release status."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import posixpath
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


USER_AGENT = "S1100W-8GT-1SX-CI/2.0"
DEFAULT_MACHINE = "HASIVO_S1100WP_8GT_1SX_SE"
DEFAULT_INSTALLER_MAKEFILE = "installer/Makefile"
MACHINE_REGISTRY_PATH = "machine/machines.json"
VERSION_RE = re.compile(r"^VERSION\s*[:?]?=\s*([^\s#]+)", re.MULTILINE)


def github_headers(token: str = "") -> dict[str, str]:
    """Build standard GitHub REST API headers."""
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _retry_delay_seconds(attempt: int, headers: object | None = None) -> float:
    """Compute retry delay, honoring numeric Retry-After headers clamped to 1..30s."""
    if headers is not None:
        raw_retry_after = headers.get("Retry-After")
        if raw_retry_after is not None:
            try:
                seconds = float(str(raw_retry_after).strip())
                return max(1.0, min(30.0, seconds))
            except ValueError:
                pass
    return float(2 ** (attempt + 1))


def fetch_url(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    retries: int = 3,
    timeout: int = 15,
) -> tuple[int, bytes]:
    """Fetch a URL with exponential backoff on transient failures."""
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)

    last_err: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url, method=method, headers=req_headers)
        delay: float | None = None
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return 404, b""
            last_err = err
            rate_limited_403 = err.code == 403 and (
                (err.headers and err.headers.get("X-RateLimit-Remaining") == "0")
                or (err.headers and err.headers.get("Retry-After") is not None)
            )
            if err.code not in (429, 500, 502, 503, 504) and not rate_limited_403:
                raise
            delay = _retry_delay_seconds(attempt, err.headers)
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as err:
            last_err = err
            delay = _retry_delay_seconds(attempt)

        if attempt < retries - 1:
            time.sleep(delay if delay is not None else _retry_delay_seconds(attempt))

    raise RuntimeError(f"Failed to {method} {url} after {retries} attempts: {last_err}")


def resolve_upstream_commit(upstream: str, ref: str, token: str) -> tuple[str, str, str]:
    """Resolve `ref` on `upstream` to (full_sha, commit_date, first_subject_line)."""
    encoded_ref = urllib.parse.quote(ref, safe="")
    api_url = f"https://api.github.com/repos/{upstream}/commits/{encoded_ref}"
    status, payload = fetch_url(api_url, headers=github_headers(token))
    if status != 200:
        raise RuntimeError(f"Failed to resolve ref '{ref}' in {upstream} (HTTP {status}).")

    data = json.loads(payload.decode("utf-8"))
    full_sha = str(data.get("sha", "")).strip()
    if not full_sha:
        raise RuntimeError(f"Missing commit SHA when resolving '{ref}' in {upstream}.")

    commit_info = data.get("commit", {})
    commit_date = (
        commit_info.get("committer", {}).get("date")
        or commit_info.get("author", {}).get("date")
        or ""
    ).strip()
    message = str(commit_info.get("message", "")).strip()
    subject = message.splitlines()[0].strip() if message else ""
    return full_sha, commit_date, subject


def is_upstream_tag(upstream: str, ref: str, token: str) -> bool:
    """Return True if `ref` resolves to a git tag in `upstream`."""
    if ref in ("main", "master"):
        return False
    encoded_ref = urllib.parse.quote(ref, safe="")
    api_url = f"https://api.github.com/repos/{upstream}/git/ref/tags/{encoded_ref}"
    status, _ = fetch_url(api_url, headers=github_headers(token))
    return status == 200


def get_makefile_version(upstream: str, commit_sha: str) -> str:
    """Fetch top-level Makefile from `upstream@commit_sha` and extract `VERSION`."""
    encoded_sha = urllib.parse.quote(commit_sha, safe="")
    raw_url = f"https://raw.githubusercontent.com/{upstream}/{encoded_sha}/Makefile"
    status, payload = fetch_url(raw_url)
    if status != 200:
        raise RuntimeError(
            f"Failed to fetch Makefile at {upstream}@{commit_sha[:7]} (HTTP {status})."
        )
    match = VERSION_RE.search(payload.decode("utf-8", errors="replace"))
    if not match:
        raise RuntimeError(
            f"Could not parse VERSION from {upstream}@{commit_sha[:7]}/Makefile."
        )
    return match.group(1).strip()


def _resolve_pcb_symlink_target(pcb_rel_path: str, payload: bytes) -> str | None:
    """Return resolved repo path if raw GitHub returned a git symlink target for a .c file."""
    text = payload.decode("utf-8", errors="replace").strip("\r\n")
    if not text or "\n" in text or "\r" in text:
        return None
    if any(ch.isspace() for ch in text):
        return None
    if text.startswith("#") or text.startswith("/") or not text.endswith(".c"):
        return None

    parent_dir = posixpath.dirname(pcb_rel_path)
    resolved = posixpath.normpath(posixpath.join(parent_dir, text))
    return resolved


def is_ref_compatible(
    upstream: str, commit_sha: str, machine: str = DEFAULT_MACHINE
) -> tuple[bool, str]:
    """Verify the upstream commit includes target machine support and OEM installer."""
    encoded_sha = urllib.parse.quote(commit_sha, safe="")
    base_raw = f"https://raw.githubusercontent.com/{upstream}/{encoded_sha}"

    inst_status, _ = fetch_url(f"{base_raw}/{DEFAULT_INSTALLER_MAKEFILE}", method="HEAD")
    if inst_status != 200:
        return False, f"missing {DEFAULT_INSTALLER_MAKEFILE} (HTTP {inst_status})"

    reg_status, reg_payload = fetch_url(f"{base_raw}/{MACHINE_REGISTRY_PATH}")
    if reg_status == 200:
        try:
            registry = json.loads(reg_payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as err:
            return False, f"invalid JSON in {MACHINE_REGISTRY_PATH}: {err}"

        if not isinstance(registry, list) or not all(
            isinstance(entry, dict) for entry in registry
        ):
            return False, f"{MACHINE_REGISTRY_PATH} must be a JSON array of objects"

        matches = [entry for entry in registry if entry.get("machine") == machine]
        if not matches:
            related = [
                str(entry.get("machine", ""))
                for entry in registry
                if any(
                    kw in f"{entry.get('machine', '')} {entry.get('friendly_name', '')} {entry.get('pcb', '')}".lower()
                    for kw in ("s1100", "hasivo")
                )
            ]
            related_str = ", ".join(m for m in related if m) or "none"
            return (
                False,
                f"machine '{machine}' not found in {MACHINE_REGISTRY_PATH} (related: {related_str})",
            )
        if len(matches) > 1:
            return False, f"duplicate machine '{machine}' entries in {MACHINE_REGISTRY_PATH}"

        entry = matches[0]
        friendly_name = entry.get("friendly_name")
        pcb = entry.get("pcb")
        if not isinstance(friendly_name, str) or not friendly_name.strip():
            return False, f"missing friendly_name for '{machine}' in {MACHINE_REGISTRY_PATH}"
        if not isinstance(pcb, str) or not pcb.strip():
            return False, f"missing pcb for '{machine}' in {MACHINE_REGISTRY_PATH}"
        pcb = pcb.strip()

        pcb_rel_path = f"machine/pcb/{pcb}.c"
        pcb_status, pcb_payload = fetch_url(f"{base_raw}/{pcb_rel_path}")
        if pcb_status != 200:
            return False, f"missing {pcb_rel_path} for '{machine}' (HTTP {pcb_status})"

        symlink_target = _resolve_pcb_symlink_target(pcb_rel_path, pcb_payload)
        if symlink_target is not None:
            if not symlink_target.startswith("machine/") or symlink_target.startswith(".."):
                return (
                    False,
                    f"invalid symlink target '{symlink_target}' for {pcb_rel_path}",
                )
            target_status, _ = fetch_url(f"{base_raw}/{symlink_target}", method="HEAD")
            if target_status != 200:
                return (
                    False,
                    f"broken symlink target '{symlink_target}' from {pcb_rel_path} (HTTP {target_status})",
                )

        return True, f"compatible via {MACHINE_REGISTRY_PATH} (pcb={pcb})"

    if reg_status == 404:
        legacy_header = f"machine/{machine}.h"
        legacy_status, _ = fetch_url(f"{base_raw}/{legacy_header}", method="HEAD")
        if legacy_status == 200:
            return True, f"compatible via legacy {legacy_header}"
        return False, f"missing {MACHINE_REGISTRY_PATH} and legacy {legacy_header}"

    return False, f"unexpected HTTP {reg_status} fetching {MACHINE_REGISTRY_PATH}"


def release_exists(repo: str, tag: str, token: str) -> bool:
    """Return True if a GitHub release for `tag` already exists in `repo`."""
    if not repo:
        return False
    encoded_tag = urllib.parse.quote(tag, safe="")
    api_url = f"https://api.github.com/repos/{repo}/releases/tags/{encoded_tag}"
    status, _ = fetch_url(api_url, headers=github_headers(token))
    return status == 200


def write_github_outputs(outputs: dict[str, str]) -> None:
    """Write key=value pairs to GITHUB_OUTPUT when running inside GitHub Actions."""
    for key, value in outputs.items():
        if "\n" in key or "\r" in key or "\n" in value or "\r" in value:
            raise ValueError(f"Multiline output is not allowed for key '{key}'.")
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8", newline="\n") as fh:
        for key, value in outputs.items():
            fh.write(f"{key}={value}\n")


def append_step_summary(lines: list[str]) -> None:
    """Append markdown lines to GITHUB_STEP_SUMMARY when running inside Actions."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def decide_build(
    *,
    event: str,
    target_ref: str,
    upstream_branch: str,
    publish_release: bool,
    force_build: bool,
    repo: str,
    upstream: str,
    token: str,
    machine: str = DEFAULT_MACHINE,
) -> tuple[dict[str, str], list[str]]:
    """Determine build outputs and summary lines for the triggering GitHub event."""
    if event in ("push", "pull_request"):
        effective_ref = upstream_branch
    elif event == "schedule":
        effective_ref = upstream_branch
    elif event == "workflow_dispatch":
        effective_ref = target_ref or upstream_branch
    else:
        effective_ref = target_ref or upstream_branch

    commit_sha, commit_date, commit_subject = resolve_upstream_commit(
        upstream, effective_ref, token
    )
    short_sha = commit_sha[:7]

    compatible, compat_reason = is_ref_compatible(upstream, commit_sha, machine=machine)
    if not compatible:
        raise RuntimeError(
            f"Upstream ref '{effective_ref}' ({short_sha}) in {upstream} is incompatible ({compat_reason})."
        )

    fw_version = get_makefile_version(upstream, commit_sha)
    if event == "workflow_dispatch" and is_upstream_tag(upstream, effective_ref, token):
        release_tag = effective_ref
    else:
        release_tag = f"v{fw_version}-{short_sha}"

    if event in ("push", "pull_request"):
        outputs = {
            "should_build": "true",
            "target_ref": effective_ref,
            "commit_sha": commit_sha,
            "short_sha": short_sha,
            "fw_version": fw_version,
            "release_tag": release_tag,
            "publish_release": "false",
            "force_build": "false",
            "machine": machine,
        }
        return outputs, [
            "### CI Build Verification",
            f"- Trigger event: `{event}`",
            f"- Upstream ref: `{upstream}@{effective_ref}` (`{short_sha}`, {commit_date or 'unknown date'})",
            f"- Target machine: `{machine}` ({compat_reason})",
            f"- Head commit: {commit_subject}",
            "- Release publication: disabled (verification & artifact build only)",
        ]

    if event == "schedule":
        if not force_build and release_exists(repo, release_tag, token):
            outputs = {
                "should_build": "false",
                "target_ref": effective_ref,
                "commit_sha": commit_sha,
                "short_sha": short_sha,
                "fw_version": fw_version,
                "release_tag": release_tag,
                "publish_release": "false",
                "force_build": "false",
                "machine": machine,
            }
            return outputs, [
                "### Weekly Upstream Main Check",
                f"- Upstream `{upstream}@{effective_ref}` is at `{short_sha}` (`{commit_subject}`).",
                f"- Compatibility: `{machine}` ({compat_reason}).",
                f"- Release `{release_tag}` is already published in `{repo}`; no new upstream commits since last release. Skipping redundant build.",
            ]

        outputs = {
            "should_build": "true",
            "target_ref": effective_ref,
            "commit_sha": commit_sha,
            "short_sha": short_sha,
            "fw_version": fw_version,
            "release_tag": release_tag,
            "publish_release": "true",
            "force_build": "true" if force_build else "false",
            "machine": machine,
        }
        return outputs, [
            "### Weekly Upstream Main Release Build",
            f"- Upstream ref: `{upstream}@{effective_ref}` (`{short_sha}`, {commit_date or 'unknown date'})",
            f"- Target machine: `{machine}` ({compat_reason})",
            f"- Head commit: {commit_subject}",
            f"- Target release tag: `{release_tag}` (Makefile `v{fw_version}`)",
            "- Proceeding to compile, verify checksums, generate release notes, and publish release.",
        ]

    # workflow_dispatch (or other manual/custom triggers)
    if publish_release and not force_build and release_exists(repo, release_tag, token):
        outputs = {
            "should_build": "false",
            "target_ref": effective_ref,
            "commit_sha": commit_sha,
            "short_sha": short_sha,
            "fw_version": fw_version,
            "release_tag": release_tag,
            "publish_release": "false",
            "force_build": "false",
            "machine": machine,
        }
        return outputs, [
            "### Manual Dispatch Skipped",
            f"- Release `{release_tag}` already exists in `{repo}` (upstream `{upstream}@{effective_ref}` -> `{short_sha}`).",
            f"- Compatibility: `{machine}` ({compat_reason}).",
            "- Re-run with `force_build=true` to rebuild and overwrite release assets.",
        ]

    outputs = {
        "should_build": "true",
        "target_ref": effective_ref,
        "commit_sha": commit_sha,
        "short_sha": short_sha,
        "fw_version": fw_version,
        "release_tag": release_tag,
        "publish_release": "true" if publish_release else "false",
        "force_build": "true" if force_build else "false",
        "machine": machine,
    }
    return outputs, [
        "### Manual Firmware Build",
        f"- Upstream ref: `{upstream}@{effective_ref}` (`{short_sha}`, {commit_date or 'unknown date'})",
        f"- Target machine: `{machine}` ({compat_reason})",
        f"- Head commit: {commit_subject}",
        f"- Target release tag: `{release_tag}`",
        f"- Publish GitHub Release: `{outputs['publish_release']}`",
        f"- Force rebuild: `{outputs['force_build']}`",
    ]


def parse_bool(val: str) -> bool:
    return val.strip().lower() in ("1", "true", "yes", "on")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", required=True)
    parser.add_argument("--target-ref", default="")
    parser.add_argument("--upstream-branch", default="main")
    parser.add_argument("--publish-release", default="false")
    parser.add_argument("--force-build", default="false")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--upstream", default="logicog/RTLPlayground")
    parser.add_argument("--machine", default=DEFAULT_MACHINE)
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN", "")
    outputs, summary = decide_build(
        event=args.event.strip(),
        target_ref=args.target_ref.strip(),
        upstream_branch=args.upstream_branch.strip() or "main",
        publish_release=parse_bool(args.publish_release),
        force_build=parse_bool(args.force_build),
        repo=args.repo.strip(),
        upstream=args.upstream.strip(),
        token=token,
        machine=args.machine.strip() or DEFAULT_MACHINE,
    )

    for key, value in outputs.items():
        print(f"{key}={value}")
    print("\n".join(summary))

    write_github_outputs(outputs)
    append_step_summary(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
