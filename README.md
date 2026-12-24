# teebee1337 APT Repository

Static APT repository for **Sileo**, **Zebra**, and **Cydia**, hosted on GitHub Pages at `teebee1337.github.io`.

## Included Tweaks

- **WAImmortal** (`com.turkbro.waimmortal`) — rootless (`iphoneos-arm64`) & rootful (`iphoneos-arm`)
- **WAImmortal Lite** (`com.turkbro.waimmortal.lite`) — rootless (`iphoneos-arm64`) & rootful (`iphoneos-arm`)
- **TWImmortal** (`com.turkbro.twimmortal`) — rootless (`iphoneos-arm64`) & rootful (`iphoneos-arm`)
- **DimTarsier** (`com.tb.dimtarsier`) — rootless (`iphoneos-arm64`) & rootful (`iphoneos-arm`)
- **GmailActions** (`com.tb.gmailactions`) — rootless (`iphoneos-arm64`), iOS 15.0+

## How Updates Work

GitHub Actions automatically pulls `.deb` assets from the latest published GitHub Releases of each repository listed in `repos.json`, generates `Packages` (`.gz`, `.bz2`, `.xz`), `Release`, Sileo native depictions, web depictions, and `index.html`, and deploys to GitHub Pages.

- Runs automatically every 6 hours, on any push to `main`, or immediately via **Actions -> Build & Deploy APT Repo -> Run workflow** after publishing a new tweak release.
- Local test build:

```bash
python3 scripts/build_repo.py --out _site
```
