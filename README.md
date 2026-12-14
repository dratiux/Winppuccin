<div align="center">

<a href="https://github.com/dratiux/Winppuccin">
  <img src="https://github.com/dratiux/Winppuccin/blob/main/assets/logos/winppuccin.png?raw=true" width="100" alt="Winppuccin logo" />
</a>

**Winppuccin — Catppuccin-Inspired Themes for Windows**

An independent, unofficial Windows customization project. Not a Dratiux project and not affiliated with or endorsed by Catppuccin or its upstream authors.

<p>
<a href="https://github.com/dratiux/Winppuccin"><img src="https://img.shields.io/badge/OS-Windows_10_%2F_11-1A2332?style=flat&logo=windows&logoColor=0078D6" alt="OS: Windows 10 / 11" /></a>
<a href="https://github.com/catppuccin/catppuccin"><img src="https://img.shields.io/badge/Palette-Catppuccin_Macchiato-1A2332?style=flat&logo=catppuccin&logoColor=CBA6F7" alt="Palette: Catppuccin Macchiato" /></a>
</p>

[Repository](https://github.com/dratiux/Winppuccin) · [Setup](#setup) · [Wallpapers](#wallpapers) · [Credits](#credits)

</div>

---

## Overview

Winppuccin is a Windows customization project inspired by the [Catppuccin](https://github.com/catppuccin/) color palette, focused on delivering a cozy, elegant, and visually consistent desktop experience.

<p align="center">
  <img src="https://github.com/dratiux/Winppuccin/blob/main/assets/banners/banner-01.webp?raw=true" width="720" alt="Winppuccin Preview" />
</p>

## Supported Software

A curated list of Windows applications and tools themed or configured to match the Catppuccin aesthetic, ensuring visual harmony across your workflow:

- **SecureUxTheme** — Enables custom Windows themes
- **ExplorerBlurMica** — Mica and blur effects for File Explorer
- **OldNewExplorer** — Classic File Explorer behavior
- **7tsp** — Icon theming for Windows
- **StartIsBack** — Classic Start menu styling and customization
- **Nilesoft Shell** — Advanced context menu customization
- **Komorebi** — Tiling window manager for Windows
- **YASB** — Yet Another Status Bar for Komorebi
- **Rainmeter** — Desktop widgets and system information
- **Flow Launcher** — Fast and minimal application launcher

## Setup

Step-by-step guides and configuration files to help you apply Winppuccin themes easily and achieve a clean, unified Windows setup.

<details>
<summary><strong>SecureUxTheme</strong></summary>

1. Download [**SecureUxTheme**](https://github.com/namazso/SecureUxTheme/releases).  
2. Run **SecureUxTheme** as administrator.  
3. Restart your computer when prompted.  
4. The local [`themes/`](themes/) files are retained in this repository but are not currently approved for distribution.

</details>

<details>
<summary><strong>ExplorerBlurMica</strong></summary>

1. Download [**ExplorerBlurMica**](https://github.com/Maplespe/ExplorerBlurMica/releases).  
2. Extract to:  
   ```
   C:\Program Files\ExplorerBlurMica
   ```
3. Run `register.cmd` as administrator.  
4. Restart File Explorer to apply effects.  

</details>

<details>
<summary><strong>OldNewExplorer</strong></summary>

1. Download [**OldNewExplorer**](https://www.oldnewexplorer.com/).  
2. Extract to:  
   ```
   C:\Program Files\OldNewExplorer
   ```
3. Run `OldNewExplorerCfg.exe` as administrator.  
4. Enable **Show details pane on the bottom**.  
5. Click **Install**.  

</details>

<details>
<summary><strong>Rainmeter</strong></summary>

1. Download & Install [**Rainmeter**](https://github.com/rainmeter/rainmeter/releases).  
2. The local [`winppuccin-vis.rmskin`](rainmeter/winppuccin-vis.rmskin) file is retained in this repository but is not currently approved for distribution.

</details>

<details>
<summary><strong>7tsp</strong></summary>

1. Download [**7tsp GUI**](https://www.deviantart.com/devillnside/art/7TSP-GUI-2019-Edition-804769422).  
2. Extract to:  
   ```
   C:\Program Files\7tsp
   ```
3. Rename `7tsp GUI v0.6(2019).ee` → `7tsp GUI v0.6(2019).exe`.  
4. The local [`7tsp/`](7tsp) icon packs are retained in this repository but are not currently approved for distribution.

</details>

<details>
<summary><strong>Cursor Themes</strong></summary>

The local cursor folders under [`cursors/`](cursors/) (including the Qogir and Capitaine variants) are retained in this repository but are not currently approved for distribution.

</details>

<details>
<summary><strong>StartIsBack</strong></summary>

1. Download & Install [**StartIsBack**](https://www.startisback.com/).  
2. The local [`startisback/Orbs`](startisback/Orbs) and [`startisback/Styles`](startisback/Styles) files are retained in this repository but are not currently approved for distribution.

</details>

<details>
<summary><strong>Nilesoft Shell</strong></summary>

1. Download & Install [**Nilesoft Shell**](https://nilesoft.org/download/shell).  
2. The local [`nilesoft-shell/theme.nss`](nilesoft-shell/theme.nss) file is retained in this repository but is not currently approved for distribution.

</details>

<details>
<summary><strong>Komorebi + YASB</strong></summary>

> [!NOTE]
> Verify that a Nerd Font is installed to ensure proper icon rendering. The configuration here uses [**JetBrainsMono Nerd Font**](https://github.com/ryanoasis/nerd-fonts/releases/latest/download/JetBrainsMono.zip); if a different Nerd Font is used, update the font settings in styles.css for YASB accordingly.

1. Download [**Komorebi**](https://github.com/LGUG2Z/komorebi/releases).  
2. Install and configure tiling window manager.  
3. Download [**YASB**](https://github.com/amnweb/yasb/releases).
4. After installing Komorebi, you'll find the **YASB tray icon** near the system clock.
5. From the tray icon, you can control Komorebi directly:  
   ```
   Tray Icon → Komorebi → Start Komorebi
   ```
6. To install the theme, click:  
   ```
   Tray Icon → Get Themes
   ```
   Then select the theme named **Soft Segment**.  
7. To customize the theme, edit the configuration file located at:
   ```
   %USERPROFILE%\.config\yasb\config.yaml
   ```
   You can tweak colors, fonts, layout, and more to match your preferences.
</details>

<details>
<summary><strong>Flow Launcher</strong></summary>

1. Download [**Flow Launcher**](https://github.com/Flow-Launcher/Flow.Launcher/releases).  
2. The local [`flow-launcher/`](flow-launcher/) files (including `Settings` and `Themes`) are retained in this repository but are not currently approved for distribution.

</details>

<details>
<summary><strong>Browser</strong></summary>

> [!NOTE]  
> These instructions apply **only to Firefox-based browsers**.

### 1. Enable Custom Stylesheets
To allow Firefox to use custom styling files:
1. Open `about:config` in the address bar.  
2. Search for `toolkit.legacyUserProfileCustomizations.stylesheets`.  
3. Set the value to **true**.  

### 2. Find Your Profile Directory
1. Navigate to `about:support` in the address bar.  
2. Locate **Profile Folder** and click **Open Folder**.  
3. Inside your profile folder, create a subfolder named `chrome` if it doesn’t already exist.  

### 3. Apply Catppuccin Browser Styles
Download your preferred theme variant from the official Catppuccin Firefox repository:  
[Catppuccin Firefox Themes](https://github.com/catppuccin/firefox)

- Choose a flavor (Latte, Frappe, Macchiato, Mocha).  
- Copy the corresponding `userChrome.css` and `userContent.css` files into: `<Your Profile Folder>/chrome/`
- **Restart Firefox** to activate the new look.  

### 4. Theme Websites
For consistent theming across websites:
1. Install the [Stylus extension](https://addons.mozilla.org/en-GB/firefox/addon/styl-us/).  
2. Download the [Userstyles import file](https://github.com/catppuccin/userstyles/releases/download/all-userstyles-export/import.json).  
3. Open Stylus → **Manage**.  
4. In the sidebar, go to **Backup → Import**, then select the downloaded `import.json`.  

If a site doesn’t have a userstyle, use [Dark Reader](https://addons.mozilla.org/en-US/firefox/addon/darkreader/):  
- Open Dark Reader settings.  
- Enable **Preview New Design** under Dev Tools → Advanced.  
- Go to **Colors → Color Schemes** and choose **Catppuccin**.  
- Close the settings tab (changes apply automatically).  

### 5. Custom Start Page
For a personalized Catppuccin start page:
1. Get the [Catppuccin Themed Start Page](https://github.com/swopnil7/startpage) or fork it.  
2. Host it on **GitHub Pages** or [Vercel](https://vercel.com/) (recommended for simplicity).  
3. Set it as your default **Home Page** in Firefox settings.  
4. To use it as a **New Tab Page**, install [New Tab Override](https://addons.mozilla.org/en-US/firefox/addon/new-tab-override/).  

</details>

## Wallpapers

A collection of carefully selected wallpapers designed to complement the Catppuccin color palette and complete the Winppuccin desktop look.

<p align="center">
  <img src="https://github.com/dratiux/Winppuccin/blob/main/assets/banners/banner-02.webp?raw=true" width="720" alt="Winppuccin Wallpapers" />
</p>

### Download
- Gradient Wallpapers (local folder retained; not currently approved for distribution — see provenance/registry.json)
- Cat Wallpapers (local folder retained; not currently approved for distribution — see provenance/registry.json for the upstream record)
- [More Wallpapers](https://github.com/orangci/walls-catppuccin-mocha)

## Licensing & Attribution

Winppuccin contains owner-created material and third-party resources. Licensing and redistribution terms vary by item. See [NOTICE.md](NOTICE.md) for the intended owner-created MIT scope and [provenance/registry.json](provenance/registry.json) for item-level provenance, attribution, and distribution status. Upstream projects are linked by default; exceptions are identified in the relevant credit entries in provenance/registry.json, and inclusion or linking does not imply endorsement by the listed project. Quoted material, third-party files, and content depicted in screenshots are excluded from the intended owner-created MIT scope; follow the terms recorded for each item in provenance/registry.json, and do not treat material with no recorded terms as MIT-licensed. Do not assume that unverified material is approved for redistribution. The repository [LICENSE](LICENSE) text remains unchanged, and NOTICE.md does not change GitHub's repository licence display.

### Catppuccin Palette Attribution

<p align="center">
<img src="https://raw.githubusercontent.com/catppuccin/catppuccin/d09787dd98ca6fba08af5ef2ae94a7e09f17daca/assets/palette/macchiato.png" width="260" alt="Catppuccin Macchiato Palette" />
</p>

Palette image: upstream repository `catppuccin/catppuccin`, commit
`d09787dd98ca6fba08af5ef2ae94a7e09f17daca`, path
`assets/palette/macchiato.png`. The upstream `LICENSE` file at that commit
is the MIT License and states "Copyright (c) 2021 Catppuccin". The upstream
README footer at that commit reads "Copyright © 2021-present Catppuccin
Org". The holder discrepancy is unresolved; the two strings are not
harmonised or blended, and no "Catppuccin Project" copyright holder is
asserted. That quotation identifies the upstream licence holder; it does
not claim that this PNG file is covered by the upstream MIT License, and
the hotlink-notice position remains unresolved. Winppuccin is not affiliated
with the Catppuccin project.

## Credits

<p align="center">
  <img src="assets/logos/catppuccin.png" width="120" alt="Catppuccin logo" />
</p>

Catppuccin marks belong to the Catppuccin project. Winppuccin is unofficial and not affiliated.

Third-party credit and licence records are listed in NOTICE.md and
provenance/registry.json, under the terms recorded there where available.

---

<p align="center">
  © 2026 Abdullah K. for the material listed as owner-created in NOTICE.md • Third-party material will be credited in the prospective provenance/registry.json, under the terms recorded there where available.
</p>
