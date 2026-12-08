#!/usr/bin/env python3

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fortnite_perf_fix as mod


class TestFortnitePerfFix(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.sys_apps = self.root / "usr_apps"
        self.desktop = self.home / "Desktop"
        self.sys_drm = self.root / "sys_drm"
        self.home.mkdir(parents=True)
        self.sys_apps.mkdir(parents=True)
        self.desktop.mkdir(parents=True)
        self.sys_drm.mkdir(parents=True)

        self.paths = mod.Paths(
            home=self.home,
            system_applications=self.sys_apps,
            sys_drm=self.sys_drm,
            desktop_dir=self.desktop,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_nvidia_sysfs_and_crash_detection(self) -> None:
        vendor = self.sys_drm / "card1" / "device" / "vendor"
        vendor.parent.mkdir(parents=True)
        vendor.write_text("0x10de\n", encoding="utf-8")

        has_nv, details = mod.detect_nvidia_gpu(self.paths)
        self.assertTrue(has_nv)
        self.assertTrue(any("0x10de" in d for d in details))

        crash_dir = (
            self.paths.eglv2_root
            / "compat"
            / "compatdata"
            / "Fortnite"
            / "pfx"
            / "drive_c"
            / "users"
            / "steamuser"
            / "AppData"
            / "Local"
            / "FortniteGame"
            / "Saved"
            / "Crashes"
            / "UECC-Test"
        )
        crash_dir.mkdir(parents=True)
        (crash_dir / "CrashContext.runtime-xml").write_text(
            "<ErrorMessage>GameThread timed out waiting for RenderThread after 40.00 seconds</ErrorMessage>",
            encoding="utf-8",
        )
        (crash_dir / "FortniteGame.log").write_text(
            "LogRHI: Selected ES31_D3D12RHI\nLogD3D12RHI: Warning: GPU timeout\n",
            encoding="utf-8",
        )

        ev = mod.find_crash_evidence(self.paths)
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["es31_d3d12"], "True")
        self.assertEqual(ev[0]["gpu_timeout"], "True")

    def test_environment_d_apply_merge_idempotent_revert(self) -> None:
        self.paths.env_d_file.parent.mkdir(parents=True)
        self.paths.env_d_file.write_text(
            "FOO=bar\nVKD3D_DISABLE_EXTENSIONS=VK_OTHER_EXT\n",
            encoding="utf-8",
        )

        changed, _ = mod.apply_environment_d(self.paths)
        self.assertTrue(changed)
        txt = self.paths.env_d_file.read_text(encoding="utf-8")
        self.assertIn("FOO=bar", txt)
        self.assertIn("VKD3D_DISABLE_EXTENSIONS=VK_OTHER_EXT,VK_NV_raw_access_chains", txt)

        changed2, _ = mod.apply_environment_d(self.paths)
        self.assertFalse(changed2)

        rev, _ = mod.revert_environment_d(self.paths)
        self.assertTrue(rev)
        txt_rev = self.paths.env_d_file.read_text(encoding="utf-8")
        self.assertIn("VKD3D_DISABLE_EXTENSIONS=VK_OTHER_EXT", txt_rev)
        self.assertNotIn("VK_NV_raw_access_chains", txt_rev)

    def test_proton_user_settings_merge_and_revert(self) -> None:
        rt = self.paths.eglv2_root / "compat" / "runtime" / "GE-Proton11-14"
        rt.mkdir(parents=True)
        (rt / "proton").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        (rt / "user_settings.py").write_text('user_settings = {"PROTON_LOG": "1"}\n', encoding="utf-8")

        changed, _ = mod.apply_proton_user_settings(rt)
        self.assertTrue(changed)
        parsed = mod._parse_user_settings_dict(rt / "user_settings.py")
        self.assertEqual(parsed["PROTON_LOG"], "1")
        self.assertEqual(parsed["VKD3D_DISABLE_EXTENSIONS"], "VK_NV_raw_access_chains")

        rev, _ = mod.revert_proton_user_settings(rt)
        self.assertTrue(rev)
        parsed_rev = mod._parse_user_settings_dict(rt / "user_settings.py")
        self.assertEqual(parsed_rev, {"PROTON_LOG": "1"})

    def test_desktop_exec_patching_and_revert(self) -> None:
        sys_egl = self.sys_apps / "epic-games-launcher.desktop"
        sys_egl.write_text(
            "[Desktop Entry]\nName=Epic Games Launcher\nExec=EpicGamesLauncher %u\n",
            encoding="utf-8",
        )
        fn_desktop = self.desktop / "Fortnite.desktop"
        fn_desktop.write_text(
            '[Desktop Entry]\nName=Fortnite\nExec="/usr/lib/epic-games-launcher/bin/EpicGamesLauncher" "com.epicgames.launcher://apps/fn?action=launch"\n',
            encoding="utf-8",
        )

        targets = mod.find_desktop_targets(self.paths)
        self.assertEqual(len(targets), 2)

        for src, dst in targets:
            changed, _ = mod._update_desktop_file(src, dst, apply_mode=True, dry_run=False)
            self.assertTrue(changed)
            changed2, _ = mod._update_desktop_file(dst, dst, apply_mode=True, dry_run=False)
            self.assertFalse(changed2)

        user_egl = self.paths.user_applications / "epic-games-launcher.desktop"
        self.assertIn("VKD3D_DISABLE_EXTENSIONS=VK_NV_raw_access_chains", user_egl.read_text(encoding="utf-8"))
        self.assertIn("VKD3D_DISABLE_EXTENSIONS=VK_NV_raw_access_chains", fn_desktop.read_text(encoding="utf-8"))

        for _, dst in targets:
            rev, _ = mod._update_desktop_file(dst, dst, apply_mode=False, dry_run=False)
            self.assertTrue(rev)
        self.assertNotIn("VKD3D_DISABLE_EXTENSIONS", fn_desktop.read_text(encoding="utf-8"))

    def test_heroic_config_apply_and_revert(self) -> None:
        h_cfg_dir = self.home / ".config" / "heroic" / "GamesConfig"
        h_cfg_dir.mkdir(parents=True)
        fn_json = h_cfg_dir / "Fortnite.json"
        fn_json.write_text(
            json.dumps(
                {
                    "Fortnite": {
                        "autoInstallVkd3d": True,
                        "enviromentOptions": [{"key": "GAMEMODE", "value": "1"}],
                    },
                    "version": "v0",
                }
            ),
            encoding="utf-8",
        )

        cfgs = mod._find_heroic_fortnite_configs(self.paths)
        self.assertEqual(len(cfgs), 1)
        changed, _ = mod.apply_heroic_config(cfgs[0][0], cfgs[0][1])
        self.assertTrue(changed)

        data = json.loads(fn_json.read_text(encoding="utf-8"))
        opts = data["Fortnite"]["enviromentOptions"]
        self.assertIn({"key": "VKD3D_DISABLE_EXTENSIONS", "value": "VK_NV_raw_access_chains"}, opts)
        self.assertIn({"key": "GAMEMODE", "value": "1"}, opts)

        changed2, _ = mod.apply_heroic_config(cfgs[0][0], cfgs[0][1])
        self.assertFalse(changed2)

        rev, _ = mod.revert_heroic_config(cfgs[0][0], cfgs[0][1])
        self.assertTrue(rev)
        data_rev = json.loads(fn_json.read_text(encoding="utf-8"))
        self.assertEqual(data_rev["Fortnite"]["enviromentOptions"], [{"key": "GAMEMODE", "value": "1"}])

    def test_dry_run_writes_nothing(self) -> None:
        self.paths.env_d_file.parent.mkdir(parents=True)
        changed, _ = mod.apply_environment_d(self.paths, dry_run=True)
        self.assertTrue(changed)
        self.assertFalse(self.paths.env_d_file.exists())

    def test_linux_only_guard(self) -> None:
        with mock.patch.object(mod.sys, "platform", "win32"):
            self.assertEqual(mod.main(["--check"]), 1)
        with mock.patch.object(mod.sys, "platform", "darwin"):
            self.assertEqual(mod.main(["--apply"]), 1)


if __name__ == "__main__":
    unittest.main()
