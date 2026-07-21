# DRwrap

[![license](https://img.shields.io/badge/License-GPLv3-blue.svg)](https://github.com/fedsfarm/drwrap/blob/main/LICENSE) [![Matrix](https://img.shields.io/badge/Matrix-Join%20chat-green?logo=matrix&logoColor=white)](https://escape.feds.farm/#main:feds.farm) [![Donate](https://img.shields.io/badge/Donate-XMR%20%C2%B7%20BTC%20%C2%B7%20ETH-orange?logo=monero&logoColor=white&labelColor=555)](#donate)

https://github.com/user-attachments/assets/7b20df1c-ca12-4555-9521-4c227bd6301a

A wrapper for Davinci Resolve on Linux that fixes codec & clipboard issues and just works. Currently it:

- Fixes broken drag 'n' drops
- Automatically converts unsupported codecs on import
- Fixes pasting from clipboard

## Install

### AUR
```
yay -S drwrap
```

### pipx
```
pipx install drwrap
```

### Manual
```sh
curl -fsSL https://raw.githubusercontent.com/fedsfarm/drwrap/main/install.sh | sh
```

## Setup

```
drwrap setup
```

Creates/replaces a .desktop entry and a systemd user service

The daemon converts drops, handles Ctrl+V, and heals clips that land in the media pool by other routes. `drwrap setup` installs and enables it as `drwrap.service`

Needs FFmpeg + DaVinci Resolve (either edition) installed.

## Watch folder

Drop files into `~/Videos/ResolveDrop` and they get converted, then imported
automatically on Studio. Converted copies stay in `~/Videos/ResolveIngest` —
drag them in yourself on Free, and don't delete the folder, your projects point
at it.

<details>
<summary>More: commands, config, how it works</summary>

```sh
drwrap                  # open Resolve + converter (what the launcher runs)
drwrap daemon           # converter only (Resolve already open)
drwrap ingest FILE...   # convert + import now (-n shows the decision instead)
drwrap paste            # ingest clipboard files (bind to a hotkey)
drwrap setup            # --adopt wraps Resolve's own launcher, --remove undoes
drwrap doctor           # health check, every problem gets a fix line
drwrap cache            # status | prune | clear
drwrap config           # init | show | path
```

</details>

## Supported platforms

Officially supported and tested by me on Arch + Hyprland with Resolve Studio 21, but it should work on other setups

| Feature                                   | Hyprland        | KDE Plasma (Wayland) | Other WMs/DEs |
| ----------------------------------------- | --------------- | -------------------- | ------------- |
| Heal clips after a native drop            | ✅ Studio only   | *✅ Studio only     | ❔            |
| Clipboard paste (`drwrap paste` / Ctrl+V) | ✅               | *✅                 | ❔            |
| Watch folder                              | ✅               | *✅                 | ❔            |
| Auto-import + timeline placement          | ✅ Studio only ² | *✅ Studio only ²   | ❔            |
| Conversion progress notification          | ✅               | *✅                 | ❔            |

\* — reportedly

On Free (no scripting API) converted files are staged in the ready folder
for a manual drag into Resolve

## Contribution

I can't test and maintain every platform. PRs are very welcome:

- [Platform test](.github/PULL_REQUEST_TEMPLATE/platform-test.md) — your setup + a row for the table, short video as proof
- [Free edition feature](.github/PULL_REQUEST_TEMPLATE/free-edition.md) — e.g. auto-import for Free (dropped, untested)
- [Bug fix](.github/PULL_REQUEST_TEMPLATE/bug.md)

Append `?template=platform-test.md` (etc.) to the PR URL to preload one.

## Donate

#### XMR:
`42uxSBp4aMyTAsPCMGEwHvJyGpemr1c7kdjtFsD5tnEsU7XsnYMjseyXBzLWHkruSWFGbQWagsh31bBRdU7vDNUBAzm1Mo4`

#### BTC:
`bc1p2xkwf9elq8wgajtq2cc6zthuh4k998tgnk6365cnjqgal7mpd09q4jtfq8`

#### ETH (ERC-20):
`0xBD636eBD3a6b9F046930101657459E90DA370e81`

---

Email [root@feds.farm](mailto:root@feds.farm) or DM [@root:feds.farm](https://escape.feds.farm/#@root:feds.farm) on Matrix if you want your donation to be visible
