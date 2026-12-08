 <div align="center">

# Yu-Gi-Oh! ONLINE 3: Private Server

**An experimental preservation project for *Yu-Gi-Oh! ONLINE 3: Duel Accelerator***

<img src="https://raw.githubusercontent.com/iteratequickly/ygo3-research/refs/heads/main/assets/image9.png" alt="Yu-Gi-Oh! ONLINE 3" width="640">

### Play Duel Accelerator again

A private server you run on your own PC. It works with the original game client and adds real duel rules, AI-powered opponents, local multiplayer and an admin dashboard.

[![MIT Licence](https://img.shields.io/badge/Licence-MIT-yellow.svg)](LICENSE)
[![Downloads](https://img.shields.io/github/downloads/iteratequickly/ygo3-research/total.svg?label=Downloads)](https://github.com/iteratequickly/ygo3-research/releases)
[![GitHub Release](https://img.shields.io/github/v/release/iteratequickly/ygo3-research)](https://github.com/iteratequickly/ygo3-research/releases)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-blue.svg)](https://www.python.org/)
[![Status](https://img.shields.io/badge/Status-Work%20in%20Progress-orange.svg)](#-project-status)

[![Download Latest Release](https://img.shields.io/badge/⬇_Download-Latest_Release-238636?style=for-the-badge&logo=github&logoColor=white)](https://github.com/iteratequickly/ygo3-research/releases/latest)

</div>

---

## 📖 Overview

This project lets you play Yu-Gi-Oh! ONLINE 3 offline using the original game client.

Everything runs on your own machine. Manage players through a dashboard and duel using the EDOPro engine.

### 🌟 Features

- ⚔️ **Duel Engine:** Accurate card rules, powered by EDOPro.
- 🤖 **AI Opponents:** NPCs that make decisions, chat and react during duels using a language model on your own PC.
- 🧑‍🤝‍🧑 **Multiplayer:** Auto Duel matchmaking, leaderboards, titles, events and championships.
- 🎬 **Replays:** Watch recorded duels and in-game duel logs.
- 🎛️ **Admin Dashboard:** Manage players, grant BP and cards, change server settings and monitor live logs.
- 🖼️ **Visual Upscaling:** Magpie support for sharper, higher-resolution gameplay.

## 🎮 Gameplay

The original Duel Accelerator client running against your local server.

<div align="center">

<img src="https://raw.githubusercontent.com/iteratequickly/ygo3-research/refs/heads/main/assets/image13.png" alt="Yu-Gi-Oh! ONLINE 3 gameplay at 1920x1080" width="100%">

*Fullscreen at 1920×1080, upscaled with Magpie using the Anime4K model.*

</div>

---

## 🚀 Installation

> [!IMPORTANT]
> **Server version v1.6 or newer is required.** Older versions are outdated.

### 📋 Requirements

| Requirement | Details |
|---|---|
| 💻 Operating system | Windows (main target) |
| 🎮 Game client | Original Yu-Gi-Oh! ONLINE 3 files |
| 🐍 Python | Python 3.12 (32-bit) |
| ⚙️ Duel engine | EDOPro engine files |
| 🖼️ Upscaling | [Magpie](https://github.com/Blinue/Magpie) (optional) |

### 🛠️ Setup

**1. Download the game**

Download the Yu-Gi-Oh! ONLINE 3 (v1.153) game client from [My Abandonware](https://www.myabandonware.com/game/yu-gi-oh-online-3-duel-accelerator-qy4).

**2. Download the duel engine**

Download the engine files from [Project Ignis](https://projectignis.github.io/download.html).

**3. Configure the game client**

Open `yo3.ini` in your game folder. The default location is:

```text
C:\Program Files (x86)\Konami\Yu-Gi-Oh! ONLINE 3\yo3.ini
```

Back up the file, then replace its contents with:

```ini
[Yo3]
GateServerAddress=127.0.0.1
GateServerPort=5730
PatchUpdateUrl=http://127.0.0.1/yo3/
PatchDataUrl=http://127.0.0.1/ygoda/patch/
InfoURL=http://127.0.0.1/app/
```

Save the file.

**4. Configure the server**

Launch `ygo3_gui.exe` (or `ygo3_gui.py` when running from source).

In **Server Settings**, configure the following:

| Dashboard setting | What to select |
|---|---|
| **32-bit Python Executable** | Your Python 3.12 (32-bit) executable |
| **Server Script (ygo3_server.py)** | Your server script |
| **YGO3 Game Directory** | Your game installation folder |
| **Ocgcore DLL** | Your `ocgcore.dll` file |
| **Cards Database (cards.cdb)** | Your `cards.cdb` file |
| **Script Directory** | Your EDOPro scripts folder |
| **Data Save Directory** | Your data folder |
| **WWW Save Directory** | Your WWW folder |

Use **Browse** to select files and folders. Use **Same Folder** where appropriate.

**Generate card IDs:**

1. Open **Card IDs** in the sidebar.
2. Find **YGOPRODeck Card IDs Generator**.
3. Set the **Output JSON Path**, or click **Same Folder**.
4. Click **Download & Generate JSON**.
5. Wait for generation to finish.

**5. Start playing**

1. Click **Start Server**.
2. Launch Yu-Gi-Oh! ONLINE 3.
3. Leave both login fields **blank**.
4. Click **OK** to connect.

**Optional:** Install [Magpie](https://github.com/Blinue/Magpie) for higher-resolution gameplay.

---

## 📸 Screenshots

More screenshots of the original client running on the private server. Click a section to open it.

<details>
<summary><strong>🖥️ Client and menus</strong></summary>

| 🏠 Main Menu | 🔑 Login Screen |
|:---:|:---:|
| ![Main menu](https://raw.githubusercontent.com/iteratequickly/ygo3-research/refs/heads/main/assets/image2.png) | ![Login screen](https://raw.githubusercontent.com/iteratequickly/ygo3-research/refs/heads/main/assets/image3.png) |

| 👤 Player Selection | 📡 Client State |
|:---:|:---:|
| ![Player selection](https://raw.githubusercontent.com/iteratequickly/ygo3-research/refs/heads/main/assets/image4.png) | ![Client state](https://raw.githubusercontent.com/iteratequickly/ygo3-research/refs/heads/main/assets/image7.png) |

</details>

<details>
<summary><strong>⚔️ In-game duels</strong></summary>

| 🃏 Duel: Draw | 🏳️ Duel: Surrender |
|:---:|:---:|
| ![Duel draw](https://raw.githubusercontent.com/iteratequickly/ygo3-research/refs/heads/main/assets/image11.png) | ![Duel surrender](https://raw.githubusercontent.com/iteratequickly/ygo3-research/refs/heads/main/assets/image12.png) |

</details>

---

## 🤖 AI Opponents

NPCs can make their own decisions, talk to you and react to what happens during duels.

The AI runs locally through [LM Studio](https://lmstudio.ai/download), using your own language model. No online AI service is required.

### ▶️ How to enable it

1. Install [LM Studio](https://lmstudio.ai/download).
2. Download and load a language model.
3. Start the LM Studio Local Server.
4. Open the private server dashboard.
5. Open **NPC AI (LM Studio)**.
6. Enable **Enable Contextual NPC Chat**.

Once enabled, your local model can generate NPC decisions and dialogue.

<div align="center">

<img src="https://raw.githubusercontent.com/iteratequickly/ygo3-research/refs/heads/main/assets/image10.png" alt="AI opponent decisions and dialogue log" width="100%">

*Live AI log showing NPC decisions and generated dialogue.*

</div>

> [!NOTE]
> AI opponents are experimental. Speed and quality depend on your selected model and hardware.

---

## 🛠️ Project Status

The project is under active development. Some features are experimental, unfinished or not fully tested.

| Component | Status |
|---|---|
| 🔑 Login and player selection | ![Working](https://img.shields.io/badge/WORKING-2ea043?style=flat-square) |
| ⚔️ Duels, PvP and web replays | ![Working](https://img.shields.io/badge/WORKING-2ea043?style=flat-square) |
| 🎛️ Dashboard and administration | ![Working](https://img.shields.io/badge/WORKING-2ea043?style=flat-square) |
| 🤖 AI opponents | ![Experimental](https://img.shields.io/badge/EXPERIMENTAL-f0883e?style=flat-square) |
| 🛒 Special Packs shop | ![Known Issue](https://img.shields.io/badge/KNOWN_ISSUE-da3633?style=flat-square) |
| 🎯 Complete end-to-end gameplay | ![Unverified](https://img.shields.io/badge/UNVERIFIED-8b949e?style=flat-square) |

---

## 🤝 Contributing

Testing, bug reports and code contributions are welcome.

Found a problem?

1. Check whether it has already been reported.
2. [Open a new issue](https://github.com/iteratequickly/ygo3-research/issues).
3. Include your server logs and the steps to reproduce the problem.

---

## ⚖️ Disclaimer

This is an independent fan-made research and preservation project. It is not affiliated with, endorsed by, or supported by Konami. Yu-Gi-Oh! and related names, trademarks, characters, artwork, and game assets belong to their respective rights holders.

This project is provided **as-is**, without warranties of any kind. You are responsible for ensuring that your use of the software and any extracted resources complies with applicable laws and the rights of the relevant intellectual property owners.

## 📄 Licence

Released under the [MIT License](LICENSE).
