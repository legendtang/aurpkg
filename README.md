# aurpkg

Personal AUR packages maintained by [Wensheng Tang](https://aur.archlinux.org/packages?SeB=m&K=legendtang), with automated upstream version tracking and AUR publishing via GitHub Actions.

[![Check & Auto-Update](https://github.com/legendtang/aurpkg/actions/workflows/update.yml/badge.svg)](https://github.com/legendtang/aurpkg/actions/workflows/update.yml)
[![Push to AUR](https://github.com/legendtang/aurpkg/actions/workflows/push-aur.yml/badge.svg)](https://github.com/legendtang/aurpkg/actions/workflows/push-aur.yml)

## Packages

| Package | Upstream Source | Auto-Update Strategy |
| :--- | :--- | :--- |
| [`bisheng-compiler`](bisheng-compiler/) | Huawei Cloud EulerOS (HCE) x86_64 RPM | Check HCE `os/` & `updates/` for newer versions; auto-bump & push to AUR |
| [`bisheng-compiler15`](bisheng-compiler15/) | Kunpeng BiSheng Compiler 3.2 archive | Check `BiShengCompiler-3.2.*-x86-linux.tar.gz` + `.sha256`; auto-bump & push |
| [`krdp-git`](krdp-git/) | `invent.kde.org/plasma/krdp` (`master`) | VCS package: bump only when upstream `PROJECT_VERSION` changes (or manual `force_vcs`) |
| [`lowlat`](lowlat/) | `github.com/nomi-san/lowlat` | Check new commits/releases & dry-run local patch; auto-bump if clean, else open Issue |
| [`ohos-sdk`](ohos-sdk/) | `mirrors.huaweicloud.com/openharmony/os/` | Track latest `*-Release` Linux Public SDK `.sha256` + header peek; auto-bump & push |
| [`welink-wine`](welink-wine/) | Huawei Cloud WeLink PC check API | Query official WeLink check API (`versionName`, `updateUrl`, `sha256`); auto-bump & push |

## Workflows

- **`.github/workflows/update.yml`**: Runs daily (`00:37 UTC` / `08:37 UTC+8`) and via `workflow_dispatch`. Runs `.github/scripts/check_updates.py`, regenerates `.SRCINFO` in `archlinux:base-devel`, commits updates to `main`, pushes updated packages to AUR, and opens/updates a GitHub Issue if manual intervention is needed.
- **`.github/workflows/push-aur.yml`**: Runs on `push` to `main` (when package directories change), `workflow_dispatch`, or `workflow_call`. Validates `PKGBUILD` / `.SRCINFO` in `archlinux:base-devel` and pushes changed packages to `ssh://aur@aur.archlinux.org/<pkg>.git` using the `AUR_SSH_PRIVATE_KEY` secret.
