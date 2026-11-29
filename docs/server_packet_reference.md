# YGO3 Server Packet Reference

This document describes the packet IDs and routes implemented in `ygo3_server.py`. It is based on the `handle_front` dispatcher, the duel session
(`DuelSession`) and the handlers they call.

A route listed here is evidence that the server recognizes the request; it does
not necessarily mean the feature is fully implemented or that every client
workflow has been tested. Each section says what has been **verified against a
real client log.** Where a handler is a placeholder,
returns empty data, or has method-defined responses, that limitation is called
out.

All packet IDs are hexadecimal unless a duel field is written in decimal.

---

## 1. Packet structure

| Field | Meaning |
|---|---|
| `request` | Outer packet ID. |
| `duelRequestName` | Duel subcommand inside a duel packet. |
| `id` | Inner engine command ID when using engine-command subcommand `0x11`. |
| `fields` | Named packet values such as player ID, command ID, position or index. |
| `items` | Repeated/nested records, such as cards, decks, players or options (each has a `name`/tag). |

“Reply” identifies the response packet explicitly sent by the server; “push” is
an unsolicited notification to a connected player. A handler may send more than
one packet or none, depending on state. Pushes to a player who is not connected
are dropped and logged (`Push 0x… for player N dropped: no front session`).

---

## 2. Gate server packets

| Packet ID | Name | Direction | Details |
|---|---|---|---|
| `0x21FE` | Gate redirect | Server → Client | Provides the Front server `host` and `port` after the Gate handshake. |
| `0x219F` | Front hello | Server → Client | Sent on the Front connection after the client version is verified. |

---

## 3. Front server packets

### 3.1 Login and player management

| Request ID | Name | Reply / push | Details |
|---|---|---|---|
| `0x1F47` | Login step 1: account info | `0x219A` | Returns `regulation_id` (the banlist in force, see §3.14), `user_id`, `uname`, `dpoint`. |
| `0x1F48` | Login step 2: language / account | `0x2201`, push `0x23F0` | Reads `lang`, sets the session country, returns the account/player summary, then pushes Duel Points/premium (`dpauth_result=0`). |
| `0x1F49` | List account players | `0x2260` | Returns the account's player records. |
| `0x1F4A` | Create player | `0x2262` / `0x2263` | `pname`, `pindex`. `0x2263` on a bad name, a full account, or the reserved name `Server` (any case). |
| `0x1F4B` | Delete player | `0x2264` / `0x2265` | Deletes the selected player. |
| `0x1F4C` | Select player | `0x2266` (+ `0x251C`) | Selects the active player and initializes session data. A player who chose a flag with `!flag` gets that country back here. |
| `0x2CEE` | Refresh player profile | `0x2CF3` | Re-sends a player's record. |
| `0x2CEF` | Update player profile | `0x2CF5` | Saves avatar, titles, speech and comments. |
| `0x2CED` | Rate player (manner) | `0x2CF1` / `0x2CF2 {error_code}` | Answers a post-duel evaluation request (`0x2CEC`, §4.5). Counts once per duel. |
| `0x2CF0` | Search players | `0x2CF7` | See §3.13 for the filters, including the new duel-status filters. |

Requests after login other than the initial login/selection routes and the
keep-alive are ignored until a player has been selected.

### 3.2 Decks and card collection

| Request ID | Name | Reply / action | Details |
|---|---|---|---|
| `0x1F4E` | List decks | `0x22C8` | Returns saved decks. |
| `0x1F4F` | Upload/update deck | `0x22CA` / `0x22CB` | `update_type` 1 saves (`deck_id`, `deck_name`, `main`, `extra`, `side`, `card_protector`). With a `duel_id` of a player-vs-player match the deck is also kept for that duel (§3.9). For NPC duels it creates the NPC duel. A saved deck that cannot duel is explained in the chat (§3.5). |
| `0x1F50` | Delete deck | `0x22CC` | Deletes a saved deck. |
| `0x1FA4`, `0x9000` | Card trunk | `0x2328` | Collection data. `0x2328` is also pushed again after a trade, `give-cards` and `unlock-cards`. |
| `0x2C34`, `0x2D6C` | Rental card list | `0x2D6C` | Running rentals. |

### 3.3 Friends and ignore lists

| Request ID | Name | Reply / push | Details |
|---|---|---|---|
| `0x24B8` | List friends | `0x251C` | Friend list. |
| `0x24C1` | List ignored players | `0x252A` | Ignore list. |
| `0x24B9` | Send friend request | `0x2522`; push `0x251F` (and `0x251E`) | Request to `to_id`; the target is notified. |
| `0x24BB` | Answer friend request | `0x2524` | `to_id`, `answer` (2 yes). |
| `0x24BD` | Cancel friend request | `0x2528` | Cancels an outgoing request. |
| `0x24BF` | Remove friend | `0x2529` | Removes a friend. |
| `0x24C2` | Add to ignore list | `0x252C` | |
| `0x24C3` | Remove from ignore list | `0x252E` | |
| `0x24C4` | Online takeover lists | `0x2530` | Acknowledged. |
| `0x251C`, `0x252A` | List refresh | push `0x251C` / `0x252A` | Empty compatibility pushes. |

### 3.4 Mail

| Request ID | Name | Reply / push | Details |
|---|---|---|---|
| `0x2583`, `0x9603` | Mail count | `0x2588 {count}` | `0x9603` is a compatibility route to the same handler. |
| `0x2582` | Fetch mail | `0x2586` | Returns mail items. |
| `0x2580` | Send mail | `0x2581` | Acknowledged; the host's D-Mails (events, prizes, give-cards) arrive through the same mailbox. D-Mail titles are limited to 16 characters, bodies to 255. |

### 3.5 Chat rooms and server chat commands

| Request ID | Name | Reply / push | Details |
|---|---|---|---|
| `0x2135` | List chat rooms | `0x2456` | Room records. |
| `0x2136` | Enter chat room | `0x2458` + membership pushes | |
| `0x2137` | Leave chat room | `0x245A` + membership pushes | |
| `0x2134` | Send chat line | `0x2456`, pushes `0x2455` | Fields in one item (tag 10): `chat_str`, `chat_type`, `to_id` (room or team) or `to_name` (whisper). |

Chat response and push IDs: `0x2455` chat line, `0x2456` result/room list,
`0x2457` membership update, `0x2458` enter result, `0x245A` leave result,
`0x245B`/`0x245C` room lifecycle.

**Server commands.** A line that is a command is intercepted *before* the mute
check and answered to the sender alone: `0x2456`, then one `0x2455` per line
with the sender name `Server`. A line is a command when it is

- a whisper to `Server` (`/p Server COMMAND ...`; the leading `/` is optional), or
- `!COMMAND ...` in any chat, where `COMMAND` is one of the names below
  (`!` followed by an unknown word is ordinary chat; a whisper to `Server`
  with an unknown word answers the help text).

| Command | Aliases | Answer |
|---|---|---|
| `help` | `h`, `?` | The command list. |
| `where CARD` | | Where a card can be had (packs, structure decks, Trade Card pools, rental, free decks, or the Special Pack). `*` in the name stands for any text; at least three letters are needed. |
| `pack [NAME]` | `packs` | The shelf's packs, or one pack's cards by rarity. |
| `draw [N] [DECK]` | `draw5` | A sample hand from a deck (default: the newest saved deck; N ≤ 10). |
| `deck [NAME]` | `decks` | Why a deck cannot duel (size, Forbidden or over the limit, cards not held, Extra Deck placement, cards the engine cannot play), or one line per deck. |
| `banlist` | `banlists` | The banlist players log in with and the choices. The host changes it (§8). |
| `flag [CODE\|auto]` | `country` | Shows or sets the player's flag (checked against the game's `countrytbl.bin`). |
| `report PLAYER reason` | | Reports a player to the host (limit: `report_limit`, default 5 an hour). |
| `bug text` | | Reports a problem; names the player's last duel if it ended within 2 hours. |
| `events`, `event ID`, `enter ID`, `leave` | | Official events (§3.15). |
| `championship [enter\|leave]` | `champ` | The Championship (§3.15). |

A saved deck that cannot duel also gets its problems as `Server` chat lines
(`0x2455`) right after `0x22CA`, once per distinct deck per connection.

### 3.6 Shop and inventory

| Request ID | Name | Reply | Details |
|---|---|---|---|
| `0x1B66`, `0x7014` | Open shop | `0x1C20` / `0x7200` | Welcome text. |
| `0x1B67` | Booster pack shelf | `0x1C22` | Pack items. |
| `0x1B69` | Avatar shelf | `0x1C2A` | |
| `0x1B6B` | Protector/sleeve shelf | `0x1C32` | |
| `0x1B6D` | Structure deck shelf | `0x1C2E` | |
| `0x1B6F` | Blister's Trade Card list | `0x1C26` | One item per exchange pool. |
| `0x1B6A` | Trade Card exchange | `0x1C28` / `0x1C29` | `sale_id` (pool), `item_id` (card), `kaban` (cards given). The card arrives as a present. |
| `0x1B68` | Buy item | `0x1C24 {dpoint}` / `0x1C25 {error_code}` | `sale_id`, `item_num`. Sale ids: a pack's id; 20000 + a structure deck's id; 30000 + a protector/avatar pbin id. Purchases arrive as presents. |
| `0x1B72` | Shop perk count | `0x1C36` | `perk_num=0`. |
| `0x2775` | Next present | `0x2777` / `0x2778` | The next present, or none. |
| `0x2C40` | Shop rental offer | `0x2D75` | Zero count/points/term unless a rental pool exists. |
| `0x2C41` | Rent from the shop | `0x2D77 {dpoint}` / `0x2D78` | `main_list` of rows from the rental pool. |
| `0x2C35` | Rental history | `0x2D6E` | `rental_kind` (0 lent / 1 borrowed), `base_id`. |
| `0x7A14` | Return a rental | (none; `0x2D6C` to both) | Borrower's Return button, added by a connection DLL. |
| `0x20D0` | Booster pass / balance | `0x23F0` (or a code redeem) | With `dpcode` redeems a BP code, else sends the balance. |

### 3.7 Regulation, news and misc

| Request ID | Name | Reply / action | Details |
|---|---|---|---|
| `0x2072` | Regulation list | `0x2398` | 20 regulation IDs, packed big-endian `>20H`. |
| `0x27D8` | Card-release dataset | `0x27D9` | One empty record (the client expects an item). |
| `0x2710` | NPC roster | Handler-defined | Builds the NPC selection scene. |
| `0x1F41` | Fetch news | `0x21FC` | One item with `lang="1"`; the host's `news` text when set. |
| `0x2724` | Keep-alive ping | none | Ignored (also sent on the duel connection). |

Auxiliary acknowledgements (`AUX_SUCCESS_REPLY`, empty replies): `0x17F2→0x17F3`,
`0x17A2→0x17A3`, `0x178E→0x178F`, `0x2580→0x2581`, `0x271A→0x271B`,
`0x10010→0x10011`, `0x10101→0x10104`, `0x9500→0x9501`, `0x9514→0x9515`,
`0x11628→0x11629`. (`0x17F2`, `0x17A2` and `0x178E` are
handled by their own routes first; see §3.9 and §3.11.)

### 3.8 Events (official list), NPC duels and duel entry

| Request ID | Name | Reply / action | Details |
|---|---|---|---|
| `0x177A` | Official event list | `0x177B` | The configured event entry. The server's chat-driven official events and Championship (§3.15) are **not** listed here. |
| `0x1793` | Championship result count | `0x177B {result_number: 0}` | Placeholder. |
| `0x19C8` | Duel logs | `0x19C9` | Empty list. |
| `0x17FC` | Duel menu status | `0x17FD` | `duel_playing` (2 × running player duels), `duel_ready` (hosted duels waiting), `duel_auto` (players waiting for Auto Duel). |
| `0x1784` | Duel/event entry | `0x1785` | Creates a join context; returns `join_id`, `server_id`, `event_score`, `duel_password_flag`, echoes `event_id`. Used by NPC duels, Auto Duel, Create Duel and user events. |
| `0x17AC` | Create Duel / NPC setup | `0x17AD {duel_id}` or `0x17AE` | See §3.10 (hosted) and the NPC row below. |
| `0x17D4` | Duel deck confirmed | `0x17D5` + `0x1839` + `0x22C4`, or `0x17D6` | Validates `join_id` and `duel_id`, then announces the duel server (below). |
| `0x1838` | Re-announce duel | duel announcement | Re-sends the announcement. |

**NPC `0x17AC`.** A rule item with `cpu_id` and the NPC event's join state:
`0x17AD` with the duel metadata, otherwise `0x17AE` (the client's “transmission
error” dialog).

**`0x17D4` for a player match.** For a match made by Auto Duel or a hosted duel
the server waits (up to 90 seconds) for the opponent's deck, because the engine
duel is created when both decks are in; then it answers `0x17D5` and announces
the duel server with `0x1839` and `0x22C4`. The announcement names the real
opponent (name and avatar) instead of `NPC`. `0x17D6` is the failure reply.

**Announcement packets.** `0x1839` carries the duel server's address, avatars
and rule; `0x22C4` is the companion push. Both players connect to the duel
server afterwards (§4).

### 3.9 Auto Duel (verified on a real client log)

| Request ID | Name | Reply / push | Details |
|---|---|---|---|
| `0x1798` | Auto Duel | `0x1799` (queued) or `0x179A {error_code: 0}` | `{event_id, join_id, match_type, level}`. Answers `0x1799` at once. `0x179A` (the “transmission error” dialog) is sent when the player has no engine, or is already in a duel. |
| `0x17A2` | Cancel the wait | `0x17A3` | Removes the player from the queue. Leaving the game does the same. |
| — | Match push | push `0x1978` | Sent to both players when two fit. The first at once, the second a second later. |

`match_type` values: `1` Single, `3` Match, `6` Both (fits either; two `Both`
players get a Single duel). Two players fit when they use the same banlist and
format.

**`0x1978`** carries two items: `vsPlayerData` (the opponent's player record)
and `duelData {duel_id, match_type}`. A hosted duel's `duelData` also carries
`lp_start`, `regulation_id` and `surrender`.

After the push each client uploads its deck with `0x1F4F` (with the match's
`duel_id`); when both decks are in the engine duel is created; each client then
sends `0x17D4` (§3.8). The second `0x1F4F` creates the duel and the first
`0x17D4` is released.

### 3.10 Hosted duels: Create Duel 

| Request ID | Name | Reply / push | Details |
|---|---|---|---|
| `0x17AC` | Create Duel | `0x17AD {duel_id}` | An item with `status` and no `cpu_id` (`lp_start`, `match_type`, `regulation_id`, `watch`, `party`, `level`, `lang_mask`, `surrender`, `time_turn`, `time_total`, `password`, `duel_server_id`). A new Create Duel replaces the player's old one. `0x17AE` if no player is selected. |
| `0x17F2` | Cancel Create Duel | `0x17F3` | `duel_id`; removes the hosted duel. |
| `0x17B6` | Challenge a hosted duel | `0x17B7`, or `0x17B8 {error_code}` | `{duel_id, password}`. Pushes `0x17B6 {duel_id}` + item `playerInfo` (the challenger's record) to the host. |
| `0x17C0` | Withdraw a challenge | `0x17C1` | The challenger cancels; the host gets push `0x17C0 {duel_id}`. A challenger who disconnects does the same. |
| `0x17CA` | Host's answer | `0x17CB` | `{duel_id, answer}`: `2` accept, anything else decline. The challenger gets push `0x17CA {duel_id, answer}`. On accept both get `0x1978` (the challenger first, one second later the host) and the flow continues as in §3.9. |

`0x17B8` error codes: `3000` host busy (another offer pending), `3001` no such
duel (or challenging yourself), `4006` wrong password, `201` refused
(friends-only `party=2` or team-only `party=3`).

The host's settings are stored; `lp_start` (100–99999) is applied to the duel.
`time_turn`, `time_total`, `surrender` and `watch` are stored and shown but not
yet applied; there is no spectator flow.

### 3.11 Trade and rental scenes

One scene at a time: nobody in a scene may invite or be invited
(`error_code 106`).

| Request ID | Name | Reply / pushes |
|---|---|---|
| `0x2BC0` / `0x2C24` | Invite to trade / rental | `{to_id}` → `{pname}` or error 106; the target's bell gets `{from_id, from_name}`. |
| `0x2BC4` / `0x2C28` | Cancel invitations | Withdraws every invitation made. |
| `0x2BC2` / `0x2C26` | Answer invitation | `{to_id, answer 2/1}`. A yes opens the scene on both. |
| `0x2BD5` / `0x2C3E` | Scene ready | With both ready, both get the start push. |
| `0x2BCB` / `0x2C33` | Leave scene | The partner is told. |
| `0x2BC6` | Trade offer | `{main_list}` → `0x2BE1`; partner gets `0x2BCF`. `0x2BE2 {error_code}`: 502 no scene, 504 more cards than owned. |
| `0x2BC7` | Trade offer seen | → `0x2BE3`; offerer gets `0x2BCE`, `0x2BD0`. |
| `0x2BC8` | Trade status | `{status}` → `0x2BE5`; partner `0x2BD1`; both on → `0x2BD2` (“Execute Trade?”). |
| `0x2BC9` | Confirm trade | `{answer}` → `0x2BE7` (`0x2BE8 {503}` before both Ready). Both yes: `0x2BCA {error_code 0, trade_result 1}` and a new trunk to both. |
| `0x2C2B` | Rental conditions | `{type 0 Free/1 Deck, days 1/3/7/14}` → `0x2D5C` (`0x2D5D {error_code}`); borrower `0x2C39`. |
| `0x2C2A` | Rental cards | `{main_list, extra_list, side_list}` → `0x2D5A`; borrower `0x2C38`. `0x2D5B {error_code}`: 700 not the lender, 504 not owned/already lent/too long. |
| `0x2C2C` | Rental data seen | → `0x2D5E`; partner `0x2C3A`. |
| `0x2C2D` | Lender confirms | → `0x2D60` (`0x2D61`); borrower `0x2C2E`. |
| `0x2C31` | Lender withdraws | → `0x2D66` (`0x2D67`); borrower `0x2C32`. |
| `0x2C2F` | Borrower answers | `{answer}` → `0x2D64` (`0x2D65`); both get `0x2C30 {trade_result}` (1 completed with `0x2D6C`, 0 cancelled). |

### 3.12 Teams

| Request ID | Name | Reply / pushes |
|---|---|---|
| `0x2AFB`, `0x11003` | Team information | Team record. |
| `0x2AFD`, `0x11005` | Team members | Member list. |
| `0x2AF9` | Form team | `{team_name}` → `0x2B0F`; `0x2B10 {error_code}`: 409 name taken, 808 bad characters, 700 other. |
| `0x2AFE` | Invite member | `{to_id}` → `0x2B19`; invited player's bell `0x2AFF`. `0x2B1A`: 106 in a team/already invited, 700 other. |
| `0x2B02` | Cancel invitation | → `0x2B1F`; bells clear (`0x2B03`). |
| `0x2B00` | Answer invitation | `{to_id, team_id, answer}` → `0x2B1D` (`0x2B1E` stale); inviter `0x2B01`; members `0x2B08` on a yes. |
| `0x2AFA` | Disband | `{player_id}` (leader) → `0x2B11` (`0x2B12`); others `0x2B07`. |
| `0x2B05` | Remove member | `{to_id}` → `0x2B25` (`0x2B26`); everyone `0x2B0A`. |
| `0x2B04` | Leave team | → `0x2B23` (`0x2B24`); others `0x2B09`. |
| `0x2B06` | Change authority | `{to_id, authority 0/1/2}` → `0x2B27` (`0x2B28`); everyone `0x2B0B`. |

### 3.13 Player search (`0x2CF0` → `0x2CF7`)

`0x2CF7` carries `result_number` and one item per match.

| `search_flag` bit | Meaning |
|---|---|
| `0x2` | Name filter (`pname`). |
| `0x20`, `0x40`, `0x80`, `0x20000` | Community filters (friends, team, …). |
| `0x40000` | By player id. |
| `0x200` | Waiting for a Single duel (a hosted Single or Both duel). |
| `0x400` | Waiting for a Match duel. |
| `0x800` | Waiting for any hosted duel. |
| `0x1000` | Duelling now. |
| `0x2000`, `0x4000`, `0x8000` | In an event (returns no result). |

Every search entry now carries the player's duel when there is one:

| Field | Meaning |
|---|---|
| `duel_status` | `1` hosting a duel, `3` duelling. |
| `duel_id` | The hosted or running duel. |
| `duel_password_flag` | `1` when the hosted duel has a password. |
| `duel_match_type`, `duel_regulation_id`, `duel_watch`, `duel_party`, `duel_level`, `duel_lang_mask`, `duel_surrender`, `duel_lp_start`, `duel_time_turn`, `duel_time_total` | A hosted duel's settings (a running duel carries `duel_match_type` and `duel_watch`). |

### 3.14 Banlist (login regulation)

`0x1F47` and the duel result data carry the **login regulation**, the banlist
the game checks decks against. It defaults to regulation `3` and the host can
change it with the `banlist` operation (§8); a change applies when players next
log in. The regulation list (`0x2072`) and the per-deck explanation in chat both
use it.

### 3.15 Official events and the Championship (chat-driven)

Official events and the Championship are scheduled by the host and played in
**ordinary player duels**. There are **no new Front packet IDs** for them: the
game's own Stadium lobby and Tournament tile are not wired. Players use the chat
commands in §3.5, and the server tells them about opponents and results by
D-Mail (`0x2580`/`0x2582`, mailbox).

- A player-vs-player result counts for each running official event both players
  entered (one Special Pack per win, up to 10 per event: a card no pack gives,
  delivered by D-Mail and a fresh trunk `0x2328`).
- A result between two players paired in the current Championship round settles
  that match. A round without a result at its deadline goes to the player who
  is online; neither online, both are out.

### 3.16 User-created events and event lobby

| Request ID | Name | Reply / pushes |
|---|---|---|
| `0x339A` | Own event | `0x33FE {remain, event_id}`. |
| `0x339B` | Create form | `0x3400 {create_status}` (0 opens; bit 4 premium needed, 8 already in an event, 1 full). |
| `0x3390` | Create event | `0x33F4 {event_id}` / `0x33F5 {error_code}`; the host's entry follows as `0x3397`. |
| `0x3397` | Enter event | `{event_id}` → `0x33FA` / `0x33FB`; others `0x3399 {entry_name, entry_type 1}`. |
| `0x178E` | Leave event | → `0x178F`; others `0x3399 {entry_type 2}`. |
| `0x1789` | Event search | `0x177B {result_number}` + a row per open/running user event. |
| `0x177F` | Lobby information | `0x1780` item[0]. |
| `0x3395` | Start event | `{event_id}` (host) → `0x33F8` / `0x33F9`; everyone `0x3396`; each pair gets the match push `0x1978`. |
| `0x3393` | Cancel event | → `0x33F6` / `0x33F7`; others `0x3394`. |
| `0x32CA`, `0x32CC`, `0x32CD`, `0x32CE`, `0x32C9`, `0x32D5`, `0x32CB` | Lobby queries | Routed to the event-lobby query handler; the response depends on the request and state. |

### 3.17 Other pushes

| Packet ID | Name | Details |
|---|---|---|
| `0x2009` | Duel result screen | Pushed to each player's Front connection when a duel ends; retried for up to 20 seconds if the Front session is not yet back. |
| `0x2CEC` | Manner evaluation request | `{eval_id}` to each player of a duel between players; answered with `0x2CED`. |
| `0x1978` | Match push | §3.9. |
| `0x251F`, `0x251E` | Friend-request notification | §3.3. |
| `0x2D6C` | Rental records | Pushed to both players after a rental changes. |
| `0x2328` | Trunk | Pushed after trades, rentals and host card gifts. |

Unknown Front request IDs are logged as unhandled.

---

## 4. Duel server packets

The duel server uses three outer packet IDs.

| Outer ID | Direction | Meaning |
|---|---|---|
| `0x200A` | Client → Server | Enter the duel: `{player_id, autoSet}`. The server finds the player's engine duel by player id. |
| `0x200C` | Client → Server | A gameplay packet; `duelRequestName` below. |
| `0x200D` | Server → Client | Duel data; `duelRequestName` below. |
| `0x2724` | Client → Server | Keep-alive (also used here), ignored. |

### 4.1 Client → server (`0x200C`, `duelRequestName`)

| Value | Name | Fields |
|---|---|---|
| `2` | Menu action | `CommandID`, `index`, `player`, `position` (a card action chosen from the command map). |
| `3` | Phase | `phase` (3 Battle, 5 End). |
| `4` | Dialog result | `DLGResult`, `debug`. |
| `5` | Cancel / right-click | Takes back an attack target or re-sends the command map. |
| `6` | Select list item | `SetIndex` (starts a selection). |
| `7` | Select data | `data`, `index`. |
| `0xC` (12) | Rock, Paper, Scissors hand | `selectHand` (0–2). |
| `0xD` (13) | First/second choice | `choice` (1 first, 2 second). |
| `0xF` (15) | Auto-set | `autoSet`. |
| `0x11` (17) | Raw engine response | `response` (bytes; the answer to the engine's prompt). |

In a duel between two players, commands `2`, `3` and `0x11` are ignored unless
the engine's pending prompt belongs to the sender.

### 4.2 Server → client (`0x200D`, `duelRequestName`)

| Value | Name | Fields |
|---|---|---|
| `0x11` (17) | Engine command | `id` plus `param1`–`param4`: the duel animation/state stream (§4.3). |
| `0x12` (18) | Command map | `comIDsize`, `helpIDsize`, `otherFlagSize`, `COMIDDATA`: big-endian `(place, mask)` pairs (8 bytes each), then `(key, value)` flag pairs. |
| `0x14` (20) | Duel timer | `timerKind` (0 and 1 the two players' turn clocks, 4 Rock-Paper-Scissors), `start`, `count1`, `total1`, `count2`, `total2`, `other`, and `*_max` copies. The server uses a 180-second turn clock, a 900-second match clock (`YGO3_DUEL_TIME`) and a 30-second Rock-Paper-Scissors clock. |

A command map's `place` is `player | zone << 8 | index << 16`; the `mask` bit
numbers are the actions as set by the idle/battle command builder (seen in
logs: bit 2 special summon, bit 5 flip, bits 8/9 change position, bit 10
surrender, bit 11 view a pile).

### 4.3 Engine command IDs (`0x11`, field `id`)

IDs the server sends, named by what the code uses them for. Where the code
gives no name the meaning is descriptive.

| `id` | Use | Params |
|---|---|---|
| `0x01` | Opening setup marker | |
| `0x02` | Duel end | `[result 1 win/2 loss/3 draw, reason, 0, 0]` |
| `0x04` | Command mode | `[mode: 2 idle, 3 battle]` |
| `0x05` | New phase / first turn | `[player, phase]` |
| `0x06` | Turn change | `[player]` |
| `0x07` | Field background | `[Konami field id]` (0 clears) |
| `0x0A` | Battle init | |
| `0x0B` | Battle select (target menu) | |
| `0x0C` | Battle attack | `[attacker place, …]` |
| `0x0D` | Battle damage | `[amount]` |
| `0x0E` | Battle end | |
| `0x0F` | Opening life points | `[player, 8000]` |
| `0x10` | Life points change | `[player, delta (two's complement), kind << 8 \| 1]` |
| `0x16` | Opening zone setup | `[player, zone]` |
| `0x1A` | Card move | `[uid \| row << 16, old place word, new place word]` |
| `0x1C` | Position/place word | `[new place word]` |
| `0x1F` | Pile refresh | `[player, zone]` |
| `0x22`, `0x33`, `0x34` | Chain activation, ChainSet, ChainRun | |
| `0x2A`/`0x2C`, `0x2D`/`0x2F`, `0x30`/`0x32`, `0x3A` | Tribute, material, tuning set/run; fusion run | |
| `0x36` | Option dialog | |
| `0x37` | Show pile | |
| `0x38`, `0x39` | Normal / Special Summon animation | `[place word, uid, …]` |
| `0x43`, `0x44`, `0x47`, `0x4C` | Speech: draw, summon, activate, turn end | |
| `0x4D` | Life points display | `[player, change, kind]` |
| `0x3E8` | Card table entry | `[uid, row, cid, place key]` |
| `0x3E9`, `0x3EA`, `0x3EB` | Monster record: race/attribute, level/ATK/DEF, stats key | |
| `1004`, `1007`, `1008`, `1010`, `1011` | Card list: pile, header, option dialog, rows, selection marks | |
| `1015`, `1016` | Material list and “more” | |
| `1500`, `1501`, `1502`, `1503` | Rock-Paper-Scissors begin / result / first-or-second begin / first-or-second result | `1501`: `[result, other hand, own hand, 0]`; `1502`: `[1 you choose, 0 the opponent chooses]`; `1503`: `[order 1 first / 2 second]` |

### 4.4 Duels between two players 

Both players connect with `0x200A`; each connection keeps its own copy of the
client's card table and sees the duel from its own side.

1. **Rock, Paper, Scissors.** Each client sends `selectHand`. Nothing happens
   until both have; then each gets `1501 [result, other hand, own hand]` with
   `result` `0` draw (both start again), `1` this player chooses, `2` the other
   does. The winner gets `1502 [1]`, the loser `1502 [0]`. A winner who never
   chooses goes first after the clock runs out.
2. **First or second.** The winner's `0xD choice` → both get `1503` with their own
   order; both boards are set up (`0x1`…`0x16`, `0x3E8`…) and the first prompt
   is sent. If the other player goes first the engine duel is rebuilt with the
   seats swapped (the engine's first turn is always team 0), keeping the host's
   starting LP.
3. **Play.** Each engine batch is translated for both players. A prompt that
   belongs to the other player waits for their client. One answer at a time is
   run to the next prompt.
4. **End.** `0x02 [result, reason]` goes to both (win for one, loss for the other,
   draw for both), then `0x2009` on each Front connection, then the evaluation
   request `0x2CEC` (§3.17). The result is counted once for the player records,
   user events, official events and the Championship.
5. **A player who leaves** mid-duel loses (`result 2`, `reason 14`); the other
   player wins with the same reason.

### 4.5 Reasons

`0x02`'s `reason`: `0` surrender, `1` normal (life points or a win effect),
`14` the opponent left. Other values are those of the client's reason table.

### 4.6 NPC/CPU duel engine behaviour

NPC duels run through the native OCG engine. The engine produces legal battle
commands in `SELECT_BATTLECMD`; the server translates a selected battle command
into an engine response. The server-side CPU logic prefers a direct attack when
one is legal and otherwise selects an available attack against an opposing
monster; if none is available it advances or ends the Battle Phase according to
the engine prompt.

---

## 5. Control port and `--admin` operations (not game packets)

The host's control port (default `127.0.0.1:7914`, token in
`data/ygo3_admin_token.txt`) and `python ygo3_server.py --admin OP ...` run these
operations. Operations marked ✔ also work offline (they only change saved data).

| Operation | Offline | Purpose |
|---|---|---|
| `ping`, `players`, `say`, `kick`, `news`, `news-clear`, `maintenance`, `maintenance-off` | | Existing operations. |
| `codes`, `new-code`, `add-code`, `remove-code`, `give-bp` | ✔ some | BP codes and gifts. |
| `mute`, `unmute`, `mutes` | ✔ | Mutes. |
| `backup`, `backups`, `restore-backup` | ✔ | State backups. |
| `banlists`, `banlist [NAME\|default]` | ✔ | List the game's banlists; set the login regulation. |
| `reports [open\|handled\|dismissed\|all]`, `handle-report ID [NOTE]`, `dismiss-report ID [NOTE]` | ✔ | Player and bug reports. |
| `give-cards PLAYER CARD [COPIES]`, `unlock-cards PLAYER` | ✔ | Give a card; three of every card. |
| `decks PLAYER`, `export-deck PLAYER DECK [FILE.ydk]`, `import-deck PLAYER FILE.ydk\|ydke://LINK [NAME]` | ✔ | EDOPro deck import/export. |
| `events`, `create-event KIND NAME START END [participation_bp=] [threshold=] [threshold_bp=]`, `edit-event`, `cancel-event`, `finish-event` | ✔ | Official events (kinds: `gunslinger`, `duelist-trial`, `anniversary`, `evolution`, `ultimate`). |
| `championships`, `create-championship NAME ENTRY_CLOSE START [entry_open=] [min_duels=] [participation_bp=] [finalist_bp=] [winner_bp=]`, `edit-championship`, `cancel-championship`, `championship-result ID PLAYER` | ✔ | The Championship. Times are UTC: `2026-12-05 18:00`, `+2h`, `now`. |

---

## 6. Implementation notes and limitations

- This reference documents the Python server's current dispatch and handlers,
  not every packet understood by the original game client.
- **Verified on real client logs:** login, characters, search, decks, friends,
  trade, NPC duels, Auto Duel (`0x1798`–`0x17A3`, `0x1978`) and a full player
  duel (§4.4). **Not yet seen on a real client:** hosted duels (§3.10), the
  server chat commands' effect on the client UI, and the first/second choice
  when the winner goes second.
- “Handler-defined” means the request is routed to a method whose response may
  depend on account state, scene state, or request fields.
- Empty-list/zero-value responses are deliberate placeholders where noted
  (`0x1793`, `0x19C8`, `0x1B72`, `0x2C40` without a pool); they should not be
  read as full feature support.
- Not implemented: spectating, applying a hosted duel's turn/total time and
  surrender settings, the game's own Stadium and Tournament screens for the
  chat-driven events (§3.15).
- The server logs unhandled Front request IDs. Those logs are useful when
  extending this reference.
