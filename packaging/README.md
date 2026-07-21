# Packaging

Templates for shipping `drwrap`. Edit the placeholders before you
publish.

## pipx (any distro)

Nothing to do here — `pyproject.toml` already exposes the `drwrap`
entry point. From a checkout:

```sh
pipx install .
```

Once released to PyPI, users install with `pipx install drwrap`.

## AUR

`PKGBUILD` + `.SRCINFO` build the Python package the standard PEP 517 way and
install:

- `/usr/bin/drwrap` — the command
- `/usr/share/applications/drwrap.desktop` — app-menu launcher
- `/usr/lib/systemd/user/drwrap.service` — optional always-on converter

Before publishing, replace in `PKGBUILD` **and** `.SRCINFO`:

- `sha256sums=('SKIP')` → the real checksum
  (`makepkg -g` after tagging `v0.1.0`)

Then regenerate metadata and test:

```sh
makepkg --printsrcinfo > .SRCINFO
makepkg -si
```

## Files

| File | Installs to | Purpose |
|---|---|---|
| `drwrap.desktop` | `~/.local/share/applications` or `/usr/share/applications` | "DaVinci Resolve (wrapped)" menu entry |
| *(generated)* `DaVinciResolve.desktop` | `~/.local/share/applications` | written by `drwrap setup --adopt`: shadows Resolve's own entry so it goes through drwrap. Carries `X-DRwrap-Adopted=true`; `setup --remove` deletes it |
| `drwrap.service` | `~/.config/systemd/user` or `/usr/lib/systemd/user` | `systemctl --user enable --now drwrap.service` |
