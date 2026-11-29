# YGO3 Private Server — Features

## Overview

A private server implementation for Yu-Gi-Oh! Online 3: Duel Accelerator (YGO3), providing the game systems and backend functionality needed to support the client.

This README documents the server's features and internal systems only. The packet-level details are in `server_packet_reference.md`.

## Server Features

### Game Data
- Loads game data from the YGO3 data archives.
- Reads item and catalogue information, including `yo3pbininfo.bin`.
- Loads avatar items, duel disks, protectors, and sleeves.
- Loads card database information from `cards.cdb`.
- Maps game cards to engine passcodes with `card-ids.json`.
- Loads the game's regulations (banlists) and its country-flag table (`countrytbl.bin`).
- Supports game assets and associated data files.

### Player Accounts and Data
- Player account and profile data.
- Persistent player state.
- Deck storage and management.
- Player-owned cards and items.
- In-game currency and BP management.
- Player-chosen country flag.

### Card and Deck Systems
- Card database integration.
- Card lookup and search.
- Player card collections.
- Deck creation and storage.
- Card quantity management.
- **Deck problem explanations:** says why a deck cannot duel (wrong size, Forbidden or over-limit cards, cards the player does not hold, Extra Deck placement, cards the engine cannot play), both on request and when a deck that cannot duel is saved.
- **EDOPro deck import and export:** `.ydk` files and `ydke://` links, mapped through `cards.cdb` and `card-ids.json`. Imported decks pick the artwork the player holds.
- Host banlist selection: the banlist the game logs in with can be changed live.

### Shop Systems

#### Booster Packs and Structure Decks
- Booster pack shelf, structure deck shelf, and presents for purchases.
- Blister's Trade Card exchange pools.
- Shop rentals from the rental pool.

#### Avatar Shop
- Sends avatar shop catalogue data.
- Includes avatar items and supported duel disk catalogue entries.
- Uses the Avatar Shop response `0x1C2A`.

#### Protector Shop
- Sends protector and sleeve catalogue data.
- Includes supported duel disk entries where applicable.
- Uses the Protector Shop response `0x1C32`.

#### Duel Disk Catalogue
- Loads duel disk item information from `data/extra/yo3pbininfo.bin` inside `data002.ypk`.
- Builds duel disk catalogue entries from the loaded game data.
- Uses the configured item type and cost values in the server implementation.

**Note:** Finding duel disk image files does not automatically mean those disks are registered as valid shop catalogue entries. The catalogue data must also be loaded and recognised by the server.

### Duelling
- Duel-related game logic.
- OCG engine integration.
- Card database and script integration.
- NPC duel support.
- **Auto Duel:** players who wait with the same banlist and rule format (Single, Match or Both) are paired; the wait can be cancelled.
- **Duels between two players:** Rock, Paper, Scissors, the winner's first-or-second choice, a shared engine with each player seeing the duel from their own side, mirrored results, and a loss for a player who leaves mid-duel.
- **Hosted duels (Create Duel):** a host's settings (including starting LP), the player-search "Duel" button and status filters, challenges with passwords, friends-only and team-only limits, and the host's accept or decline. 
- Post-duel manner ratings between the two players.
- Per-duel results counted once for player records, user events, official events, and the Championship.

### NPC Systems
- NPC duel functionality.
- Optional AI-assisted NPC responses using LM Studio.

### Social and Player Systems
- Player-related social functionality.
- Friends and ignore lists.
- Chat rooms, whispers, and team chat.
- In-game mail, including D-Mails from the host.
- Teams: forming, invitations, member management, and authority levels.
- Trading support.
- Card rentals between players.
- Event-related systems, including user-created events and their lobby.

### Chat Commands
Private commands to the server: whisper `Server` (`/p Server COMMAND`) or start a line with `!COMMAND`. Replies go to the sender alone, even if they are muted. The name `Server` is reserved.

| Command | Purpose |
|---|---|
| `help` | List the commands. |
| `where CARD` | Where a card can be had (packs, structure decks, Trade Card pools, rental, free decks, or the Special Pack). `*` stands for any text. |
| `pack [NAME]` | The packs on the shelf, or one pack's cards by rarity. |
| `draw [N] [DECK]` / `draw5` | Draw a sample hand. |
| `deck [NAME]` | Why a deck cannot duel. |
| `banlist` | The banlist in force. |
| `flag [CODE\|auto]` | Show or choose your country flag. |
| `report PLAYER reason` / `bug text` | Report a player or a problem (limited per hour). |
| `events`, `event ID`, `enter ID`, `leave` | Official events. |
| `championship [enter\|leave]` | The Championship. |

### Official Events and the Championship
Scheduled by the host and played in ordinary player duels; the game's own Stadium and Tournament screens are not used. Players join with chat commands and receive opponents and results by D-Mail.

- **Official events:** kinds `gunslinger` (best win streak), `duelist-trial`, `anniversary`, `evolution` and `ultimate` (wins). Every win earns a **Special Pack**: a card no pack, deck or rental gives (up to 10 per event). BP prizes for taking part and for reaching a score threshold are paid when the event ends.
- **Championship:** a knockout for up to 16 players with byes spread across the first round. Two players meet in the Final. Each round has a time limit; a match without a result goes to the player who is online. Prizes for taking part, reaching the Final, and winning are paid by D-Mail.

### Administration
- BP granting.
- Card granting by name, and unlocking three copies of every card for a player.
- Card database search.
- Game data validation and diagnostic output.
- Control port and `--admin` command line for live and offline operations.
- Player reports and bug reports: list, handle, dismiss.
- Mutes, kicks, broadcast messages, a news text, and a maintenance mode.
- BP codes.
- State backups: manual and scheduled, with restore.
- Banlist selection.
- Deck import and export for any player.
- Creating, editing, cancelling and finishing official events and Championships.

### Diagnostics
- Detailed request and duel logging.
- On a connection drop during a duel, the server logs the last commands sent and the board as it holds it (hands, field, piles, and the last command map decoded), so a client crash can be diagnosed from the log.
- Startup banner with the build's feature list.

## Optional AI Integration

The server includes optional LM Studio integration for AI-assisted NPC functionality.

AI integration is optional and is not required for the standard game systems.

## Persistent Data

The server stores persistent state in:

`data/ygo3_state.pkl`

This includes accounts, players, decks, collections, mail, mutes, rentals, user events, reports, the login banlist, official events, and Championships. State saved by an earlier version still loads; the new parts start empty.

Back up this file before making changes to persistent player data or server state. Scheduled and manual backups are written to `data/backups`.

## Configuration

Settings come from `ygo3_launcher_config.json` or environment variables. Notable ones:

| Setting | Environment variable | Default | Purpose |
|---|---|---|---|
| `report_limit` | `YGO3_REPORT_LIMIT` | 5 | Reports a player may send per hour (0 = no limit). |
| `championship_round_seconds` | `YGO3_CHAMPIONSHIP_ROUND_SECONDS` | 1800 | Time limit of a Championship round. |
| `backups_enabled` | `YGO3_BACKUPS_ENABLED` | off | Scheduled state backups. |
| `backup_interval_minutes` | `YGO3_BACKUP_INTERVAL` | 60 | Minutes between scheduled backups. |
| `backup_keep` | `YGO3_BACKUP_KEEP` | 24 | Backups kept. |
| — | `YGO3_DUEL_TIME` | 900 | Total time of a duel, in seconds. |
| — | `YGO3_SUMMON_ANIMATIONS` | on | Set to `0` to turn off the summon animations (useful when narrowing down a client crash). |

## Known Limitations

- Hosted duels have not yet been confirmed on a real client log.
- A hosted duel's turn and total time limits, surrender setting, and spectating are stored or shown but not applied.
- Official events and the Championship are chat-driven; they do not appear on the game's own event screens.
- Cards whose Lua scripts are missing from the scripts folder cannot be played in a duel.

## Disclaimer

Yu-Gi-Oh! is a trademark of Konami. This is an independently developed private server project and is not affiliated with or endorsed by Konami.
