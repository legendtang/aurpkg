#!/usr/bin/env python3
"""Check upstream versions and optionally update PKGBUILDs in this AUR monorepo."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zlib
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
UA = "Mozilla/5.0 (X11; Linux x86_64) aurpkg-updater/1.0"


@dataclass
class CheckResult:
    package: str
    status: str  # up-to-date | updated | update-available | needs-manual | error
    current: str
    latest: str
    message: str
    changed: bool = False


def make_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    h = {"User-Agent": UA}
    if extra:
        h.update(extra)
    return h


def http_get_bytes(url: str, headers: dict[str, str] | None = None, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers=make_headers(headers))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def http_get_text(url: str, headers: dict[str, str] | None = None, timeout: int = 30) -> str:
    return http_get_bytes(url, headers=headers, timeout=timeout).decode("utf-8", errors="ignore")


def http_post_json(url: str, payload: dict[str, Any], timeout: int = 30) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers=make_headers({"Content-Type": "application/json"}),
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_head_ok(url: str, timeout: int = 20) -> bool:
    req = urllib.request.Request(url, headers=make_headers(), method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 400
    except urllib.error.HTTPError:
        return False


def download_and_sha256(url: str, dest: Path | None = None, timeout: int = 300) -> str:
    req = urllib.request.Request(url, headers=make_headers())
    h = hashlib.sha256()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        f = dest.open("wb") if dest else None
        try:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
                if f:
                    f.write(chunk)
        finally:
            if f:
                f.close()
    return h.hexdigest()


def parse_ver(v: str) -> tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", v)]
    return tuple(nums) if nums else (0,)


def list_hrefs(url: str) -> list[str]:
    html = http_get_text(url)
    return re.findall(r'href="([^"]+)"', html)


def read_var(text: str, name: str) -> str:
    m = re.search(rf"^{re.escape(name)}=(?:'([^']*)'|\"([^\"]*)\"|([^\s#]+))", text, re.M)
    if not m:
        return ""
    return next(g for g in m.groups() if g is not None)


def replace_var(text: str, name: str, value: str) -> str:
    pattern = re.compile(rf"^({re.escape(name)}=)(?:'[^']*'|\"[^\"]*\"|[^\s#]+)", re.M)
    m = pattern.search(text)
    if not m:
        raise ValueError(f"Variable {name} not found in PKGBUILD")
    existing = m.group(0)[len(m.group(1)) :]
    if existing.startswith("'") and existing.endswith("'"):
        formatted = f"'{value}'"
    elif existing.startswith('"') and existing.endswith('"'):
        formatted = f'"{value}"'
    else:
        formatted = value
    return pattern.sub(lambda match: match.group(1) + formatted, text, count=1)


def read_first_sha256(text: str) -> str:
    m = re.search(r"sha256sums=\(\s*'([0-9a-fA-F]{64})'", text, re.S)
    return m.group(1).lower() if m else ""


def replace_first_sha256(text: str, new_sha: str) -> str:
    pattern = re.compile(r"(sha256sums=\(\s*')([0-9a-fA-F]{64})(')", re.S)
    if not pattern.search(text):
        raise ValueError("First sha256sums entry not found in PKGBUILD")
    return pattern.sub(rf"\g<1>{new_sha.lower()}\g<3>", text, count=1)


def gh_headers() -> dict[str, str]:
    h = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


# ---------------------------------------------------------------------------
# Per-package checkers
# ---------------------------------------------------------------------------


def check_welink_wine(apply: bool) -> CheckResult:
    pkg_dir = ROOT / "welink-wine"
    pb_path = pkg_dir / "PKGBUILD"
    text = pb_path.read_text(encoding="utf-8")
    cur_ver = read_var(text, "pkgver")
    cur_rel = int(read_var(text, "pkgrel") or "1")
    cur_build = read_var(text, "_build")
    cur_fileid = read_var(text, "_fileid")

    api = (
        "https://api.welink.huaweicloud.com/mcloud/mag/ProxyForText/pc/"
        "appstore_appservice/api/cloudlink/patch/free/check/version/pc/1"
    )
    resp = http_post_json(
        api,
        {
            "appId": "com.huawei.cloud.welink",
            "weOs": "10.0.19045",
            "weDevice": "5",
            "weVCode": 1,
        },
    )
    if resp.get("status") != 1 or not resp.get("data"):
        return CheckResult("welink-wine", "error", cur_ver, "?", f"Unexpected API response: {resp}")

    data = resp["data"]
    new_ver = str(data["versionName"]).strip()
    update_url = str(data["updateUrl"]).strip()
    new_sha = str(data["sha256"]).strip().lower()

    m = re.search(r"/down/([0-9a-fA-F]+)/WeLink_Win_cloud_(.+?)\.exe$", update_url)
    if not m:
        return CheckResult("welink-wine", "error", cur_ver, new_ver, f"Cannot parse updateUrl: {update_url}")
    new_fileid, new_build = m.group(1), m.group(2)

    if new_ver == cur_ver and new_build == cur_build and new_fileid == cur_fileid:
        return CheckResult("welink-wine", "up-to-date", f"{cur_ver}-{cur_rel}", new_ver, "Already latest")

    if parse_ver(new_ver) < parse_ver(cur_ver):
        return CheckResult("welink-wine", "up-to-date", f"{cur_ver}-{cur_rel}", new_ver, "API returned older version")

    dl_url = f"https://welink.huaweicloud.com/appstore/file/web/free/down/{new_fileid}/WeLink_Win_cloud_{new_build}.exe"
    if not http_head_ok(dl_url):
        return CheckResult("welink-wine", "error", cur_ver, new_ver, f"Download URL failed HEAD check: {dl_url}")

    new_rel = 1 if new_ver != cur_ver else cur_rel + 1
    if not apply:
        return CheckResult("welink-wine", "update-available", f"{cur_ver}-{cur_rel}", f"{new_ver}-{new_rel}", f"New WeLink build {new_build}")

    updated = text
    updated = replace_var(updated, "pkgver", new_ver)
    updated = replace_var(updated, "_build", new_build)
    updated = replace_var(updated, "_fileid", new_fileid)
    updated = replace_var(updated, "pkgrel", str(new_rel))
    updated = replace_first_sha256(updated, new_sha)
    pb_path.write_text(updated, encoding="utf-8")
    return CheckResult(
        "welink-wine",
        "updated",
        f"{cur_ver}-{cur_rel}",
        f"{new_ver}-{new_rel}",
        f"Updated WeLink to {new_ver} (build {new_build})",
        changed=True,
    )


def peek_ohos_sdk_version(tar_gz_url: str) -> tuple[str, str] | None:
    """Peek first 2 MiB of ohos-sdk tarball via HTTP Range to read linux zip version & releaseType."""
    data = http_get_bytes(tar_gz_url, headers={"Range": "bytes=0-2097151"}, timeout=60)
    raw = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(data)
    pos = 0
    while pos + 512 <= len(raw):
        hdr = raw[pos : pos + 512]
        if hdr == b"\x00" * 512:
            break
        name = hdr[:100].split(b"\x00", 1)[0].decode("utf-8", errors="ignore")
        size_s = hdr[124:136].split(b"\x00", 1)[0].strip()
        size = int(size_s, 8) if size_s else 0
        m = re.match(r"^ohos-sdk/linux/[a-z]+-linux-x64-(\d+(?:\.\d+)+)-(Release|Beta)\.zip$", name)
        if m:
            return m.group(1), m.group(2)
        pos += 512 + ((size + 511) // 512) * 512
    return None


def check_ohos_sdk(apply: bool) -> CheckResult:
    pkg_dir = ROOT / "ohos-sdk"
    pb_path = pkg_dir / "PKGBUILD"
    text = pb_path.read_text(encoding="utf-8")
    cur_ver = read_var(text, "pkgver")
    cur_rel = int(read_var(text, "pkgrel") or "1")
    cur_sha = read_first_sha256(text)

    base = "https://mirrors.huaweicloud.com/openharmony/os/"
    rel_dirs = []
    for href in list_hrefs(base):
        m = re.match(r"^(\d+(?:\.\d+)+)-Release/$", href)
        if m:
            rel_dirs.append((parse_ver(m.group(1)), href))
    if not rel_dirs:
        return CheckResult("ohos-sdk", "error", cur_ver, "?", "No *-Release/ directories found on mirror")

    rel_dirs.sort(key=lambda x: x[0], reverse=True)
    latest_os_dir = rel_dirs[0][1]
    dir_url = base + latest_os_dir

    candidates: list[tuple[str, str]] = []
    for href in list_hrefs(dir_url):
        m = re.match(r"^ohos-sdk-windows_linux-public(?:_(\d{8}))?\.tar\.gz$", href)
        if m:
            candidates.append((m.group(1) or "00000000", href))
    if not candidates:
        return CheckResult("ohos-sdk", "error", cur_ver, "?", f"No linux public SDK tarball in {dir_url}")

    candidates.sort(key=lambda x: x[0], reverse=True)
    reldate, filename = candidates[0]
    tar_url = dir_url + filename
    sha_txt = http_get_text(tar_url + ".sha256").strip()
    m_sha = re.search(r"([0-9a-fA-F]{64})", sha_txt)
    if not m_sha:
        return CheckResult("ohos-sdk", "error", cur_ver, "?", f"Cannot parse .sha256 from {tar_url}.sha256")
    new_sha = m_sha.group(1).lower()

    if new_sha == cur_sha:
        return CheckResult("ohos-sdk", "up-to-date", f"{cur_ver}-{cur_rel}", f"{cur_ver} ({latest_os_dir.rstrip('/')})", "SHA256 matches latest Release SDK")

    peek = peek_ohos_sdk_version(tar_url)
    if not peek:
        return CheckResult(
            "ohos-sdk",
            "needs-manual",
            f"{cur_ver}-{cur_rel}",
            latest_os_dir.rstrip("/"),
            f"New SDK archive {tar_url} detected, but could not peek linux zip version from header",
        )
    new_ver, rel_type = peek
    if rel_type != "Release":
        return CheckResult(
            "ohos-sdk",
            "needs-manual",
            f"{cur_ver}-{cur_rel}",
            f"{new_ver}-{rel_type}",
            f"New archive {filename} in {latest_os_dir} is tagged {rel_type}, skipping auto-update",
        )

    new_api = new_ver.split(".")[0]
    new_rel = 1 if new_ver != cur_ver else cur_rel + 1
    if not apply:
        return CheckResult(
            "ohos-sdk",
            "update-available",
            f"{cur_ver}-{cur_rel}",
            f"{new_ver}-{new_rel}",
            f"New OpenHarmony SDK in {latest_os_dir}{filename}",
        )

    updated = text
    updated = replace_var(updated, "pkgver", new_ver)
    updated = replace_var(updated, "_api", new_api)
    updated = replace_var(updated, "pkgrel", str(new_rel))
    if reldate != "00000000":
        updated = replace_var(updated, "_reldate", reldate)
        local_name = "ohos-sdk-${pkgver}-${_reldate}.tar.gz"
        remote_url = f"https://mirrors.huaweicloud.com/openharmony/os/{latest_os_dir}ohos-sdk-windows_linux-public_${{_reldate}}.tar.gz"
    else:
        updated = replace_var(updated, "_reldate", latest_os_dir.rstrip("/"))
        local_name = "ohos-sdk-${pkgver}-${_reldate}.tar.gz"
        remote_url = f"https://mirrors.huaweicloud.com/openharmony/os/{latest_os_dir}ohos-sdk-windows_linux-public.tar.gz"

    updated = re.sub(
        r'^source=\("[^"]+"\)',
        f'source=("{local_name}::{remote_url}")',
        updated,
        count=1,
        flags=re.M,
    )
    updated = re.sub(
        r'^noextract=\("[^"]+"\)',
        f'noextract=("{local_name}")',
        updated,
        count=1,
        flags=re.M,
    )
    updated = replace_first_sha256(updated, new_sha)
    pb_path.write_text(updated, encoding="utf-8")
    return CheckResult(
        "ohos-sdk",
        "updated",
        f"{cur_ver}-{cur_rel}",
        f"{new_ver}-{new_rel}",
        f"Updated to {latest_os_dir}{filename} (API {new_api})",
        changed=True,
    )


def check_bisheng_compiler(apply: bool) -> CheckResult:
    pkg_dir = ROOT / "bisheng-compiler"
    pb_path = pkg_dir / "PKGBUILD"
    text = pb_path.read_text(encoding="utf-8")
    cur_ver = read_var(text, "pkgver")
    cur_rel = int(read_var(text, "pkgrel") or "1")

    hce_base = "https://repo.huaweicloud.com/hce/"
    hce_vers = []
    for href in list_hrefs(hce_base):
        m = re.match(r"^(\d+\.\d+)/$", href)
        if m:
            hce_vers.append((parse_ver(m.group(1)), m.group(1)))
    hce_vers.sort(reverse=True)

    best_rpm: tuple[tuple[int, ...], int, str, str, str, str] | None = None
    # Check top 2 HCE major versions (e.g. 3.0, 2.0)
    for _, hce_ver in hce_vers[:2]:
        for repo_kind in ("os", "updates"):
            url = f"{hce_base}{hce_ver}/{repo_kind}/x86_64/Packages/"
            try:
                hrefs = list_hrefs(url)
            except Exception:
                continue
            for href in hrefs:
                m = re.match(r"^bisheng-compiler-(\d+(?:\.\d+)+)-(\d+)\.(hce\d+)\.x86_64\.rpm$", href)
                if m:
                    ver, rpm_rel, hce_tag = m.group(1), int(m.group(2)), m.group(3)
                    cand = (parse_ver(ver), rpm_rel, ver, hce_tag, url + href, href)
                    if best_rpm is None or (cand[0], cand[1]) > (best_rpm[0], best_rpm[1]):
                        best_rpm = cand

    # Also check Kunpeng archive for any newer x86 tarball
    kunpeng_url = "https://mirrors.huaweicloud.com/kunpeng/archive/compiler/bisheng_compiler/"
    best_x86_tar: tuple[tuple[int, ...], str] | None = None
    try:
        for href in list_hrefs(kunpeng_url):
            m = re.match(r"^BiShengCompiler-(\d+(?:\.\d+)+)-x86-linux\.tar\.gz$", href)
            if m:
                v = m.group(1)
                if best_x86_tar is None or parse_ver(v) > best_x86_tar[0]:
                    best_x86_tar = (parse_ver(v), v)
    except Exception:
        pass

    if best_rpm and best_rpm[0] > parse_ver(cur_ver):
        _, _, new_ver, new_hce, rpm_url, rpm_file = best_rpm
        if not apply:
            return CheckResult("bisheng-compiler", "update-available", f"{cur_ver}-{cur_rel}", f"{new_ver}-1", f"New HCE RPM: {rpm_file}")
        new_sha = download_and_sha256(rpm_url)
        updated = text
        updated = replace_var(updated, "pkgver", new_ver)
        updated = replace_var(updated, "_hce", new_hce)
        updated = replace_var(updated, "pkgrel", "1")
        updated = re.sub(
            r'^source=\("[^"]+"\)',
            f'source=("{rpm_file}::{rpm_url}")',
            updated,
            count=1,
            flags=re.M,
        )
        updated = re.sub(
            r'^noextract=\("[^"]+"\)',
            f'noextract=("{rpm_file}")',
            updated,
            count=1,
            flags=re.M,
        )
        updated = replace_first_sha256(updated, new_sha)
        pb_path.write_text(updated, encoding="utf-8")
        return CheckResult("bisheng-compiler", "updated", f"{cur_ver}-{cur_rel}", f"{new_ver}-1", f"Updated from HCE RPM {rpm_file}", changed=True)

    if best_x86_tar and best_x86_tar[0] > parse_ver(cur_ver):
        return CheckResult(
            "bisheng-compiler",
            "needs-manual",
            f"{cur_ver}-{cur_rel}",
            best_x86_tar[1],
            f"Newer x86 tarball BiShengCompiler-{best_x86_tar[1]}-x86-linux.tar.gz appeared on Kunpeng archive (needs packaging switch from RPM)",
        )

    latest_seen = best_rpm[2] if best_rpm else cur_ver
    return CheckResult("bisheng-compiler", "up-to-date", f"{cur_ver}-{cur_rel}", latest_seen, "Latest x86_64 RPM on HCE")


def check_bisheng_compiler15(apply: bool) -> CheckResult:
    pkg_dir = ROOT / "bisheng-compiler15"
    pb_path = pkg_dir / "PKGBUILD"
    text = pb_path.read_text(encoding="utf-8")
    cur_ver = read_var(text, "pkgver")
    cur_rel = int(read_var(text, "pkgrel") or "1")

    base = "https://mirrors.huaweicloud.com/kunpeng/archive/compiler/bisheng_compiler/"
    hrefs = list_hrefs(base)
    cands: list[tuple[tuple[int, ...], str, str]] = []
    for href in hrefs:
        m = re.match(r"^BiShengCompiler-(3\.2(?:\.\d+)*)-x86-linux\.tar\.gz$", href)
        if m:
            cands.append((parse_ver(m.group(1)), m.group(1), href))
    if not cands:
        return CheckResult("bisheng-compiler15", "error", cur_ver, "?", "No 3.2.* x86 tarballs found")

    cands.sort(reverse=True)
    best_tuple, new_ver, filename = cands[0]
    if best_tuple <= parse_ver(cur_ver):
        return CheckResult("bisheng-compiler15", "up-to-date", f"{cur_ver}-{cur_rel}", new_ver, "Already latest 3.2.x x86 release")

    if not apply:
        return CheckResult("bisheng-compiler15", "update-available", f"{cur_ver}-{cur_rel}", f"{new_ver}-1", f"New tarball {filename}")

    tar_url = base + filename
    new_sha = ""
    try:
        sha_txt = http_get_text(tar_url + ".sha256")
        m_sha = re.search(r"([0-9a-fA-F]{64})", sha_txt)
        if m_sha:
            new_sha = m_sha.group(1).lower()
    except Exception:
        pass
    if not new_sha:
        new_sha = download_and_sha256(tar_url)

    updated = text
    updated = replace_var(updated, "pkgver", new_ver)
    updated = replace_var(updated, "pkgrel", "1")
    updated = replace_first_sha256(updated, new_sha)
    pb_path.write_text(updated, encoding="utf-8")
    return CheckResult("bisheng-compiler15", "updated", f"{cur_ver}-{cur_rel}", f"{new_ver}-1", f"Updated to {filename}", changed=True)


def check_lowlat(apply: bool) -> CheckResult:
    pkg_dir = ROOT / "lowlat"
    pb_path = pkg_dir / "PKGBUILD"
    text = pb_path.read_text(encoding="utf-8")
    cur_ver = read_var(text, "pkgver")
    cur_rel = int(read_var(text, "pkgrel") or "1")
    cur_commit = read_var(text, "_commit")

    repo_info = json.loads(http_get_text("https://api.github.com/repos/nomi-san/lowlat", headers=gh_headers()))
    default_branch = repo_info["default_branch"]
    commit_info = json.loads(
        http_get_text(f"https://api.github.com/repos/nomi-san/lowlat/commits/{default_branch}", headers=gh_headers())
    )
    new_commit = commit_info["sha"]
    commit_date_iso = commit_info["commit"]["committer"]["date"]
    commit_date = datetime.fromisoformat(commit_date_iso.replace("Z", "+00:00")).astimezone(timezone.utc).strftime("%Y%m%d")
    commit_subject = commit_info["commit"]["message"].splitlines()[0]

    if new_commit == cur_commit:
        return CheckResult("lowlat", "up-to-date", f"{cur_ver}-{cur_rel}", f"{cur_ver} ({cur_commit[:7]})", "HEAD matches _commit")

    # Derive new pkgver (preserve 0.1.0pre1 prefix if still pre-release)
    base_prefix = cur_ver.rsplit(".", 1)[0] if re.search(r"\.\d{8}$", cur_ver) else cur_ver
    new_ver = f"{base_prefix}.{commit_date}"
    if new_ver == cur_ver:
        new_ver = f"{base_prefix}.{commit_date}r{new_commit[:7]}"

    # Test local patches cleanly against the new tarball before touching PKGBUILD
    tar_url = f"https://github.com/nomi-san/lowlat/archive/{new_commit}.tar.gz"
    patches = sorted(pkg_dir.glob("*.patch"))
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        tar_path = tmp_path / f"lowlat-{new_commit}.tar.gz"
        new_sha = download_and_sha256(tar_url, dest=tar_path)
        with tarfile.open(tar_path, "r:gz") as tf:
            tf.extractall(tmp_path)
        src_dir = tmp_path / f"lowlat-{new_commit}"
        for p in patches:
            res = subprocess.run(
                ["patch", "--dry-run", "-Np1", "-i", str(p)],
                cwd=src_dir,
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                detail = (res.stdout + "\n" + res.stderr).strip()[:600]
                return CheckResult(
                    "lowlat",
                    "needs-manual",
                    f"{cur_ver}-{cur_rel}",
                    f"{new_ver} ({new_commit[:7]})",
                    f"New upstream commit `{new_commit[:10]}` ({commit_subject}), but `{p.name}` failed dry-run:\n```\n{detail}\n```",
                )

    if not apply:
        return CheckResult(
            "lowlat",
            "update-available",
            f"{cur_ver}-{cur_rel}",
            f"{new_ver}-1",
            f"New commit {new_commit[:10]} ({commit_subject}); local patches apply cleanly",
        )

    updated = text
    updated = replace_var(updated, "_commit", new_commit)
    updated = replace_var(updated, "pkgver", new_ver)
    updated = replace_var(updated, "pkgrel", "1")
    updated = replace_first_sha256(updated, new_sha)
    pb_path.write_text(updated, encoding="utf-8")
    return CheckResult(
        "lowlat",
        "updated",
        f"{cur_ver}-{cur_rel}",
        f"{new_ver}-1",
        f"Updated to commit {new_commit[:10]} ({commit_subject}); patches verified",
        changed=True,
    )


def check_krdp_git(apply: bool, force_vcs: bool = False) -> CheckResult:
    pkg_dir = ROOT / "krdp-git"
    pb_path = pkg_dir / "PKGBUILD"
    text = pb_path.read_text(encoding="utf-8")
    cur_ver = read_var(text, "pkgver")
    cur_rel = int(read_var(text, "pkgrel") or "1")
    cur_base = cur_ver.split(".r", 1)[0]

    # Use git protocol rather than GitLab web raw URLs, which may return 403 to cloud runner IPs.
    with tempfile.TemporaryDirectory() as tmp:
        repo_dir = Path(tmp) / "krdp.git"
        subprocess.run(
            [
                "git",
                "clone",
                "--bare",
                "--depth=1",
                "--filter=blob:none",
                "--single-branch",
                "--branch",
                "master",
                "https://invent.kde.org/plasma/krdp.git",
                str(repo_dir),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        cmake = subprocess.check_output(
            ["git", "-C", str(repo_dir), "show", "HEAD:CMakeLists.txt"],
            text=True,
        )

    m = re.search(r'^set\(PROJECT_VERSION\s+"([^"]+)"\)', cmake, re.M)
    if not m:
        return CheckResult("krdp-git", "error", cur_ver, "?", "Cannot parse PROJECT_VERSION from CMakeLists.txt")
    proj_ver = m.group(1)

    if proj_ver == cur_base and not force_vcs:
        return CheckResult("krdp-git", "up-to-date", f"{cur_ver}-{cur_rel}", proj_ver, "VCS package; PROJECT_VERSION unchanged")

    with tempfile.TemporaryDirectory() as tmp:
        repo_dir = Path(tmp) / "krdp.git"
        subprocess.run(
            ["git", "clone", "--bare", "--single-branch", "--branch", "master", "https://invent.kde.org/plasma/krdp.git", str(repo_dir)],
            check=True,
            capture_output=True,
            text=True,
        )
        rev_count = subprocess.check_output(["git", "-C", str(repo_dir), "rev-list", "--count", "HEAD"], text=True).strip()
        short_sha = subprocess.check_output(["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"], text=True).strip()

    new_ver = f"{proj_ver}.r{rev_count}.g{short_sha}"
    if new_ver == cur_ver:
        return CheckResult("krdp-git", "up-to-date", f"{cur_ver}-{cur_rel}", new_ver, "Already at latest commit")

    if not apply:
        return CheckResult("krdp-git", "update-available", f"{cur_ver}-{cur_rel}", f"{new_ver}-1", f"PROJECT_VERSION={proj_ver}")

    updated = text
    updated = replace_var(updated, "pkgver", new_ver)
    updated = replace_var(updated, "pkgrel", "1")
    pb_path.write_text(updated, encoding="utf-8")
    return CheckResult("krdp-git", "updated", f"{cur_ver}-{cur_rel}", f"{new_ver}-1", f"Bumped VCS pkgver to {new_ver}", changed=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Check & update AUR packages")
    parser.add_argument("--apply", action="store_true", help="Apply updates to PKGBUILD files")
    parser.add_argument("--package", default="", help="Only check a single package")
    parser.add_argument("--force-vcs", action="store_true", help="Force bump VCS packages (krdp-git)")
    parser.add_argument("--report-json", default="", help="Write JSON report to this path")
    args = parser.parse_args()

    checkers = {
        "bisheng-compiler": lambda: check_bisheng_compiler(args.apply),
        "bisheng-compiler15": lambda: check_bisheng_compiler15(args.apply),
        "krdp-git": lambda: check_krdp_git(args.apply, force_vcs=args.force_vcs),
        "lowlat": lambda: check_lowlat(args.apply),
        "ohos-sdk": lambda: check_ohos_sdk(args.apply),
        "welink-wine": lambda: check_welink_wine(args.apply),
    }

    targets = [args.package] if args.package else list(checkers.keys())
    results: list[CheckResult] = []
    for pkg in targets:
        if pkg not in checkers:
            print(f"Unknown package: {pkg}", file=sys.stderr)
            return 2
        try:
            res = checkers[pkg]()
        except Exception as exc:
            res = CheckResult(pkg, "error", "?", "?", f"{type(exc).__name__}: {exc}")
        results.append(res)

    lines = [
        "| Package | Status | Current | Latest | Details |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    for r in results:
        single_line_msg = r.message.splitlines()[0].replace("|", "\\|")
        lines.append(f"| `{r.package}` | `{r.status}` | `{r.current}` | `{r.latest}` | {single_line_msg} |")
    md = "\n".join(lines)
    print(md)

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write("### Upstream Version Check\n\n" + md + "\n\n")

    if args.report_json:
        Path(args.report_json).write_text(
            json.dumps([asdict(r) for r in results], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
