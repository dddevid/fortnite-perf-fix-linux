# fortnite-perf-fix-linux

If you play Fortnite on Linux with an NVIDIA GPU and keep getting the "Application Hang Detected" popup right after loading into a match or after a minute in Creative while using Performance Mode, this script fixes it.

I got tired of setting environment variables by hand across Proton updates and launcher shortcuts, so I put everything into one small script.

## What's actually breaking

When Performance Mode runs on Linux through Proton (`ES31_D3D12RHI` via `vkd3d-proton`), NVIDIA's `VK_NV_raw_access_chains` Vulkan extension can stall the GPU queue during particle/Niagara compute passes. Audio keeps playing for a few seconds, the screen freezes, and Unreal eventually kills the game with `GameThread timed out waiting for RenderThread after 40.00 seconds`.

Disabling just that extension fixes the freeze while keeping Performance Mode enabled:

```
VKD3D_DISABLE_EXTENSIONS=VK_NV_raw_access_chains
```

## How to use it

You only need Python 3 (no extra pip packages).

Check your setup first without changing anything:

```bash
python3 fortnite_perf_fix.py --check
```

Apply the fix:

```bash
python3 fortnite_perf_fix.py --apply
```

If you want to preview what it will touch before writing anything, add `--dry-run`. And if you ever want to undo everything:

```bash
python3 fortnite_perf_fix.py --revert
```

After running `--apply`, completely quit Epic Games Launcher (from the tray icon too) or Heroic and open it again so the new environment gets picked up.

## What it touches

Everything stays inside your home folder (no `sudo` needed), and existing files get a `.bak` backup before being edited:

- `~/.config/environment.d/99-fortnite-vkd3d.conf` (and the active `systemd --user` session)
- `user_settings.py` inside Epic Games Launcher v2 Proton runtimes (`~/.local/share/com.epicgames.eglv2/compat/runtime/*`)
- Epic Games Launcher & Fortnite `.desktop` shortcuts in `~/.local/share/applications/` and your Desktop folder
- Heroic Games Launcher's `GamesConfig` JSON for Fortnite (both native and Flatpak installs)
