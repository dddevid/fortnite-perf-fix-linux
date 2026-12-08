#!/usr/bin/env python3

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

EXT_NAME = "VK_NV_raw_access_chains"
ENV_VAR = "VKD3D_DISABLE_EXTENSIONS"
ENV_CONF_NAME = "99-fortnite-vkd3d.conf"
MANAGED_MARKER = "# Managed by fortnite-perf-fix-linux"


@dataclass
class Paths:
    home: Path = field(default_factory=Path.home)
    system_applications: Path = Path("/usr/share/applications")
    sys_drm: Path = Path("/sys/class/drm")
    desktop_dir: Path | None = None

    def __post_init__(self) -> None:
        if self.desktop_dir is None:
            self.desktop_dir = detect_desktop_dir(self.home)

    @property
    def env_d_file(self) -> Path:
        return self.home / ".config" / "environment.d" / ENV_CONF_NAME

    @property
    def user_applications(self) -> Path:
        return self.home / ".local" / "share" / "applications"

    @property
    def eglv2_root(self) -> Path:
        return self.home / ".local" / "share" / "com.epicgames.eglv2"

    @property
    def heroic_dirs(self) -> list[Path]:
        return [
            self.home / ".config" / "heroic",
            self.home / ".var" / "app" / "com.heroicgameslauncher.hgl" / "config" / "heroic",
        ]


def detect_desktop_dir(home: Path) -> Path:
    try:
        out = subprocess.check_output(
            ["xdg-user-dir", "DESKTOP"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        ).strip()
        if out:
            p = Path(out)
            if p.exists():
                return p
    except Exception:
        pass
    for candidate in ("Desktop", "Scrivania", "Escritorio", "Bureau", "Schreibtisch"):
        p = home / candidate
        if p.exists():
            return p
    return home / "Desktop"


def detect_nvidia_gpu(paths: Paths) -> tuple[bool, list[str]]:
    details: list[str] = []
    has_nvidia = False

    if paths.sys_drm.exists():
        for vendor_file in sorted(paths.sys_drm.glob("card*/device/vendor")):
            try:
                if vendor_file.read_text(encoding="utf-8").strip().lower() == "0x10de":
                    has_nvidia = True
                    details.append(f"PCI vendor 0x10de ({vendor_file.parent.parent.name})")
            except OSError:
                pass

    if shutil.which("nvidia-smi"):
        try:
            out = subprocess.check_output(
                ["nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=3,
            ).strip()
            if out:
                has_nvidia = True
                for line in out.splitlines():
                    details.append(f"nvidia-smi: {line.strip()}")
        except Exception:
            pass

    return has_nvidia, details


def detect_vulkan_raw_access_chains() -> bool | None:
    if not shutil.which("vulkaninfo"):
        return None
    try:
        out = subprocess.check_output(
            ["vulkaninfo"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        return EXT_NAME in out
    except Exception:
        return None


def find_crash_evidence(paths: Paths) -> list[dict[str, str]]:
    evidence: list[dict[str, str]] = []
    search_roots = [
        paths.eglv2_root / "compat" / "compatdata",
        paths.home / "Games" / "Heroic" / "Prefixes",
        paths.home / ".wine",
    ]
    seen: set[Path] = set()
    for root in search_roots:
        if not root.exists():
            continue
        for crash_xml in root.glob("**/FortniteGame/Saved/Crashes/*/CrashContext.runtime-xml"):
            if crash_xml in seen:
                continue
            seen.add(crash_xml)
            try:
                xml_text = crash_xml.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            has_hang = "GameThread timed out waiting for RenderThread" in xml_text
            log_file = crash_xml.with_name("FortniteGame.log")
            has_es31_d3d12 = False
            has_gpu_timeout = False
            if log_file.exists():
                try:
                    log_text = log_file.read_text(encoding="utf-8", errors="ignore")
                    has_es31_d3d12 = "ES31_D3D12RHI" in log_text
                    has_gpu_timeout = "LogD3D12RHI: Warning: GPU timeout" in log_text
                except OSError:
                    pass
            if has_hang and (has_es31_d3d12 or has_gpu_timeout):
                evidence.append(
                    {
                        "crash_dir": str(crash_xml.parent),
                        "es31_d3d12": str(has_es31_d3d12),
                        "gpu_timeout": str(has_gpu_timeout),
                    }
                )
    return evidence


def merge_extension_list(existing: str, ext: str = EXT_NAME) -> str:
    items = [part.strip() for part in existing.split(",") if part.strip()]
    if ext not in items:
        items.append(ext)
    return ",".join(items)


def remove_extension_from_list(existing: str, ext: str = EXT_NAME) -> str:
    items = [part.strip() for part in existing.split(",") if part.strip() and part.strip() != ext]
    return ",".join(items)


def atomic_write_text(path: Path, content: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        if mode is not None:
            os.chmod(tmp_path, mode)
        elif path.exists():
            os.chmod(tmp_path, path.stat().st_mode & 0o777)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def backup_once(path: Path) -> Path | None:
    if not path.exists():
        return None
    bak = path.with_name(path.name + ".bak")
    if not bak.exists():
        shutil.copy2(path, bak)
    return bak


def apply_environment_d(paths: Paths, dry_run: bool = False) -> tuple[bool, str]:
    target = paths.env_d_file
    if target.exists():
        lines = target.read_text(encoding="utf-8", errors="ignore").splitlines()
        new_lines: list[str] = []
        found = False
        changed = False
        for line in lines:
            stripped = line.strip()
            if stripped.startswith(f"{ENV_VAR}="):
                found = True
                current_val = stripped.split("=", 1)[1].strip().strip('"').strip("'")
                merged = merge_extension_list(current_val)
                if merged != current_val:
                    new_lines.append(f"{ENV_VAR}={merged}")
                    changed = True
                else:
                    new_lines.append(line)
            else:
                new_lines.append(line)
        if not found:
            new_lines.append(f"{ENV_VAR}={EXT_NAME}")
            changed = True
        if not changed:
            return False, f"Already configured: {target}"
        if not dry_run:
            backup_once(target)
            atomic_write_text(target, "\n".join(new_lines) + "\n")
        return True, f"Updated {target}"

    content = f"{MANAGED_MARKER}\n{ENV_VAR}={EXT_NAME}\n"
    if not dry_run:
        atomic_write_text(target, content)
    return True, f"Created {target}"


def revert_environment_d(paths: Paths, dry_run: bool = False) -> tuple[bool, str]:
    target = paths.env_d_file
    if not target.exists():
        return False, f"Not present: {target}"
    text = target.read_text(encoding="utf-8", errors="ignore")
    lines = text.splitlines()
    if MANAGED_MARKER in text and len([l for l in lines if l.strip() and not l.strip().startswith("#")]) <= 1:
        if not dry_run:
            target.unlink()
        return True, f"Removed {target}"

    new_lines: list[str] = []
    changed = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(f"{ENV_VAR}="):
            current_val = stripped.split("=", 1)[1].strip().strip('"').strip("'")
            reduced = remove_extension_from_list(current_val)
            if reduced != current_val:
                changed = True
            if reduced:
                new_lines.append(f"{ENV_VAR}={reduced}")
        elif stripped != MANAGED_MARKER:
            new_lines.append(line)
    if not changed:
        return False, f"No change needed in {target}"
    if not dry_run:
        if any(l.strip() and not l.strip().startswith("#") for l in new_lines):
            atomic_write_text(target, "\n".join(new_lines) + "\n")
        else:
            target.unlink()
    return True, f"Reverted {target}"


def sync_systemd_user_env(apply_mode: bool, dry_run: bool = False) -> tuple[bool, str]:
    if not shutil.which("systemctl"):
        return False, "systemctl not found; skipped live systemd user env"
    try:
        current_out = subprocess.check_output(
            ["systemctl", "--user", "show-environment"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
    except Exception:
        return False, "systemd user session unavailable; skipped live env update"

    current_val = ""
    for line in current_out.splitlines():
        if line.startswith(f"{ENV_VAR}="):
            current_val = line.split("=", 1)[1]
            break

    if apply_mode:
        merged = merge_extension_list(current_val)
        if merged == current_val:
            return False, f"systemd --user already has {ENV_VAR}={merged}"
        if not dry_run:
            subprocess.run(
                ["systemctl", "--user", "set-environment", f"{ENV_VAR}={merged}"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
        return True, f"Updated systemd --user {ENV_VAR}={merged}"

    if not current_val or EXT_NAME not in current_val.split(","):
        return False, f"systemd --user does not contain {EXT_NAME}"
    reduced = remove_extension_from_list(current_val)
    if not dry_run:
        if reduced:
            subprocess.run(
                ["systemctl", "--user", "set-environment", f"{ENV_VAR}={reduced}"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
        else:
            subprocess.run(
                ["systemctl", "--user", "unset-environment", ENV_VAR],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
    return True, f"Reverted systemd --user {ENV_VAR}"


def _parse_user_settings_dict(path: Path) -> dict[str, Any] | None:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except Exception:
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "user_settings":
                    try:
                        val = ast.literal_eval(node.value)
                        if isinstance(val, dict):
                            return dict(val)
                    except Exception:
                        return None
    return None


def find_eglv2_proton_runtimes(paths: Paths) -> list[Path]:
    runtime_dir = paths.eglv2_root / "compat" / "runtime"
    if not runtime_dir.exists():
        return []
    return sorted(p for p in runtime_dir.iterdir() if p.is_dir() and (p / "proton").exists())


def apply_proton_user_settings(runtime_dir: Path, dry_run: bool = False) -> tuple[bool, str]:
    target = runtime_dir / "user_settings.py"
    if target.exists():
        parsed = _parse_user_settings_dict(target)
        if parsed is None:
            return False, f"Skipped custom/non-literal {target} (not overwritten)"
        existing_val = str(parsed.get(ENV_VAR, ""))
        merged = merge_extension_list(existing_val)
        if existing_val == merged:
            return False, f"Already configured: {target}"
        parsed[ENV_VAR] = merged
        content = f"{MANAGED_MARKER}\nuser_settings = {json.dumps(parsed, indent=4)}\n"
        if not dry_run:
            backup_once(target)
            atomic_write_text(target, content)
        return True, f"Updated {target}"

    content = (
        f"{MANAGED_MARKER}\n"
        "user_settings = {\n"
        f'    "{ENV_VAR}": "{EXT_NAME}",\n'
        "}\n"
    )
    if not dry_run:
        atomic_write_text(target, content)
    return True, f"Created {target}"


def revert_proton_user_settings(runtime_dir: Path, dry_run: bool = False) -> tuple[bool, str]:
    target = runtime_dir / "user_settings.py"
    if not target.exists():
        return False, f"Not present: {target}"
    text = target.read_text(encoding="utf-8", errors="ignore")
    parsed = _parse_user_settings_dict(target)
    if parsed is None:
        return False, f"Skipped custom/non-literal {target}"
    if ENV_VAR not in parsed or EXT_NAME not in str(parsed[ENV_VAR]).split(","):
        return False, f"No change needed in {target}"

    reduced = remove_extension_from_list(str(parsed[ENV_VAR]))
    if reduced:
        parsed[ENV_VAR] = reduced
    else:
        parsed.pop(ENV_VAR, None)

    if not parsed and MANAGED_MARKER in text:
        if not dry_run:
            target.unlink()
        return True, f"Removed {target}"

    content = f"user_settings = {json.dumps(parsed, indent=4)}\n"
    if MANAGED_MARKER in text:
        content = f"{MANAGED_MARKER}\n" + content
    if not dry_run:
        atomic_write_text(target, content)
    return True, f"Reverted {target}"


def patch_desktop_exec_line(exec_value: str, apply_mode: bool) -> tuple[str, bool]:
    try:
        tokens = shlex.split(exec_value)
    except ValueError:
        return exec_value, False
    if not tokens:
        return exec_value, False

    idx = 0
    if tokens[0] == "env":
        idx = 1

    env_tokens: list[str] = []
    while idx < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[idx]):
        env_tokens.append(tokens[idx])
        idx += 1

    cmd_tokens = tokens[idx:]
    if not cmd_tokens:
        return exec_value, False

    new_env_tokens: list[str] = []
    found_var = False
    changed = False

    for tok in env_tokens:
        key, val = tok.split("=", 1)
        if key == ENV_VAR:
            found_var = True
            if apply_mode:
                merged = merge_extension_list(val)
                if merged != val:
                    changed = True
                new_env_tokens.append(f"{ENV_VAR}={merged}")
            else:
                reduced = remove_extension_from_list(val)
                if reduced != val:
                    changed = True
                if reduced:
                    new_env_tokens.append(f"{ENV_VAR}={reduced}")
        else:
            new_env_tokens.append(tok)

    if apply_mode and not found_var:
        new_env_tokens.append(f"{ENV_VAR}={EXT_NAME}")
        changed = True

    if not changed:
        return exec_value, False

    rebuilt_tokens = (["env"] + new_env_tokens if new_env_tokens else []) + cmd_tokens
    return shlex.join(rebuilt_tokens), True


def _update_desktop_file(source: Path, dest: Path, apply_mode: bool, dry_run: bool) -> tuple[bool, str]:
    if not source.exists():
        return False, f"Missing {source}"
    raw = source.read_text(encoding="utf-8", errors="ignore")
    line_ending = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.splitlines()
    new_lines: list[str] = []
    changed = False
    in_desktop_entry = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("["):
            in_desktop_entry = stripped == "[Desktop Entry]"
        if in_desktop_entry and line.startswith("Exec="):
            exec_val = line[len("Exec="):]
            new_exec, line_changed = patch_desktop_exec_line(exec_val, apply_mode=apply_mode)
            if line_changed:
                changed = True
                new_lines.append(f"Exec={new_exec}")
                continue
        new_lines.append(line)

    if not changed:
        return False, f"Already up to date: {dest}"

    if not dry_run:
        if dest.exists():
            backup_once(dest)
        mode = source.stat().st_mode & 0o777
        atomic_write_text(dest, line_ending.join(new_lines) + line_ending, mode=mode)
    return True, f"Updated {dest}"


def find_desktop_targets(paths: Paths) -> list[tuple[Path, Path]]:
    targets: list[tuple[Path, Path]] = []

    user_egl = paths.user_applications / "epic-games-launcher.desktop"
    sys_egl = paths.system_applications / "epic-games-launcher.desktop"
    if user_egl.exists():
        targets.append((user_egl, user_egl))
    elif sys_egl.exists():
        targets.append((sys_egl, user_egl))

    if paths.user_applications.exists():
        for df in sorted(paths.user_applications.glob("*.desktop")):
            if df == user_egl:
                continue
            try:
                txt = df.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if "EpicGamesLauncher" in txt or "com.epicgames.launcher://" in txt:
                targets.append((df, df))

    if paths.desktop_dir and paths.desktop_dir.exists():
        for df in sorted(paths.desktop_dir.glob("*.desktop")):
            try:
                txt = df.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if "Fortnite" in txt or "com.epicgames.launcher://" in txt or "EpicGamesLauncher" in txt:
                targets.append((df, df))

    return targets


def _find_heroic_fortnite_configs(paths: Paths) -> list[tuple[Path, str]]:
    found: list[tuple[Path, str]] = []
    for hdir in paths.heroic_dirs:
        games_cfg = hdir / "GamesConfig"
        if not games_cfg.exists():
            continue
        for jf in sorted(games_cfg.glob("*.json")):
            try:
                data = json.loads(jf.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            app_key: str | None = None
            if jf.stem.lower() == "fortnite" and "Fortnite" in data:
                app_key = "Fortnite"
            else:
                for k, v in data.items():
                    if k == "version" or not isinstance(v, dict):
                        continue
                    prefix = str(v.get("winePrefix", ""))
                    if "fortnite" in k.lower() or "fortnite" in prefix.lower():
                        app_key = k
                        break
            if app_key and isinstance(data.get(app_key), dict):
                found.append((jf, app_key))
    return found


def apply_heroic_config(jf: Path, app_key: str, dry_run: bool = False) -> tuple[bool, str]:
    data = json.loads(jf.read_text(encoding="utf-8"))
    cfg = data[app_key]
    env_opts = cfg.setdefault("enviromentOptions", [])
    if not isinstance(env_opts, list):
        return False, f"Unexpected enviromentOptions format in {jf}"

    for entry in env_opts:
        if isinstance(entry, dict) and entry.get("key") == ENV_VAR:
            current_val = str(entry.get("value", ""))
            merged = merge_extension_list(current_val)
            if merged == current_val:
                return False, f"Already configured: {jf}"
            entry["value"] = merged
            if not dry_run:
                backup_once(jf)
                atomic_write_text(jf, json.dumps(data, indent=2) + "\n")
            return True, f"Updated {jf}"

    env_opts.append({"key": ENV_VAR, "value": EXT_NAME})
    if not dry_run:
        backup_once(jf)
        atomic_write_text(jf, json.dumps(data, indent=2) + "\n")
    return True, f"Updated {jf}"


def revert_heroic_config(jf: Path, app_key: str, dry_run: bool = False) -> tuple[bool, str]:
    data = json.loads(jf.read_text(encoding="utf-8"))
    cfg = data.get(app_key, {})
    env_opts = cfg.get("enviromentOptions")
    if not isinstance(env_opts, list):
        return False, f"No change needed in {jf}"

    new_opts: list[Any] = []
    changed = False
    for entry in env_opts:
        if isinstance(entry, dict) and entry.get("key") == ENV_VAR:
            val = str(entry.get("value", ""))
            reduced = remove_extension_from_list(val)
            if reduced != val:
                changed = True
            if reduced:
                new_entry = dict(entry)
                new_entry["value"] = reduced
                new_opts.append(new_entry)
        else:
            new_opts.append(entry)

    if not changed:
        return False, f"No change needed in {jf}"
    cfg["enviromentOptions"] = new_opts
    if not dry_run:
        atomic_write_text(jf, json.dumps(data, indent=2) + "\n")
    return True, f"Reverted {jf}"


def run_diagnose(paths: Paths) -> int:
    has_nvidia, gpu_details = detect_nvidia_gpu(paths)
    has_ext = detect_vulkan_raw_access_chains()
    crashes = find_crash_evidence(paths)
    runtimes = find_eglv2_proton_runtimes(paths)
    desktop_targets = find_desktop_targets(paths)
    heroic_cfgs = _find_heroic_fortnite_configs(paths)

    print("=== Fortnite Performance Mode (Linux / NVIDIA) Diagnostics ===")
    print(f"NVIDIA GPU detected : {'Yes' if has_nvidia else 'No'}")
    for d in gpu_details:
        print(f"  - {d}")

    if has_ext is True:
        print(f"Vulkan {EXT_NAME}: Present")
    elif has_ext is False:
        print(f"Vulkan {EXT_NAME}: Not reported")
    else:
        print(f"Vulkan {EXT_NAME}: Unknown (vulkaninfo unavailable)")

    print(f"Matching crash logs : {len(crashes)}")
    for c in crashes[:5]:
        print(f"  - {c['crash_dir']} (ES31_D3D12RHI={c['es31_d3d12']}, GPU timeout={c['gpu_timeout']})")

    print("\n=== Detected Targets & Fix Status ===")
    env_ok = False
    if paths.env_d_file.exists():
        env_ok = EXT_NAME in paths.env_d_file.read_text(encoding="utf-8", errors="ignore")
    print(f"environment.d       : {'APPLIED' if env_ok else 'NOT APPLIED'} ({paths.env_d_file})")

    if runtimes:
        for rt in runtimes:
            us = rt / "user_settings.py"
            parsed = _parse_user_settings_dict(us) if us.exists() else None
            rt_ok = bool(parsed and EXT_NAME in str(parsed.get(ENV_VAR, "")).split(","))
            print(f"EGLv2 Proton        : {'APPLIED' if rt_ok else 'NOT APPLIED'} ({rt.name})")
    else:
        print("EGLv2 Proton        : None detected")

    if desktop_targets:
        for src, dst in desktop_targets:
            txt = (dst if dst.exists() else src).read_text(encoding="utf-8", errors="ignore")
            ok = EXT_NAME in txt
            print(f"Desktop shortcut    : {'APPLIED' if ok else 'NOT APPLIED'} ({dst})")
    else:
        print("Desktop shortcut    : None detected")

    if heroic_cfgs:
        for jf, key in heroic_cfgs:
            data = json.loads(jf.read_text(encoding="utf-8"))
            opts = data.get(key, {}).get("enviromentOptions", [])
            ok = any(
                isinstance(e, dict) and e.get("key") == ENV_VAR and EXT_NAME in str(e.get("value", "")).split(",")
                for e in opts
            )
            print(f"Heroic config       : {'APPLIED' if ok else 'NOT APPLIED'} ({jf})")
    else:
        print("Heroic config       : None detected")

    return 0


def run_apply(paths: Paths, dry_run: bool = False) -> int:
    prefix = "[DRY-RUN] " if dry_run else ""
    print(f"{prefix}Applying {ENV_VAR}={EXT_NAME} ...")
    changes = 0

    for changed, msg in [
        apply_environment_d(paths, dry_run=dry_run),
        sync_systemd_user_env(apply_mode=True, dry_run=dry_run),
    ]:
        changes += int(changed)
        print(f"  - {msg}")

    for rt in find_eglv2_proton_runtimes(paths):
        changed, msg = apply_proton_user_settings(rt, dry_run=dry_run)
        changes += int(changed)
        print(f"  - {msg}")

    for src, dst in find_desktop_targets(paths):
        changed, msg = _update_desktop_file(src, dst, apply_mode=True, dry_run=dry_run)
        changes += int(changed)
        print(f"  - {msg}")

    for jf, key in _find_heroic_fortnite_configs(paths):
        changed, msg = apply_heroic_config(jf, key, dry_run=dry_run)
        changes += int(changed)
        print(f"  - {msg}")

    if not dry_run and shutil.which("update-desktop-database") and paths.user_applications.exists():
        subprocess.run(
            ["update-desktop-database", str(paths.user_applications)],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )

    print(f"\nDone ({changes} update(s)). Restart Epic Games Launcher / Heroic if it was already running.")
    return 0


def run_revert(paths: Paths, dry_run: bool = False) -> int:
    prefix = "[DRY-RUN] " if dry_run else ""
    print(f"{prefix}Reverting {ENV_VAR}={EXT_NAME} ...")
    changes = 0

    for changed, msg in [
        revert_environment_d(paths, dry_run=dry_run),
        sync_systemd_user_env(apply_mode=False, dry_run=dry_run),
    ]:
        changes += int(changed)
        print(f"  - {msg}")

    for rt in find_eglv2_proton_runtimes(paths):
        changed, msg = revert_proton_user_settings(rt, dry_run=dry_run)
        changes += int(changed)
        print(f"  - {msg}")

    for src, dst in find_desktop_targets(paths):
        if dst.exists():
            changed, msg = _update_desktop_file(dst, dst, apply_mode=False, dry_run=dry_run)
            changes += int(changed)
            print(f"  - {msg}")

    for jf, key in _find_heroic_fortnite_configs(paths):
        changed, msg = revert_heroic_config(jf, key, dry_run=dry_run)
        changes += int(changed)
        print(f"  - {msg}")

    print(f"\nDone ({changes} revert(s)).")
    return 0


def main(argv: list[str] | None = None) -> int:
    if not sys.platform.startswith("linux"):
        print("This tool only works on Linux.", file=sys.stderr)
        return 1

    parser = argparse.ArgumentParser(
        description="Diagnose and fix Fortnite Performance Mode GPU hangs on Linux + NVIDIA."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Run read-only diagnostics (default)")
    mode.add_argument("--apply", action="store_true", help="Apply the VKD3D fix automatically")
    mode.add_argument("--revert", action="store_true", help="Revert changes made by --apply")
    parser.add_argument("--dry-run", action="store_true", help="Show planned changes without writing files")

    args = parser.parse_args(argv)
    paths = Paths()

    if args.apply:
        return run_apply(paths, dry_run=args.dry_run)
    if args.revert:
        return run_revert(paths, dry_run=args.dry_run)
    if args.check or not sys.stdin.isatty():
        return run_diagnose(paths)

    run_diagnose(paths)
    try:
        answer = input("\nApply the fix now? [y/N]: ").strip().lower()
    except EOFError:
        return 0
    if answer in {"y", "yes", "s", "si", "sì"}:
        return run_apply(paths, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
