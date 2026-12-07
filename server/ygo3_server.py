"""YGO3 private server: Yu-Gi-Oh! Online 3 gate, front and duel servers plus a small HTTP server.

Layout of this file, top to bottom:

  1. configuration and protocol constants (ports, message and location ids)
  2. ocgcore message parsing and response builders (the duel engine's wire format)
  3. the native duel engine wrapper, the duel manager and the matchmaking router
  4. persistent state (accounts, teams, rentals, events), game data and the shop
  5. teams, trade/rental scenes, manner ratings and user events (module-level logic)
  6. the client wire format (Blowfish frames, field encoding)
  7. ClientSession (front/gate requests) and DuelSession (the duel port)
  8. server start-up and the command-line tools

Request ids are the client's; replies and pushes use the ids named in comments.
"""

import asyncio
import logging
import os
import struct
import mimetypes
import pickle
import time
import sys

# The launcher expects UTF-8 output. The Windows console's default cp1252 encoding cannot represent
# characters such as the model's non-breaking hyphen (U+2011), which previously caused AI decisions to fail.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
import zlib
import socket
import json
import ctypes
import re
import secrets
import random
import shutil
import sqlite3
import threading
import urllib.request

from datetime import datetime, timedelta, timezone
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit, unquote, parse_qs
from Crypto.Cipher import Blowfish

from typing import Optional

# Logger used throughout this module.
log = logging.getLogger("ygo3.duel_engine")


# --- Paths, launcher configuration and NPC AI -------------------------------

APP_DIR = Path(__file__).resolve().parent
CONFIG_FILE = APP_DIR / "ygo3_launcher_config.json"


def load_server_config():
    """Load launcher settings, with environment variables taking priority."""

    data = {}

    if CONFIG_FILE.is_file():
        try:
            with CONFIG_FILE.open("r", encoding="utf-8") as f:
                loaded = json.load(f)

            if isinstance(loaded, dict):
                data.update(loaded)

        except (OSError, json.JSONDecodeError) as exc:
            print(f"Warning: Failed to load launcher config: {exc}")

    return data


config = load_server_config()


def config_value(name, default="", env_name=None):
    """Read a setting from the environment first, then launcher JSON."""

    if env_name and env_name in os.environ:
        return os.environ[env_name]

    value = config.get(name, default)

    return default if value is None else value


def config_bool(name, default=False, env_name=None):
    """Read a boolean setting."""

    value = config_value(
        name,
        str(default),
        env_name,
    )

    if isinstance(value, bool):
        return value

    return str(value).strip().lower() in ("1", "true", "yes", "on", "enabled")


def config_int(name, default, env_name=None):
    """Read and validate an integer setting."""

    value = config_value(
        name,
        str(default),
        env_name,
    )

    try:
        return int(value)
    except (TypeError, ValueError):
        log.warning(
            "Invalid configuration value for %s: %r. Using %s.",
            name,
            value,
            default,
        )
        return default


def config_required(name):
    """Read a required setting from ygo3_launcher_config.json only."""
    if name not in config or config[name] is None or str(config[name]).strip() == "":
        raise RuntimeError(
            f"Missing required setting '{name}' in {CONFIG_FILE.name}. "
            "Set it in the launcher configuration."
        )
    return config[name]


def config_required_int(name):
    """Read a required integer setting from ygo3_launcher_config.json only."""
    value = config_required(name)
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(
            f"Invalid integer for '{name}' in {CONFIG_FILE.name}: {value!r}"
        ) from exc


def config_path(name, default, env_name=None):
    """Resolve a configured path relative to the server directory."""

    value = config_value(
        name,
        str(default),
        env_name,
    )

    path = Path(str(value)).expanduser()

    if not path.is_absolute():
        path = APP_DIR / path

    return path.resolve()


# ---------------------------------------------------------------------------
# Server directories and files
# ---------------------------------------------------------------------------

DEFAULT_DLL = config_path(
    "ocg_dll",
    APP_DIR / "ocgcore.dll",
    "YGO3_DLL_PATH",
)

DEFAULT_DATABASE = config_path(
    "card_database",
    APP_DIR / "cards.cdb",
    "YGO3_CARD_DB",
)

DEFAULT_SCRIPTS = config_path(
    "script_dir",
    APP_DIR / "script",
    "YGO3_SCRIPT_DIR",
)

DATA_DIR = config_path(
    "data_dir",
    APP_DIR / "data",
    "YGO3_DATA_DIR",
)


GAME_DIR = config_path(
    "game_dir",
    APP_DIR,
    "YGO3_GAME_DIR",
)


# ---------------------------------------------------------------------------
# NPC AI configuration — LM Studio
# ---------------------------------------------------------------------------

NPC_AI_ENABLED = config_bool(
    "npc_ai_enabled",
    False,
    "YGO3_NPC_AI_ENABLED",
)

LM_STUDIO_URL = str(
    config_value(
        "lm_studio_url",
        "http://localhost:1234/v1",
        "YGO3_LM_STUDIO_URL",
    )
).rstrip("/")

LM_STUDIO_MODEL = str(
    config_value(
        "lm_studio_model",
        "",
        "YGO3_LM_STUDIO_MODEL",
    )
)

LM_STUDIO_API_KEY = str(
    config_value(
        "lm_studio_api_key",
        "",
        "YGO3_LM_STUDIO_API_KEY",
    )
)

NPC_AI_TIMEOUT = config_int(
    "npc_ai_timeout",
    30,
    "YGO3_NPC_AI_TIMEOUT",
)

if NPC_AI_TIMEOUT < 1:
    log.warning("NPC AI timeout must be positive. Resetting to 30 seconds.")
    NPC_AI_TIMEOUT = 120


# The NPC AI is available only when it is enabled and an LM Studio model has been selected.
NPC_AI_AVAILABLE = NPC_AI_ENABLED and bool(LM_STUDIO_URL) and bool(LM_STUDIO_MODEL)

# =====================================================================================================================
# NPCs: configuration for the game's computer-controlled opponents.
#
# The client already defines 25 NPC characters, each with three decks. This section adds no characters or decks;
# it supplies their names and tunes how they chat and play. A duel against NPC n uses the virtual player ID
# A duel uses NPC_VIRTUAL_BASE + n, where n starts at NPC_FIRST_ID and advances by NPC_ID_STEP per character;
# each character's three deck IDs are consecutive.
# Character profile fields:
#   id          virtual player ID of the character's first deck     name      character name and chat sender
#   aggression  -1 (defensive) to +1 (always attacks)                caution  0 (spends freely) to 1 (conserves resources)
#   sees        whether the character can read face-down cards      skills   flavour tags passed to the LM Studio persona
#   style       playing style used by the LM Studio persona          voice    speaking style used by the persona
#   lines       chat lines for greet, turn, direct attack, win and lose; {p} is replaced by the player's name
# =====================================================================================================================

NPC_VIRTUAL_BASE = (
    0x70000000  # Offset added to an NPC's number to form its virtual player ID.
)
NPC_FIRST_ID = 120  # Number assigned to the first character's first deck.
NPC_ID_STEP = 3  # Number of decks assigned to each character.
NPC_NAME_TEXT = (
    0x5208  # Client text ID of the first character's name (two entries per character).
)
NPC_DECK_TITLE = (
    0x5FB4  # Client text ID of the first deck's title (two entries per deck).
)

NPC_CHARACTERS = [
    dict(
        id=1879048312,
        name="Yami Yugi",
        aggression=0.25,
        caution=0.35,
        skills=["heart_of_the_cards"],
        style="Patient and calculating; sets traps, baits attacks and wins with a perfectly timed combo.",
        voice="Calm, composed and quietly confident.",
        lines=dict(
            greet=[
                "I accept your challenge, {p}. Let's play.",
                "Every duel is decided by the heart of the duelist.",
            ],
            turn=["My move. I trust the cards.", "Let's see if you saw this coming."],
            direct=["Your defenses are open.", "Nothing stands in the way now."],
            win=[
                "A fine duel. The cards chose their path.",
                "Believe in your deck and you'll be back.",
            ],
            lose=[
                "Well played, {p}. You earned it.",
                "Your faith in your cards was stronger today.",
            ],
        ),
    ),
    dict(
        id=1879048315,
        name="Seto Kaiba",
        aggression=0.85,
        caution=0.05,
        style="Relentless and proud; overwhelms with its strongest monsters and attacks at every opening.",
        voice="Arrogant, cutting and impatient.",
        lines=dict(
            greet=["Don't waste my time, {p}.", "You're about to meet a real duelist."],
            turn=[
                "My turn, and it will be your last good one.",
                "Watch closely. This is power.",
            ],
            direct=["Pathetic. Take it!", "No defense left. Finish!"],
            win=[
                "Predictable. Come back when you can keep up.",
                "That's the gap between us.",
            ],
            lose=[
                "Impossible... this isn't over.",
                "Enjoy it, {p}. It won't happen twice.",
            ],
        ),
    ),
    dict(
        id=1879048318,
        name="Joey Wheeler",
        aggression=0.55,
        caution=0.05,
        style="Scrappy gambler; plays on instinct, takes risks and relies on lucky draws and comebacks.",
        voice="Loud, friendly and a little rough around the edges.",
        lines=dict(
            greet=[
                "Hey {p}! Let's make this a good one!",
                "I'm not backing down, so bring it!",
            ],
            turn=["Here goes nothin'!", "Time to roll the dice!"],
            direct=["Wide open! Take this!", "Heads up, {p}, here it comes!"],
            win=["Yeah! How'd ya like that?", "Good game, {p}. I got lucky too, ha!"],
            lose=["Aw man, you got me!", "Nice one, {p}. I'll beat you next time."],
        ),
    ),
    dict(
        id=1879048321,
        name="Mai Valentine",
        aggression=0.4,
        caution=0.25,
        style="Graceful and tricky; mixes bait, defensive tricks and clean pressure from her Harpies.",
        voice="Confident, teasing and elegant.",
        lines=dict(
            greet=[
                "Ready to lose, {p}? I'll make it elegant.",
                "Let's see if you can handle a lady.",
            ],
            turn=["My turn, darling.", "Let me show you some style."],
            direct=["Open as a book, sweetie.", "Spread your wings, girls!"],
            win=["Better luck next time, {p}.", "That was almost a challenge."],
            lose=["Not bad at all. You've got style.", "Enjoy the win. I'll be back."],
        ),
    ),
    dict(
        id=1879048324,
        name="Bandit Keith",
        aggression=0.45,
        caution=0.1,
        style="Aggressive and showy; forces his way through with pressure and burn damage.",
        voice="Cocky, swaggering and boastful.",
        lines=dict(
            greet=[
                "You're up against a champion, {p}.",
                "Hope you brought your best, kid.",
            ],
            turn=["Show time!", "Watch how the pros do it."],
            direct=["Easy pickings!", "Straight through, no mercy!"],
            win=["Too slow, kid. Better luck next time!", "That's how a pro wins."],
            lose=[
                "Bah! A lucky draw, that's all.",
                "Okay, okay. You got me this time.",
            ],
        ),
    ),
    dict(
        id=1879048327,
        name="Maximillion Pegasus",
        aggression=0.5,
        caution=0.15,
        sees=True,
        style="Theatrical and unsettling; reads face-down cards and plays around them with Toons and tricks.",
        voice="Silky, amused and playful, as if he already knows the ending.",
        lines=dict(
            greet=[
                "Ah, {p}. Shall we play a little game?",
                "How delightful. I do love a fresh challenger.",
            ],
            turn=[
                "Oh, I know exactly what you've hidden.",
                "Allow me to entertain you.",
            ],
            direct=[
                "Wide open. How charming!",
                "Forgive me, but you left the door open.",
            ],
            win=[
                "A marvelous show, {p}. Thank you!",
                "Splendid! Do come back sometime.",
            ],
            lose=[
                "Well, well. You surprised me.",
                "Bravo, {p}! I didn't see that coming.",
            ],
        ),
    ),
    dict(
        id=1879048330,
        name="Yami Bakura",
        aggression=0.25,
        caution=0.5,
        style="Sly and vicious; sets up devious traps, disrupts the opponent and strikes when it hurts most.",
        voice="Cold, mocking and menacing.",
        lines=dict(
            greet=[
                "Let's play, {p}. Let's see what you're made of.",
                "Your fear will be the best part.",
            ],
            turn=["Walk right into it.", "Everything is going as planned."],
            direct=["How pitiful. Down you go.", "Did you think I'd let that slide?"],
            win=[
                "Oh, that was too easy.",
                "Such a shame, {p}. Your loss is delicious.",
            ],
            lose=["Tch... this isn't the end.", "Enjoy it while it lasts, {p}."],
        ),
    ),
    dict(
        id=1879048333,
        name="Yami Marik",
        aggression=0.8,
        caution=0.0,
        style="Brutal and gleeful; floods the field, destroys what it can and loves punishing the opponent's life points.",
        voice="Unhinged, cruel and gleeful.",
        lines=dict(
            greet=["Time to suffer, {p}!", "I've waited so long for this."],
            turn=["Ha ha, my turn!", "Squirm for me!"],
            direct=["Scream for me!", "Crush them all!"],
            win=["Ha ha ha! Is that all?", "Nothing left of you, {p}."],
            lose=["No! This can't be!", "You... you'll pay for this!"],
        ),
    ),
    dict(
        id=1879048336,
        name="Yugi Muto",
        aggression=-0.15,
        caution=0.55,
        skills=["heart_of_the_cards"],
        style="Careful and kind; builds slowly, protects his life points and relies on trusting his deck.",
        voice="Polite, earnest and encouraging.",
        lines=dict(
            greet=["Let's have a great duel, {p}!", "I'll do my best. Good luck!"],
            turn=["Okay, here goes.", "I believe in my deck."],
            direct=["I'm sorry, {p}, but here goes!", "Now! Attack!"],
            win=["Thanks for the duel, {p}! That was fun.", "Phew, that was close."],
            lose=["Great duel, {p}! You were amazing.", "You played really well!"],
        ),
    ),
    dict(
        id=1879048339,
        name="Jaden Yuki",
        aggression=0.5,
        caution=0.1,
        skills=["heart_of_the_cards"],
        style="Creative and fearless; improvises combos and has fun taking chances for big plays.",
        voice="Upbeat, playful and cheerful.",
        lines=dict(
            greet=["Get your game on, {p}!", "This is gonna be fun!"],
            turn=["Time to get my game on!", "Let's see what I draw!"],
            direct=["Here we go, {p}!", "Direct hit! Sweet!"],
            win=["That was awesome, {p}! Let's go again!", "Gotcha! Good game!"],
            lose=["Whoa, nice one, {p}!", "I lost, but that was a blast!"],
        ),
    ),
    dict(
        id=1879048342,
        name="Chazz Princeton",
        aggression=0.6,
        caution=0.1,
        style="Proud and forceful; leads with his strongest monsters and wants to win in style.",
        voice="Boastful, snobbish and dramatic.",
        lines=dict(
            greet=["Prepare to be crushed, {p}!", "You're lucky I'm in a good mood."],
            turn=["Chazz it up!", "My turn, and the show's mine."],
            direct=["Take that!", "Out of my way, loser!"],
            win=["Of course I won. I'm Chazz Princeton!", "Not even close, {p}."],
            lose=["Grr... I'll get you next time!", "Beginner's luck, that's all!"],
        ),
    ),
    dict(
        id=1879048345,
        name="Alexis Rhodes",
        aggression=0.2,
        caution=0.35,
        style="Poised and tactical; keeps resources, plays around threats and strikes when it counts.",
        voice="Cool, composed and a little teasing.",
        lines=dict(
            greet=["Let's make this a good one, {p}.", "I won't go easy on you."],
            turn=["My move.", "Let's see how you handle this."],
            direct=["Nowhere to hide.", "Sorry, {p}. Here it comes."],
            win=["Good effort, {p}.", "That went my way."],
            lose=["You've earned this one.", "Well played, {p}. I'll be better."],
        ),
    ),
    dict(
        id=1879048348,
        name="Syrus Truesdale",
        aggression=-0.3,
        caution=0.6,
        style="Nervous but clever; plays defensively, protects his life points and waits for a safe opening.",
        voice="Anxious, polite and quietly determined.",
        lines=dict(
            greet=[
                "Um, hi {p}. Let's do our best.",
                "I'm a little nervous, but let's go.",
            ],
            turn=["Okay, okay, my turn.", "I have to be careful here."],
            direct=["Sorry, {p}! Here it comes!", "I can do this!"],
            win=["I won? Really?!", "Whew! That was close, {p}."],
            lose=["Aw, I almost had it.", "Good duel, {p}. I'll keep practicing."],
        ),
    ),
    dict(
        id=1879048351,
        name="Hell Kaiser",
        aggression=1.0,
        caution=0.0,
        style="Ruthless and direct; goes all in every turn and stacks attacks to finish the duel fast.",
        voice="Dark, grim and merciless.",
        lines=dict(
            greet=["Let us end this quickly, {p}.", "I show no mercy."],
            turn=["The end begins now.", "I won't hold back."],
            direct=["Fall.", "No escape."],
            win=["It is over.", "That is all you are, {p}."],
            lose=["...I see. You have power.", "This isn't over, {p}."],
        ),
    ),
    dict(
        id=1879048354,
        name="Vellian Crowler",
        aggression=0.3,
        caution=0.25,
        style="Proud and methodical; plays ancient-machine strategy and leans on his best monster.",
        voice="Pompous, theatrical and sniffy.",
        lines=dict(
            greet=[
                "Let me show you how it's done, {p}.",
                "Prepare yourself for a lesson.",
            ],
            turn=["Observe, and learn.", "Class is in session."],
            direct=["Face the consequences!", "A lesson in humility!"],
            win=["Study harder next time, {p}.", "A predictable outcome."],
            lose=["Unthinkable! How dare you!", "Hmph. A fluke, surely."],
        ),
    ),
    dict(
        id=1879048357,
        name="Aster Phoenix",
        aggression=0.4,
        caution=0.3,
        style="Elegant and focused; uses polished combos and keeps tight control of the board.",
        voice="Smooth, confident and calm.",
        lines=dict(
            greet=["Show me what you've got, {p}.", "Let's enjoy this duel."],
            turn=["Time to show some style.", "My turn."],
            direct=["A clean hit.", "Right through."],
            win=["A good duel, {p}.", "I'm glad we played."],
            lose=["You were the better duelist today.", "Nice play, {p}."],
        ),
    ),
    dict(
        id=1879048360,
        name="Jesse Andersen",
        aggression=0.45,
        caution=0.2,
        style="Warm and intuitive; makes lively plays, summons friendly crystal beasts and shrugs off setbacks.",
        voice="Easygoing, friendly and bright.",
        lines=dict(
            greet=["Let's have fun, {p}!", "I'm ready when you are!"],
            turn=["Let's see what shines!", "Here we go!"],
            direct=["Hope that didn't sting too much!", "Right on target!"],
            win=["Thanks for the duel, {p}!", "That was a blast!"],
            lose=["You got me, {p}! Great duel!", "Wow, you're good!"],
        ),
    ),
    dict(
        id=1879048363,
        name="Yusei Fudo",
        aggression=0.3,
        caution=0.3,
        skills=["heart_of_the_cards"],
        style="Focused and efficient; chains quick Synchro plays and keeps the board tight.",
        voice="Calm, direct and sincere.",
        lines=dict(
            greet=["Let's go, {p}. Give it everything.", "I'm ready."],
            turn=["My turn. Let's do this.", "I'll tune things up."],
            direct=["Here it comes.", "It's over!"],
            win=["Good duel, {p}.", "Thanks. That was a good one."],
            lose=["You earned that win.", "Nice duel, {p}. I'll train harder."],
        ),
    ),
    dict(
        id=1879048366,
        name="Jack Atlas",
        aggression=0.85,
        caution=0.0,
        style="Dominant and flashy; leads with big Synchro monsters and presses a lead without slowing.",
        voice="Regal, loud and proud.",
        lines=dict(
            greet=["Behold the King, {p}!", "Only the best will do."],
            turn=["Bow before the King!", "My turn, and it's a grand one."],
            direct=["Feel the power!", "You can't stop a king!"],
            win=["Of course the King wins!", "Know your place, {p}."],
            lose=["Unacceptable! I'll be back!", "You... fought well. Just this once."],
        ),
    ),
    dict(
        id=1879048369,
        name="Akiza Izinski",
        aggression=0.45,
        caution=0.15,
        style="Intense and strategic; builds up a strong board and punishes with explosive turns.",
        voice="Reserved, serious and sharp.",
        lines=dict(
            greet=["Don't hold back, {p}.", "I'll show you my power."],
            turn=["My turn.", "Let the garden grow."],
            direct=["It's done.", "Sorry, {p}. Here it comes."],
            win=["I played my best.", "Thank you for the duel."],
            lose=["You've outplayed me, {p}.", "I... respect that."],
        ),
    ),
    dict(
        id=1879048372,
        name="Leo",
        aggression=0.55,
        caution=0.0,
        style="Cheerful and bold; goes straight for attacks and big monsters and plays fast.",
        voice="Excitable, boyish and enthusiastic.",
        lines=dict(
            greet=["Let's duel, {p}! I'm so pumped!", "Get ready!"],
            turn=["My turn! Let's go!", "Here I come!"],
            direct=["Take that!", "Boom!"],
            win=["Yes! I did it!", "That was awesome, {p}!"],
            lose=["Aww, you beat me!", "Let's go again, {p}!"],
        ),
    ),
    dict(
        id=1879048375,
        name="Luna",
        aggression=-0.2,
        caution=0.55,
        style="Gentle and careful; protects her life points, plays safely and waits for a clear opening.",
        voice="Soft-spoken, sweet and careful.",
        lines=dict(
            greet=["Please be gentle with me, {p}.", "I'll do my best!"],
            turn=["Okay, here I go.", "I'll be careful."],
            direct=["Sorry, {p}!", "Here it comes!"],
            win=["I won! Thank you, {p}!", "That was nice. Let's play again."],
            lose=["You were really strong, {p}.", "I'll practice more."],
        ),
    ),
    dict(
        id=1879048378,
        name="Crow Hogan",
        aggression=0.55,
        caution=0.1,
        style="Quick and daring; uses fast, evasive flying monsters and goes for tempo.",
        voice="Cocky, friendly and a bit cheeky.",
        lines=dict(
            greet=["Let's fly, {p}!", "Don't blink, or you'll miss me."],
            turn=["Time to take off!", "Too slow!"],
            direct=["Fast and clean!", "Gotcha, {p}!"],
            win=["Ha! Too quick for ya!", "Good duel, {p}. Next time too."],
            lose=["Whoa, you got me!", "Not bad at all, {p}."],
        ),
    ),
    dict(
        id=1879048381,
        name="Carly Carmine",
        aggression=0.05,
        caution=0.25,
        style="Cheerful and balanced; plays straightforward and steady, with nothing fancy but nothing reckless.",
        voice="Bright, chatty and good-humored.",
        lines=dict(
            greet=["Hi {p}! Let's have a good one!", "No hard feelings, okay?"],
            turn=["Okay, my turn!", "Let's see what happens!"],
            direct=["Sorry, {p}! Direct attack!", "Here goes!"],
            win=["Yay, I did it!", "Thanks for the duel, {p}!"],
            lose=["Aw, you won! Good job!", "Great duel, {p}!"],
        ),
    ),
    dict(
        id=1879048384,
        name="Kalin Kessler",
        aggression=0.5,
        caution=0.25,
        style="Driven and relentless; builds a heavy board and pushes steadily until the duel is over.",
        voice="Intense, bitter and determined.",
        lines=dict(
            greet=["Don't expect mercy, {p}.", "Let's see what you're made of."],
            turn=["I'm not stopping.", "Another step closer."],
            direct=["You're done.", "No more running."],
            win=["I told you I would win.", "That's how it goes, {p}."],
            lose=["...Not enough, again.", "You're strong, {p}."],
        ),
    ),
]

# Derived look-ups; edit NPC_CHARACTERS rather than these mappings. Each character has decks id, id + 1 and id + 2.
NPC_PLAYER_NAMES = {
    c["id"] + deck: c["name"] for c in NPC_CHARACTERS for deck in range(NPC_ID_STEP)
}
NPC_CHARACTER_STYLES = {c["name"].casefold(): c for c in NPC_CHARACTERS}


# Return the character profile for any of its deck IDs, or None if the ID is not an NPC.
def npc_character(virtual_id):
    try:
        index = (int(virtual_id) - NPC_VIRTUAL_BASE - NPC_FIRST_ID) // NPC_ID_STEP
    except (TypeError, ValueError):
        return None
    return NPC_CHARACTERS[index] if 0 <= index < len(NPC_CHARACTERS) else None


for _index, _character in enumerate(NPC_CHARACTERS):
    if _character["id"] != NPC_VIRTUAL_BASE + NPC_FIRST_ID + NPC_ID_STEP * _index:
        raise RuntimeError(
            f"NPC_CHARACTERS: {_character['name']} has id {_character['id']}, "
            f"expected {NPC_VIRTUAL_BASE + NPC_FIRST_ID + NPC_ID_STEP * _index}"
        )

if NPC_AI_ENABLED:
    if not LM_STUDIO_MODEL:
        log.warning("NPC AI is enabled, but no LM Studio model ID is configured.")
    else:
        log.info(
            "NPC AI enabled. LM Studio URL: %s | Model: %s",
            LM_STUDIO_URL,
            LM_STUDIO_MODEL,
        )
else:
    log.info("NPC AI is disabled.")


# ---------------------------------------------------------------------------
# ocgcore configuration
# ---------------------------------------------------------------------------

# Status values returned by ocgcore's process() function.
OCG_DUEL_STATUS_END = 0
OCG_DUEL_STATUS_AWAITING = 1
OCG_DUEL_STATUS_CONTINUE = 2

TYPE_NORMAL = 0x10
TYPE_LINK = 0x4000000

DEFAULT_SCRIPT_FOLDERS = (
    "official",
    "pre-release",
    "pre-errata",
    "goat",
    "rush",
    "skill",
    "unofficial",
)


# ocgcore message type IDs (MSG_*); MSG_NAME maps each ID back to its name for logging.
MSG = dict(
    RETRY=1,
    HINT=2,
    WAITING=3,
    START=4,
    WIN=5,
    UPDATE_DATA=6,
    UPDATE_CARD=7,
    REQUEST_DECK=8,
    SELECT_BATTLECMD=10,
    SELECT_IDLECMD=11,
    SELECT_EFFECTYN=12,
    SELECT_YESNO=13,
    SELECT_OPTION=14,
    SELECT_CARD=15,
    SELECT_CHAIN=16,
    SELECT_PLACE=18,
    SELECT_POSITION=19,
    SELECT_TRIBUTE=20,
    SORT_CHAIN=21,
    SELECT_COUNTER=22,
    SELECT_SUM=23,
    SELECT_DISFIELD=24,
    SORT_CARD=25,
    SELECT_UNSELECT_CARD=26,
    CONFIRM_DECKTOP=30,
    CONFIRM_CARDS=31,
    SHUFFLE_DECK=32,
    SHUFFLE_HAND=33,
    REFRESH_DECK=34,
    SWAP_GRAVE_DECK=35,
    SHUFFLE_SET_CARD=36,
    REVERSE_DECK=37,
    DECK_TOP=38,
    SHUFFLE_EXTRA=39,
    NEW_TURN=40,
    NEW_PHASE=41,
    CONFIRM_EXTRATOP=42,
    MOVE=50,
    POS_CHANGE=53,
    SET=54,
    SWAP=55,
    FIELD_DISABLED=56,
    SUMMONING=60,
    SUMMONED=61,
    SPSUMMONING=62,
    SPSUMMONED=63,
    FLIPSUMMONING=64,
    FLIPSUMMONED=65,
    CHAINING=70,
    CHAINED=71,
    CHAIN_SOLVING=72,
    CHAIN_SOLVED=73,
    CHAIN_END=74,
    CHAIN_NEGATED=75,
    CHAIN_DISABLED=76,
    CARD_SELECTED=80,
    RANDOM_SELECTED=81,
    BECOME_TARGET=83,
    DRAW=90,
    DAMAGE=91,
    RECOVER=92,
    EQUIP=93,
    LPUPDATE=94,
    CARD_TARGET=96,
    CANCEL_TARGET=97,
    PAY_LPCOST=100,
    ADD_COUNTER=101,
    REMOVE_COUNTER=102,
    ATTACK=110,
    BATTLE=111,
    ATTACK_DISABLED=112,
    DAMAGE_STEP_START=113,
    DAMAGE_STEP_END=114,
    MISSED_EFFECT=120,
    BE_CHAIN_TARGET=121,
    CREATE_RELATION=122,
    RELEASE_RELATION=123,
    TOSS_COIN=130,
    TOSS_DICE=131,
    ROCK_PAPER_SCISSORS=132,
    HAND_RES=133,
    ANNOUNCE_RACE=140,
    ANNOUNCE_ATTRIB=141,
    ANNOUNCE_CARD=142,
    ANNOUNCE_NUMBER=143,
    CARD_HINT=160,
    TAG_SWAP=161,
    RELOAD_FIELD=162,
    AI_NAME=163,
    SHOW_HINT=164,
    PLAYER_HINT=165,
    MATCH_KILL=170,
    CUSTOM_MSG=180,
    REMOVE_CARDS=190,
)
MSG_NAME = {v: k for k, v in MSG.items()}

# Card locations, positions and query flags as ocgcore defines them.
LOC_DECK, LOC_HAND, LOC_MZONE, LOC_SZONE = 0x01, 0x02, 0x04, 0x08
LOC_GRAVE, LOC_REMOVED, LOC_EXTRA = 0x10, 0x20, 0x40
LOC_OVERLAY = 0x80

POS_FACEUP_ATTACK, POS_FACEDOWN_ATTACK = 0x1, 0x2
POS_FACEUP_DEFENSE, POS_FACEDOWN_DEFENSE = 0x4, 0x8

Q_CODE, Q_POSITION, Q_ALIAS, Q_TYPE = 0x1, 0x2, 0x4, 0x8
Q_LEVEL, Q_RANK, Q_ATTRIBUTE, Q_RACE = 0x10, 0x20, 0x40, 0x80
Q_ATTACK, Q_DEFENSE, Q_BASE_ATTACK, Q_BASE_DEFENSE = 0x100, 0x200, 0x400, 0x800
Q_REASON = 0x1000


# Raised when an ocgcore message buffer is truncated or malformed.
class ParseError(ValueError):
    pass


# Little-endian reader for an ocgcore message buffer, with methods for u8/u16/u32/i32/u64 and raw bytes.
class Reader:
    __slots__ = ("b", "o")

    # Initialise the reader with `data` and an optional starting `offset`.
    def __init__(self, data: bytes, offset: int = 0):
        self.b = data
        self.o = offset

    # Number of bytes remaining in the buffer.
    @property
    def avail(self) -> int:
        return len(self.b) - self.o

    # Advance by n bytes and return the starting offset; raise ParseError if the buffer is too short.
    def _take(self, n: int) -> int:
        if self.avail < n:
            raise ParseError("eof")
        start = self.o
        self.o += n
        return start

    # Reads one unsigned byte.
    def u8(self):
        return self.b[self._take(1)]

    # Reads an unsigned 16-bit integer.
    def u16(self):
        s = self._take(2)
        return struct.unpack_from("<H", self.b, s)[0]

    # Reads an unsigned 32-bit integer.
    def u32(self):
        s = self._take(4)
        return struct.unpack_from("<I", self.b, s)[0]

    # Reads a signed 32-bit integer.
    def i32(self):
        s = self._take(4)
        return struct.unpack_from("<i", self.b, s)[0]

    # Reads an unsigned 64-bit integer.
    def u64(self):
        s = self._take(8)
        return struct.unpack_from("<Q", self.b, s)[0]

    # Reads n raw bytes.
    def raw(self, n: int) -> bytes:
        s = self._take(n)
        return self.b[s : s + n]


# Read a card location: controller, location, sequence and position.
def _loc(r: Reader) -> dict:
    controller = r.u8()
    location = r.u8()
    sequence = r.u32()
    position = r.u32()
    if location & LOC_OVERLAY:
        return {
            "controller": controller,
            "location": location & ~LOC_OVERLAY,
            "sequence": sequence,
            "position": POS_FACEUP_ATTACK,
            "overlay_sequence": position,
        }
    return {
        "controller": controller,
        "location": location,
        "sequence": sequence,
        "position": position,
    }


# Return True when the engine uses its 'nowhere' placeholder for a location.
def _loc_empty(loc: dict) -> bool:
    return not (
        loc["controller"]
        or loc["location"]
        or loc["sequence"]
        or loc["position"]
        or loc.get("overlay_sequence")
    )


# Read `count` records by calling `fn` for each one.
def _many(r: Reader, count, fn):
    return [fn() for _ in range(count)]


# Read a card reference without its position (code, controller, location and sequence).
def _plain_card(r: Reader) -> dict:
    return {
        "code": r.u32(),
        "controller": r.u8(),
        "location": r.u8(),
        "sequence": r.u32(),
    }


# Read a card code followed by its location details.
def _card_loc(r: Reader) -> dict:
    d = {"code": r.u32()}
    d.update(_loc(r))
    return d


# Read the complete MSG_RELOAD_FIELD field snapshot into a dictionary.
def _read_field(r: Reader) -> dict:
    flags = r.u32()
    players = []
    for _ in range(2):
        p = {"lp": r.u32()}
        monsters = []
        for _ in range(7):
            monsters.append(
                {"position": r.u8(), "materials": r.u32()} if r.u8() else None
            )
        spells = []
        for _ in range(8):
            spells.append(
                {"position": r.u8(), "materials": r.u32()} if r.u8() else None
            )
        p["monsters"], p["spells"] = monsters, spells
        p["deck_size"], p["hand_size"] = r.u32(), r.u32()
        p["grave_size"], p["banish_size"] = r.u32(), r.u32()
        p["extra_size"], p["extra_faceup_count"] = r.u32(), r.u32()
        players.append(p)
    chain = []
    for _ in range(r.u32()):
        chain.append(
            {
                "code": r.u32(),
                "controller": r.u8(),
                "location": r.u8(),
                "sequence": r.u32(),
                "position": r.u32(),
                "triggering_controller": r.u8(),
                "triggering_location": r.u8(),
                "triggering_sequence": r.u32(),
                "description": r.u64(),
            }
        )
    return {"flags": flags, "players": players, "chain": chain}


# --- SELECT_IDLECMD / SELECT_BATTLECMD: effect `sequence` field width -------------------------------
# Some ProjectIgnis-generation cores write an activatable effect's
# sequence as a u32 in the idle `activates` and battle `chains` lists (19 bytes per entry), but as
# a u8 in the battle `attacks` and idle `pos_changes` lists. Reading an effect sequence as a u8
# when the core wrote a u32 shifts the parser by four bytes per entry. Subsequent fields are then misread,
# which can clear the to_bp/to_ep/shuffle flags and leave the player unable to enter Battle Phase or end the
# turn; a battle command may fail to parse altogether. The mismatch is only visible when an effect is available;
# without activatable cards, both layouts consume the same number of bytes.
# Each message arrives in a frame with a known length, so the correct layout consumes the entire frame.
# Try the most recently successful layout first, then fall back to the alternative if it does not fit.
_EFFECT_SEQUENCE_WIDE = True
_LAYOUT_WARNED = set()


def _effect_sequence(r: Reader, wide: bool):
    return r.u32() if wide else r.u8()


def _read_battlecmd(r: Reader, m: dict, wide: bool) -> dict:
    m["player"] = r.u8()
    m["chains"] = _many(
        r,
        r.u32(),
        lambda: {
            "code": r.u32(),
            "controller": r.u8(),
            "location": r.u8(),
            "sequence": _effect_sequence(r, wide),
            "description": r.u64(),
            "client_mode": r.u8(),
        },
    )
    m["attacks"] = _many(
        r,
        r.u32(),
        lambda: {
            "code": r.u32(),
            "controller": r.u8(),
            "location": r.u8(),
            "sequence": r.u8(),
            "can_direct": r.u8() != 0,
        },
    )
    m["to_m2"], m["to_ep"] = r.u8() != 0, r.u8() != 0
    return m


def _read_idlecmd(r: Reader, m: dict, wide: bool) -> dict:
    m["player"] = r.u8()
    m["summons"] = _many(r, r.u32(), lambda: _plain_card(r))
    m["special_summons"] = _many(r, r.u32(), lambda: _plain_card(r))
    m["pos_changes"] = _many(
        r,
        r.u32(),
        lambda: {
            "code": r.u32(),
            "controller": r.u8(),
            "location": r.u8(),
            "sequence": r.u8(),
        },
    )
    m["monster_sets"] = _many(r, r.u32(), lambda: _plain_card(r))
    m["spell_sets"] = _many(r, r.u32(), lambda: _plain_card(r))
    m["activates"] = _many(
        r,
        r.u32(),
        lambda: {
            "code": r.u32(),
            "controller": r.u8(),
            "location": r.u8(),
            "sequence": _effect_sequence(r, wide),
            "description": r.u64(),
            "client_mode": r.u8(),
        },
    )
    m["to_bp"], m["to_ep"], m["shuffle"] = (r.u8() != 0, r.u8() != 0, r.u8() != 0)
    return m


def _read_with_effect_layout(r: Reader, m: dict, reader):
    """Read a command prompt using the effect-sequence width that consumes the entire frame."""
    global _EFFECT_SEQUENCE_WIDE
    start = r.o
    preferred = _EFFECT_SEQUENCE_WIDE
    for wide in (preferred, not preferred):
        r.o = start
        try:
            parsed = reader(r, dict(m), wide)
        except ParseError:
            continue
        if r.avail == 0:
            if wide != preferred:
                _EFFECT_SEQUENCE_WIDE = wide
                log.warning(
                    "[Core] %s: this core writes an effect's sequence as a %s; reading it that way from now on",
                    MSG_NAME.get(m["type"], m["type"]),
                    "u32" if wide else "u8",
                )
            return parsed
    # If neither width consumes the whole frame, retain the preferred layout (leaving any trailing bytes unread) and warn.
    r.o = start
    parsed = reader(r, dict(m), preferred)
    _warn_layout(m["type"], r.avail)
    return parsed


def _warn_layout(msg_type, unread):
    """Log once per message type when the parser and core disagree about a message layout."""
    if msg_type in _LAYOUT_WARNED:
        return
    _LAYOUT_WARNED.add(msg_type)
    if unread < 0:
        log.warning(
            "[Core] %s could not be read: this core's layout of the message differs from the parser's "
            "(this is logged once per message type)",
            MSG_NAME.get(msg_type, msg_type),
        )
        return
    log.warning(
        "[Core] %s left %d bytes unread: this core's layout of the message differs from the parser's, "
        "so fields after the mismatch are wrong (this is logged once per message type)",
        MSG_NAME.get(msg_type, msg_type),
        unread,
    )


# Decode one ocgcore message, using its MSG_* type byte to select the corresponding wire layout.
# Each branch below reads the fields defined for that message type.
def read_message(r: Reader):
    t = r.u8()
    m: dict = {"type": t}

    if t == MSG["RETRY"]:
        return m
    if t == MSG["HINT"]:
        m["hint_type"] = r.u8()
        m["player"] = r.u8()
        m["hint"] = r.u64() if r.avail > 4 else r.u32()
        return m
    if t == MSG["WIN"]:
        m["player"], m["reason"] = r.u8(), r.u8()
        return m
    if t == MSG["SELECT_BATTLECMD"]:
        return _read_with_effect_layout(r, m, _read_battlecmd)
    if t == MSG["SELECT_IDLECMD"]:
        return _read_with_effect_layout(r, m, _read_idlecmd)
    if t == MSG["SELECT_EFFECTYN"]:
        m["player"], m["code"] = r.u8(), r.u32()
        m.update(_loc(r))
        m["description"] = r.u64()
        return m
    if t == MSG["SELECT_YESNO"]:
        m["player"], m["description"] = r.u8(), r.u64()
        return m
    if t == MSG["SELECT_OPTION"]:
        m["player"] = r.u8()
        m["options"] = _many(r, r.u8(), r.u64)
        return m
    if t == MSG["SELECT_CARD"]:
        m["player"], m["can_cancel"] = r.u8(), r.u8() != 0
        m["min"], m["max"] = r.u32(), r.u32()
        m["selects"] = _many(r, r.u32(), lambda: _card_loc(r))
        return m
    if t == MSG["SELECT_CHAIN"]:
        m["player"], m["spe_count"] = r.u8(), r.u8()
        m["forced"] = r.u8() != 0
        m["hint_timing"], m["hint_timing_other"] = r.u32(), r.u32()

        def chain_sel():
            d = _card_loc(r)
            d["description"] = r.u64()
            d["client_mode"] = r.u8()
            return d

        m["selects"] = _many(r, r.u32(), chain_sel)
        return m
    if t in (MSG["SELECT_PLACE"], MSG["SELECT_DISFIELD"]):
        m["player"], m["count"], m["field_mask"] = r.u8(), r.u8(), r.u32()
        return m
    if t == MSG["SELECT_POSITION"]:
        m["player"], m["code"], m["positions"] = r.u8(), r.u32(), r.u8()
        return m
    if t == MSG["SELECT_TRIBUTE"]:
        m["player"], m["can_cancel"] = r.u8(), r.u8() != 0
        m["min"], m["max"] = r.u32(), r.u32()
        m["selects"] = _many(
            r,
            r.u32(),
            lambda: {
                "code": r.u32(),
                "controller": r.u8(),
                "location": r.u8(),
                "sequence": r.u32(),
                "release_param": r.u8(),
            },
        )
        return m
    if t in (MSG["SORT_CHAIN"], MSG["SORT_CARD"]):
        m["player"] = r.u8()
        m["cards"] = _many(
            r,
            r.u32(),
            lambda: {
                "code": r.u32(),
                "controller": r.u8(),
                "location": r.u32(),
                "sequence": r.u32(),
            },
        )
        return m
    if t == MSG["SELECT_COUNTER"]:
        m["player"], m["counter_type"], m["count"] = r.u8(), r.u16(), r.u16()
        m["cards"] = _many(
            r,
            r.u32(),
            lambda: {
                "code": r.u32(),
                "controller": r.u8(),
                "location": r.u8(),
                "sequence": r.u8(),
                "count": r.u16(),
            },
        )
        return m
    if t == MSG["SELECT_SUM"]:
        m["player"], m["select_max"] = r.u8(), r.u8()
        m["amount"], m["min"], m["max"] = r.u32(), r.u32(), r.u32()

        def sum_sel():
            d = _card_loc(r)
            d["amount"] = r.u32()
            return d

        m["selects_must"] = _many(r, r.u32(), sum_sel)
        m["selects"] = _many(r, r.u32(), sum_sel)
        return m
    if t == MSG["SELECT_UNSELECT_CARD"]:
        m["player"] = r.u8()
        m["can_finish"], m["can_cancel"] = r.u8() != 0, r.u8() != 0
        m["min"], m["max"] = r.u32(), r.u32()
        m["select_cards"] = _many(r, r.u32(), lambda: _card_loc(r))
        m["unselect_cards"] = _many(r, r.u32(), lambda: _card_loc(r))
        return m
    if t in (MSG["CONFIRM_DECKTOP"], MSG["CONFIRM_CARDS"], MSG["CONFIRM_EXTRATOP"]):
        m["player"] = r.u8()
        m["cards"] = _many(r, r.u32(), lambda: _plain_card(r))
        return m
    if t == MSG["SHUFFLE_DECK"]:
        m["player"] = r.u8()
        return m
    if t in (MSG["SHUFFLE_HAND"], MSG["SHUFFLE_EXTRA"]):
        m["player"] = r.u8()
        m["cards"] = _many(r, r.u32(), r.u32)
        return m
    if t in (MSG["REFRESH_DECK"], MSG["REVERSE_DECK"]):
        return m
    if t == MSG["SWAP_GRAVE_DECK"]:
        m["player"] = r.u8()
        size = r.u32()
        m["deck_size"] = size
        data = r.raw(r.u32())
        m["returned_to_extra"] = [
            i
            for i in range(size)
            if i // 8 < len(data) and data[i // 8] & (1 << (i % 8))
        ]  # a shorter mask than the deck's size is not an error
        return m
    if t == MSG["SHUFFLE_SET_CARD"]:
        m["location"] = r.u8()
        m["cards"] = _many(r, r.u8(), lambda: {"from": _loc(r), "to": _loc(r)})
        return m
    if t == MSG["DECK_TOP"]:
        m["player"], m["count"] = r.u8(), r.u32()
        m["code"], m["position"] = r.u32(), r.u32()
        return m
    if t == MSG["NEW_TURN"]:
        m["player"] = r.u8()
        return m
    if t == MSG["NEW_PHASE"]:
        m["phase"] = r.u16()
        return m
    if t == MSG["MOVE"]:
        m["card"] = r.u32()
        m["from"], m["to"] = _loc(r), _loc(r)
        m["reason"] = r.u32() if r.avail >= 4 else 0
        return m
    if t == MSG["POS_CHANGE"]:
        m["code"], m["controller"], m["location"] = r.u32(), r.u8(), r.u8()
        m["sequence"], m["prev_position"], m["position"] = (r.u8(), r.u8(), r.u8())
        return m
    if t in (MSG["SET"], MSG["SUMMONING"], MSG["SPSUMMONING"], MSG["FLIPSUMMONING"]):
        m["code"] = r.u32()
        m.update(_loc(r))
        return m
    if t == MSG["SWAP"]:
        m["card1"], m["card2"] = _card_loc(r), _card_loc(r)
        return m
    if t == MSG["FIELD_DISABLED"]:
        m["field_mask"] = r.u32()
        return m
    if t in (
        MSG["SUMMONED"],
        MSG["SPSUMMONED"],
        MSG["FLIPSUMMONED"],
        MSG["CHAIN_END"],
        MSG["ATTACK_DISABLED"],
        MSG["DAMAGE_STEP_START"],
        MSG["DAMAGE_STEP_END"],
        MSG["BE_CHAIN_TARGET"],
        MSG["CREATE_RELATION"],
        MSG["RELEASE_RELATION"],
        MSG["CUSTOM_MSG"],
    ):
        return m
    if t == MSG["CHAINING"]:
        m["code"] = r.u32()
        m.update(_loc(r))
        m["triggering_controller"], m["triggering_location"] = r.u8(), r.u8()
        m["triggering_sequence"] = r.u32()
        m["description"], m["chain_size"] = r.u64(), r.u32()
        return m
    if t in (
        MSG["CHAINED"],
        MSG["CHAIN_SOLVING"],
        MSG["CHAIN_SOLVED"],
        MSG["CHAIN_NEGATED"],
        MSG["CHAIN_DISABLED"],
    ):
        m["chain_size"] = r.u8()
        return m
    if t in (MSG["CARD_SELECTED"], MSG["BECOME_TARGET"], MSG["REMOVE_CARDS"]):
        m["cards"] = _many(r, r.u32(), lambda: _loc(r))
        return m
    if t == MSG["RANDOM_SELECTED"]:
        m["player"] = r.u8()
        m["cards"] = _many(r, r.u32(), lambda: _loc(r))
        return m
    if t == MSG["DRAW"]:
        m["player"] = r.u8()
        m["drawn"] = _many(r, r.u32(), lambda: {"code": r.u32(), "position": r.u32()})
        return m
    if t in (MSG["DAMAGE"], MSG["RECOVER"], MSG["PAY_LPCOST"]):
        m["player"], m["amount"] = r.u8(), r.u32()
        return m
    if t == MSG["LPUPDATE"]:
        m["player"], m["lp"] = r.u8(), r.u32()
        return m
    if t in (MSG["EQUIP"], MSG["CARD_TARGET"], MSG["CANCEL_TARGET"]):
        m["card"], m["target"] = _loc(r), _loc(r)
        return m
    if t in (MSG["ADD_COUNTER"], MSG["REMOVE_COUNTER"]):
        m["counter_type"], m["controller"] = r.u16(), r.u8()
        m["location"], m["sequence"], m["count"] = r.u8(), r.u8(), r.u16()
        return m
    if t == MSG["ATTACK"]:
        m["card"] = _loc(r)
        target = _loc(r)
        m["target"] = None if _loc_empty(target) else target
        return m
    if t == MSG["BATTLE"]:
        for key in ("card", "target"):
            d = _loc(r)
            d["attack"], d["defense"] = r.u32(), r.u32()
            d["destroyed"] = r.u8() != 0
            m[key] = d
        return m
    if t == MSG["MISSED_EFFECT"]:
        m.update(_loc(r))
        m["code"] = r.u32()
        return m
    if t == MSG["TOSS_COIN"]:
        m["player"] = r.u8()
        m["results"] = _many(r, r.u8(), lambda: r.u8() != 0)
        return m
    if t == MSG["TOSS_DICE"]:
        m["player"] = r.u8()
        m["results"] = _many(r, r.u8(), r.u8)
        return m
    if t == MSG["ROCK_PAPER_SCISSORS"]:
        m["player"] = r.u8()
        return m
    if t == MSG["HAND_RES"]:
        v = r.u8()
        m["results"] = (v & 3, (v >> 2) & 3)
        return m
    if t == MSG["ANNOUNCE_RACE"]:
        m["player"], m["count"], m["available"] = r.u8(), r.u8(), r.u64()
        return m
    if t == MSG["ANNOUNCE_ATTRIB"]:
        m["player"], m["count"] = r.u8(), r.u8()
        # The mask of Attributes the player may name: a u32 in the core reads as a u8 (the
        # mask has seven bits, so either holds it). The frame's length says which this core writes.
        m["available"] = r.u32() if r.avail >= 4 else r.u8()
        return m
    if t in (MSG["ANNOUNCE_CARD"], MSG["ANNOUNCE_NUMBER"]):
        m["player"] = r.u8()
        key = "opcodes" if t == MSG["ANNOUNCE_CARD"] else "options"
        m[key] = _many(r, r.u8(), r.u64)
        return m
    if t == MSG["CARD_HINT"]:
        m.update(_loc(r))
        m["card_hint"], m["description"] = r.u8(), r.u64()
        return m
    if t == MSG["TAG_SWAP"]:
        m["player"] = r.u8()
        deck, extra = r.u32(), r.u32()
        m["deck_size"], m["extra_faceup_count"] = deck, r.u32()
        hand = r.u32()
        top = r.u32()
        m["deck_top_card"] = None if top == 0 else top
        m["hand"] = _many(r, hand, lambda: {"code": r.u32(), "position": r.u32()})
        m["extra"] = _many(r, extra, lambda: {"code": r.u32(), "position": r.u32()})
        return m
    if t == MSG["RELOAD_FIELD"]:
        m.update(_read_field(r))
        return m
    if t in (MSG["AI_NAME"], MSG["SHOW_HINT"]):
        key = "name" if t == MSG["AI_NAME"] else "hint"
        m[key] = r.raw(r.u16()).decode("utf-8", "replace")
        return m
    if t == MSG["PLAYER_HINT"]:
        m["player"], m["player_hint"], m["description"] = (r.u8(), r.u8(), r.u64())
        return m
    if t == MSG["MATCH_KILL"]:
        m["card"] = r.u32()
        return m
    return None


# Split an engine output buffer into messages. In strict mode, raise on malformed data; otherwise stop at the first error.
def parse_messages(buf: bytes, strict: bool = True) -> list[dict]:
    out = []
    r = Reader(buf)
    while r.avail > 0:
        length = r.i32()
        if length < 1 or length > r.avail:
            raise ParseError(f"bad frame length {length} ({r.avail} left)")
        body = r.raw(length)
        sub = Reader(body)
        try:
            msg = read_message(sub)
        except ParseError:
            if strict:
                raise
            _warn_layout(
                body[0], -1
            )  # The message could not be decoded; report it once rather than returning a silent placeholder.
            msg = None
        except (IndexError, KeyError, ValueError, struct.error) as exc:
            # A message with an unexpected layout must not cause the entire batch to fail.
            if strict:
                raise ParseError(f"{MSG_NAME.get(body[0], body[0])}: {exc!r}")
            _warn_layout(body[0], -1)
            msg = None
        if msg is None:
            if strict and body[0] not in MSG_NAME:
                raise ParseError(f"unknown message type {body[0]}")
            out.append({"type": body[0], "unparsed": body})
            continue
        if sub.avail:
            if strict:
                raise ParseError(
                    f"{MSG_NAME.get(msg['type'], msg['type'])}: "
                    f"{sub.avail} unread bytes"
                )
            _warn_layout(msg["type"], sub.avail)
        out.append(msg)
    return out


# Interprets a value as a signed 32-bit integer.
def _i32(v):
    return struct.pack("<i", v)


# Build an idle/battle command response: the action occupies the high bits and the card index the
# low bits.
def resp_idle(action: int, index: int = 0) -> bytes:
    return _i32(action | (index << 16))


resp_battle = resp_idle


# Response to a yes/no prompt.
def resp_bool(yes: bool) -> bytes:
    return _i32(1 if yes else 0)


# Response choosing one option by index.
def resp_index(i: int) -> bytes:
    return _i32(i)


# Response selecting several cards by index (count then indices).
def resp_cards(indices) -> bytes:
    if indices is None:
        return _i32(-1)
    return _i32(0) + _i32(len(indices)) + b"".join(_i32(i) for i in indices)


# Response to a select/unselect prompt; None/-1 finishes the selection.
def resp_unselect(index) -> bytes:
    if index is None:
        return _i32(-1)
    return _i32(1) + _i32(index)


# Response to a chain prompt; -1 declines to chain.
def resp_chain(index) -> bytes:
    return _i32(-1 if index is None else index)


# Response choosing field places (controller, location, sequence triples).
def resp_places(places) -> bytes:
    return b"".join(struct.pack("<bbb", p, l, s) for p, l, s in places)


# Response choosing a card position.
def resp_position(position: int) -> bytes:
    return _i32(position)


# Response distributing counters over cards.
def resp_counters(counts) -> bytes:
    return b"".join(struct.pack("<h", c) for c in counts)


# Response ordering cards (chain/card sort prompts); empty keeps the default order.
def resp_sort(order) -> bytes:
    if order is None:
        return struct.pack("<b", -1)
    return struct.pack("<b", len(order)) + bytes(order)


# Response announcing a monster-race mask.
def resp_race(mask: int) -> bytes:
    return struct.pack("<Q", mask)


# Response announcing an attribute mask.
def resp_attrib(mask: int) -> bytes:
    return struct.pack("<I", mask)


# Response announcing a number.
def resp_number(value: int) -> bytes:
    return _i32(value)


# ctypes representation of the engine's card-query request structure.
class OCG_QueryInfo(ctypes.Structure):
    _fields_ = [
        ("flags", ctypes.c_uint32),
        ("con", ctypes.c_uint8),
        ("loc", ctypes.c_uint32),
        ("seq", ctypes.c_uint32),
        ("overlay_seq", ctypes.c_uint32),
    ]


# Declare the argument and return types for the engine's card-query functions.
def bind_queries(dll) -> None:
    if getattr(dll, "_ygo3_query_bound", False):
        return
    for name in ("OCG_DuelQuery", "OCG_DuelQueryLocation"):
        fn = getattr(dll, name)
        fn.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(OCG_QueryInfo),
        ]
        fn.restype = ctypes.c_void_p
    dll.OCG_DuelQueryCount.argtypes = [ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint32]
    dll.OCG_DuelQueryCount.restype = ctypes.c_uint32
    dll._ygo3_query_bound = True


# Decode the engine's card-query result; the fields present depend on the query flags.
def _read_query(r: Reader):
    out = {}
    while r.avail > 0:
        size = r.u16()
        if size == 0:
            return None
        if size < 4:
            break
        flag = r.u32()
        size -= 4
        if flag == 0x80000000:
            break
        body = r.raw(size)
        if (
            flag
            in (
                Q_CODE,
                Q_POSITION,
                Q_ALIAS,
                Q_TYPE,
                Q_LEVEL,
                Q_RANK,
                Q_ATTRIBUTE,
                Q_ATTACK,
                Q_DEFENSE,
                Q_BASE_ATTACK,
                Q_BASE_DEFENSE,
                Q_REASON,
            )
            and size == 4
        ):
            name = {
                Q_CODE: "code",
                Q_POSITION: "position",
                Q_ALIAS: "alias",
                Q_TYPE: "type",
                Q_LEVEL: "level",
                Q_RANK: "rank",
                Q_ATTRIBUTE: "attribute",
                Q_ATTACK: "attack",
                Q_DEFENSE: "defense",
                Q_BASE_ATTACK: "base_attack",
                Q_BASE_DEFENSE: "base_defense",
                Q_REASON: "reason",
            }[flag]
            out[name] = struct.unpack("<I", body)[0]
        elif flag == Q_RACE and size == 8:
            out["race"] = struct.unpack("<Q", body)[0]
    return out


# Query every card in a location, such as a player's Monster Zone.
def query_location(dll, handle, flags: int, controller: int, location: int):
    bind_queries(dll)
    info = OCG_QueryInfo(flags, controller, location, 0, 0)
    length = ctypes.c_uint32(0)
    ptr = dll.OCG_DuelQueryLocation(handle, ctypes.byref(length), ctypes.byref(info))
    if not ptr or not length.value:
        return []
    r = Reader(ctypes.string_at(ptr, length.value))
    r.u32()
    cards = []
    while r.avail > 0:
        cards.append(_read_query(r))
    return cards


MONSTER_STATS = (
    Q_POSITION | Q_LEVEL | Q_ATTACK | Q_DEFENSE | Q_BASE_ATTACK | Q_BASE_DEFENSE
)


# Return both players' fielded monsters, including their stats.
def field_monsters(dll, handle) -> list[dict]:
    out = []
    for controller in (0, 1):
        for seq, card in enumerate(
            query_location(dll, handle, MONSTER_STATS, controller, LOC_MZONE)
        ):
            if not card:
                continue
            out.append({"controller": controller, "sequence": seq, **card})
    return out


PROMPTS = frozenset(
    MSG[n]
    for n in (
        "SELECT_BATTLECMD",
        "SELECT_IDLECMD",
        "SELECT_EFFECTYN",
        "SELECT_YESNO",
        "SELECT_OPTION",
        "SELECT_CARD",
        "SELECT_CHAIN",
        "SELECT_PLACE",
        "SELECT_POSITION",
        "SELECT_TRIBUTE",
        "SORT_CHAIN",
        "SELECT_COUNTER",
        "SELECT_SUM",
        "SELECT_DISFIELD",
        "SORT_CARD",
        "SELECT_UNSELECT_CARD",
        "ROCK_PAPER_SCISSORS",
        "ANNOUNCE_RACE",
        "ANNOUNCE_ATTRIB",
        "ANNOUNCE_CARD",
        "ANNOUNCE_NUMBER",
    )
)


# --- Protocol and server settings -----------------------------------------------
# Network addresses and ports are read from ygo3_launcher_config.json.
HOST = str(config_required("host"))
FRONT_ADDRESS = str(config_required("front_address"))
GATE_PORT = config_required_int("gate_port")
FRONT_PORT = config_required_int("front_port")
DUEL_PORT = config_required_int("duel_port")
HTTP_PORT = config_required_int("http_port")

KEY = b"12345678"
LENGTH_MASK = 0x77777777

MAX_PACKET_SIZE = 1024 * 1024
MAX_NESTING = 16

VERSION = b"\x00\x12" + b"2010.03.23 skelton"

USER_ID = 1001
USERNAME = "Duelist"

REGULATION_ID = 3

EVENT_ID = 1
EVENT_TYPE = int(os.getenv("YGO3_EVENT_TYPE", "1"))
EVENT_STATUS = int(os.getenv("YGO3_EVENT_STATUS", "1"))
EVENT_LAYOUT = os.getenv("YGO3_EVENT_LAYOUT", "items").lower()
EVENT_COUNTRY = "GB"

DUEL_ANNOUNCE = os.getenv("YGO3_DUEL_ANNOUNCE", "both").lower()

AUX_SUCCESS_REPLY = {
    0x17F2: 0x17F3,
    0x17A2: 0x17A3,
    0x178E: 0x178F,
    0x2580: 0x2581,
    0x271A: 0x271B,
    0x2775: 0x2778,
    0x9500: 0x9501,
    0x9514: 0x9515,
    0x11628: 0x11629,
    0x10010: 0x10011,
    0x10101: 0x10104,
    0x9603: 0x9608,
}

DUEL_POINTS = 10000
DUEL_TURN_TIME = 180
# The whole match's time in seconds (15 minutes); when it runs out the duel ends as a draw.
DUEL_TOTAL_TIME = int(os.getenv("YGO3_DUEL_TIME", "900") or 900)
# Seconds the Rock, Paper, Scissors screen shows (engine clock slot 4). Nothing in the client acts when it
# reaches 0, so it is only a display.
Roshambo_TIME = int(os.getenv("YGO3_Roshambo_TIME", "30") or 30)
PREMIUM = int(os.getenv("YGO3_PREMIUM", "1") or 1)
# Duelist Premium (the eagle at the top left). The client parses this text ("%4d-%2d-%2d %2d:%2d:%2d",
# JST) with mktime/localtime (0x485B50/0x485C00); a missing or unparsable value makes localtime return
# NULL and the client crashes (0x485CA1). 2037-12-31 23:59:59 is the last day a 32-bit time_t holds and

PREMIUM_EXPIRE = os.getenv("YGO3_PREMIUM_EXPIRE", "2037-12-31 23:59:59")


def premium_fields(dpoints, got=0):
    """The 0x23F0 {dpauth_result, dpPoints, dpGetPoints, premium, premium_expire} body. Only a reply with
    dpauth_result 0 fills the client's premium_expire (global case 0x4F5349), so every 0x23F0 we send
    carries a valid date."""
    return {
        "dpauth_result": 0,
        "dpPoints": max(0, int(dpoints or 0)),
        "dpGetPoints": int(got),
        "premium": PREMIUM,
        "premium_expire": ExactText(PREMIUM_EXPIRE),
    }


LANG_COUNTRY = {0: "JP", 1: "GB", 2: "DE", 3: "FR", 4: "IT", 5: "ES", 6: "KR", 7: "CN"}

LEGACY = {x.strip() for x in os.getenv("YGO3_LEGACY", "").split(",") if x.strip()}

JST = timezone(timedelta(hours=9))

MAX_FRIENDS = 100
MAIL_TITLE_MAX = 16
# --- Social limits ------------------------------------------------------------------
MAIL_BODY_MAX = 255

# --- Teams ---------------------------------------------------------------
TEAM_NAME_MAX = 16  # characters in a team name
TEAM_LEADER, TEAM_SUBLEADER, TEAM_MEMBER = 2, 1, 0  # the authority values

# --- Trade and rental scenes ---------------------------------------------
TRADE_OFFER_MAX = 500  # most card rows one trade offer may hold (defensive cap)
RENTAL_DAYS = (1, 3, 7, 14)  # the terms the lender's dialog offers
RENTAL_FREE_MAX = 90  # a Free rental holds at most this many cards
RENTAL_DECK_MAIN_MAX = 60  # a Deck rental's main list
RENTAL_DECK_SIDE_MAX = 15  # a Deck rental's extra and side lists

# --- Manner evaluations ---------------------------------------------------
EVALUATION_VALUES = (-10, -5, 0, 5, 10)  # the five buttons of dlg_manner.swf
EVALUATIONS_KEPT = 1000  # unanswered evaluations kept before the oldest go

# --- User events (tournaments) ---------------------------------------------
USER_EVENT_OPEN, USER_EVENT_RUNNING, USER_EVENT_DONE = 12, 13, 14  # list statuses
USER_EVENT_MAX_ENTRY = 512  # 64 blocks of 8 seats
USER_EVENT_MAX_OPEN = 100  # events listed at once ("full" in create_status)
USER_EVENTS_FINISHED_KEPT = 50  # finished events a lobby can still ask about
ROUND_DELAY = float(os.getenv("YGO3_ROUND_DELAY", "20"))  # seconds between rounds

DATA_DIR = Path(__file__).resolve().parent / "data"
DATA_DIR.mkdir(exist_ok=True)
STATE_FILE = DATA_DIR / "ygo3_state.pkl"
CONFIG_FILE = DATA_DIR / "ygo3_launcher_config.json"


def _load_config():
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            pass
    return {}


# Reads the game folder from --game-dir on the command line, if given.
def game_dir_from_args():
    if "--game-dir" in sys.argv:
        index = sys.argv.index("--game-dir")
        if index + 1 < len(sys.argv):
            return sys.argv[index + 1]
    return None


# Finds the game folder from config file if no args/env are provided.
def _default_game_dir():
    config = _load_config()
    return config.get("game_dir")


_raw_game_dir = (
    game_dir_from_args() or os.getenv("YGO3_GAME_DIR") or _default_game_dir()
)
GAME_DIR = Path(_raw_game_dir).expanduser() if _raw_game_dir else None

WEB_ROOT = Path(__file__).resolve().parent / "www"
WEB_ROOT.mkdir(exist_ok=True)

# --- Limits and prices of the account, deck editor and shop ---------------------
MAX_PLAYERS = 4
MAX_DECKS = 10
MAX_DECK_ROWS = 100
MAX_DECK_NAME = 64

PACK_COST = 100
PACK_MAX = 10

DECK_COST = 500
DECK_MAX = 3
DECK_SALE = 20000

PROTECTOR_COST = 200
AVATAR_ITEM_COST = 100

ITEM_SALE = 30000

PROTECTOR_TYPE = 6
AVATAR_ITEM_TYPE = 3

ITEM_DATE = "2010-03-23 00:00:00"
COMMONS = 4

FALLBACK_CARD_ROWS = 4833

# --- Starter and official decks granted to new players ------------------------------
STARTER_REGULATION = 1
STARTER_DECK_ID = 1
STARTER_DECK_NAME = "Starter Deck"

GRANT_STARTER_DECK = True
GRANT_OFFICIAL_DECKS = True

# Official NPC deck order used by the pre-duel deck chooser.
# The starter deck is inserted after the three Jaden decks in deck_list().
OFFICIAL_DECKS = (
    (147, "Jaden"),  # Elemental Heroes on parade!
    (148, "Jaden"),  # New Powers
    (149, "Jaden"),  # Solidarity of the Elemental Heroes
    (121, "Yugi"),  # Attack of the Ancients
    (120, "Yugi"),  # Miracle Magic
    (122, "Yugi"),  # Slifer the Lightning
    (171, "Yusei"),  # Evolving Bonds
    (172, "Yusei"),  # Power of Bonds
    (173, "Yusei"),  # Regained Bonds
)

NEVER_ALLOWED_CARDS = (5280, 5434, 6276)

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
log = logging.getLogger("YGO3Server")


# ctypes mirror: a player's starting LP, hand and draw count.
class OCG_Player(ctypes.Structure):
    _fields_ = [
        ("startingLP", ctypes.c_uint32),
        ("startingDrawCount", ctypes.c_uint32),
        ("drawCountPerTurn", ctypes.c_uint32),
    ]


# ctypes mirror: one card's database row as ocgcore wants it.
class OCG_CardData(ctypes.Structure):
    _fields_ = [
        ("code", ctypes.c_uint32),
        ("alias", ctypes.c_uint32),
        ("setcodes", ctypes.POINTER(ctypes.c_uint16)),
        ("type", ctypes.c_uint32),
        ("level", ctypes.c_uint32),
        ("attribute", ctypes.c_uint32),
        ("race", ctypes.c_uint64),
        ("attack", ctypes.c_int32),
        ("defense", ctypes.c_int32),
        ("lscale", ctypes.c_uint32),
        ("rscale", ctypes.c_uint32),
        ("link_marker", ctypes.c_uint32),
    ]


# ctypes mirror: where to place a new card when building a duel.
class OCG_NewCardInfo(ctypes.Structure):
    _fields_ = [
        ("team", ctypes.c_uint8),
        ("duelist", ctypes.c_uint8),
        ("code", ctypes.c_uint32),
        ("con", ctypes.c_uint8),
        ("loc", ctypes.c_uint32),
        ("seq", ctypes.c_uint32),
        ("pos", ctypes.c_uint32),
    ]


OCG_DataReader = ctypes.CFUNCTYPE(
    None, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(OCG_CardData)
)

OCG_DataReaderDone = ctypes.CFUNCTYPE(
    None, ctypes.c_void_p, ctypes.POINTER(OCG_CardData)
)

OCG_ScriptReader = ctypes.CFUNCTYPE(
    ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p
)

OCG_LogHandler = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int)


# ctypes mirror: duel creation options (seed, flags, readers, players).
class OCG_DuelOptions(ctypes.Structure):
    _fields_ = [
        ("seed", ctypes.c_uint64 * 4),
        ("flags", ctypes.c_uint64),
        ("team1", OCG_Player),
        ("team2", OCG_Player),
        ("cardReader", OCG_DataReader),
        ("payload1", ctypes.c_void_p),
        ("scriptReader", OCG_ScriptReader),
        ("payload2", ctypes.c_void_p),
        ("logHandler", OCG_LogHandler),
        ("payload3", ctypes.c_void_p),
        ("cardReaderDone", OCG_DataReaderDone),
        ("payload4", ctypes.c_void_p),
        ("enableUnsafeLibraries", ctypes.c_uint8),
    ]


# Read-only access to the OCG cards.cdb (stats, texts, setcodes) and the YGO3-row -> passcode
# mapping.
class CardDatabase:
    # Opens the database and loads its name index.
    def __init__(self, database_path: Path | str):
        self.path = Path(database_path).resolve()
        if not self.path.is_file():
            raise FileNotFoundError(f"Card database not found: {self.path}")

        self.connection = sqlite3.connect(
            f"file:{self.path.as_posix()}?mode=ro",
            uri=True,
            check_same_thread=False,
        )
        self.connection.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self._ygo3_cid_passcodes = {}

        # The Konami id -> passcode file (card-ids.json, YGOPRODeck's cardinfo
        # format). Without it cards are matched by name and stats, which fails on the client's abbreviated
        # names ("Red-Eyes B. Chick"). The first existing file of these is used.
        here = Path(__file__).resolve().parent
        candidates = [Path(p) for p in (os.getenv("YGO3_CARD_INFO"),) if p] + [
            self.path.parent / "cardinfo.json",
            self.path.parent / "card-ids.json",
            here / "card-ids.json",
            here / "cardinfo.json",
            here.parent / "card-ids.json",
        ]
        mapping_file = next((c for c in candidates if c.is_file()), None)
        if mapping_file is None:
            log.warning(
                "No card-ids.json / cardinfo.json found (looked next to cards.cdb and the server); "
                "cards are matched by name, and some NPC decks may lose cards. Put card-ids.json next to "
                "ygo3_server.py or set YGO3_CARD_INFO."
            )
        else:
            try:

                payload = json.loads(mapping_file.read_text(encoding="utf-8"))
                for entry in payload.get("data", []):
                    passcode = int(entry.get("id", 0))
                    for misc in entry.get("misc_info", []) or []:
                        cid = int(misc.get("konami_id", 0) or 0)
                        if cid and passcode:
                            self._ygo3_cid_passcodes.setdefault(cid, passcode)
                log.info(
                    "Loaded %d authoritative YGO3 CID/passcode mappings from %s",
                    len(self._ygo3_cid_passcodes),
                    mapping_file,
                )
            except Exception:
                log.exception(
                    "Could not load %s; using CDB name/stat matching", mapping_file
                )

        columns = {
            row["name"] for row in self.connection.execute("PRAGMA table_info(datas)")
        }
        required = {
            "id",
            "alias",
            "setcode",
            "type",
            "atk",
            "def",
            "level",
            "race",
            "attribute",
        }
        missing = required - columns

        if missing:
            self.connection.close()
            raise RuntimeError(
                "Unsupported cards.cdb schema. Missing: " + ", ".join(sorted(missing))
            )

        log.info("Loaded card database: %s", self.path)

    # Splits the packed 64-bit setcode column into its 16-bit archetype codes.
    @staticmethod
    def unpack_setcodes(value: int) -> list[int]:
        packed = int(value or 0) & 0xFFFFFFFFFFFFFFFF
        result = []
        for index in range(4):
            item = (packed >> (index * 16)) & 0xFFFF
            if item:
                result.append(item)
        return result

    # Returns the database row for a passcode, or None.
    def get_card(self, code: int):
        with self.lock:
            return self.connection.execute(
                "SELECT id, alias, setcode, type, atk, def, level, race, attribute FROM datas WHERE id = ?",
                (int(code),),
            ).fetchone()

    def card_string(self, code: int, index: int) -> str:
        """The card's own string `index` (0-15: the `n` of EDOPro's code << 20 | n, in str1..str16), or ''."""
        if not 0 <= int(index) < 16:
            return ""
        with self.lock:
            row = self.connection.execute(
                f"SELECT str{int(index) + 1} FROM texts WHERE id = ?", (int(code),)
            ).fetchone()
        return str(row[0] or "") if row else ""

    # Lower-cases and strips punctuation so names compare loosely.
    @staticmethod
    def _normalise_card_name(name: str) -> str:
        return re.sub(r"[^a-z0-9]", "", str(name or "").casefold())

    # Finds rows whose name matches a YGO3 name shortened with '...'.
    def _abbreviated_name_rows(self, ygo3_name: str):
        tokens = ygo3_name.split()
        if not any(token.endswith(".") for token in tokens):
            return []

        def token_matches(ygo3_token, cdb_token):
            wanted = self._normalise_card_name(ygo3_token)
            have = self._normalise_card_name(cdb_token)
            if ygo3_token.endswith("."):
                return bool(wanted) and have.startswith(wanted)
            return wanted == have

        with self.lock:
            candidates = self.connection.execute(
                "SELECT d.id, d.alias, d.atk, d.def, d.level, d.attribute, d.race, t.name FROM texts t JOIN datas d ON d.id=t.id"
            ).fetchall()

        matches = []
        for row in candidates:
            parts = str(row["name"] or "").split()
            if len(parts) == len(tokens) and all(
                token_matches(a, b) for a, b in zip(tokens, parts)
            ):
                matches.append(row)

        return matches

    # Maps a YGO3 card (by name/cid) to the OCG passcode, trying exact, normalised and abbreviated
    # names.
    def resolve_ygo3_card(self, card) -> int:
        cid = int(getattr(card, "cid", 0) or 0)
        mapped = self._ygo3_cid_passcodes.get(cid)
        if mapped:
            if self.get_card(mapped) is not None:
                return mapped
            # A card this cards.cdb does not have (client-only cards): fall back to name matching below.
            log.warning(
                "YGO3 CID %s maps to passcode %s, which cards.cdb does not have",
                cid,
                mapped,
            )

        name = self._normalise_card_name(getattr(card, "name", ""))
        if not name:
            raise DuelDeckError(
                f"YGO3 CID {getattr(card, 'cid', '?')} has no name for passcode lookup"
            )

        with self.lock:
            rows = self.connection.execute(
                "SELECT d.id, d.alias, d.atk, d.def, d.level, d.attribute, d.race, t.name FROM texts t JOIN datas d ON d.id=t.id WHERE lower(t.name)=lower(?)",
                (str(card.name),),
            ).fetchall()
            if not rows:
                rows = [
                    r
                    for r in self.connection.execute(
                        "SELECT d.id, d.alias, d.atk, d.def, d.level, d.attribute, d.race, t.name FROM texts t JOIN datas d ON d.id=t.id"
                    )
                    if self._normalise_card_name(r["name"]) == name
                ]

        if not rows:
            rows = self._abbreviated_name_rows(str(card.name))

        if not rows:
            raise DuelDeckError(
                f"No cards.cdb passcode found for YGO3 CID {card.cid} ({card.name!r})"
            )

        def score(row):
            level = int(row["level"] or 0) & 0xFF
            checks = (
                (int(row["atk"] or 0), int(getattr(card, "atk", -999))),
                (int(row["def"] or 0), int(getattr(card, "defense", -999))),
                (level, int(getattr(card, "level", -999))),
                (int(row["attribute"] or 0), int(getattr(card, "attribute", -999))),
                (int(row["race"] or 0), int(getattr(card, "race", -999))),
            )
            return sum(a == b for a, b in checks)

        ranked = sorted(((score(r), int(r["id"])) for r in rows), reverse=True)
        best = ranked[0][0]
        winners = sorted({code for points, code in ranked if points == best})

        if len(winners) > 1:
            aliases = {int(r["id"]): int(r["alias"] or 0) for r in rows}
            canonical = [c for c in winners if aliases.get(c, 0) not in winners]
            if len(canonical) == 1:
                winners = canonical
            elif canonical and best >= 2:
                log.warning(
                    "YGO3 CID %s (%r) matches several identical CDB entries %s; using %d",
                    card.cid,
                    card.name,
                    canonical,
                    canonical[0],
                )
                winners = canonical[:1]

        if len(winners) != 1 or best < 2:
            raise DuelDeckError(
                f"Ambiguous passcode for YGO3 CID {card.cid} ({card.name!r}); candidates={winners}, matched_stats={best}/5."
            )
        return winners[0]

    # Closes the SQLite connection.
    def close(self):
        with self.lock:
            self.connection.close()


# One live ocgcore duel: create cards, process, read messages, answer prompts.
class NativeDuel:
    # Wraps the engine handle and its DLL.
    def __init__(
        self,
        engine: "DuelEngine",
        handle,
        options: OCG_DuelOptions,
        callbacks: tuple,
        card_arrays: dict,
    ):
        self.engine = engine
        self.handle = handle
        self.options = options
        self.callbacks = callbacks
        self.card_arrays = card_arrays
        self.destroyed = False

    # Adds a card to the duel (deck/extra at setup time).
    def new_card(
        self,
        team: int,
        duelist: int,
        code: int,
        con: int,
        location: int,
        sequence: int = 0,
        position: int = 0,
    ):
        self._check_alive()
        info = OCG_NewCardInfo(team, duelist, code, con, location, sequence, position)
        self.engine.dll.OCG_DuelNewCard(self.handle, ctypes.byref(info))

    # Starts the duel (shuffles, draws the opening hands).
    def start(self):
        self._check_alive()
        self.engine.dll.OCG_StartDuel(self.handle)

    # Runs the engine one step; returns its status (END/AWAITING/CONTINUE).
    def process(self) -> int:
        self._check_alive()
        return int(self.engine.dll.OCG_DuelProcess(self.handle))

    # Fetches the raw output the last step produced.
    def get_message(self) -> bytes:
        self._check_alive()
        length = ctypes.c_uint32(0)
        pointer = self.engine.dll.OCG_DuelGetMessage(self.handle, ctypes.byref(length))
        if not pointer or length.value == 0:
            return b""
        return ctypes.string_at(pointer, length.value)

    # Hands the engine the answer to its pending prompt.
    def set_response(self, response: bytes):
        self._check_alive()
        if not isinstance(response, bytes):
            raise TypeError("response must be bytes")
        if not response:
            self.engine.dll.OCG_DuelSetResponse(self.handle, None, 0)
            return
        buffer = ctypes.create_string_buffer(response)
        self.engine.dll.OCG_DuelSetResponse(
            self.handle, ctypes.cast(buffer, ctypes.c_void_p), len(response)
        )

    # Raises if the duel was destroyed.
    def _check_alive(self):
        if self.destroyed or not self.handle:
            raise RuntimeError("This duel has already been destroyed")

    # Steps until the engine wants input or ends (bounded by max_steps); returns (status, bytes).
    def process_until_waiting(self, max_steps: int = 10000) -> tuple[int, bytes]:
        self._check_alive()
        if max_steps < 1:
            raise ValueError("max_steps must be positive")

        batches = []
        for _ in range(max_steps):
            status = self.process()
            payload = self.get_message()
            if payload:
                batches.append(payload)
            if status in (OCG_DUEL_STATUS_END, OCG_DUEL_STATUS_AWAITING):
                return status, b"".join(batches)
            if status != OCG_DUEL_STATUS_CONTINUE:
                raise RuntimeError(f"Unknown OCG_DuelProcess status: {status}")
        raise TimeoutError(f"ocgcore did not yield after {max_steps} steps")

    # Answers the prompt, then steps until the next prompt or the end.
    def respond_and_process(self, response: bytes, max_steps: int = 10000):
        self.set_response(response)
        return self.process_until_waiting(max_steps=max_steps)

    # Frees the engine's duel; safe to call twice.
    def destroy(self):
        if self.destroyed:
            return
        if self.handle:
            self.engine.dll.OCG_DestroyDuel(self.handle)
        self.handle = None
        self.destroyed = True
        self.card_arrays.clear()

    # Context-manager entry.
    def __enter__(self):
        self._check_alive()
        return self

    # Context-manager exit: destroys the duel.
    def __exit__(self, exc_type, exc_value, traceback):
        self.destroy()


# Loads ocgcore.dll and creates duels, supplying card data and Lua scripts through callbacks.
class DuelEngine:
    # Loads the DLL, opens the card database and binds the API.
    def __init__(
        self,
        dll_path: Path | str = DEFAULT_DLL,
        database_path: Path | str = DEFAULT_DATABASE,
        scripts_path: Path | str = DEFAULT_SCRIPTS,
        script_folders=DEFAULT_SCRIPT_FOLDERS,
        mingw_runtime: Optional[Path | str] = (r"C:\msys64\mingw64\bin"),
    ):
        self.dll_path = Path(dll_path).resolve()
        self.scripts_path = Path(scripts_path).resolve()
        self.script_folders = tuple(script_folders)

        if not self.dll_path.is_file():
            raise FileNotFoundError(f"OCG core DLL not found: {self.dll_path}")

        if not self.scripts_path.is_dir():
            raise FileNotFoundError(
                f"CardScripts folder not found: {self.scripts_path}"
            )

        self._dll_directory = None
        if mingw_runtime:
            runtime_path = Path(mingw_runtime)
            if runtime_path.is_dir() and hasattr(os, "add_dll_directory"):
                self._dll_directory = os.add_dll_directory(str(runtime_path))

        self.dll = ctypes.CDLL(str(self.dll_path))
        self._bind_api()
        self.database = CardDatabase(database_path)
        self._missing_scripts = set()
        self.major, self.minor = self.get_version()
        log.info("Loaded OCG core version %d.%d", self.major, self.minor)

    # Declares ctypes signatures for every ocgcore function used.
    def _bind_api(self):
        dll = self.dll
        dll.OCG_GetVersion.argtypes = [
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
        ]
        dll.OCG_GetVersion.restype = None
        dll.OCG_CreateDuel.argtypes = [
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(OCG_DuelOptions),
        ]
        dll.OCG_CreateDuel.restype = ctypes.c_int
        dll.OCG_DestroyDuel.argtypes = [ctypes.c_void_p]
        dll.OCG_DestroyDuel.restype = None
        dll.OCG_DuelNewCard.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(OCG_NewCardInfo),
        ]
        dll.OCG_DuelNewCard.restype = None
        dll.OCG_StartDuel.argtypes = [ctypes.c_void_p]
        dll.OCG_StartDuel.restype = None
        dll.OCG_DuelProcess.argtypes = [ctypes.c_void_p]
        dll.OCG_DuelProcess.restype = ctypes.c_int
        dll.OCG_DuelGetMessage.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        dll.OCG_DuelGetMessage.restype = ctypes.c_void_p
        dll.OCG_DuelSetResponse.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        dll.OCG_DuelSetResponse.restype = None
        dll.OCG_LoadScript.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_uint32,
            ctypes.c_char_p,
        ]
        dll.OCG_LoadScript.restype = ctypes.c_int

    # The core's (major, minor) version.
    def get_version(self) -> tuple[int, int]:
        major = ctypes.c_int()
        minor = ctypes.c_int()
        self.dll.OCG_GetVersion(ctypes.byref(major), ctypes.byref(minor))
        return major.value, minor.value

    # Builds the callback ocgcore uses to fetch card data by code.
    def _make_card_reader(self, arrays: dict):
        def read_card(payload, code, output):
            try:
                row = self.database.get_card(code)
                if row is None:
                    log.warning("Card ID %d is missing from cards.cdb", code)
                    return
                card = output.contents
                card.code = int(row["id"])
                card.alias = int(row["alias"] or 0)

                raw_level = int(row["level"] or 0)
                raw_defense = int(row["def"] or 0)

                card.type = int(row["type"] or 0) & 0xFFFFFFFF
                card.level = raw_level & 0xFF
                card.lscale = (raw_level >> 24) & 0xFF
                card.rscale = (raw_level >> 16) & 0xFF
                card.attribute = int(row["attribute"] or 0) & 0xFFFFFFFF
                card.race = int(row["race"] or 0) & 0xFFFFFFFFFFFFFFFF
                card.attack = int(row["atk"] or 0)

                if card.type & TYPE_LINK:
                    card.link_marker = raw_defense & 0xFFFFFFFF
                    card.defense = 0
                else:
                    card.link_marker = 0
                    card.defense = raw_defense

                setcodes = CardDatabase.unpack_setcodes(row["setcode"])
                array = (ctypes.c_uint16 * (len(setcodes) + 1))(*setcodes, 0)
                card.setcodes = ctypes.cast(array, ctypes.POINTER(ctypes.c_uint16))
                arrays[ctypes.addressof(card)] = array
            except Exception:
                log.exception("Card reader callback failed for ID %s", code)

        return OCG_DataReader(read_card)

    # Builds the callback ocgcore calls to release card data.
    @staticmethod
    def _make_card_reader_done(arrays: dict):
        def card_reader_done(payload, card_pointer):
            try:
                address = ctypes.addressof(card_pointer.contents)
                arrays.pop(address, None)
            except Exception:
                log.exception("Card reader cleanup callback failed")

        return OCG_DataReaderDone(card_reader_done)

    # Locates a Lua script in the configured script folders.
    def _find_script(self, script_name: str) -> Optional[Path]:
        if not script_name or Path(script_name).name != script_name:
            return None
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.lua", script_name):
            return None

        root_file = self.scripts_path / script_name
        if root_file.is_file():
            return root_file

        for folder in self.script_folders:
            candidate = self.scripts_path / folder / script_name
            if candidate.is_file():
                return candidate
        return None

    # True when "c<passcode>.lua" belongs to a Normal Monster (they have no script).
    def _is_normal_monster(self, script_name: str) -> bool:
        match = re.fullmatch(r"c(\d+)\.lua", script_name)
        if not match:
            return False
        try:
            row = self.database.get_card(int(match.group(1)))
        except Exception:
            return False
        return row is not None and bool(int(row["type"]) & TYPE_NORMAL)

    # Builds the callback ocgcore uses to load Lua scripts.
    def _make_script_reader(self):
        def read_script(payload, duel_handle, name):
            try:
                if not name:
                    return 0
                script_name = name.decode("utf-8", errors="strict")
                script_path = self._find_script(script_name)

                if script_path is None:
                    if (
                        script_name != "c0.lua"
                        and script_name not in self._missing_scripts
                    ):
                        self._missing_scripts.add(script_name)
                        # Normal Monsters have no script, so ocgcore asking for one is expected.
                        if not self._is_normal_monster(script_name):
                            log.warning("Lua script not found: %s", script_name)
                    return 0

                script_bytes = script_path.read_bytes()
                name_bytes = script_name.encode("utf-8")
                result = self.dll.OCG_LoadScript(
                    duel_handle, script_bytes, len(script_bytes), name_bytes
                )
                if result == 0:
                    log.warning("OCG_LoadScript returned 0 for %s", script_name)
                return int(result)
            except Exception:
                log.exception("Script reader callback failed")
                return 0

        return OCG_ScriptReader(read_script)

    # Builds the callback receiving the engine's log lines.
    @staticmethod
    def _make_log_handler():
        def handle_log(payload, message, message_type):
            try:
                text = message.decode("utf-8", errors="replace") if message else ""
                log.info("[OCG:%d] %s", message_type, text)
            except Exception:
                log.exception("OCG log callback failed")

        return OCG_LogHandler(handle_log)

    # Creates a duel (random 256-bit seed, 8000 LP by default, 1 draw per turn) and loads the
    # base scripts.
    def create_duel(
        self,
        flags: int = 0,
        starting_lp: int = 8000,
        starting_hand: int = 5,
        draw_per_turn: int = 1,
        enable_unsafe_libraries: bool = False,
        seed: Optional[tuple[int, int, int, int]] = None,
    ) -> NativeDuel:

        if seed is None:
            seed = tuple(secrets.randbits(64) for _ in range(4))

        if len(seed) != 4:
            raise ValueError("seed must contain exactly four integers")

        seed = tuple(int(value) & 0xFFFFFFFFFFFFFFFF for value in seed)
        if not any(seed):
            seed = (1, 2, 3, 4)

        card_arrays = {}
        card_reader = self._make_card_reader(card_arrays)
        card_reader_done = self._make_card_reader_done(card_arrays)
        script_reader = self._make_script_reader()
        log_handler = self._make_log_handler()

        player = OCG_Player(starting_lp, starting_hand, draw_per_turn)
        options = OCG_DuelOptions(
            (ctypes.c_uint64 * 4)(*seed),
            int(flags) & 0xFFFFFFFFFFFFFFFF,
            player,
            player,
            card_reader,
            None,
            script_reader,
            None,
            log_handler,
            None,
            card_reader_done,
            None,
            int(bool(enable_unsafe_libraries)),
        )

        handle = ctypes.c_void_p()
        status = self.dll.OCG_CreateDuel(ctypes.byref(handle), ctypes.byref(options))

        if status != 0 or not handle.value:
            raise RuntimeError(f"OCG_CreateDuel failed with status {status}")

        duel = NativeDuel(
            self,
            handle,
            options,
            (card_reader, card_reader_done, script_reader, log_handler),
            card_arrays,
        )

        try:
            self.load_base_scripts(duel)
        except Exception:
            duel.destroy()
            raise

        return duel

    # Loads the constants/utility scripts every duel needs.
    def load_base_scripts(self, duel: NativeDuel):
        for script_name in ("constant.lua", "utility.lua"):
            script_path = self.scripts_path / script_name
            if not script_path.is_file():
                raise FileNotFoundError(
                    f"Required base Lua script missing: {script_path}"
                )

            script_bytes = script_path.read_bytes()
            result = self.dll.OCG_LoadScript(
                duel.handle,
                script_bytes,
                len(script_bytes),
                script_name.encode("utf-8"),
            )
            if result == 0:
                raise RuntimeError(f"OCG_LoadScript failed for {script_name}")
            log.info("Loaded base Lua script: %s", script_name)

    # Unloads the engine.
    def close(self):
        self.database.close()
        if self._dll_directory is not None:
            self._dll_directory.close()
            self._dll_directory = None


# A deck cannot be used in a duel (unknown row, bad size...).
class DuelDeckError(ValueError):
    pass


# Owns the live duels: converts YGO3 decks to passcodes, creates duels and tracks them by id.
class DuelManager:
    # Binds the engine and the YGO3 card table.
    def __init__(self, engine: DuelEngine, ygo3_cards: dict):
        if not isinstance(engine, DuelEngine):
            raise TypeError("engine must be a DuelEngine")
        if not isinstance(ygo3_cards, dict):
            raise TypeError("ygo3_cards must be a dictionary")

        self.engine = engine
        self.ygo3_cards = ygo3_cards
        self._passcode_by_row = {}
        self.duels = {}
        self.lock = threading.RLock()

    # Turns big-endian u16 YGO3 rows into OCG passcodes.
    def convert_rows(self, raw: bytes, lenient: bool = False) -> list[int]:
        if not isinstance(raw, bytes):
            raise DuelDeckError("Deck section must be bytes")

        if len(raw) % 2:
            raise DuelDeckError("Incomplete 16-bit card row")

        if not raw:
            return []

        rows = struct.unpack(f">{len(raw) // 2}H", raw)
        result = []
        for row in rows:
            card = self.ygo3_cards.get(row)
            if card is None:
                raise DuelDeckError(f"YGO3 card row {row} does not exist")

            card_id = self._passcode_by_row.get(row)
            if card_id is None:
                try:
                    card_id = self.engine.database.resolve_ygo3_card(card)
                except DuelDeckError as exc:
                    if not lenient:
                        raise
                    # An NPC deck plays on without a card this cards.cdb cannot give us.
                    log.warning("[NPC] Leaving a card out of the deck: %s", exc)
                    continue
                self._passcode_by_row[row] = card_id

            if not 0 < card_id <= 0xFFFFFFFF:
                raise DuelDeckError(f"Invalid card ID {card_id} for YGO3 row {row}")

            result.append(card_id)

        return result

    # Splits a deck (bytes, dict or object) into main/extra/side YGO3 row lists.
    def extract_deck_rows(self, deck):
        if isinstance(deck, (bytes, bytearray)):
            sections = {
                "main": bytes(deck),
                "extra": b"",
                "side": b"",
            }
        elif isinstance(deck, dict):
            sections = {
                "main": deck.get("main", b""),
                "extra": deck.get("extra", b""),
                "side": deck.get("side", b""),
            }
        else:
            sections = {
                "main": getattr(deck, "main", b""),
                "extra": getattr(deck, "extra", b""),
                "side": getattr(deck, "side", b""),
            }

        result = {}
        for name, raw in sections.items():
            if not isinstance(raw, (bytes, bytearray)):
                raise DuelDeckError(f"{name} Deck section must be bytes")
            raw = bytes(raw)
            if len(raw) % 2:
                raise DuelDeckError(f"Incomplete 16-bit card row in {name} Deck")
            result[name] = list(struct.unpack(f">{len(raw) // 2}H", raw))

        return result

    # Converts and validates a deck (main 1-60, extra and side up to 15).
    def convert_deck(self, deck, lenient: bool = False):
        if isinstance(deck, (bytes, bytearray)):
            main_raw = bytes(deck)
            extra_raw = b""
            side_raw = b""
        elif isinstance(deck, dict):
            main_raw = deck.get("main", b"")
            extra_raw = deck.get("extra", b"")
            side_raw = deck.get("side", b"")
        else:
            main_raw = getattr(deck, "main", b"")
            extra_raw = getattr(deck, "extra", b"")
            side_raw = getattr(deck, "side", b"")

        main = self.convert_rows(main_raw, lenient)
        extra = self.convert_rows(extra_raw, lenient)
        side = self.convert_rows(side_raw, lenient)

        if not main:
            raise DuelDeckError("Main Deck is empty")
        if len(main) > 60:
            raise DuelDeckError("Main Deck exceeds 60 cards")
        if len(extra) > 15:
            raise DuelDeckError("Extra Deck exceeds 15 cards")
        if len(side) > 15:
            raise DuelDeckError("Side Deck exceeds 15 cards")

        return {"main": main, "extra": extra, "side": side}

    # Builds a native duel for two players from their decks and registers it under a new id.
    def create_duel(
        self,
        player1_id: int,
        player2_id: int,
        deck1,
        deck2,
        npc_player_id: Optional[int] = None,
        **engine_options,
    ):
        player1_id = int(player1_id)
        player2_id = int(player2_id)

        if player1_id <= 0 or player2_id <= 0:
            raise ValueError("Player IDs must be positive")
        if player1_id == player2_id:
            raise ValueError("A player cannot duel themselves")

        if npc_player_id is not None:
            npc_player_id = int(npc_player_id)
            if npc_player_id not in (player1_id, player2_id):
                raise ValueError("NPC player ID must match one of the duel players")

        original_deck1 = deck1
        original_deck2 = deck2
        original_rows1 = self.extract_deck_rows(deck1)
        original_rows2 = self.extract_deck_rows(deck2)
        converted1 = self.convert_deck(deck1)
        converted2 = self.convert_deck(deck2, lenient=npc_player_id is not None)

        with self.lock:
            duel_id = secrets.token_hex(8)
            while duel_id in self.duels:
                duel_id = secrets.token_hex(8)

            native = self.engine.create_duel(**engine_options)

            LOCATION_DECK = 0x01
            LOCATION_EXTRA = 0x40
            POS_FACEDOWN_DEFENSE = 0x08

            try:
                for team, converted in ((0, converted1), (1, converted2)):
                    # Every duel gets its own order: the deck goes into the engine
                    # shuffled here, so the opening hand never depends on whether the
                    # engine shuffled (the rows are matched back by passcode later).
                    shuffled_main = list(converted["main"])
                    secrets.SystemRandom().shuffle(shuffled_main)
                    for sequence, code in enumerate(shuffled_main):
                        native.new_card(
                            team=team,
                            duelist=0,
                            code=code,
                            con=team,
                            location=LOCATION_DECK,
                            sequence=sequence,
                            position=POS_FACEDOWN_DEFENSE,
                        )
                    for sequence, code in enumerate(converted["extra"]):
                        native.new_card(
                            team=team,
                            duelist=0,
                            code=code,
                            con=team,
                            location=LOCATION_EXTRA,
                            sequence=sequence,
                            position=POS_FACEDOWN_DEFENSE,
                        )

                native.start()
                status, initial_messages = native.process_until_waiting()

                if status not in (OCG_DUEL_STATUS_AWAITING, OCG_DUEL_STATUS_END):
                    raise RuntimeError(f"Unexpected initial duel status: {status}")

            except Exception:
                native.destroy()
                raise

            npc_seat = None
            if npc_player_id is not None:
                npc_seat = 0 if player1_id == npc_player_id else 1

            self.duels[duel_id] = {
                "duel_id": duel_id,
                "players": (player1_id, player2_id),
                "decks": (converted1, converted2),
                "original_decks": (original_deck1, original_deck2),
                "original_deck_rows": (original_rows1, original_rows2),
                "recording_events": [],
                "native": native,
                "started": True,
                "ocg_status": status,
                "ocg_messages": initial_messages,
                "awaiting_response": (status == OCG_DUEL_STATUS_AWAITING),
                "ended": (status == OCG_DUEL_STATUS_END),
                "npc_player_id": npc_player_id,
                "npc_seat": npc_seat,
                "npc_controlled": (npc_player_id is not None),
                "initial_processed": True,
                "engine_options": dict(engine_options),
            }

        log.info(
            "Created native duel %s for players %d and %d; NPC=%s seat=%s",
            duel_id,
            player1_id,
            player2_id,
            npc_player_id,
            npc_seat,
        )
        return duel_id

    # Steps a registered duel until it needs an answer.
    def process_duel(self, duel_id, max_steps: int = 10000):
        with self.lock:
            duel = self.duels.get(duel_id)
            if duel is None:
                raise KeyError(f"Unknown duel: {duel_id}")
            native = duel["native"]

        status, messages = native.process_until_waiting(max_steps=max_steps)
        with self.lock:
            duel["ocg_status"] = status
            duel["ocg_messages"] = messages
            duel["awaiting_response"] = status == OCG_DUEL_STATUS_AWAITING
            duel["ended"] = status == OCG_DUEL_STATUS_END

        return status, messages

    # Answers a registered duel's prompt and steps on.
    def respond_duel(self, duel_id, response: bytes, max_steps: int = 10000):
        with self.lock:
            duel = self.duels.get(duel_id)
            if duel is None:
                raise KeyError(f"Unknown duel: {duel_id}")
            if not duel.get("awaiting_response", False):
                raise RuntimeError("Duel is not waiting for a player response")
            native = duel["native"]

        status, messages = native.respond_and_process(response, max_steps=max_steps)
        with self.lock:
            duel["ocg_status"] = status
            duel["ocg_messages"] = messages
            duel["awaiting_response"] = status == OCG_DUEL_STATUS_AWAITING
            duel["ended"] = status == OCG_DUEL_STATUS_END

        return status, messages

    # A registered duel's record, or None.
    def get_duel(self, duel_id):
        with self.lock:
            return self.duels.get(duel_id)

    # (duel_id, duel) the player is assigned to, or None.
    def find_duel_for_player(self, player_id):
        player_id = int(player_id)
        with self.lock:
            for duel_id, duel in self.duels.items():
                if player_id in duel["players"]:
                    return duel_id, duel
        return None

    # Destroys a duel and forgets it.
    def remove_duel(self, duel_id):
        with self.lock:
            duel = self.duels.pop(duel_id, None)

        if duel is None:
            return False

        native = duel.get("native")
        if native is not None:
            native.destroy()

        log.info("Destroyed native duel %s", duel_id)
        return True

    # Destroys every duel.
    def close(self):
        with self.lock:
            duel_ids = list(self.duels)

        for duel_id in duel_ids:
            self.remove_duel(duel_id)

        log.info("Duel manager closed")


# Front-server side of hosted duels: registers challenges and creates duels when accepted.
class FrontMatchmakingRouter:
    # Binds the duel manager and the address clients should use for the duel server.
    def __init__(
        self,
        duel_manager: DuelManager,
        default_duel_host: str,
        default_duel_port: int,
    ):
        if not isinstance(duel_manager, DuelManager):
            raise TypeError("duel_manager must be a DuelManager")

        if not default_duel_host:
            raise ValueError("A duel host address is required")

        port = int(default_duel_port)
        if not 1 <= port <= 65535:
            raise ValueError("Invalid duel port")

        self.duel_manager = duel_manager
        self.default_duel_host = str(default_duel_host)
        self.default_duel_port = port

        self.lock = threading.RLock()
        self.challenges = {}
        self.player_challenges = {}

        log.info(
            "Front matchmaking router initialized: %s:%d",
            self.default_duel_host,
            self.default_duel_port,
        )

    # Drops a player's challenges (they went away).
    def remove_player(self, player_id):
        player_id = int(player_id)

        with self.lock:
            host_id = self.player_challenges.pop(player_id, None)

            if host_id is not None:
                self.challenges.pop(host_id, None)

            self.challenges.pop(player_id, None)

    # Forgets every challenge.
    def close(self):
        with self.lock:
            self.challenges.clear()
            self.player_challenges.clear()

        log.info("Front matchmaking router closed")


# Atomic pickle persistence for the server state.
class ServerStore:

    # Reads a state file; a missing, unreadable or non-dict file logs an error and gives {}.
    @staticmethod
    def read_or_keep(path: Path, what: str) -> dict:
        if not path.is_file():
            return {}

        try:
            with path.open("rb") as f:
                value = pickle.load(f)

            if not isinstance(value, dict):
                log.error("%s NOT LOADED: stored value is not a dictionary", what)
                return {}

            return value

        except Exception as e:
            log.error("%s NOT LOADED: %s", what, e)
            return {}

    # Writes the state to a .tmp file, fsyncs and atomically renames it over the real one.
    @staticmethod
    def write(path: Path, value: dict):
        if not isinstance(value, dict):
            raise TypeError("ServerStore.write expects a dictionary")

        path.parent.mkdir(exist_ok=True, parents=True)

        tmp = path.with_name(path.name + ".tmp")

        try:
            with tmp.open("wb") as f:
                pickle.dump(
                    value,
                    f,
                    protocol=pickle.HIGHEST_PROTOCOL,
                )
                f.flush()
                os.fsync(f.fileno())

            os.replace(tmp, path)

        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass


# A data-file text field as str (the decoder may hand back bytes or None).
def _text_field(value, default="noImage"):
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    value = str(value or "").strip("\x00 ")
    return value or default


# A booster pack on the shop shelf.
@dataclass
class ShopPack:
    id: int
    released: str = ITEM_DATE
    modified: str = ITEM_DATE
    tiers: list = field(default_factory=list)
    pack_type: int = 1
    image: str = "noImage"
    name_id: int = 0
    description_id: int = 0


# A structure deck on the shop shelf.
@dataclass
class ShopDeck:
    released: str = ITEM_DATE
    modified: str = ITEM_DATE
    deck: object = None


# Splits a pack's card rows into tiers: a new tier starts wherever the row numbers stop rising.
def split_tiers(cards):
    tiers = []

    for row in cards:
        if not tiers or row <= tiers[-1][-1]:
            tiers.append([row])
        else:
            tiers[-1].append(row)

    return tiers


# Opens one pack: COMMONS (4) random cards of the first tier plus one from a random higher tier;
# returns CARD rows.
def open_shop_pack(pack):
    if pack is None or not pack.tiers:
        return []

    first = pack.tiers[0]

    if not first:
        return []

    cards = [first[secrets.randbelow(len(first))] for _ in range(COMMONS)]

    higher = [tier for tier in pack.tiers[1:] if tier]

    if not higher:
        higher = [first]

    tier = higher[secrets.randbelow(len(higher))]

    cards.append(tier[secrets.randbelow(len(tier))])

    return cards


# A pack as a shop shelf entry (0x1C22).
# Blister's "Trade Card": the client's exchange pools are its pack files 264-268 (pack_type 4), one per run of the
# first 48 booster packs; a card of a pool costs EXCHANGE_COST of the player's own cards. Shop rental: the client
# lists the cards of its pack file 10000 to pick from; the server sets the offer. Both costs are the project's choices (the original's are unknown).
EXCHANGE_POOLS = range(264, 269)
EXCHANGE_COST = 10
RENTAL_POOL = 10000
RENTAL_CARDS = 5
RENTAL_BP = 100
SHOP_RENTAL_DAYS = (
    7  # was a second RENTAL_DAYS that replaced the lender's tuple of terms
)


def pool_rows(pack):
    """Every card row of a pack file, whatever its rarity tiers."""
    return [row for tier in pack.tiers for row in tier]


def exchange_packs():
    """The exchange pools this game data has (pack files 264-268 with cards)."""
    return [
        p
        for p in (getattr(GAME, "packs", []) or [])
        if int(p.id) in EXCHANGE_POOLS
        and int(getattr(p, "pack_type", 0)) == 4
        and pool_rows(p)
    ]


def rental_pool():
    """The rows of the shop rental pool (pack file 10000); empty when this game data has none."""
    pack = next(
        (p for p in (getattr(GAME, "packs", []) or []) if int(p.id) == RENTAL_POOL),
        None,
    )
    return set(pool_rows(pack)) if pack is not None else set()


# A pool on Blister's Trade Card list (a 0x1C26 item): the client expands item_id, its own pack file, into one card
# per row, each costing item_cost of the player's cards; item_trade 0 leaves the received card tradable.
def exchange_item(pack):
    return MessageRecord(
        fields={
            "item_type": 0,
            "item_id": int(pack.id),
            "item_cost": EXCHANGE_COST,
            "item_trade": 0,
            "sale_id": int(pack.id),
            "modified": pack.modified,
            "rel_time": pack.released,
        }
    )


def shelf_item(pack, item_type=0):
    return MessageRecord(
        fields={
            "item_type": item_type,
            "item_id": int(pack.id),
            "item_cost": PACK_COST,
            "item_max": PACK_MAX,
            "sale_id": int(pack.id),
            "sale": 0,
            "item_trade": 0,
            "modified": pack.modified,
            "rel_time": pack.released,
        }
    )


# A structure deck as a shop shelf entry.
def shelf_deck(deck):
    if deck is None or deck.deck is None:
        raise ValueError("Invalid structure deck")

    deck_id = int(deck.deck.deck_id)

    return MessageRecord(
        fields={
            "item_type": 1,
            "item_id": deck_id,
            "item_cost": DECK_COST,
            "item_max": DECK_MAX,
            "sale_id": DECK_SALE + deck_id,
            "sale": 0,
            "item_trade": 0,
            "modified": deck.modified,
            "rel_time": deck.released,
        }
    )


# A shop shelf entry for any item type (id, price, dates).
def shelf_entry(item_type, id_val, cost):
    item_type = int(item_type)
    id_val = int(id_val)
    cost = int(cost)

    if id_val <= 0:
        raise ValueError("Shop item ID must be positive")

    if cost < 0:
        raise ValueError("Shop item cost cannot be negative")

    return MessageRecord(
        fields={
            "item_type": item_type,
            "item_id": id_val,
            "item_param": id_val,
            "item_cost": cost,
            "item_max": 1,
            "sale_id": ITEM_SALE + id_val,
            "sale": 0,
            "item_trade": 0,
            "modified": ITEM_DATE,
            "rel_time": ITEM_DATE,
        }
    )


TAG_RECORD = 3
TAG_DECK = 6


# A nested wire record: fields, child items and a tag (record 3, deck 6, ...).
@dataclass
class MessageRecord:
    fields: dict = field(default_factory=dict)
    items: list = field(default_factory=list)
    tag: int = TAG_RECORD


# Fields and items of the 0x1839 duel announcement (server address, avatars, rule).
def duel_announce_payload(host, port, duel_id, name, avatar_1=b"", avatar_2=b""):
    fields = {
        "duel_id": duel_id,
        "avatar_1": avatar_1,
        "name": name,
        "avatar_2": avatar_2,
        "card_protector_1": 0,
        "card_protector_2": 0,
        "duel_match_type": 4,
        "match_type": 4,
        "time_total": DUEL_TOTAL_TIME,
        "time_turn": DUEL_TURN_TIME,
        "host": host,
        "port": port,
    }
    return fields, [duel_data_item(host, port)]


# The `duelData` record (host, port, timers, rule) the client reads to join a duel.
def duel_data_item(host, port):
    return MessageRecord(
        fields={
            "name": "duelData",
            "host": host,
            "port": port,
            "time_total": DUEL_TOTAL_TIME,
            "time_turn": DUEL_TURN_TIME,
        },
        items=[
            MessageRecord(
                fields={
                    "name": "rule",
                    "match_type": 1,
                    "time_total": DUEL_TOTAL_TIME,
                    "time_turn": DUEL_TURN_TIME,
                }
            )
        ],
    )


# One saved deck: id, name and main/extra/side rows (big-endian u16).
@dataclass
class Deck:
    deck_id: int = 0
    deck_name: str = ""
    main: bytes = b""
    extra: bytes = b""
    side: bytes = b""

    # The deck as a wire record (tag 6).
    def record(self):
        return MessageRecord(
            fields={
                "deck_id": self.deck_id,
                "deck_name": self.deck_name,
                "discription": "",
                "card_protector": 0,
                "main": self.main,
                "extra": self.extra,
                "side": self.side,
            },
            tag=TAG_DECK,
        )

    # Builds a deck from a client record, clamping names and lengths.
    @classmethod
    def from_record(cls, record):
        fields = record.get("fields", {})

        def get_bytes(name):
            value = fields.get(name, b"")
            if not isinstance(value, bytes):
                return b""
            return value[: MAX_DECK_ROWS * 2]

        name = fields.get("deck_name", "")
        if not isinstance(name, str):
            name = ""

        return cls(
            deck_id=int(fields.get("deck_id", 0)),
            deck_name=name[:MAX_DECK_NAME],
            main=get_bytes("main"),
            extra=get_bytes("extra"),
            side=get_bytes("side"),
        )


# A fresh player character with default stats, empty collections and speech slots.
def make_player(player_id=1, player_name="Duelist", player_index=0):
    player = {
        "pname": player_name,
        "pindex": player_index,
        "player_id": player_id,
        "dlv": 1,
        "title": 0,
        "n_win": 0,
        "n_lose": 0,
        "n_draw": 0,
        "n_duelall": 0,
        "team_level": 0,
        "team_name": "",
        "team_authority": 0,
        "country": "GB",
        "avatar1": b"\x00" * 82,
        "pbin": b"\x00" * 512,
        "comment00": "",
        "comment01": "",
        "decks": [],
        "cards": {},
        "given": {},
        "eval_num": 0,
        "eval_total": 0,
    }
    for i in range(23):
        player[f"speech{i:02d}"] = ""
    return player


def eval_level(player):
    """Manner level 0-4: (average + 10) / 5, 2 (the middle) without ratings."""
    num = int(player.get("eval_num", 0) or 0)
    if num <= 0:
        return 2
    average = int(player.get("eval_total", 0) or 0) / num
    return max(0, min(4, round((average + 10) / 5)))


def player_pbin(player):
    """The owned-items bitmap: exactly 512 bytes (4096 bits), read unchecked.

    Bit 0x4B*8 is set so MainGamen skips the Online 2 takeover step, bits
    0x250-0x253 let Kaiba, Marik, Alexis and Jack duel, and every bought
    protector or avatar item sets its own pbin id's bit.
    """
    bits = bytearray(bytes(player.get("pbin") or b"")[:512].ljust(512, b"\x00"))
    bits[0x4B] |= 0x01
    bits[74] |= 0x0F
    for item_id in player.get("pbin_items", ()):
        if isinstance(item_id, int) and 0 <= item_id < 4096:
            bits[item_id >> 3] |= 1 << (item_id & 7)
    return bytes(bits)


# A player as the client's record (strips server-only keys, adds pbin, team, evaluation).
def make_player_record(player, country=None):
    if "record" in LEGACY:
        original = {
            "pname",
            "pindex",
            "player_id",
            "dlv",
            "title",
            "n_win",
            "n_lose",
            "n_draw",
            "n_duelall",
            "team_level",
            "team_name",
            "team_authority",
            "country",
            "avatar1",
            "pbin",
            "comment00",
            "comment01",
        } | {f"speech{i:02d}" for i in range(23)}
        return {k: v for k, v in player.items() if k in original}
    allowed_fields = {
        "pname",
        "pindex",
        "player_id",
        "dlv",
        "title",
        "n_win",
        "n_lose",
        "n_draw",
        "n_duelall",
        "team_level",
        "team_name",
        "team_authority",
        "country",
        "avatar1",
        "comment00",
        "comment01",
    }
    for i in range(23):
        allowed_fields.add(f"speech{i:02d}")
    record = {key: value for key, value in player.items() if key in allowed_fields}

    if country:
        record["country"] = country

    avatar = player.get("avatar1")
    record["avatar1"] = avatar if isinstance(avatar, bytes) and avatar else b"\x00" * 82
    record["pbin"] = player_pbin(player)
    npcbin = player.get("npcbin")
    record["npcbin"] = (
        bytes(npcbin)[:2048].ljust(2048, b"\x00")
        if isinstance(npcbin, (bytes, bytearray))
        else b"\x00" * 2048
    )

    record["evalnum"] = max(0, int(player.get("eval_num", 0) or 0))
    record["evaltotal"] = max(0, int(player.get("eval_total", 0) or 0))
    record["evallevel"] = eval_level(player)

    team_id = STATE.player_teams.get(player.get("player_id"))
    team = STATE.teams.get(team_id) if team_id else None
    if team is not None:
        record["team_level"] = 1
        record["team_name"] = team.get("name", "")
        record["team_authority"] = team.get("members", {}).get(
            player.get("player_id"), 0
        )
    return record


def friend_list_items(player_id):
    """0x251C items: {friend_id, friend_name, login_flag}."""
    items = []
    for friend_id in sorted(STATE.friends.get(player_id, ())):
        friend = STATE.player(friend_id)
        if friend is not None:
            items.append(
                {
                    "friend_id": friend_id,
                    "friend_name": friend["pname"],
                    "login_flag": 1 if friend_id in STATE.online else 0,
                }
            )
    return items


def ignore_list_items(player_id):
    """0x252A items: {black_id, black_name, login_flag}."""
    items = []
    for black_id in sorted(STATE.ignored.get(player_id, ())):
        black = STATE.player(black_id)
        if black is not None:
            items.append(
                {
                    "black_id": black_id,
                    "black_name": black["pname"],
                    "login_flag": 1 if black_id in STATE.online else 0,
                }
            )
    return items


def notify_friend_presence(player_id):
    """Whenever a player logs in or out, their online friends get their list again."""
    for friend_id in list(STATE.friends.get(player_id, ())):
        if friend_id in STATE.online:
            STATE.online_push(friend_id, 0x251C, items=friend_list_items(friend_id))


# (team_id, team) of a player, or (None, None).
def team_of(player_id):
    team_id = STATE.player_teams.get(player_id)
    team = STATE.teams.get(team_id) if team_id else None
    return (team_id, team) if team is not None else (None, None)


# A stored mail as the client's D-Mail record.
def mail_record(mail):
    sent = mail.get("send_date")
    if not sent:
        stamp = mail.get("timestamp", int(time.time()))
        sent = datetime.fromtimestamp(stamp, JST).strftime("%Y-%m-%d %H:%M:%S")
    return {
        "mail_id": int(mail.get("mail_id", 0)),
        "mail_type": int(mail.get("mail_type", 0)),
        "from_id": int(mail.get("from_id", 0)),
        "from_name": mail.get("from_name", ""),
        "to_id": int(mail.get("to_id", 0)),
        "to_name": mail.get("to_name", ""),
        "title": mail.get("title", ""),
        "body": mail.get("body", ""),
        "send_date": sent,
        "team_id": int(mail.get("team_id", 0)),
        "team_name": mail.get("team_name", ""),
    }


def new_present(kind, **extra):
    """A present for 0x2777: PresentWindow reads these fields (see Shop)."""
    present = {
        "present_id": secrets.randbelow(0x7FFFFFFF) + 1,
        "type": kind,
        "level": 0,
        "form": 0,
        "item_img": "",
        "end_time": "",
        "item": b"",
        "pack_id": 0,
        "name_id": 0,
        "desc": "",
    }
    present.update(extra)
    return present


# A login account: user id, name, Duel Points, premium flag and its player characters.
class Account:
    # Starts with one default player.
    def __init__(self):
        self.user_id = USER_ID
        self.username = USERNAME
        self.duel_points = DUEL_POINTS
        self.premium = PREMIUM
        self.players = [make_player()]

    # The player character with this id, or None.
    def find_player(self, player_id):
        return next(
            (player for player in self.players if player["player_id"] == player_id),
            None,
        )


# All shared server data: accounts, social graph, teams, rentals, events and live sessions.
class ServerState:
    # Empty state; see the field comments below.
    def __init__(self):
        self.accounts = {}
        self.friends = {}
        self.ignored = {}
        self.friend_requests = {}
        self.mailboxes = {}
        self.teams = {}
        self.player_teams = {}
        self.chat_rooms = {}
        self.events = []
        self.online = {}
        self.ratings = {}
        self.duel_records = []

        self.next_mail_id = 1
        self.next_team_id = 1
        self.next_event_id = 100
        self.next_message_id = 1

        # Persistent: card rentals (one dict per rental, see rental_wire)
        # and the user events (tournaments) that are still open.
        self.rentals = []
        self.next_rental_id = 1
        self.user_events = {}

        # Persistent: the host's BOOSTERPASS codes {CODE: {...}}, the mutes {player_id: {"until", "reason"}}
        # and the login news the host set live (None until set; then a list of (title, body)).
        self.bp_codes = {}
        self.mutes = {}
        self.news = None
        # Player reports, the next report number and the banlist the game logs in with (None: login_regulation()),
        # the official events, the Championships.
        self.reports = []
        self.next_report_id = 1
        self.login_regulation = None
        self.official_events = {}
        self.championships = {}

        # Transient (never saved, they die with the connections):
        # pending team invitations {invitee: inviter}, pending trade and
        # rental invitations {kind: {invitee: inviter}}, the trade or rental
        # scene each player sits in {player_id: scene}, the manner
        # evaluations asked for {eval_id: {...}} and the finished events
        # the lobby can still ask about {event_id: event}.
        self.team_invites = {}
        self.scene_invites = {"trade": {}, "rental": {}}
        self.scenes = {}
        self.evaluations = {}
        self.next_eval_id = 1
        self.finished_events = {}

    # The account for a user id, created on first use.
    def get_account(self, user_id):
        if user_id not in self.accounts:
            account = Account()
            account.user_id = user_id
            self.accounts[user_id] = account
        return self.accounts[user_id]

    # Writes the persistent part of the state to disk.
    def save(self):
        state = {
            "accounts": self.accounts,
            "friends": self.friends,
            "ignored": self.ignored,
            "friend_requests": self.friend_requests,
            "mailboxes": self.mailboxes,
            "teams": self.teams,
            "player_teams": self.player_teams,
            "events": self.events,
            "ratings": self.ratings,
            "duel_records": self.duel_records[-500:],
            "next_mail_id": self.next_mail_id,
            "next_team_id": self.next_team_id,
            "next_event_id": self.next_event_id,
            "next_message_id": self.next_message_id,
            "rentals": self.rentals,
            "next_rental_id": self.next_rental_id,
            "bp_codes": self.bp_codes,
            "mutes": self.mutes,
            "news": self.news,
            "reports": self.reports,
            "next_report_id": self.next_report_id,
            "login_regulation": self.login_regulation,
            "official_events": self.official_events,
            "championships": self.championships,
            # Only the open events survive; their runtime part is dropped.
            "user_events": {
                event_id: {k: v for k, v in event.items() if k != "run"}
                for event_id, event in self.user_events.items()
                if event.get("status") == USER_EVENT_OPEN
            },
        }
        ServerStore.write(STATE_FILE, state)

    # Reads the saved state back (open events only; running ones cannot survive a restart).
    def load(self):
        if not STATE_FILE.exists():
            return
        state = ServerStore.read_or_keep(STATE_FILE, "server state")
        if state:
            for key, value in state.items():
                if hasattr(self, key):
                    setattr(self, key, value)
            self.friend_requests = {}
            # A running event cannot come back (its duels and the players'
            # lobbies died with the server): keep the open ones only.
            self.user_events = {
                event_id: event
                for event_id, event in self.user_events.items()
                if event.get("status") == USER_EVENT_OPEN
            }
            log.info("Persistent server state loaded")

    # The player with this id across all accounts, or None.
    def player(self, player_id):
        for account in self.accounts.values():
            player = account.find_player(player_id)
            if player is not None:
                return player
        return None

    # Queues a message to a player's online session (no-op if offline).
    def online_push(self, player_id, request_id, fields=None, items=None):
        """Pushes a message on a player's front connection; False (and a log line) when there is none."""
        session = self.online.get(player_id)
        if session is None:
            try:
                session = self.online.get(int(player_id))
            except (TypeError, ValueError):
                session = None
        if session is None or session.closed:
            log.warning(
                "[Front] Push 0x%04X for player %r dropped: %s (online: %s)",
                request_id,
                player_id,
                "no front session" if session is None else "front session closed",
                sorted(self.online),
            )
            return False
        try:
            asyncio.create_task(session.send_message(request_id, fields, items))
        except RuntimeError:
            return False
        return True


STATE = ServerState()
STATE.load()


# ===========================================================================
# Teams (the community agent's modes 5-12, Team window 0x4BBEC0)
#
# A team is {"name", "created", "members": {player_id: authority}}, kept in
# STATE.teams; STATE.player_teams maps each member back to the team id.
# Authority: 2 leader, 1 subleader, 0 member (dicts keep the join order).
# ===========================================================================


def valid_team_name(name):
    """A team name is 1-16 printable characters without spaces at the edges."""
    return (
        isinstance(name, str)
        and name == name.strip()
        and 1 <= len(name) <= TEAM_NAME_MAX
        and all(ch.isprintable() for ch in name)
    )


def team_name_taken(name):
    """Names are unique regardless of case ("millennium" == "Millennium")."""
    wanted = name.casefold()
    return any(t.get("name", "").casefold() == wanted for t in STATE.teams.values())


def team_push(team, request_id, fields=None, items=None, skip=()):
    """Pushes one message to every online member of the team except `skip`."""
    for member_id in list(team["members"]):
        if member_id not in skip:
            STATE.online_push(member_id, request_id, fields, items)


def team_drop_member(player_id):
    """Takes a player out of their team.

    A leader who goes hands the leadership to the first subleader (else the
    longest-standing member); a team left without members is deleted.
    """
    team_id = STATE.player_teams.pop(player_id, None)
    team = STATE.teams.get(team_id)
    if team is None:
        return
    was_leader = team["members"].pop(player_id, None) == TEAM_LEADER
    if not team["members"]:
        del STATE.teams[team_id]
    elif was_leader:
        successor = next(
            (pid for pid, auth in team["members"].items() if auth == TEAM_SUBLEADER),
            next(iter(team["members"])),
        )
        team["members"][successor] = TEAM_LEADER
    STATE.save()


def team_disband(team_id):
    """Deletes a team and releases every member (the leader's Disband)."""
    team = STATE.teams.pop(team_id, None)
    if team is None:
        return
    for member_id in team["members"]:
        STATE.player_teams.pop(member_id, None)
    STATE.save()


# ===========================================================================
# Invitations and scenes (trade and rental)
#
# Both scenes follow one pattern: Player Information invites, the other
# player answers from their bell, a yes opens the scene on both clients.
# The ids differ per kind, so they sit in one table.
# ===========================================================================

SCENE_IDS = {
    "trade": {
        "invite_push": 0x2BC1,
        "invite_ok": 0x2BD7,
        "invite_err": 0x2BD8,
        "cancel_push": 0x2BC5,
        "cancel_ok": 0x2BDD,
        "answer_push": 0x2BC3,
        "answer_ok": 0x2BDB,
        "answer_err": 0x2BDC,
        "ready_ok": 0x2BED,
        "ready_err": 0x2BEE,
        "start_push": 0x2BD6,
        "leave_ok": 0x2BE9,
        "leave_push": 0x2BCD,
    },
    "rental": {
        "invite_push": 0x2C25,
        "invite_ok": 0x2D50,
        "invite_err": 0x2D51,
        "cancel_push": 0x2C29,
        "cancel_ok": 0x2D56,
        "answer_push": 0x2C27,
        "answer_ok": 0x2D54,
        "answer_err": 0x2D55,
        "ready_ok": 0x2D68,
        "ready_err": 0x2D69,
        "start_push": 0x2C3F,
        "leave_ok": 0x2D6A,
        "leave_push": 0x2C37,
    },
}


def drop_invites(player_id):
    """Forgets every invitation the player made or was sent (they left).

    Invitations they made also vanish from the invited players' bells.
    """
    for invitee, inviter in list(STATE.team_invites.items()):
        if player_id in (invitee, inviter):
            del STATE.team_invites[invitee]
            if inviter == player_id:
                STATE.online_push(invitee, 0x2B03)
    for kind, invites in STATE.scene_invites.items():
        for invitee, inviter in list(invites.items()):
            if player_id in (invitee, inviter):
                del invites[invitee]
                if inviter == player_id:
                    STATE.online_push(invitee, SCENE_IDS[kind]["cancel_push"])


def scene_partner(scene, player_id):
    """The other player of a two-player scene."""
    first, second = scene["players"]
    return second if player_id == first else first


def scene_end(scene, notify=None):
    """Closes a scene for both players; `notify` (a player) is told it ended."""
    for player_id in scene["players"]:
        if STATE.scenes.get(player_id) is scene:
            del STATE.scenes[player_id]
    if notify is not None:
        STATE.online_push(notify, SCENE_IDS[scene["kind"]]["leave_push"])


def new_scene(kind, inviter, answerer):
    """Opens a scene; by convention the inviter is first (the lender)."""
    scene = {
        "kind": kind,
        "players": (inviter, answerer),
        "ready": set(),
        "started": False,
    }
    if kind == "trade":
        scene.update(offers={inviter: [], answerer: []}, ok=set(), final={})
    else:
        scene.update(type=0, days=1, main=b"", extra=b"", side=b"", confirmed=False)
    STATE.scenes[inviter] = STATE.scenes[answerer] = scene
    return scene


# --- Collections: what a player can offer ----------------------------------


def rows_of(raw):
    """Decodes a list of big-endian u16 CARD_Prop rows (as sent by the client)."""
    raw = bytes(raw or b"")
    count = len(raw) // 2
    return list(struct.unpack(f">{count}H", raw[: count * 2]))


def rental_active(rental):
    """A rental runs until its confirm flags turn 1."""
    return not rental.get("confirm_from")


def lent_counts(player_id):
    """The cards (row -> count) the player has lent out and not got back."""
    lent = Counter()
    for rental in STATE.rentals:
        if rental["from_id"] == player_id and rental_active(rental):
            for part in ("main", "extra", "side"):
                lent.update(rows_of(rental.get(part)))
    return lent


def tradable_counts(player_id):
    """What the player may offer: owned cards less the ones they lent."""
    player = STATE.player(player_id)
    if player is None:
        return Counter()
    return Counter(player_collection(player)) - lent_counts(player_id)


def execute_trade(first_id, first_rows, second_id, second_rows):
    """Moves both offers between the two players' collections.

    The giver's `given` count rises (the collection is starter + `cards`
    less `given`), the taker's `cards` count rises. Returns False, changing
    nothing, when either side no longer owns its offer.
    """
    first_offer, second_offer = Counter(first_rows), Counter(second_rows)
    if first_offer - tradable_counts(first_id) or second_offer - tradable_counts(
        second_id
    ):
        return False
    first, second = STATE.player(first_id), STATE.player(second_id)
    if first is None or second is None:
        return False
    for giver, taker, offer in (
        (first, second, first_offer),
        (second, first, second_offer),
    ):
        given, cards = giver.setdefault("given", {}), taker.setdefault("cards", {})
        for row, count in offer.items():
            given[row] = given.get(row, 0) + count
            cards[row] = cards.get(row, 0) + count
    STATE.save()
    return True


# --- Rental records ----------------------------------------------------------


def rental_wire(rental):
    """A rental as the client's record 0x2D6C / 0x2D6E item."""
    return {
        "from_id": rental["from_id"],
        "from_name": rental["from_name"],
        "from_type": rental.get("from_type", 0),
        "to_id": rental["to_id"],
        "to_name": rental["to_name"],
        "rent_end": rental["rent_end"],
        "deck_type": rental["deck_type"],
        "confirm_from": rental["confirm_from"],
        "confirm_to": rental["confirm_to"],
        "main": rental["main"],
        "extra": rental["extra"],
        "side": rental["side"],
    }


def active_rentals(player_id):
    """The rentals not over in which the player lends or borrows."""
    return [
        r
        for r in STATE.rentals
        if rental_active(r) and player_id in (r["from_id"], r["to_id"])
    ]


def push_rentals(player_id):
    """Pushes the player's running rentals (0x2D6C) to their client."""
    STATE.online_push(
        player_id, 0x2D6C, items=[rental_wire(r) for r in active_rentals(player_id)]
    )


def create_rental(lender_id, borrower_id, scene):
    """Starts a rental from a confirmed scene; None if the lender lacks the cards."""
    lender, borrower = STATE.player(lender_id), STATE.player(borrower_id)
    if lender is None or borrower is None:
        return None
    wanted = Counter()
    for part in ("main", "extra", "side"):
        wanted.update(rows_of(scene[part]))
    if not wanted or wanted - tradable_counts(lender_id):
        return None
    end_ts = int(time.time()) + scene["days"] * 86400
    rental = {
        "rental_id": STATE.next_rental_id,
        "from_id": lender_id,
        "from_name": lender["pname"],
        "from_type": 0,
        "to_id": borrower_id,
        "to_name": borrower["pname"],
        "end_ts": end_ts,
        "rent_end": datetime.fromtimestamp(end_ts, JST).strftime("%Y-%m-%d %H:%M:%S"),
        "deck_type": scene["type"],
        "confirm_from": 0,
        "confirm_to": 0,
        "main": scene["main"],
        "extra": scene["extra"],
        "side": scene["side"],
    }
    STATE.next_rental_id += 1
    STATE.rentals.append(rental)
    STATE.save()
    return rental


def tick_rentals(now=None):
    """Ends the rentals whose term is up and tells both sides.

    An ended rental stays in the history with both confirm flags at 1; the
    lender owns the cards again because the client stops subtracting them.
    Returns how many rentals ended.
    """
    now = int(time.time()) if now is None else int(now)
    ended = [r for r in STATE.rentals if rental_active(r) and r["end_ts"] <= now]
    if not ended:
        return 0
    for rental in ended:
        rental["confirm_from"] = rental["confirm_to"] = 1
    STATE.save()
    # Player 0 is the shop (a rental from the shop has no lender to tell).
    for player_id in ({r["from_id"] for r in ended} | {r["to_id"] for r in ended}) - {
        0
    }:
        push_rentals(player_id)
    return len(ended)


async def rental_ticker():
    """Checks the rental terms once a second (started by main)."""
    while True:
        await asyncio.sleep(1)
        try:
            tick_rentals()
        except Exception:
            log.exception("[Rental] Could not check the rental terms")


async def maintenance_ticker():
    """Refreshes the in-game maintenance countdown when its displayed minute changes."""
    last_minute = None
    while True:
        await asyncio.sleep(1)
        try:
            left = maintenance_in()
            # The client receives `lefttime` in seconds but does not continuously
            # advance the displayed value itself. Re-send the Information list at
            # each minute boundary so players already online see it count down.
            minute = (left + 59) // 60 if left is not None else None
            if minute != last_minute:
                if last_minute is not None or minute is not None:
                    push_information()
                last_minute = minute
        except Exception:
            log.exception("[Maintenance] Could not refresh the countdown")


def return_rental(rental_id, player_id, now=None):
    """The borrower gives a running rental back before its term: it ends now, as at its term (both confirm flags
    at 1) and both sides get their records again. False when it is not theirs or is over.
    """
    now = int(time.time()) if now is None else int(now)
    for rental in STATE.rentals:
        if (
            rental.get("rental_id") != rental_id
            or rental["to_id"] != player_id
            or not rental_active(rental)
        ):
            continue
        old = (
            rental["confirm_from"],
            rental["confirm_to"],
            rental["end_ts"],
            rental["rent_end"],
        )
        rental["confirm_from"] = rental["confirm_to"] = 1
        rental["end_ts"] = min(rental["end_ts"], now)
        rental["rent_end"] = datetime.fromtimestamp(rental["end_ts"], JST).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        try:
            STATE.save()
        except Exception:
            (
                rental["confirm_from"],
                rental["confirm_to"],
                rental["end_ts"],
                rental["rent_end"],
            ) = old
            log.exception(
                "[Rental] Could not save the early return of rental %s", rental_id
            )
            return False
        log.info("[Rental] Rental %s returned early by its borrower", rental_id)
        for who in {rental["from_id"], rental["to_id"]} - {0}:
            push_rentals(who)
        return True
    return False


# ===========================================================================
# Manner evaluations (dlg_manner.swf)
# ===========================================================================


def request_evaluations(first_id, second_id):
    """After a duel between two players each is asked to rate the other.

    Each gets its own evaluation id (0x2CEC); the answer 0x2CED counts once,
    from the rater, for the player that evaluation names.
    """
    for rater, rated in ((first_id, second_id), (second_id, first_id)):
        eval_id = STATE.next_eval_id
        STATE.next_eval_id += 1
        STATE.evaluations[eval_id] = {"rater": rater, "rated": rated}
        STATE.online_push(rater, 0x2CEC, {"eval_id": eval_id})
    while len(STATE.evaluations) > EVALUATIONS_KEPT:
        del STATE.evaluations[next(iter(STATE.evaluations))]


# ===========================================================================
# User events: Satellite Plaza's tournaments (UserEventScene / lobby)
#
# An event is a plain dict (so it pickles): the form's settings, the host,
# the entrants in entry order and a status of 12 open / 13 running. While it
# runs, event["run"] holds the knockout: the survivors in order, each
# player's round wins (they draw the bracket), the round's duels and timers.
# The server pairs survivors in order, an odd one out goes through on a bye
# (which counts as a win), a duel's winner stays in, and a player who leaves
# forfeits. A finished event leaves the list but its lobby can still ask.
# ===========================================================================


def uev_run(event):
    """The runtime part of an event, created on first use."""
    return event.setdefault(
        "run",
        {
            "status": 0,  # the lobby's state: 0 open, 4 waiting, 6 paired, 7 duelling, 8 done
            "round": 0,
            "to_go": 0,  # rounds left including this one (names the round)
            "alive": [],
            "wins": {},
            "duels": {},
            "deadline": 0.0,
            "timer": None,
            "winner": 0,
            "second": 0,
            "last_loser": 0,
        },
    )


def uev_of_player(player_id):
    """The open or running event a player is entered in (forfeited ones don't count)."""
    for event in STATE.user_events.values():
        if player_id in event["entrants"] and player_id not in event.get("left", ()):
            return event
    return None


def uev_hosted_by(player_id):
    """The open or running event a player hosts."""
    return next(
        (e for e in STATE.user_events.values() if e["host_id"] == player_id), None
    )


def uev_lobby_event(event_id):
    """An event the lobby may ask about: live, or finished a moment ago."""
    return STATE.user_events.get(event_id) or STATE.finished_events.get(event_id)


def uev_create_status(player_id, account):
    """0x3400 create_status: bit 4 premium needed, 8 already in an event, 1 full."""
    status = 0
    if not account.premium:
        status |= 4
    if uev_of_player(player_id) is not None or uev_hosted_by(player_id) is not None:
        status |= 8
    if len(STATE.user_events) >= USER_EVENT_MAX_OPEN:
        status |= 1
    return status


def uev_new(host_id, fields):
    """Builds an event from the Create form (0x3390), clamping what the client sent."""

    def number(name, default, low, high):
        return max(low, min(high, as_int(fields.get(name), default)))

    event_id = STATE.next_event_id
    STATE.next_event_id += 1
    event = {
        "event_id": event_id,
        "host_id": host_id,
        "event_name": clip_text(fields.get("event_name", ""), 64) or "Duel Event",
        "comment": clip_text(fields.get("comment", ""), 255),
        "entry_max": number("entry_max", 8, 2, USER_EVENT_MAX_ENTRY),
        "prize_type": number("prize_type", 0, 0, 0xFFFF),
        "level_min": number("level_min", 0, 0, 0xFFFF),
        "level_max": number("level_max", 0, 0, 0xFFFF),
        "eval_level": number("eval_level", 0, 0, 0xFFFF),
        "player_limit": number("player_limit", 0, 0, 0xFFFF),
        "password1": clip_text(fields.get("password1", ""), 32),
        "lang": number("lang", 0, 0, 0xFFFF),
        "match_type": number("match_type", 1, 1, 6),
        "duel_surrender": number("duel_surrender", 1, 0, 1),
        "duel_watch": number("duel_watch", 1, 0, 1),
        "duel_time_turn": number("duel_time_turn", 180, 10, 3600),
        "duel_time_total": number("duel_time_total", DUEL_TOTAL_TIME, 10, 7200),
        "duel_lp_start": number("duel_lp_start", 8000, 100, 99999),
        "regulation_id": number("regulation_id", login_regulation(), 0, 0xFFFF)
        or login_regulation(),
        "join_max": number("join_max", 0, 0, 0xFFFF),
        "status": USER_EVENT_OPEN,
        "entrants": [],
        "left": [],
    }
    STATE.user_events[event_id] = event
    STATE.save()
    return event


def uev_entry_error(event, player_id):
    """Why a player cannot enter an event: 0 they can, else an error code."""
    player = STATE.player(player_id)
    if player is None:
        return 700
    if player_id in event["entrants"] and player_id not in event.get("left", ()):
        return 0  # entering again is accepted (e.g. after a restart)
    if event["status"] != USER_EVENT_OPEN:
        return 701
    if len(event["entrants"]) >= event["entry_max"]:
        return 702
    other = uev_of_player(player_id)
    if other is not None and other is not event:
        return 703
    if (
        event["level_max"]
        and not event["level_min"] <= player["dlv"] <= event["level_max"]
    ):
        return 704
    if event["eval_level"] and not event["eval_level"] >> eval_level(player) & 1:
        return 705
    return 0


def uev_row(event, viewer_id=0):
    """An event as a row of the list 0x177B / the lobby's 0x1780."""
    host = STATE.player(event["host_id"]) or {}
    can_join = uev_entry_error(event, viewer_id) == 0 if viewer_id else True
    return {
        "official": 0,
        "event_id": event["event_id"],
        "event_name": event["event_name"],
        "comment": event["comment"],
        "status": event["status"],
        # Non-zero crosses the row out: the viewer can only close the details.
        "join_flag": 0 if can_join or event["status"] != USER_EVENT_OPEN else 1,
        "password1": event["password1"],
        "prize_type": event["prize_type"],
        "entry_max": event["entry_max"],
        "entry_num": len(event["entrants"]),
        "match_type": event["match_type"],
        "regulation_id": event["regulation_id"],
        "level_min": event["level_min"],
        "level_max": event["level_max"],
        "eval_level": event["eval_level"],
        "lang": event["lang"],
        "player_limit": event["player_limit"],
        "duel_surrender": event["duel_surrender"],
        "duel_watch": event["duel_watch"],
        "duel_time_turn": event["duel_time_turn"],
        "duel_time_total": event["duel_time_total"],
        "duel_lp_start": event["duel_lp_start"],
        "join_max": event["join_max"],
        "player_id": event["host_id"],
        "pname": host.get("pname", ""),
    }


def uev_push(event, request_id, fields=None, items=None, skip=()):
    """Pushes one message to every entrant of the event except `skip`."""
    for player_id in list(event["entrants"]):
        if player_id not in skip:
            STATE.online_push(player_id, request_id, fields, items)


def uev_refresh(event, flags, skip=()):
    """0x32D4: tells the lobbies to ask again (2 entries, 3 bracket, 4 timer, 5 counts, 6 state)."""
    for flag in flags:
        uev_push(event, 0x32D4, {"flag": flag}, skip=skip)


def uev_name(player_id):
    """A player's name, or "" for 0 / an unknown id."""
    player = STATE.player(player_id) if player_id else None
    return player["pname"] if player else ""


def uev_enter(event, player_id):
    """Adds an entrant (or lets a forfeited one back into an open event)."""
    if player_id in event["entrants"]:
        return
    event["entrants"].append(player_id)
    STATE.save()
    uev_push(
        event,
        0x3399,
        {"entry_name": uev_name(player_id), "entry_type": 1},
        skip={player_id},
    )
    uev_refresh(event, (2, 3, 5), skip={player_id})


def uev_leave(event, player_id):
    """An entrant leaves an open event."""
    if player_id not in event["entrants"]:
        return
    event["entrants"].remove(player_id)
    STATE.save()
    uev_push(
        event,
        0x3399,
        {"entry_name": uev_name(player_id), "entry_type": 2},
        skip={player_id},
    )
    uev_refresh(event, (2, 3, 5), skip={player_id})


def uev_cancel(event, skip=()):
    """The host cancels: the others' lobbies close and the event leaves the list."""
    run = event.get("run")
    if run and run.get("timer") is not None:
        run["timer"].cancel()
    uev_push(event, 0x3394, skip=skip)
    STATE.user_events.pop(event["event_id"], None)
    STATE.save()


def uev_round_label(run):
    """The round's name for the lobby: 7 Quarter-Final, 8 Semi-Finals, 9 Final, else the round's number."""
    to_go = run.get("to_go", 0)
    if to_go <= 0:
        return 0
    return 10 - to_go if to_go <= 3 else min(run["round"], 6)


def uev_start(event):
    """The host's Start: everyone is told, then the first round is paired."""
    run = uev_run(event)
    event["status"] = USER_EVENT_RUNNING
    run.update(
        round=0, alive=list(event["entrants"]), wins={p: 0 for p in event["entrants"]}
    )
    STATE.save()
    uev_push(event, 0x3396)
    uev_begin_round(event)


def uev_begin_round(event):
    """Pairs the survivors in order and starts the round's matches."""
    run = uev_run(event)
    alive = run["alive"]
    if len(alive) < 2:
        uev_finish(event)
        return
    run["round"] += 1
    run["to_go"] = (len(alive) - 1).bit_length()  # rounds left, this one included
    run["timer"], run["deadline"], run["status"] = None, 0.0, 6
    run["duels"] = {}
    for index in range(0, len(alive) - 1, 2):
        duel_id = next_ygo3_id("duel")
        run["duels"][duel_id] = {
            "players": (alive[index], alive[index + 1]),
            "winner": None,
            "began": False,
        }
    if len(alive) % 2:
        run["wins"][alive[-1]] = run["wins"].get(alive[-1], 0) + 1  # a bye is a win
    for duel_id, duel in run["duels"].items():
        uev_match_push(event, duel_id, duel)
    banner = {"round": run["round"], "total_round": uev_round_label(run), "status": 1}
    uev_push(event, 0x32D3, banner)
    uev_refresh(event, (6, 5, 2, 3))


def uev_match_push(event, duel_id, duel):
    """0x1978 to each player of a pair: the opponent's record and the event's rule."""
    first, second = duel["players"]
    for me, opponent in ((first, second), (second, first)):
        rival = STATE.player(opponent)
        if rival is None:
            continue
        rule = {
            "name": "duelData",
            "duel_id": duel_id,
            "match_type": event["match_type"],
            "regulation_id": event["regulation_id"],
            "lp_start": event["duel_lp_start"],
            "surrender": event["duel_surrender"],
            "time_turn": event["duel_time_turn"],
            "time_total": event["duel_time_total"],
        }
        versus = dict(make_player_record(rival), name="vsPlayerData")
        STATE.online_push(
            me, 0x1978, items=[MessageRecord(fields=versus), MessageRecord(fields=rule)]
        )


def uev_duel_began(duel_id):
    """A player sat down at a duel's table: the lobbies show "Duel in Progress"."""
    for event in STATE.user_events.values():
        run = event.get("run")
        duel = run["duels"].get(duel_id) if run else None
        if duel is None or duel["began"]:
            continue
        duel["began"] = True
        if run["status"] == 6:
            run["status"] = 7
            uev_refresh(event, (6,))
        return True
    return False


def uev_report_result(player_id, opponent_id, winner_id):
    """The duel server reports a finished duel by its players: finds the event's match."""
    for event in list(STATE.user_events.values()):
        run = event.get("run")
        for duel_id, duel in (run["duels"].items() if run else ()):
            if duel["winner"] is None and {player_id, opponent_id} == set(
                duel["players"]
            ):
                return uev_record_result(event, duel_id, winner_id)
    return False


def uev_record_result(event, duel_id, winner_id):
    """Records a duel's winner; the loser is out, and the round may end."""
    run = uev_run(event)
    duel = run["duels"].get(duel_id)
    if duel is None or duel["winner"] is not None:
        return False
    first, second = duel["players"]
    if winner_id not in (first, second):
        winner_id = first  # a draw: the first seat goes on (a guess)
    loser_id = second if winner_id == first else first
    duel["winner"] = winner_id
    run["wins"][winner_id] = run["wins"].get(winner_id, 0) + 1
    if loser_id in run["alive"]:
        run["alive"].remove(loser_id)
    run["last_loser"] = loser_id
    if all(d["winner"] is not None for d in run["duels"].values()):
        uev_round_over(event)
    else:
        uev_refresh(event, (5, 3))
    return True


def uev_round_over(event):
    """Every duel of the round is over: banner, then wait (or finish)."""
    run = uev_run(event)
    uev_push(
        event,
        0x32D3,
        {"round": run["round"], "total_round": uev_round_label(run), "status": 0},
    )
    if len(run["alive"]) <= 1:
        uev_finish(event)
        return
    run["status"] = 4
    uev_refresh(event, (6, 5, 2, 3))
    if ROUND_DELAY > 0:
        # The winners are still on their result screens: a match push that
        # arrives there is lost, so the lobby waits and counts down.
        run["deadline"] = time.time() + ROUND_DELAY
        uev_push(event, 0x3301, {"timer": int(ROUND_DELAY)})
        run["timer"] = asyncio.get_running_loop().call_later(
            ROUND_DELAY, uev_next_round, event["event_id"]
        )
    else:
        uev_next_round(event["event_id"])


def uev_next_round(event_id):
    """The wait is over: the countdown clears and the next round is paired."""
    event = STATE.user_events.get(event_id)
    if event is None or event["status"] != USER_EVENT_RUNNING:
        return
    run = uev_run(event)
    run["timer"] = None
    if len(run["alive"]) < 2:
        uev_finish(event)
        return
    uev_push(event, 0x3302)
    uev_begin_round(event)


def uev_finish(event):
    """The event is over: winner and runner-up are announced, the event leaves the list."""
    run = uev_run(event)
    if run.get("timer") is not None:
        run["timer"].cancel()
        run["timer"] = None
    winner = run["alive"][0] if run["alive"] else 0
    second = run["last_loser"] if winner else 0
    run.update(status=8, winner=winner, second=second, deadline=0.0)
    event["status"] = USER_EVENT_DONE
    uev_push(
        event,
        0x3307,
        {
            "winner": winner,
            "winner_name": uev_name(winner),
            "second": second,
            "second_name": uev_name(second),
        },
    )
    uev_refresh(event, (6, 5, 2, 3))
    STATE.user_events.pop(event["event_id"], None)
    STATE.finished_events[event["event_id"]] = event
    while len(STATE.finished_events) > USER_EVENTS_FINISHED_KEPT:
        del STATE.finished_events[next(iter(STATE.finished_events))]
    STATE.save()


def uev_player_left(player_id):
    """A player disconnected or left: out of an open event, a forfeit in a running one."""
    event = uev_of_player(player_id)
    if event is None:
        return
    if event["status"] == USER_EVENT_OPEN:
        if player_id == event["host_id"]:
            uev_cancel(event, skip={player_id})
        else:
            uev_leave(event, player_id)
        return
    run = uev_run(event)
    event.setdefault("left", []).append(player_id)
    duel_id = next(
        (
            d_id
            for d_id, d in run["duels"].items()
            if d["winner"] is None and player_id in d["players"]
        ),
        None,
    )
    if duel_id is not None:
        first, second = run["duels"][duel_id]["players"]
        uev_record_result(event, duel_id, second if first == player_id else first)
    elif player_id in run["alive"]:
        run["alive"].remove(player_id)
        run["last_loser"] = player_id
        if len(run["alive"]) <= 1 and run["status"] in (4, 6, 7):
            if all(d["winner"] is not None for d in run["duels"].values()):
                uev_finish(event)


# --- The lobby's views of an event ------------------------------------------


def uev_state_wire(event):
    """0x32FB: the lobby's state, round name and (once over) the podium."""
    run = uev_run(event)
    return {
        "event_id": event["event_id"],
        "status": run["status"],
        "phase": 0,
        "round": run["round"],
        "total_round": uev_round_label(run),
        "winner": run["winner"],
        "winner_name": uev_name(run["winner"]),
        "second": run["second"],
        "second_name": uev_name(run["second"]),
        "tournament_id": 0,
        "championship_id": 0,
        "year": 0,
        "season": 0,
    }


def uev_block_exists(event, block):
    """Blocks 0-0x3F hold 8 seats each, 0x40-0x47 the champions of eight of those, 0x48 theirs."""
    seats = len(event["entrants"])
    if block < 0x40:
        return block * 8 < seats
    if block < 0x48:
        return ((block - 0x40) * 8 + 1) * 8 < seats  # needs the group's second block
    return block == 0x48 and 72 < seats


def uev_map_data(event):
    """0x3309: one flag byte per bracket block (0x49 of them)."""
    return bytes(1 if uev_block_exists(event, b) else 0 for b in range(0x49))


def uev_champion(event, level, index):
    """The player who won block `index` of a level (3 wins per level), else 0."""
    wins = uev_run(event)["wins"]
    return next(
        (
            p
            for p in uev_seats(event, level, index)
            if p and wins.get(p, 0) >= 3 * (level + 1)
        ),
        0,
    )


def uev_seats(event, level, index):
    """The eight seats of a block: entrants (level 0) or lower blocks' champions."""
    if level == 0:
        entrants = event["entrants"]
        return [
            entrants[index * 8 + k] if index * 8 + k < len(entrants) else 0
            for k in range(8)
        ]
    return [uev_champion(event, level - 1, index * 8 + k) for k in range(8)]


def uev_block_item(event, block):
    """0x32FF's item for a bracket block, None if the block doesn't exist."""
    if not uev_block_exists(event, block):
        return None
    level, index = (
        (0, block) if block < 0x40 else (1, block - 0x40) if block < 0x48 else (2, 0)
    )
    wins = uev_run(event)["wins"]
    item = {"block_number": block, "start_level": level}
    for number, player_id in enumerate(uev_seats(event, level, index), 1):
        item[f"player_id{number}"] = player_id
        item[f"win_count{number}"] = (
            max(0, min(3, wins.get(player_id, 0) - 3 * level)) if player_id else 0
        )
    return item


def uev_phase_blocks(event):
    """The blocks the round's unfinished duels play in (0x3305): up to three, -1 for none."""
    run = uev_run(event)
    entrants = event["entrants"]
    blocks = []
    for duel in run["duels"].values():
        if duel["winner"] is not None:
            continue
        first, second = duel["players"]
        level = min(run["wins"].get(first, 0), run["wins"].get(second, 0)) // 3
        base = entrants.index(first) // 8 if first in entrants else 0
        block = base if level == 0 else 0x40 + base // 8 if level == 1 else 0x48
        if block not in blocks:
            blocks.append(block)
    return (blocks + [0xFFFFFFFF] * 3)[:3]


def player_left(player_id):
    """Everything a player's departure ends: invitations, scenes, an event, a match wait.

    Called when their connection drops, when they pick another character
    and when their character is deleted.
    """
    drop_invites(player_id)
    auto_cancel(player_id)
    host_left(player_id)
    scene = STATE.scenes.get(player_id)
    if scene is not None:
        scene_end(scene, notify=scene_partner(scene, player_id))
    uev_player_left(player_id)
    if FRONT_MATCHMAKER is not None:
        FRONT_MATCHMAKER.remove_player(player_id)


# One YGO3 card row: row, cid, name and stats.
@dataclass(frozen=True)
class Card:
    row: int
    cid: int
    atk: int
    defense: int
    level: int
    attribute: int
    race: int
    name: str
    kind: int = 0  # the card table's type (bits 3-7 of its second word)
    art: int = 0  # which artwork of the card


# A built-in deck (starter, structure, NPC): main/extra/side rows.
@dataclass
class PresetDeck:
    deck_id: int
    kind: int
    name_id: int
    main: list = field(default_factory=list)
    extra: list = field(default_factory=list)
    side: list = field(default_factory=list)
    image: str = "noImage"
    released: str = ITEM_DATE
    modified: str = ITEM_DATE

    # Every row of the deck in one list.
    def cards(self):
        return self.main + self.extra + self.side


# A banlist: lists[n] holds the cids limited to n copies (default 3); some cards are never allowed.
@dataclass
class Regulation:
    regulation_id: int
    lists: list
    default_limit: int = 3
    name_id: int = 0

    # How many copies of a card the regulation allows.
    def limit(self, cid):
        for index in range(4):
            if index != self.default_limit and cid in self.lists[index]:
                return index
        return self.default_limit

    # True if no card exceeds its limit and none is on the never-allowed list.
    def allows(self, cids):
        return all(
            cid not in NEVER_ALLOWED_CARDS and count <= self.limit(cid)
            for cid, count in Counter(cids).items()
        )


# The game's data files are missing or malformed.
class GameDataError(Exception):
    pass


# Coerces ints, bools and numeric text (the client sends some ids as text) to int, else default.
def as_int(value, default=0):
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


# Decodes a binary field of big-endian u16 values into a list.
def u16_list(fields, name):
    raw = fields.get(name)
    if not isinstance(raw, bytes):
        return []
    count = len(raw) // 2
    return list(struct.unpack(f">{count}H", raw[: count * 2]))


# Encodes rows as big-endian u16 bytes.
def pack_rows(rows):
    return struct.pack(f">{len(rows)}H", *rows)


# Reads a NUL-terminated UTF-16 string from a buffer.
def utf16z(buffer, start):
    if start >= len(buffer):
        return ""
    end = buffer.find(b"\x00\x00", start)
    while end != -1 and (end - start) % 2:
        end = buffer.find(b"\x00\x00", end + 1)
    if end == -1:
        end = len(buffer) - (len(buffer) - start) % 2
    return buffer[start:end].decode("utf-16le", errors="replace")


# Reader for the game's .ypk archives.
class Ypk:
    SIGNATURE = b"YO\x03\x04"

    # Indexes the archive's entries.
    def __init__(self, path):
        self.path = Path(path)
        self.entries = {}

        try:
            with self.path.open("rb") as file:
                size = os.fstat(file.fileno()).st_size
                position = 0

                while position + 30 <= size:
                    file.seek(position)
                    head = file.read(30)

                    if len(head) < 30 or head[:4] != self.SIGNATURE:
                        break

                    method = struct.unpack_from("<H", head, 8)[0]
                    compressed, original = struct.unpack_from("<II", head, 18)
                    name_length, extra_length = struct.unpack_from("<HH", head, 26)

                    name_bytes = file.read(name_length)

                    if len(name_bytes) != name_length:
                        raise GameDataError(f"Truncated filename in {self.path}")

                    name = name_bytes.decode("utf-8", errors="replace")

                    offset = position + 30 + name_length + extra_length

                    if offset + compressed > size:
                        raise GameDataError(f"Invalid archive entry: {name}")

                    self.entries.setdefault(
                        name, (method, compressed, original, offset)
                    )

                    position = offset + compressed

        except OSError as exc:
            raise GameDataError(f"Cannot read {self.path}: {exc}") from exc

        log.info("[Ypk] Loaded %s entries from %s", len(self.entries), self.path.name)

    # Contents of an entry, or None.
    def read(self, name):
        entry = self.entries.get(name)

        if entry is None:
            return None

        method, compressed, original, offset = entry

        with self.path.open("rb") as file:
            file.seek(offset)
            raw = file.read(compressed)

        if len(raw) != compressed:
            raise GameDataError(f"{name} is truncated")

        if method == 0:
            data = raw
        elif method == 8:
            data = zlib.decompress(raw, -15)
        else:
            raise GameDataError(f"Unsupported compression method {method}: {name}")

        if len(data) != original:
            log.warning(
                "[Ypk] Size mismatch for %s: expected %s, got %s",
                name,
                original,
                len(data),
            )

        return data

    # Contents of an entry; GameDataError if missing.
    def read_required(self, name):
        data = self.read(name)

        if data is None:
            raise GameDataError(f"{name} is missing from {self.path.name}")

        return data

    # Entries of a directory with the given extensions.
    def records(self, directory, extensions):
        directory = directory.replace("\\", "/").strip("/").lower() + "/"

        extensions = tuple(ext.lower() for ext in extensions)

        for name in sorted(self.entries):
            normalized = name.replace("\\", "/").lower()

            if not normalized.startswith(directory):
                continue

            if not normalized.endswith(extensions):
                continue

            try:
                data = self.read_required(name)
                fields = decode_data_file(data)

                yield name, fields

            except (ValueError, struct.error, zlib.error, GameDataError) as exc:
                log.warning("[Ypk] Skipping unreadable %s: %s", name, exc)


# Decodes (decrypts/decompresses) one of the game's data files.
def decode_data_file(blob):
    if len(blob) < 4:
        raise ValueError("data file too short")
    length = struct.unpack(">I", blob[:4])[0] ^ LENGTH_MASK
    body = blob[4 : 4 + length]
    if len(body) != length:
        raise ValueError("data file truncated")
    message, _ = decode_message(decrypt_body(body))
    return message["fields"]


# Parses the CARD_Prop table into Card objects.
def parse_card_table(prop, index, names):
    cards = {}
    for row in range(len(prop) // 8):
        a, b = struct.unpack_from("<II", prop, row * 8)
        cid = a & 0x3FFF
        if cid == 0:
            continue
        name = ""
        if row * 8 + 4 <= len(index):
            offset = struct.unpack_from("<I", index, row * 8)[0]
            name = utf16z(names, offset)

        cards[row] = Card(
            row=row,
            cid=cid,
            atk=((a >> 14) & 0x1FF) * 10,
            defense=((a >> 23) & 0x1FF) * 10,
            level=(b >> 12) & 0xF,
            attribute=(b >> 8) & 0xF,
            race=(b >> 19) & 0x1F,
            name=name,
            kind=(b >> 3) & 0x1F,
            art=(b >> 27) & 7,
        )
    return cards


# Parses a text table into {id: string}.
def parse_text_table(table):
    texts = {}
    if len(table) < 4:
        return texts
    count = struct.unpack_from("<I", table, 0)[0]
    base = 8 + 8 * count
    for i in range(count):
        at = 4 + 8 * i
        if at + 8 > len(table):
            break
        text_id, offset = struct.unpack_from("<II", table, at)
        if base + offset > len(table):
            continue
        texts[text_id] = utf16z(table, base + offset)
    return texts


# Everything read from the game folder: cards, packs, decks, regulations, NPCs, items.
class GameData:
    # Starts empty (loaded is False).
    def __init__(self):
        self.cards = {}
        self.regulations = []
        self.decks = []
        self.texts = {}
        self.packs = []
        self.structure_decks = []
        self.avatar_items = []
        self.protector_items = []
        self.starter_deck = None
        self.official_decks = []
        self.countries = []  # the flags the game has

    # True once the card table is present.
    @property
    def loaded(self):
        return bool(self.cards)

    # Highest card row: the length of a trunk's `cards` array.
    @property
    def card_rows(self):
        return max(self.cards, default=FALLBACK_CARD_ROWS)

    # Reads all the game's archives and builds the tables.
    @classmethod
    def load(cls, game_dir):
        archive = Path(game_dir) / "package" / "data002.ypk"
        if not archive.is_file():
            raise GameDataError(
                f"{archive} not found. Point YGO3_GAME_DIR (or --game-dir) at the installation folder."
            )

        ypk = Ypk(archive)
        data = cls()
        data.cards = parse_card_table(
            ypk.read_required("data/bin#/CARD_Prop.bin"),
            ypk.read_required("data/bin#/CARD_Indx_E.bin"),
            ypk.read_required("data/bin#/CARD_Name_E.bin"),
        )
        for _, fields in ypk.records("data/regulation/", (".y3r",)):
            data.regulations.append(
                Regulation(
                    regulation_id=as_int(fields.get("regulation_id")),
                    lists=[
                        u16_list(fields, key)
                        for key in ("card0", "card1", "card2", "card3")
                    ],
                    default_limit=as_int(fields.get("addition_card"), 3),
                    name_id=as_int(fields.get("name_id")),
                )
            )
        data.regulations.sort(key=lambda r: r.regulation_id)

        for _, fields in ypk.records("data/recipe/", (".y3d", ".y3a")):
            deck = PresetDeck(
                deck_id=as_int(fields.get("deck_id")),
                kind=as_int(fields.get("deck_type")),
                name_id=as_int(fields.get("name_id")),
                main=u16_list(fields, "main"),
                extra=u16_list(fields, "extra"),
                side=u16_list(fields, "side"),
                image=_text_field(fields.get("deck_image")),
                released=_text_field(fields.get("created"), ITEM_DATE),
                modified=_text_field(fields.get("modified"), ITEM_DATE),
            )
            data.decks.append(deck)
            # Structure decks SD001-SD005 are the deck_type 1 recipes that carry their own box art
            # (decks 1-3 are art-less starters). The client's STRUCTURE DECK tab lists item_type 1.
            if deck.kind == 1 and deck.image not in ("", "noImage"):
                data.structure_decks.append(
                    ShopDeck(released=deck.released, modified=deck.modified, deck=deck)
                )

        log.info(
            "[GameData] deck_type 1 recipes: %s",
            [(d.deck_id, d.image, d.name_id) for d in data.decks if d.kind == 1],
        )

        kind_counts = {}
        for deck in data.decks:
            kind_counts[deck.kind] = kind_counts.get(deck.kind, 0) + 1

        target_name_id = NPC_DECK_TITLE + 2 * 135
        print("[DEBUG] Recipe deck counts by kind:", kind_counts)
        print("[DEBUG] NPC 135 expected name_id:", target_name_id)

        for deck in data.decks:
            if abs(deck.name_id - target_name_id) <= 20:
                print(
                    "[DEBUG] Nearby recipe:",
                    "deck_id=",
                    deck.deck_id,
                    "kind=",
                    deck.kind,
                    "name_id=",
                    deck.name_id,
                    "main_cards=",
                    len(deck.main),
                )

        unreadable = []
        for path, fields in ypk.records("data/pack/", (".y3a",)):
            pack_id = as_int(fields.get("pack_id"))
            cards = u16_list(fields, "pack")
            if pack_id <= 0 or not cards:
                continue
            if any(existing.id == pack_id for existing in data.packs):
                continue
            data.packs.append(
                ShopPack(
                    id=pack_id,
                    tiers=split_tiers(cards),
                    released=_text_field(fields.get("created"), ITEM_DATE),
                    modified=_text_field(fields.get("modified"), ITEM_DATE),
                    pack_type=as_int(fields.get("pack_type")),
                    image=_text_field(fields.get("pack_image")),
                    name_id=as_int(fields.get("name_id")),
                    description_id=as_int(fields.get("discription_id")),
                )
            )

        data.packs.sort(key=lambda pack: pack.id)
        log.info(
            "[GameData] Pack files by type: %s",
            dict(Counter(pack.pack_type for pack in data.packs)),
        )
        log.info(
            "[GameData] Loaded %d pack records from data/pack/*.y3a",
            len(data.packs),
        )

        data.decks.sort(key=lambda d: d.deck_id)
        data.texts = parse_text_table(ypk.read_required("data/text/txttbl_E.bin"))
        try:
            data.countries = [
                code
                for _, code in sorted(
                    parse_text_table(
                        ypk.read_required("data/text/countrytbl.bin")
                    ).items()
                )
                if code
            ]
        except Exception as exc:
            log.warning("The game's flag table could not be read: %s", exc)
        data.starter_deck = data.find_starter_deck(STARTER_REGULATION)

        for npc_id, duelist in OFFICIAL_DECKS:
            deck = data.find_npc_deck(npc_id)
            if deck is None:
                continue
            title = data.texts.get(NPC_DECK_TITLE + 2 * npc_id, "")
            data.official_decks.append((f"{duelist} - {title}", deck))

        no_deck = [
            i for i in range(120, 195) if data.find_npc_deck(i, exact=True) is None
        ]
        log.info(
            "[GameData] NPC decks: %d of 75 found; stand-in decks for NPC ids %s",
            75 - len(no_deck),
            no_deck or "none",
        )

        return data

    # The starter deck for a regulation.
    def find_starter_deck(self, regulation_id):
        regulation = next(
            (r for r in self.regulations if r.regulation_id == regulation_id), None
        )
        if regulation is None:
            return None
        for deck in self.decks:
            if deck.kind != 1:
                continue
            cids = [self.cards[row].cid for row in deck.cards() if row in self.cards]
            if regulation.allows(cids):
                return deck
        return None

    # The deck an NPC plays.
    def find_npc_deck(self, npc_id, exact=False):
        name_id = NPC_DECK_TITLE + 2 * npc_id
        deck = next(
            (d for d in self.decks if d.kind == 3 and d.name_id == name_id), None
        )
        if deck is not None or exact:
            return deck
        # This game data has no deck for the NPC (140 preset decks here). The same level of the nearest character that has one stands in, so the
        # NPC can still be dueled.
        first = 120
        level, group = (npc_id - first) % 3, (npc_id - first) // 3
        for step in range(1, 26):
            for other in (group - step, group + step):
                if 0 <= other < 25:
                    stand_in = self.find_npc_deck(first + 3 * other + level, exact=True)
                    if stand_in is not None:
                        return stand_in
        return None

    # Cards whose name contains the text (case-insensitive), up to `limit`.
    def search(self, text, limit=30):
        text = text.strip().lower()
        found = [
            card
            for card in self.cards.values()
            if text in card.name.lower() or text == str(card.cid)
        ]
        found.sort(key=lambda card: (card.name, card.row))
        return found[:limit]


GAME = GameData()
DUEL_ENGINE = None
DUEL_MANAGER = None
FRONT_MATCHMAKER = None

DUEL_CONNECTIONS = {}
YGO3_JOIN_COUNTER = int(time.time()) & 0x7FFFFFFF
YGO3_DUEL_COUNTER = int(time.time() * 1000) & 0x7FFFFFFF


# Next join id or duel id (31-bit counters).
def next_ygo3_id(which="join"):
    global YGO3_JOIN_COUNTER, YGO3_DUEL_COUNTER
    if which == "duel":
        YGO3_DUEL_COUNTER = (YGO3_DUEL_COUNTER + 1) & 0x7FFFFFFF
        return YGO3_DUEL_COUNTER
    YGO3_JOIN_COUNTER = (YGO3_JOIN_COUNTER + 1) & 0x7FFFFFFF
    return YGO3_JOIN_COUNTER


# Loads the game data and builds the original game's shop catalogues from its pack and pbin records.
def init_game_data():
    global GAME

    try:
        GAME = GameData.load(GAME_DIR)

    except (GameDataError, zlib.error) as exc:
        GAME = GameData()
        log.error(
            "Could not read the game data: %s",
            exc,
        )

    def make_shop_item(item_id, item_type, cost):
        return type(
            "Item",
            (),
            {
                "item_type": item_type,
                "item_id": item_id,
                "cost": cost,
            },
        )()

    catalogue_ypk = Ypk(Path(GAME_DIR) / "package" / "data002.ypk")

    # Reads the game's pbin catalogue directly. The file is a little-endian
    # count followed by 4096 fixed 8-byte rows: id, sub, kind, a, b.
    # Avatar shop stock: kinds 1/2, sub 0, id < 0x4FA. Protectors: kind 11, ids 2305..2512.
    GAME.pbin_disk_items = []
    pbin = []
    try:
        raw = catalogue_ypk.read_required("data/extra/yo3pbininfo.bin")
        if len(raw) < 4:
            raise GameDataError("yo3pbininfo.bin is shorter than its count header")
        count = struct.unpack_from("<I", raw, 0)[0]
        if len(raw) != 4 + count * 8:
            raise GameDataError(
                f"yo3pbininfo.bin has {len(raw)} bytes; expected {4 + count * 8} for {count} rows"
            )
        for i in range(count):
            pid, sub, kind, a_, b_ = struct.unpack_from("<HBBHH", raw, 4 + 8 * i)
            pbin.append((pid, sub, kind, a_, b_))
    except Exception as exc:
        log.warning("[GameData] yo3pbininfo.bin not readable from data002.ypk: %s", exc)

    GAME.titles = {pid: (sub, b_) for pid, sub, kind, a_, b_ in pbin if kind == 10}

    def pbin_item(entry, item_type, cost):
        item = make_shop_item(entry[0], item_type, cost)
        item.name_id = entry[4]
        return item

    GAME.protector_items = [
        pbin_item(entry, PROTECTOR_TYPE, PROTECTOR_COST)
        for entry in pbin
        if entry[2] == 11 and 2305 <= entry[0] <= 2512
    ]
    GAME.avatar_items = [
        pbin_item(entry, AVATAR_ITEM_TYPE, AVATAR_ITEM_COST)
        for entry in pbin
        if entry[2] in (1, 2) and entry[1] == 0 and entry[0] < 0x4FA
    ]
    # Does not invent protector/sleeve/disk stock from image filenames; those are not
    # shop catalogue entries. Keep these compatibility attributes empty so they cannot add stock.
    GAME.sleeve_items = []
    GAME.duel_disk_items = []

    log.info("[GameData] Protectors: %d", len(GAME.protector_items))
    log.info("[GameData] Card sleeves: %d", len(GAME.sleeve_items))
    log.info("[GameData] Duel disks: %d", len(GAME.duel_disk_items))
    log.info("[GameData] Avatar items: %d", len(GAME.avatar_items))
    log.info(
        "[GameData] Trade Card pools: %d of %d | shop rental pool (pack %d): %d cards",
        len(exchange_packs()),
        len(EXCHANGE_POOLS),
        RENTAL_POOL,
        len(rental_pool()),
    )
    log.info("[GameData] Booster packs: %d", len(GAME.packs))
    log.info("[GameData] Structure decks: %d", len(GAME.structure_decks))

    try:
        load_host_banlists()
    except Exception:
        log.exception("[Banlist] The host's banlists could not be loaded")

    return GAME


# One-line summary of what was loaded.
def describe_game_data():
    if not GAME.loaded:
        return "NOT LOADED"
    starter = f"deck {GAME.starter_deck.deck_id}" if GAME.starter_deck else "none found"
    return (
        f"{len(GAME.cards)} cards (trunk of {GAME.card_rows} bytes), "
        f"{len(GAME.regulations)} regulations, "
        f"{len(GAME.decks)} preset decks, starter: {starter}, "
        f"official decks: {len(GAME.official_decks)}, "
        f"packs: {len(GAME.packs)}, shop structure decks: {len(GAME.structure_decks)}"
    )


# Names of the built-in decks.
def preset_names():
    names = {STARTER_DECK_NAME}
    names.update(name for name, _ in GAME.official_decks)
    return names


# A preset deck as a saved Deck.
def preset_as_deck(preset, deck_id, name):
    return Deck(
        deck_id=deck_id,
        deck_name=name[:MAX_DECK_NAME],
        main=pack_rows(preset.main),
        extra=pack_rows(preset.extra),
        side=pack_rows(preset.side),
    )


# A preset deck as {main, extra, side} bytes for the duel manager.
def preset_payload(preset):
    return {
        "main": pack_rows(preset.main),
        "extra": pack_rows(preset.extra),
        "side": pack_rows(preset.side),
    }


# {row: count} a player owns: grants + bought/got cards, less the ones given away.
def player_collection(player):
    owned = Counter()
    if GRANT_STARTER_DECK and GAME.starter_deck is not None:
        owned.update(GAME.starter_deck.cards())
    if GRANT_OFFICIAL_DECKS:
        for _, deck in GAME.official_decks:
            owned.update(deck.cards())
    for row, count in player.get("cards", {}).items():
        owned[row] += count
    for row, count in player.get("given", {}).items():
        owned[row] = max(0, owned[row] - count)
    return {row: n for row, n in owned.items() if n > 0}


# The trunk's `cards` and `noTrade` byte arrays (one byte per row).
def build_trunk(player):
    rows = GAME.card_rows
    cards = bytearray(rows)
    for row, count in player_collection(player).items():
        if 1 <= row <= rows:
            cards[row - 1] = min(count, 255)
    return bytes(cards), bytes(rows)


# Gives a player copies of a card (CLI --grant-card).
def grant_card(player_id, row, quantity=1):
    row, quantity = int(row), int(quantity)
    if quantity < 1:
        raise ValueError("Quantity must be at least 1")
    if row not in GAME.cards:
        raise ValueError(f"Unknown card row: {row}")
    player = STATE.player(player_id)
    if player is None:
        STATE.get_account(USER_ID)
        player = STATE.player(player_id)
    if player is None:
        raise ValueError(f"Player {player_id} does not exist")
    cards = player.setdefault("cards", {})
    cards[row] = cards.get(row, 0) + quantity
    STATE.save()


# (card, count) pairs a player owns (CLI --inventory).
def get_inventory(player_id):
    player = STATE.player(player_id)
    if player is None:
        STATE.get_account(USER_ID)
        player = STATE.player(player_id)
    if player is None:
        raise ValueError(f"Player {player_id} does not exist")
    return [
        (GAME.cards[row], count)
        for row, count in sorted(player_collection(player).items())
        if row in GAME.cards
    ]


# Reverses the byte order inside every 32-bit word (the client's Blowfish layout).
def swap_u32_words(data):
    if len(data) % 4:
        raise ValueError("Data is not aligned to 32-bit words")
    return b"".join(data[i : i + 4][::-1] for i in range(0, len(data), 4))


# Blowfish-encrypts a message body in the client's word order.
def encrypt_body(data):
    data = bytes(data)
    padding = (-len(data)) % 8
    data += b"\x00" * padding
    transformed = swap_u32_words(data)
    cipher = Blowfish.new(KEY, Blowfish.MODE_ECB)
    encrypted = cipher.encrypt(transformed)
    return swap_u32_words(encrypted)


# Inverse of encrypt_body.
def decrypt_body(data):
    if not data or len(data) % 8:
        raise ValueError("Invalid Blowfish data length")
    transformed = swap_u32_words(data)
    cipher = Blowfish.new(KEY, Blowfish.MODE_ECB)
    decrypted = cipher.decrypt(transformed)
    return swap_u32_words(decrypted)


# Encrypts a message and prefixes the masked length.
def encode_frame(message):
    encrypted = encrypt_body(message)
    if len(encrypted) > MAX_PACKET_SIZE:
        raise ValueError("Outgoing packet too large")
    encoded_length = len(encrypted) ^ LENGTH_MASK
    return struct.pack(">I", encoded_length) + encrypted


# Reads and decrypts one frame from a stream.
async def read_frame(reader):
    header = await reader.readexactly(4)
    encoded_length = struct.unpack(">I", header)[0]
    packet_length = encoded_length ^ LENGTH_MASK
    if packet_length <= 0 or packet_length > MAX_PACKET_SIZE or packet_length % 8:
        raise ValueError(f"Invalid packet format: {packet_length}")
    encrypted = await reader.readexactly(packet_length)
    return decrypt_body(encrypted)


TYPE_UINT32 = 5
TYPE_TEXT = 7
TYPE_BINARY = 8


# Encodes one field value: int -> uint32, str -> text, bytes -> binary.
class ExactText(str):
    """A text value sent with exactly its own bytes. Ordinary text carries a terminating NUL in its length
    (20 bytes for a 19-character date); the server sends the date without it, and the client's
    parse of premium_expire (0x485B50) is the one place where that may matter."""


def encode_value(value):
    if isinstance(value, ExactText):
        raw = value.encode("utf-8")
        return (TYPE_TEXT, struct.pack(">I", len(raw)) + raw)
    if isinstance(value, bool):
        return (TYPE_UINT32, struct.pack(">I", int(value)))
    if isinstance(value, int):
        if not 0 <= value <= 0xFFFFFFFF:
            raise ValueError("Integer outside uint32 range")
        return (TYPE_UINT32, struct.pack(">I", value))
    if isinstance(value, str):
        raw = value.encode("utf-8") + b"\x00"
        return (TYPE_TEXT, struct.pack(">I", len(raw)) + raw)
    if isinstance(value, bytes):
        return (TYPE_BINARY, struct.pack(">I", len(value)) + value)
    raise TypeError(f"Unsupported YGO3 value type: {type(value)}")


# Accepts a dict or MessageRecord and returns (fields, items, tag).
def normalize_record(item):
    if isinstance(item, MessageRecord):
        return item.fields, item.items, item.tag
    if isinstance(item, dict):
        return item, [], TAG_RECORD
    raise TypeError(f"Invalid YGO3 record: {type(item)}")


# Serialises fields and nested items into the wire format.
def encode_message(fields=None, items=None, tag=4, depth=0):
    if depth > MAX_NESTING:
        raise ValueError("Message nesting too deep")
    fields = fields or {}
    items = items or []
    output = bytearray()
    output.append(tag)
    output.extend(struct.pack(">H", len(fields)))

    for name, value in fields.items():
        name_bytes = name.encode("ascii")
        if not name_bytes or len(name_bytes) > 255:
            raise ValueError(f"Invalid field name: {name}")
        value_type, encoded_value = encode_value(value)
        output.append(len(name_bytes))
        output.extend(name_bytes)
        output.append(value_type)
        output.extend(encoded_value)

    output.extend(struct.pack(">H", len(items)))
    for item in items:
        item_fields, item_children, item_tag = normalize_record(item)
        item_bytes = encode_message(
            fields=item_fields, items=item_children, tag=item_tag, depth=depth + 1
        )
        output.extend(item_bytes)
    return bytes(output)


# A message whose `request` field is the given id.
def make_reply(request_id, fields=None, items=None):
    reply_fields = {"request": request_id}
    if fields:
        reply_fields.update(fields)
    return encode_message(fields=reply_fields, items=items, tag=4)


# Parses the wire format into {tag, fields, items} (bounded nesting).
def decode_message(data, offset=0, depth=0):
    if depth > MAX_NESTING:
        raise ValueError("Maximum nesting exceeded")
    if offset + 3 > len(data):
        raise ValueError("Incomplete message header")

    tag = data[offset]
    offset += 1
    field_count = struct.unpack_from(">H", data, offset)[0]
    offset += 2
    fields = {}

    for _ in range(field_count):
        if offset >= len(data):
            raise ValueError("Incomplete field name")
        name_length = data[offset]
        offset += 1
        if offset + name_length + 1 > len(data):
            raise ValueError("Incomplete field")
        name = data[offset : offset + name_length].decode("ascii", errors="replace")
        offset += name_length
        value_type = data[offset]
        offset += 1

        if value_type in (5, 6):
            if offset + 4 > len(data):
                raise ValueError("Incomplete integer")
            value = struct.unpack_from(">I", data, offset)[0]
            offset += 4
        elif value_type in (7, 8, 9):
            if offset + 4 > len(data):
                raise ValueError("Incomplete value length")
            length = struct.unpack_from(">I", data, offset)[0]
            offset += 4
            if length > MAX_PACKET_SIZE or offset + length > len(data):
                raise ValueError("Incomplete field value")
            raw = data[offset : offset + length]
            offset += length
            value = (
                raw
                if value_type == 8
                else raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
            )
        else:
            raise ValueError(f"Unknown value type: {value_type}")

        fields[name] = value

    if offset + 2 > len(data):
        raise ValueError("Missing item count")
    item_count = struct.unpack_from(">H", data, offset)[0]
    offset += 2
    items = []
    for _ in range(item_count):
        item, offset = decode_message(data, offset, depth + 1)
        items.append(item)

    return {"tag": tag, "fields": fields, "items": items}, offset


# Truncates text to a UTF-8 byte limit without splitting a character.
def clip_text(value, maximum):
    if not isinstance(value, str):
        return ""
    raw = value.encode("utf-8")[:maximum]
    while True:
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raw = raw[:-1]


# The fields of a decoded record.
def record_fields(record):
    if isinstance(record, dict):
        return record.get("fields", record)
    return {}


# One front/gate connection: reads requests, answers them and receives pushes for its player.
class ClientSession:
    # Binds the stream and the (single) account; no player selected yet.
    def __init__(self, reader, writer, service):
        self.reader = reader
        self.writer = writer
        self.service = service
        self.addr = writer.get_extra_info("peername")

        self.account = STATE.get_account(USER_ID)
        self.selected_player = None
        self.closed = False
        self.send_lock = asyncio.Lock()

        self.lang = 1
        self.country = "GB"
        self.room_id = None

        self.npc_join_id = None
        self.npc_event_id = None
        self.npc_duel_id = None
        self.npc_id = None
        self.npc_native_duel_id = None

    # Writes bytes under the send lock so frames never interleave.
    async def send_raw(self, data):
        async with self.send_lock:
            if self.closed:
                return

            self.writer.write(data)
            await self.writer.drain()

    # Encodes and sends one message.
    async def send_message(self, request_id, fields=None, items=None):
        message = make_reply(request_id, fields, items)

        if request_id == 0x23F0:
            log.info(
                "[%s] PREMIUM OUTGOING 0x23F0 fields=%r items=%r",
                self.service,
                fields,
                items,
            )

        await self.send_raw(encode_frame(message))

        log.info(
            "[%s] Sent 0x%04X",
            self.service,
            request_id,
        )

    # Sends a server-initiated message (same wire format as a reply).
    async def send_push(self, request_id, fields=None, items=None):
        await self.send_message(
            request_id,
            fields=fields,
            items=items,
        )

    # The selected player character, or None.
    def player(self):
        if self.selected_player is None:
            return None

        return self.account.find_player(self.selected_player)

    # Sends the collection (9000) plus the friend, ignore and rental lists the client expects with
    # it.
    async def trunk(self):
        player = self.player()

        if player is None:
            log.warning(
                "Cannot send trunk: no selected player for session %s",
                self.addr,
            )
            return

        if not GAME.loaded:
            log.warning("Game data is not loaded; trunk may be incomplete")

        cards, no_trade = build_trunk(player)

        await self.send_message(
            0x2328,
            items=[
                {
                    "cards": cards,
                    "noTrade": no_trade,
                }
            ],
        )

        await self.send_push(0x251C, items=friend_list_items(self.selected_player))
        await self.send_push(0x252A, items=ignore_list_items(self.selected_player))
        push_rentals(self.selected_player)

        log.info(
            "Trunk sent for player %s (%d card types owned)",
            self.selected_player,
            sum(1 for count in cards if count),
        )

    # 0x2588: how many mails wait.
    async def mail_count(self):
        player = self.player()

        if player is None:
            log.warning("Cannot send mail count: no selected player")
            return

        count = len(STATE.mailboxes.get(self.selected_player, []))

        await self.send_message(0x2588, fields={"count": count})

        log.info("Mail count sent for player %s: %d", self.selected_player, count)

    # 0x23F0: the Duel Points balance and premium status.
    async def send_bp_balance(self):
        bp = max(
            0,
            int(getattr(self.account, "duel_points", 0) or 0),
        )

        log.info(
            "[Front] Current account Booster Pass balance: %d",
            bp,
        )

        await self.send_message(0x23F0, fields=premium_fields(bp))

    # 0x20D0 {dpcode} -> 0x23F0: the BOOSTERPASS window. A code the host made gives its BP (dpauth_result 0 adds
    # dpGetPoints to the shown BP); anything else is "Incorrect BOOSTERPASS CODE." (dpauth_result 1).
    async def redeem_code(self, code):
        code = code if isinstance(code, str) else ""
        try:
            got, total = redeem_bp_code(self.account, self.selected_player, code)
        except ValueError as exc:
            log.info(
                "[Front] BOOSTERPASS code refused for player %r: %s",
                self.selected_player,
                exc,
            )
            refused = premium_fields(self.account.duel_points)
            refused["dpauth_result"] = 1
            await self.send_message(0x23F0, fields=refused)
            return
        log.info(
            "[Front] Player %r redeemed a BOOSTERPASS code: %d BP, %d now",
            self.selected_player,
            got,
            total,
        )
        await self.send_message(0x23F0, fields=premium_fields(total, got))

    # 0x1C22: the booster-pack shelf.
    async def send_pack_shelf(self):
        # Booster packs only: pack files 264-268 are Blister's exchange pools and 10000 the rental pool, which
        # have no name or art of their own and are served by their own requests.
        packs = [
            p
            for p in (getattr(GAME, "packs", []) or [])
            if int(getattr(p, "pack_type", 0)) == 1 and int(p.id) != RENTAL_POOL
        ]

        # Only pack_type 1 records are original booster packs. Exchange pools and the rental
        # pool are handled by their own shop requests and must not appear on this shelf.
        decks = getattr(GAME, "structure_decks", []) or []
        for d in decks:
            log.info(
                "[Shop]   structure deck id=%s kind=%s name_id=%s image=%s",
                d.deck.deck_id,
                d.deck.kind,
                d.deck.name_id,
                d.deck.image,
            )

        log.info(
            "[Shop] Packs: %d | Structure decks: %d",
            len(packs),
            len(decks),
        )

        # The client's STRUCTURE DECK tab is filled from item_type 1 entries of this same reply
        # (AddStruct, 0x48CE40); 0x1B6D is the Special Packs shelf, not the deck shelf.
        await self.send_message(
            0x1C22,
            items=[shelf_item(pack) for pack in packs]
            + [shelf_deck(deck) for deck in decks],
        )

    # Avatar item shelf.
    async def send_avatar_shelf(self):
        avatar_items = getattr(GAME, "avatar_items", []) or []

        log.info(
            "[Shop] Avatar items available: %d",
            len(avatar_items),
        )

        if not avatar_items:
            log.error(
                "[Shop] Avatar catalogue is empty. "
                "GAME.avatar_items must be loaded from game data."
            )
            return

        await self.send_message(
            0x1C2A,
            items=[
                shelf_entry(
                    item.item_type,
                    item.item_id,
                    item.cost,
                )
                for item in avatar_items
            ],
        )

    # Card protector shelf.
    async def send_protector_shelf(self):
        protector_items = getattr(GAME, "protector_items", []) or []

        log.info(
            "[Shop] Protector items available: %d",
            len(protector_items),
        )

        if not protector_items:
            log.error(
                "[Shop] Protector catalogue is empty. "
                "GAME.protector_items must be loaded from game data."
            )
            return

        await self.send_message(
            0x1C32,
            items=[
                shelf_entry(
                    item.item_type,
                    item.item_id,
                    item.cost,
                )
                for item in protector_items
            ],
        )

    # Structure deck shelf.
    # 0x1B6D: the Special Packs shelf, kept empty (event prizes the original server handed out as presents); an
    # empty list leaves Purchase Special Packs disabled. The five type-4 packs once tried here are Blister's exchange
    # pools (0x1B6F).
    async def send_structure_deck_shelf(self):
        await self.send_message(0x1C2E, items=[])

    # Dispatches one front request by id; the numbers are the client's request ids (see
    async def handle_front(self, request_id, message):
        fields = message.get("fields", {})
        items = message.get("items", [])

        log.info(
            "[Front] Handling request 0x%04X fields=%r items=%r",
            request_id,
            fields,
            items,
        )

        # 0x2724 keep-alive ping: no reply
        if request_id == 0x2724:
            return

        # 0x1F47 login step 1: account info (0x219A)
        if request_id == 0x1F47:
            await self.send_message(
                0x219A,
                {
                    "regulation_id": login_regulation(),
                    "user_id": self.account.user_id,
                    "uname": self.account.username,
                    "dpoint": self.account.duel_points,
                },
            )
            return

        # 0x1F48 login step 2: language, user list (0x2201) and the 0x23F0 premium push
        if request_id == 0x1F48:
            self.lang = as_int(fields.get("lang"), 1)
            self.country = LANG_COUNTRY.get(self.lang, "GB")

            await self.send_message(
                0x2201,
                {"regulation_id": login_regulation()},
                [
                    {
                        "user_id": self.account.user_id,
                        "uname": self.account.username,
                        "dpoint": self.account.duel_points,
                        "premium": PREMIUM,
                        "country": self.country,
                    }
                ],
            )

            if "login_push" not in LEGACY:
                await self.send_push(0x23F0, premium_fields(self.account.duel_points))
            return

        # 0x1F49 character list (0x2260)
        if request_id == 0x1F49:
            await self.send_message(
                0x2260,
                items=[
                    make_player_record(player, self.country)
                    for player in self.account.players
                ],
            )
            return

        # 0x1F4A create a character
        if request_id == 0x1F4A:
            await self.create_player(fields)
            return

        # 0x1F4B delete a character
        if request_id == 0x1F4B:
            await self.delete_player(fields)
            return

        # 0x1F4C select a character
        if request_id == 0x1F4C:
            await self.select_player(fields)
            return

        if self.selected_player is None:
            log.warning(
                "[Front] Ignoring 0x%04X before player selection",
                request_id,
            )
            return

        # 0x2CEE refresh own record
        if request_id == 0x2CEE:
            await self.refresh_player()
            return

        # 0x2CEF save profile edits
        if request_id == 0x2CEF:
            await self.update_player(message)
            return

        # 0x2CF0 player search
        if request_id == 0x2CF0:
            await self.search_player(fields)
            return

        # 0x2CED manner rating of an opponent
        if request_id == 0x2CED:
            await self.rate_player(fields)
            return

        # 0x1F4E deck list
        if request_id == 0x1F4E:
            await self.deck_list()
            return

        # 0x1F4F deck save/upload
        if request_id == 0x1F4F:
            await self.deck_update(message)
            return

        # 0x1F50 deck delete
        if request_id == 0x1F50:
            await self.deck_delete(fields)
            return

        if request_id in (0x1FA4, 0x9000):
            await self.trunk()
            return

        if request_id in (
            0x251C,
            0x252A,
            0x9500,
            0x9514,
            0x11628,
        ):
            await self.send_push(
                request_id + 1 if request_id in (0x9500, 0x9514) else request_id,
                items=[],
            )
            return

        # 0x24C4 Online 2 takeover lists: acknowledged with 0x2530
        if request_id == 0x24C4:
            await self.send_message(0x2530)
            return

        # 0x2072 regulation list
        if request_id == 0x2072:
            regulations = struct.pack(">20H", *range(1, 21))
            await self.send_message(
                0x2398,
                {"regulations": regulations},
            )
            return

        # 0x27D8 card release lists (empty record)
        if request_id == 0x27D8:
            await self.send_message(
                0x27D9,
                items=[{}],
            )
            return

        if request_id in (0x2583, 0x9603):
            await self.mail_count()
            return

        # 0x2582 fetch mail
        if request_id == 0x2582:
            await self.mail_fetch()
            return

        # 0x2580 send mail
        if request_id == 0x2580:
            await self.mail_send(fields)
            return

        if request_id in (0x271A, 0x10010):
            await self.send_message(0x271B if request_id == 0x271A else 0x10011)
            return

        # 0x2710 NPC roster
        if request_id == 0x2710:
            await self.npc_roster()
            return

        if request_id in (0x2AFB, 0x11003):
            await self.team_info()
            return

        if request_id in (0x2AFD, 0x11005):
            await self.team_members()
            return

        # 0x2775 next present (shop purchases arrive as presents)
        if request_id == 0x2775:
            await self.next_present()
            return

        if request_id == 0x10101:
            await self.send_message(0x10104)
            return

        if request_id == 0x1F41:
            # item[0] {lang} whose items are {starttime (JST), title, body}: what the world menu's
            # information window lists (InfoWindow 0x458410).
            # (the news and, while one is planned, the maintenance countdown: see information_items)
            await self.send_message(0x21FC, items=information_items())
            return

        if request_id in (0x24B8, 0x24C1):
            await self.social_list(request_id)
            return

        if request_id in (
            0x24B9,
            0x24BB,
            0x24BD,
            0x24BF,
            0x24C2,
            0x24C3,
        ):
            await self.social_action(request_id, fields)
            return

        # 0x2135 chat room list
        if request_id == 0x2135:
            await self.room_list()
            return

        # 0x2136 enter chat room
        if request_id == 0x2136:
            await self.enter_room(fields)
            return

        # 0x2137 leave chat room
        if request_id == 0x2137:
            await self.leave_room()
            return

        # 0x2134 chat line
        if request_id == 0x2134:
            await self.chat_message(message)
            return

        if request_id in (0x1B66, 0x7014):
            await self.send_message(
                0x1C20 if request_id == 0x1B66 else 0x7200,
                {"text": "Welcome! Take a look at the packs."},
            )
            return

        # 0x1B67 pack shelf
        if request_id == 0x1B67:
            await self.send_pack_shelf()
            return

        # 0x1B69 avatar shelf
        if request_id == 0x1B69:
            await self.send_avatar_shelf()
            return

        # 0x1B6B protector shelf
        if request_id == 0x1B6B:
            await self.send_protector_shelf()
            return

        # 0x1B6D structure deck shelf
        if request_id == 0x1B6D:
            await self.send_structure_deck_shelf()
            return

        # 0x1B6F Blister's Trade Card list
        if request_id == 0x1B6F:
            pools = exchange_packs()
            log.info("[Shop] Trade Card pools available: %d", len(pools))
            await self.send_message(0x1C26, items=[exchange_item(p) for p in pools])
            return

        # 0x1B6A a card exchange
        if request_id == 0x1B6A:
            await self.shop_exchange(fields)
            return

        # 0x1B68 buy an item
        if request_id == 0x1B68:
            await self.shop_buy(fields)
            return

        # 0x1B72 perk count (none)
        if request_id == 0x1B72:
            await self.send_message(
                0x1C36,
                fields={"perk_num": 0},
            )
            return

        # --- card trade and rental scenes ---
        trade_routes = {
            0x2BC0: lambda: self.scene_invite("trade", fields),
            0x2BC4: lambda: self.scene_cancel_invite("trade"),
            0x2BC2: lambda: self.scene_answer("trade", fields),
            0x2BD5: lambda: self.scene_ready("trade"),
            0x2BC6: lambda: self.trade_offer(fields),
            0x2BC7: lambda: self.trade_seen(),
            0x2BC8: lambda: self.trade_status(fields),
            0x2BC9: lambda: self.trade_confirm(fields),
            0x2BCB: lambda: self.scene_leave("trade"),
            0x2C24: lambda: self.scene_invite("rental", fields),
            0x2C28: lambda: self.scene_cancel_invite("rental"),
            0x2C26: lambda: self.scene_answer("rental", fields),
            0x2C3E: lambda: self.scene_ready("rental"),
            0x2C2B: lambda: self.rental_conditions(fields),
            0x2C2A: lambda: self.rental_cards(fields),
            0x2C2C: lambda: self.rental_seen(),
            0x2C2D: lambda: self.rental_confirm(),
            0x2C31: lambda: self.rental_withdraw(),
            0x2C2F: lambda: self.rental_answer(fields),
            0x2C33: lambda: self.scene_leave("rental"),
            0x2C34: lambda: self.rental_records(),
            0x2C35: lambda: self.rental_history(fields),
            0x7A14: lambda: self.rental_return(fields),
            0x2D6C: lambda: self.rental_records(),
            # --- teams ---
            0x2AF9: lambda: self.team_form(fields),
            0x2AFE: lambda: self.team_invite(fields),
            0x2B02: lambda: self.team_cancel_invite(),
            0x2B00: lambda: self.team_answer(fields),
            0x2AFA: lambda: self.team_disband_request(),
            0x2B05: lambda: self.team_remove(fields),
            0x2B04: lambda: self.team_leave(),
            0x2B06: lambda: self.team_authority(fields),
            # --- user events ---
            0x339A: lambda: self.event_own(),
            0x339B: lambda: self.event_create_form(),
            0x3390: lambda: self.event_create(fields),
            0x3397: lambda: self.event_enter(fields),
            0x178E: lambda: self.event_leave(fields),
            0x1789: lambda: self.event_search(fields),
            0x177F: lambda: self.event_lobby_info(fields),
            0x3395: lambda: self.event_start(fields),
            0x3393: lambda: self.event_cancel(fields),
        }
        if request_id in trade_routes:
            await trade_routes[request_id]()
            return

        if request_id in (0x32CA, 0x32CC, 0x32CD, 0x32CE, 0x32C9, 0x32D5, 0x32CB):
            await self.event_lobby_query(request_id, fields)
            return

        # 0x2C40 the shop's rental offer: how many cards, for how many BP, for how many days (all 0, an offer
        # nobody can confirm, without the client's rental pool)
        if request_id == 0x2C40:
            # The offer always goes out, so the Rent option shows; the client lists its own pack file 10000.
            await self.send_message(
                0x2D75,
                {
                    "rental_cardnum": RENTAL_CARDS,
                    "rental_point": RENTAL_BP,
                    "rental_term": SHOP_RENTAL_DAYS,
                },
            )
            return

        # 0x2C41 a rental from the shop
        if request_id == 0x2C41:
            await self.shop_rent(fields)
            return

        # 0x177A official event list
        if request_id == 0x177A:
            await self.event_list(fields)
            return

        # 0x1793 event result count (none)
        if request_id == 0x1793:

            await self.send_message(0x177B, {"result_number": 0})
            return

        # 0x19C8 Server Duel Logs: the kept logs, each with the URL the client downloads it from
        if request_id == 0x19C8:
            items = (
                []
                if fields.get("event_id") is not None
                else dlog_rows(fields, _connection_host(self))
            )
            await self.send_message(0x19C9, items=items)
            return

        log.info(
            "[Front] Battle Pass diagnostic: request_id=0x%04X fields=%s",
            request_id,
            fields,
        )

        # 0x20D0 BOOSTERPASS window: {dpcode} is a code to redeem; without one, the Duel Points balance
        if request_id == 0x20D0:
            if "dpcode" in fields:
                await self.redeem_code(fields.get("dpcode"))
            else:
                await self.send_bp_balance()
            return

        # 0x17FC Duel Menu counts
        if request_id == 0x17FC:
            await self.send_message(
                0x17FD,
                {
                    "duel_playing": 2
                    * sum(1 for m in PVP_MATCHES.values() if m["native"]),
                    "duel_ready": len(HOSTS),
                    "duel_auto": len(AUTO_WAITING),
                },
            )
            return

        # 0x1784 duel/event entry: hands out a join id
        if request_id == 0x1784:
            self.npc_event_id = fields.get("event_id")
            self.npc_join_id = next_ygo3_id("join")
            self.npc_duel_id = None
            self.npc_id = None
            self.npc_native_duel_id = None

            reply = {
                "join_id": self.npc_join_id,
                "server_id": as_int(fields.get("server_id")),
                "event_score": 0,
                "duel_password_flag": as_int(fields.get("duel_password_flag")),
            }
            # Only the NPC event's id and a user event's go back: echoing
            # Auto Duel's id made clients queue again after each match.
            if (
                as_int(self.npc_event_id) == EVENT_ID
                or as_int(self.npc_event_id) in STATE.user_events
            ):
                reply["event_id"] = self.npc_event_id
            await self.send_message(0x1785, reply)
            return

        # 0x17AC host/NPC duel setup: hands out a duel id
        if request_id == 0x17AC:
            rule = record_fields(message["items"][0]) if message.get("items") else {}
            if (
                "status" in rule and "cpu_id" not in rule
            ):  # Create Duel: the host waits for a challenger
                if self.player() is None:
                    await self.send_message(0x17AE, {"error_code": 1})
                    return
                await self.send_message(
                    0x17AD, {"duel_id": host_register(self.selected_player, rule)}
                )
                return
            if (
                self.npc_event_id != EVENT_ID
                or self.npc_join_id is None
                or fields.get("join_id") != self.npc_join_id
            ):
                await self.send_message(0x17AE)
                return

            item = message["items"][0] if message.get("items") else {}

            npc_id = record_fields(item).get("cpu_id")

            if not isinstance(npc_id, int) or npc_id <= 0:
                await self.send_message(0x17AE)
                return

            self.npc_id = npc_id
            self.npc_duel_id = next_ygo3_id("duel")

            await self.send_message(
                0x17AD,
                {
                    "duel_id": self.npc_duel_id,
                    "regulation_id": login_regulation(),
                    "country": EVENT_COUNTRY,
                },
            )
            return

        # 0x1798 Auto Duel: answer 0x1799 at once, pair with a waiting player (the match push is 0x1978)
        if request_id == 0x1798:
            player = self.player()
            manager = (
                FRONT_MATCHMAKER.duel_manager if FRONT_MATCHMAKER else DUEL_MANAGER
            )
            if (
                player is None
                or manager is None
                or manager.find_duel_for_player(self.selected_player)
            ):
                await self.send_message(0x179A, {"error_code": 0})
                return
            match = auto_wait(
                self.selected_player,
                as_int(fields.get("match_type"), SINGLE_MODE) or SINGLE_MODE,
            )
            await self.send_message(0x1799)
            if match is not None:
                match_push(match, match["players"][0])
                asyncio.create_task(_delayed_match_push(match, match["players"][1]))
            return

        # 0x17A2 the wait cancelled
        if request_id == 0x17A2:
            auto_cancel(self.selected_player)
            await self.send_message(0x17A3)
            return

        # 0x17B6 a challenger's offer for a hosted duel; 0x17C0 its withdrawal; 0x17CA the host's answer
        if request_id == 0x17B6:
            reply_id, reply_fields = host_challenge(self, fields)
            await self.send_message(reply_id, reply_fields)
            return
        if request_id == 0x17C0:
            duel_id = as_int(fields.get("duel_id"))
            host = HOSTS.get(duel_id)
            if host is not None and host["offer"] == self.selected_player:
                host_withdraw(duel_id)
            await self.send_message(0x17C1)
            return
        if request_id == 0x17CA:
            host_answer(self, fields)
            await self.send_message(0x17CB)
            return

        # 0x17F2 Create Duel's Cancel
        if request_id == 0x17F2:
            duel_id = as_int(fields.get("duel_id"))
            if duel_id in HOSTS and HOSTS[duel_id]["player_id"] == self.selected_player:
                del HOSTS[duel_id]
            await self.send_message(0x17F3)
            return

        # 0x17D4 duel deck confirmed: announce the duel server
        if request_id == 0x17D4:
            match = PVP_MATCHES.get(fields.get("duel_id"))
            if match is not None and self.selected_player in match["players"]:
                self.npc_duel_id = match["duel_id"]
                self.npc_native_duel_id = await pvp_wait_native(match, self)
            if (
                self.npc_join_id is None
                or fields.get("join_id") != self.npc_join_id
                or fields.get("duel_id") != self.npc_duel_id
                or not self.npc_native_duel_id
            ):
                await self.send_message(0x17D6)
                return

            await self.send_message(0x17D5)
            await self.announce_duel()
            return

        # 0x1838 re-announce the duel server
        if request_id == 0x1838:
            await self.announce_duel()
            return

        if request_id in AUX_SUCCESS_REPLY:
            await self.send_message(AUX_SUCCESS_REPLY[request_id])
            return

        log.warning(
            "[Front] Unhandled request 0x%04X",
            request_id,
        )

    # Reads the client's version string and answers: the gate sends the front address, the front
    # 0x219F.
    async def opener(self):
        packet = await asyncio.wait_for(
            read_frame(self.reader),
            timeout=10,
        )

        if packet.startswith(VERSION):
            log.info(
                "[%s] Client version verified",
                self.service,
            )
        else:
            log.warning(
                "[%s] Unexpected initial payload: %s",
                self.service,
                packet.hex(" "),
            )

        if self.service == "Gate":
            await self.send_message(
                0x21FE,
                {
                    "host": FRONT_ADDRESS,
                    "port": FRONT_PORT,
                },
            )
        else:
            await self.send_message(0x219F)

    # Connection loop: read, decode, dispatch; cleans up presence, rooms and scenes on exit.
    async def handle(self):
        log.info(
            "[%s] Connection from %s",
            self.service,
            self.addr,
        )

        try:
            await self.opener()

            while not self.closed:
                if self.service == "Front":
                    # The Front socket must stay registered while the client plays on
                    # the separate Duel socket. A duel can easily be idle for more
                    # than three minutes; timing this connection out removes the
                    # player from STATE.online and makes the 0x2009 result push fail.
                    # read_frame still returns/raises immediately when the peer
                    # actually disconnects.
                    packet = await read_frame(self.reader)
                else:
                    # Gate is only a short-lived hand-off connection.
                    packet = await asyncio.wait_for(
                        read_frame(self.reader),
                        timeout=180,
                    )

                log.info(
                    "[%s] RAW incoming packet (%d bytes): %s",
                    self.service,
                    len(packet),
                    packet[:128].hex(" "),
                )

                message, _ = decode_message(packet)

                fields = message.get("fields", {})
                request_id = fields.get("request")

                log.info(
                    "[%s] Request %s fields=%r items=%r",
                    self.service,
                    hex(request_id) if isinstance(request_id, int) else None,
                    fields,
                    message.get("items", []),
                )

                if not isinstance(request_id, int):
                    continue

                if self.service == "Front":
                    await self.handle_front(
                        request_id,
                        message,
                    )

        except (
            asyncio.TimeoutError,
            asyncio.IncompleteReadError,
            ConnectionError,
        ):
            log.info(
                "[%s] Disconnected or timed out",
                self.service,
            )

        except Exception:
            log.exception(
                "[%s] Session error",
                self.service,
            )

        finally:
            self.closed = True

            if (
                self.selected_player is not None
                and STATE.online.get(self.selected_player) is self
            ):
                STATE.online.pop(
                    self.selected_player,
                    None,
                )
                notify_friend_presence(self.selected_player)
                player_left(self.selected_player)

            if self.room_id is not None:
                STATE.chat_rooms.get(
                    self.room_id,
                    {},
                ).get(
                    "members",
                    set(),
                ).discard(self.selected_player)

            STATE.save()

            self.writer.close()

            try:
                await self.writer.wait_closed()
            except (ConnectionError, OSError):
                pass

            log.info(
                "[%s] Connection closed",
                self.service,
            )

    # 0x1F4A: creates a player character (unique name and index, up to 4).
    async def create_player(self, fields):
        name = fields.get("pname")
        index = fields.get("pindex")
        if not isinstance(name, str) or not isinstance(index, int):
            await self.send_message(0x2263)
            return
        name = name.strip()
        if (
            not 1 <= len(name) <= 16
            or len(self.account.players) >= MAX_PLAYERS
            or name.lower() == SERVER_NAME.lower()
        ):
            await self.send_message(0x2263)
            return
        if any(
            p["pname"].lower() == name.lower() or p["pindex"] == index
            for p in self.account.players
        ):
            await self.send_message(0x2263)
            return
        new_id = max((p["player_id"] for p in self.account.players), default=0) + 1
        self.account.players.append(make_player(new_id, name, index))
        STATE.save()
        await self.send_message(0x2262)

    # 0x1F4B: deletes a character (never the last one) and takes it out of its team.
    async def delete_player(self, fields):
        player_id = fields.get("player_id")
        player = self.account.find_player(player_id)
        if player is None or len(self.account.players) <= 1:
            await self.send_message(0x2265)
            return
        self.account.players.remove(player)
        team_drop_member(player_id)
        player_left(player_id)
        if self.selected_player == player_id:
            STATE.online.pop(player_id, None)
            self.selected_player = None
        STATE.save()
        await self.send_message(0x2264)

    # 0x1F4C: picks the character to play; registers it online.
    async def select_player(self, fields):
        player_id = fields.get("player_id")
        player = self.account.find_player(player_id)
        if player is None:
            return
        if (
            self.selected_player is not None
            and STATE.online.get(self.selected_player) is self
        ):
            STATE.online.pop(self.selected_player, None)
            player_left(self.selected_player)
        self.selected_player = player_id
        STATE.online[player_id] = self
        if player.get("flag"):
            self.country = player["flag"]
        await self.send_message(0x2266)
        notify_friend_presence(player_id)

    # 0x2CEE: re-sends the selected player's record.
    async def refresh_player(self):
        player = self.player()
        if player is None:
            await self.send_message(0x2CF4)
            return
        await self.send_message(
            0x2CF3, items=[make_player_record(player, self.country)]
        )

    # 0x2CEF: saves the player's profile edits (comments, speech, avatar).
    async def update_player(self, message):
        player = self.player()
        if player is None:
            await self.send_message(0x2CF6)
            return
        fields = message["fields"]
        if message["items"]:
            nested = record_fields(message["items"][0])
            if "avatar1" in nested:
                fields = nested
        avatar = fields.get("avatar1")
        if not isinstance(avatar, bytes) or len(avatar) > 256:
            await self.send_message(0x2CF6)
            return
        player["avatar1"] = avatar
        if isinstance(fields.get("title"), int):
            player["title"] = fields["title"]
        for i in range(2):
            key = f"comment{i:02d}"
            if isinstance(fields.get(key), str):
                player[key] = clip_text(fields[key], 200)
        for i in range(23):
            key = f"speech{i:02d}"
            if isinstance(fields.get(key), str):
                player[key] = clip_text(fields[key], 200)
        STATE.save()
        await self.send_message(0x2CF5)

    async def rate_player(self, fields):
        """0x2CED {eval_id, eval_data} -> 0x2CF1 (0x2CF2 {error_code}).

        The evaluation was asked for by 0x2CEC after a duel between players:
        it counts once, from the rater it names, with one of the five button
        values (-10, -5, 0, 5, 10; sent as a u32, so -10 arrives huge).
        """
        value = as_int(fields.get("eval_data"))
        if value >= 0x80000000:
            value -= 0x100000000
        evaluation = STATE.evaluations.get(as_int(fields.get("eval_id")))
        rated = STATE.player(evaluation["rated"]) if evaluation else None
        if (
            evaluation is None
            or evaluation["rater"] != self.selected_player
            or rated is None
            or value not in EVALUATION_VALUES
        ):
            await self.send_message(0x2CF2, {"error_code": 700})
            return
        del STATE.evaluations[as_int(fields.get("eval_id"))]
        STATE.ratings.setdefault(self.selected_player, {})[evaluation["rated"]] = value
        rated["eval_num"] = int(rated.get("eval_num", 0)) + 1
        rated["eval_total"] = int(rated.get("eval_total", 0)) + value
        STATE.save()
        await self.send_message(0x2CF1)

    # A player as a search result row (record, duel and event status, team).
    def search_entry(self, player_id):
        return duel_fields(player_id, self._search_entry_base(player_id))

    def _search_entry_base(self, player_id):
        player = STATE.player(player_id)
        session = STATE.online.get(player_id)
        team_id, team = team_of(player_id)
        return {
            "player_id": player_id,
            "pname": player["pname"],
            "dlv": player["dlv"],
            "n_win": int(player.get("n_win", 0)),
            "n_lose": int(player.get("n_lose", 0)),
            "n_draw": int(player.get("n_draw", 0)),
            "duel_id": 0,
            "event_score": 0,
            "duel_status": 0,
            "tprank": 0,
            "duel_match_type": 0,
            "world_evid": 0,
            "official_evid": 0,
            "user_evid": (uev_of_player(player_id) or {}).get("event_id", 0),
            "userevent_remain": 1 if uev_of_player(player_id) else 0,
            "team_id": team_id or 0,
            "team_name": team["name"] if team else "",
            "team_authority": team["members"].get(player_id, 0) if team else 0,
            "country": session.country if session else "GB",
            "evallevel": eval_level(player),
        }

    async def search_player(self, fields):
        """0x2CF0 -> 0x2CF7 {result_number} + items. Filters follow the
        search_flag bits of the protocol; paging (base_point, front_num) is a guess."""
        me = self.selected_player
        flag = as_int(fields.get("search_flag"), 1)
        base = as_int(fields.get("base_point"))
        front = as_int(fields.get("front_num"), 100) or 100

        if flag & 0x40000:
            target = as_int(fields.get("player_id"))
            ids = [target] if STATE.player(target) is not None else []
            entries = [self.search_entry(pid) for pid in ids]
            await self.send_message(0x2CF7, {"result_number": len(entries)}, entries)
            return

        if flag & 0x20 and not flag & (0x40 | 0x80 | 0x20000):
            # The Team tab: the player's own team, themselves included.
            _, my_team_data = team_of(me)
            ids = [
                p
                for p in (my_team_data or {"members": {}})["members"]
                if STATE.player(p)
            ]
            await self.send_message(
                0x2CF7,
                {"result_number": len(ids)},
                [self.search_entry(p) for p in ids[base : base + front]],
            )
            return

        if flag & (0x2000 | 0x4000 | 0x8000):
            await self.send_message(0x2CF7, {"result_number": 0}, [])
            return

        community = flag & (0x40 | 0x80 | 0x20 | 0x20000)
        my_team, _ = team_of(me)
        name = fields.get("pname", "")
        name = name.lower() if isinstance(name, str) else ""
        lang_mask = as_int(fields.get("lang"))
        country = fields.get("country", "")
        eval_mask = as_int(fields.get("eval_level"))
        low = as_int(fields.get("min_level"))
        high = as_int(fields.get("max_level"), 0xFFFF)

        matches = []
        for player_id in sorted(STATE.online):
            player = STATE.player(player_id)
            if player is None or player_id == me:
                continue
            if flag & 0x1E00 and not duel_status_fits(player_id, flag):
                continue
            if flag & 0x2 and name and name not in player["pname"].lower():
                continue
            if flag & 0x10 and not low <= player["dlv"] <= high:
                continue
            session = STATE.online[player_id]
            if flag & 0x4 and not lang_mask >> session.lang & 1:
                continue
            if flag & 0x8 and country and session.country != country:
                continue
            if flag & 0x100 and not eval_mask >> eval_level(player) & 1:
                continue
            if community:
                in_group = (
                    (flag & 0x40 and player_id in self.friend_set(me))
                    or (flag & 0x80 and player_id in self.ignore_set(me))
                    or (
                        flag & 0x20
                        and my_team is not None
                        and STATE.player_teams.get(player_id) == my_team
                    )
                    or (
                        flag & 0x20000
                        and self.room_id is not None
                        and session.room_id == self.room_id
                    )
                )
                if not in_group:
                    continue
            matches.append(player_id)

        page = matches[base : base + front]
        await self.send_message(
            0x2CF7,
            {"result_number": len(matches)},
            [self.search_entry(player_id) for player_id in page],
        )

    # 0x1F4E: the player's decks.
    async def deck_list(self):
        """Send the fixed ten-deck catalogue in the required pre-duel order."""
        player = self.player()
        if player is None:
            return

        # The client uses the holder's deck_id as an identity, so preserve the
        # real preset IDs where possible and remap any collision for the wire.
        ordered_decks = []
        if len(GAME.official_decks) != 9:
            log.warning(
                "[Deck] Expected 9 official pre-duel decks, loaded %d",
                len(GAME.official_decks),
            )

        # OFFICIAL_DECKS is loaded in the requested Jaden/Yugi/Yusei order.
        official_by_name = {
            name.casefold(): preset for name, preset in GAME.official_decks
        }

        def find_official(prefix, title):
            expected = f"{prefix} - {title}".casefold()
            preset = official_by_name.get(expected)
            if preset is None:
                # Match by duelist and title fragments in case the game text
                # contains minor punctuation/spacing differences.
                preset = next(
                    (
                        deck
                        for name, deck in GAME.official_decks
                        if name.casefold().startswith(prefix.casefold() + " - ")
                        and title.casefold() in name.casefold()
                    ),
                    None,
                )
            if preset is None:
                log.error(
                    "[Deck] Required pre-duel deck is missing: %s - %s",
                    prefix,
                    title,
                )
                return
            ordered_decks.append(
                preset_as_deck(preset, preset.deck_id, f"{prefix} - {title}")
            )

        find_official("Jaden", "Elemental Heroes on parade!")
        find_official("Jaden", "New Powers")
        find_official("Jaden", "Solidarity of the Elemental Heroes")

        if GAME.starter_deck is not None:
            ordered_decks.append(
                preset_as_deck(GAME.starter_deck, STARTER_DECK_ID, STARTER_DECK_NAME)
            )
        else:
            log.error("[Deck] Required pre-duel deck is missing: %s", STARTER_DECK_NAME)

        find_official("Yugi", "Attack of the Ancients")
        find_official("Yugi", "Miracle Magic")
        find_official("Yugi", "Slifer the Lightning")
        find_official("Yusei", "Evolving Bonds")
        find_official("Yusei", "Power of Bonds")
        find_official("Yusei", "Regained Bonds")

        used_ids = set()
        wire_items = []
        remapped = []
        for index, deck in enumerate(ordered_decks):
            wire_id = int(deck.deck_id)
            if wire_id in used_ids:
                wire_id = 0x60000000 + index
                while wire_id in used_ids:
                    wire_id += 1
                remapped.append((deck.deck_name, int(deck.deck_id), wire_id))
            used_ids.add(wire_id)
            record = deck.record()
            record.fields["deck_id"] = wire_id
            wire_items.append(record)

        log.info(
            "[Deck] Pre-duel catalogue for player %s: %d/%d required decks",
            self.selected_player,
            len(wire_items),
            10,
        )
        if remapped:
            log.info("[Deck] Remapped duplicate holder IDs: %r", remapped)
        await self.send_message(0x22C8, items=wire_items)

    # 0x1F4F: saves a deck; with the NPC duel's id in the request it also builds that duel (the
    # player's deck against the NPC's preset).
    async def deck_update(self, message):
        player = self.player()

        if player is None or not message.get("items"):
            await self.send_message(0x22CA)
            return

        try:
            deck = Deck.from_record(message["items"][0])
        except Exception:
            log.exception("[Deck] Failed to read uploaded deck")
            await self.send_message(0x22CB)
            return

        if not deck.deck_name:
            await self.send_message(0x22CA)
            return

        fields = message.get("fields", {})

        match = (
            PVP_MATCHES.get(fields.get("duel_id")) if fields.get("duel_id") else None
        )
        if match is not None and self.selected_player in match["players"]:
            if not pvp_store_deck(match, self.selected_player, deck):
                await self.send_message(0x22CB)
                return
        elif self.npc_duel_id is not None and fields.get("duel_id") == self.npc_duel_id:
            if self.npc_id is None or FRONT_MATCHMAKER is None:
                log.error(
                    "[NPC] Cannot create duel: npc_id=%s, matchmaking=%s",
                    self.npc_id,
                    FRONT_MATCHMAKER is not None,
                )
                await self.send_message(0x22CB)
                return

            if not self.npc_native_duel_id:
                npc_preset = GAME.find_npc_deck(self.npc_id)
                if (
                    npc_preset is not None
                    and GAME.find_npc_deck(self.npc_id, exact=True) is None
                ):
                    log.warning(
                        "[NPC] NPC %s has no deck in this game data; playing stand-in deck %s",
                        self.npc_id,
                        npc_preset.deck_id,
                    )

                if npc_preset is None:
                    log.error(
                        "[NPC] No preset deck found for NPC %s",
                        self.npc_id,
                    )
                    await self.send_message(0x22CB)
                    return

                player_payload = {
                    "main": deck.main,
                    "extra": deck.extra,
                    "side": deck.side,
                }

                npc_payload = preset_payload(npc_preset)
                npc_virtual_id = NPC_VIRTUAL_BASE + self.npc_id

                try:
                    log.info(
                        "[NPC] Creating native duel: player=%s, NPC=%s",
                        self.selected_player,
                        self.npc_id,
                    )

                    self.npc_native_duel_id = FRONT_MATCHMAKER.duel_manager.create_duel(
                        player1_id=self.selected_player,
                        player2_id=npc_virtual_id,
                        deck1=player_payload,
                        deck2=npc_payload,
                        npc_player_id=npc_virtual_id,
                    )

                    log.info(
                        "[NPC] Native duel successfully created: %s",
                        self.npc_native_duel_id,
                    )

                except Exception:
                    log.exception(
                        "[NPC] Native duel creation failed " "(player=%s, NPC=%s)",
                        self.selected_player,
                        self.npc_id,
                    )
                    await self.send_message(0x22CB)
                    return

        decks = player.setdefault("decks", [])

        if fields.get("update_type", 0) == 1 and deck.deck_name not in preset_names():
            decks[:] = [old for old in decks if old.deck_name != deck.deck_name]

            decks.append(deck)

            if len(decks) > MAX_DECKS:
                decks.pop(0)

        try:
            STATE.save()
        except Exception:
            log.exception("[Deck] Failed to save player deck")
            await self.send_message(0x22CB)
            return

        await self.send_message(0x22CA)

        # A deck that can't duel: say why in the chat (once per deck as it is).
        try:
            if GAME.loaded:
                view = DeckView(
                    deck.deck_name,
                    rows_of(deck.main),
                    rows_of(deck.extra),
                    rows_of(deck.side),
                    "saved",
                )
                lines = deck_problem_lines(player, view)
                seen = self.__dict__.setdefault("_deck_told", set())
                key = (deck.deck_name, deck.main, deck.extra, deck.side)
                if lines and key not in seen:
                    seen.add(key)
                    for line in lines:
                        await self.send_message(
                            0x2455, items=[chat_note(line, SERVER_NAME)]
                        )
        except Exception:
            log.exception("[Deck] Could not explain the deck's problems")

    # 0x1F50: deletes a deck.
    async def deck_delete(self, fields):
        player = self.player()
        if player is None:
            return
        name = fields.get("deck_name", "")
        if isinstance(name, str):
            player["decks"] = [
                deck for deck in player.get("decks", []) if deck.deck_name != name
            ]
        STATE.save()
        await self.send_message(0x22CC)

    # The player's friend ids (created on demand).
    def friend_set(self, player_id):
        return STATE.friends.setdefault(player_id, set())

    # The player's ignore-list ids (created on demand).
    def ignore_set(self, player_id):
        return STATE.ignored.setdefault(player_id, set())

    # Friend (0x24B8) or ignore (0x24C1) list.
    async def social_list(self, request_id):
        if request_id == 0x24B8:
            await self.send_message(
                0x251C, items=friend_list_items(self.selected_player)
            )
        else:
            await self.send_message(
                0x252A, items=ignore_list_items(self.selected_player)
            )

    # Friend requests, answers, cancels, removal and ignore/unignore.
    async def social_action(self, request_id, fields):
        me = self.selected_player
        mine = self.player()
        target = as_int(fields.get("to_id"))
        other = STATE.player(target)

        if mine is None:
            return

        friends = self.friend_set(me)
        ignored = self.ignore_set(me)

        if request_id == 0x24B9:
            if other is None or target == me:
                await self.send_message(0x251F, {"error_code": 700})
            elif target not in STATE.online:
                await self.send_message(0x251F, {"error_code": 112})
            elif len(friends) >= MAX_FRIENDS:
                await self.send_message(0x251F, {"error_code": 110})
            elif target in friends or STATE.friend_requests.get(target):
                await self.send_message(0x251F, {"error_code": 106})
            else:
                STATE.friend_requests.setdefault(target, set()).add(me)
                await self.send_message(0x251E)
                STATE.online_push(
                    target, 0x24BA, {"from_id": me, "from_name": mine["pname"]}
                )
            return

        if request_id == 0x24BB:
            pending = STATE.friend_requests.setdefault(me, set())
            answer = as_int(fields.get("answer"), 1)
            if other is None or target not in pending:
                await self.send_message(0x2523, {"error_code": 700})
                return
            pending.discard(target)
            if answer == 2:
                friends.add(target)
                self.friend_set(target).add(me)
                STATE.save()
            await self.send_message(
                0x2522,
                {
                    "answer": answer,
                    "friend_id": target,
                    "friend_name": other["pname"],
                },
            )
            STATE.online_push(
                target,
                0x24BC,
                {"answer": answer, "friend_id": me, "friend_name": mine["pname"]},
            )
            return

        if request_id == 0x24BD:
            for waiting_id, pending in list(STATE.friend_requests.items()):
                if me in pending:
                    pending.discard(me)
                    STATE.online_push(waiting_id, 0x24BE)
            await self.send_message(0x2524)
            return

        if request_id == 0x24BF:
            if other is None:
                await self.send_message(0x2529, {"error_code": 700})
                return
            friends.discard(target)
            self.friend_set(target).discard(me)
            STATE.save()
            await self.send_message(0x2528, {"to_id": target})
            STATE.online_push(target, 0x2528, {"to_id": me})
            return

        if request_id == 0x24C2:
            if other is None or target == me:
                await self.send_message(0x252D, {"error_code": 700})
                return
            ignored.add(target)
            STATE.save()
            await self.send_message(
                0x252C, {"to_id": target, "to_name": other["pname"]}
            )
            return

        if request_id == 0x24C3:
            ignored.discard(target)
            STATE.save()
            await self.send_message(0x252E, {"to_id": target})
            return

    # 0x2582: delivers and clears the mailbox.
    async def mail_fetch(self):
        mailbox = STATE.mailboxes.setdefault(self.selected_player, [])
        items = [mail_record(mail) for mail in mailbox]
        mailbox.clear()
        STATE.save()
        await self.send_message(0x2586, items=items)

    # 0x2580: sends a D-Mail to a player or, with type 3, to the sender's team.
    async def mail_send(self, fields):
        sender = self.player()
        if sender is None:
            return

        # A mute covers D-Mail too: "a transmission error", as the game has no text for a mute.
        if mute_of(self.selected_player) is not None:
            await self.send_message(0x2585, {"error_code": 700})
            return

        mail_type = as_int(fields.get("mail_type"))
        title = fields.get("title", "")
        body = fields.get("body", "")
        title = title[:MAIL_TITLE_MAX] if isinstance(title, str) else ""
        body = body[:MAIL_BODY_MAX] if isinstance(body, str) else ""

        if mail_type == 3:
            team_id, team = team_of(self.selected_player)
            if team is None:
                await self.send_message(0x2585, {"error_code": 700})
                return
            recipients = [pid for pid in team["members"] if pid != self.selected_player]
            team_name = team.get("name", "")
        else:
            team_id, team_name = 0, ""
            to_id = as_int(fields.get("to_id"))
            if STATE.player(to_id) is None:
                await self.send_message(0x2585, {"error_code": 301})
                return
            recipients = [to_id]

        sent = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S")
        first_id = STATE.next_mail_id

        for recipient_id in recipients:
            recipient = STATE.player(recipient_id)
            if recipient is None:
                continue
            STATE.mailboxes.setdefault(recipient_id, []).append(
                {
                    "mail_id": STATE.next_mail_id,
                    "mail_type": 3 if mail_type == 3 else 0,
                    "from_id": self.selected_player,
                    "from_name": sender["pname"],
                    "to_id": recipient_id,
                    "to_name": recipient["pname"],
                    "title": title,
                    "body": body,
                    "send_date": sent,
                    "team_id": team_id or 0,
                    "team_name": team_name,
                }
            )
            STATE.next_mail_id += 1
            STATE.online_push(recipient_id, 0x2581)

        STATE.save()
        await self.send_message(0x2584, {"mail_id": first_id})

    # 0x2135: the chat rooms.
    async def room_list(self):

        rooms = [
            {
                "id": room_id,
                "name": room["name"],
                "capacity": 50,
                "num": len(room.get("members", ())),
                "region": 0,
                "status": 0,
                "type": 0,
            }
            for room_id, room in sorted(STATE.chat_rooms.items())
        ]
        await self.send_message(0x2458, {"lang": 1}, rooms)

    # 0x2136: joins a chat room.
    async def enter_room(self, fields):
        room_id = as_int(fields.get("room_id"))
        if room_id not in STATE.chat_rooms:
            await self.send_message(0x245B, {"error_code": 1})
            return
        if self.room_id is not None:
            STATE.chat_rooms.get(self.room_id, {}).get("members", set()).discard(
                self.selected_player
            )
        STATE.chat_rooms[room_id].setdefault("members", set()).add(self.selected_player)
        self.room_id = room_id
        await self.send_message(0x245A, {"room_id": room_id})

    # 0x2137: leaves the chat room.
    async def leave_room(self):
        if self.room_id is not None:
            STATE.chat_rooms.get(self.room_id, {}).get("members", set()).discard(
                self.selected_player
            )
        self.room_id = None
        await self.send_message(0x245C)

    async def chat_message(self, message):
        """0x2134: the fields sit in one item (tag 10): chat_str, chat_type and
        to_id (room id / team id) or to_name (whisper)."""
        sender = self.player()
        if sender is None:
            return

        data = dict(message.get("fields", {}))
        for item in message.get("items", []):
            data.update(record_fields(item))

        text = clip_text(data.get("chat_str", ""), 512)

        # A command to the server (/p Server COMMAND or !COMMAND) is answered to the sender alone, even when muted.
        command = parse_chat_command(text, data.get("to_name"))
        if command is not None:
            try:
                lines = run_chat_command(self, sender, *command)
            except Exception:
                log.exception("[Chat] The command %r failed", command)
                lines = ["That command failed; the host can see why in the server log."]
            await self.send_message(0x2456)
            for line in lines:
                await self.send_message(0x2455, items=[chat_note(line, SERVER_NAME)])
            return

        # A muted player's lines go nowhere; they are told why in their own chat window.
        mute = mute_of(self.selected_player)
        if mute is not None:
            await self.send_message(0x2456)
            await self.send_message(0x2455, items=[chat_note(mute_notice(mute))])
            return
        chat_type = as_int(data.get("chat_type"), 1)

        if not text:
            await self.send_message(0x2457, {"error_code": 700})
            return

        recipients = set()
        if chat_type == 3:
            _, team = team_of(self.selected_player)
            if team is not None:
                recipients = set(team["members"])
        elif isinstance(data.get("to_name"), str) and data["to_name"]:
            wanted = data["to_name"].lower()
            for player_id in STATE.online:
                player = STATE.player(player_id)
                if player and player["pname"].lower() == wanted:
                    recipients = {player_id, self.selected_player}
                    break
            if not recipients:
                await self.send_message(0x2457, {"error_code": 112})
                return
        else:
            if self.room_id is None:
                await self.send_message(0x2457, {"error_code": 700})
                return
            recipients = set(
                STATE.chat_rooms.get(self.room_id, {}).get("members", set())
            )

        recipients.add(self.selected_player)
        line = {
            "from_id": self.selected_player,
            "pname": sender["pname"],
            "chat_type": chat_type,
            "chat_str": text,
        }
        for player_id in recipients:
            STATE.online_push(player_id, 0x2455, items=[dict(line)])

        await self.send_message(0x2456)

    # 0x177A: the official event list (one configurable entry).
    async def event_list(self, fields):
        entry = {"event_type": EVENT_TYPE, "event_id": EVENT_ID, "status": EVENT_STATUS}
        if EVENT_LAYOUT == "fields":
            await self.send_message(0x177B, entry)
        elif EVENT_LAYOUT == "empty":
            await self.send_message(0x177B, {"result_number": 0})
        else:
            await self.send_message(0x177B, items=[entry])

    # Announces the NPC duel server (0x1839 and/or 0x22C4).
    async def announce_duel(self):
        if self.npc_duel_id is None or not self.npc_native_duel_id:
            await self.send_message(0x183A)
            return
        player = self.player() or {}
        avatar = player.get("avatar1", b"\x00" * 82)
        opponent_name, opponent_avatar = "NPC", b"\x00" * len(avatar)
        match = PVP_MATCHES.get(self.npc_duel_id)
        if match is not None:  # a player's duel: show the opponent
            rival = STATE.player(
                next((p for p in match["players"] if p != self.selected_player), 0)
            )
            if rival is not None:
                opponent_name = rival["pname"]
                opponent_avatar = rival.get("avatar1", opponent_avatar)
        fields, items = duel_announce_payload(
            FRONT_ADDRESS,
            DUEL_PORT,
            self.npc_duel_id,
            opponent_name,
            avatar_1=avatar,
            avatar_2=opponent_avatar,
        )
        if DUEL_ANNOUNCE in ("both", "1839"):
            await self.send_message(0x1839, fields, items)
        if DUEL_ANNOUNCE in ("both", "22c4"):
            await self.send_message(
                0x22C4, items=[duel_data_item(FRONT_ADDRESS, DUEL_PORT)]
            )

    # 0x2710: the NPCs and their levels.
    async def npc_roster(self):

        if "roster" in LEGACY:
            await self.send_message(
                0x2711,
                items=[
                    {
                        "npc_type": min((i - 120) // 3, 2),
                        "npc_id": i,
                        "need_ex": 100 * ((i % 3) + 1),
                    }
                    for i in range(120, 195)
                ],
            )
            return
        items = []
        for first_id in range(120, 195, 3):
            index = (first_id - 120) // 3
            npc_type = 0 if index < 9 else 1 if index < 17 else 2
            for level in range(3):
                # List only NPCs that have a preset deck: the others cannot be
                # played (the duel fails with "No preset deck found").
                if GAME.decks and GAME.find_npc_deck(first_id + level) is None:
                    continue
                items.append(
                    {
                        "npc_type": npc_type,
                        "npc_id": first_id + level,
                        "need_ex": 100 * (level + 1),
                    }
                )
        await self.send_message(0x2711, items=items)

    # 0x2AFB: the player's team (0x2B13), or 0x2B14 404 without one.
    async def team_info(self):
        team_id, team = team_of(self.selected_player)
        if team is None:

            await self.send_message(0x2B14, {"error_code": 404})
            return
        leader = next(
            (
                STATE.player(pid)["pname"]
                for pid, authority in team["members"].items()
                if authority == 2 and STATE.player(pid)
            ),
            "",
        )
        await self.send_message(
            0x2B13,
            {
                "team_id": team_id,
                "team_name": team["name"],
                "level": 1,
                "leader_name": leader,
                "created": team.get("created", "2010-03-23 00:00:00"),
                "season_score": 0,
                "score": 0,
            },
        )

    # 0x2AFD: the team's members (0x2B17), or 0x2B18 without a team.
    async def team_members(self):
        team_id, team = team_of(self.selected_player)
        if team is None:
            await self.send_message(0x2B18, {"error_code": 404})
            return
        items = [
            {
                "member_id": pid,
                "member_name": STATE.player(pid)["pname"],
                "login_flag": 1 if pid in STATE.online else 0,
                "authority": authority,
            }
            for pid, authority in team["members"].items()
            if STATE.player(pid)
        ]
        await self.send_message(0x2B17, items=items)

    # ------------------------------------------------------------------
    # Teams: forming, inviting, answering, leaving, removing, authority
    # ------------------------------------------------------------------

    async def team_form(self, fields):
        """0x2AF9 {team_name} -> 0x2B0F {team_name}; 0x2B10 {error_code}:
        409 the name is taken, 808 bad characters, 700 anything else."""
        me = self.selected_player
        name = fields.get("team_name")
        name = name.strip() if isinstance(name, str) else ""

        if me is None or not self.account.premium or team_of(me)[1] is not None:
            await self.send_message(0x2B10, {"error_code": 700})
            return
        if not valid_team_name(name):
            await self.send_message(0x2B10, {"error_code": 808})
            return
        if team_name_taken(name):
            await self.send_message(0x2B10, {"error_code": 409})
            return

        team_id = STATE.next_team_id
        STATE.next_team_id += 1
        STATE.teams[team_id] = {
            "name": name,
            "created": datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S"),
            "members": {me: TEAM_LEADER},
        }
        STATE.player_teams[me] = team_id
        STATE.save()
        await self.send_message(0x2B0F, {"team_name": name})

    async def team_invite(self, fields):
        """0x2AFE {to_id} -> 0x2B19; the invited player's bell gets 0x2AFF.
        0x2B1A {error_code}: 106 the player is in a team or already invited,
        700 anything else (offline, no right to invite)."""
        me = self.selected_player
        target = as_int(fields.get("to_id"))
        team_id, team = team_of(me)
        mine = self.player()

        async def refuse(code):
            await self.send_message(0x2B1A, {"error_code": code})

        if (
            mine is None
            or team is None
            or team["members"].get(me, TEAM_MEMBER) < TEAM_SUBLEADER
            or target == me
            or STATE.player(target) is None
            or target not in STATE.online
        ):
            await refuse(700)
        elif team_of(target)[1] is not None or target in STATE.team_invites:
            await refuse(106)
        else:
            STATE.team_invites[target] = me
            await self.send_message(0x2B19)
            STATE.online_push(
                target,
                0x2AFF,
                {
                    "from_id": me,
                    "from_name": mine["pname"],
                    "team_id": team_id,
                    "team_name": team["name"],
                },
            )

    async def team_cancel_invite(self):
        """0x2B02 (bare) -> 0x2B1F; every invited player's bell clears (0x2B03)."""
        me = self.selected_player
        for invitee, inviter in list(STATE.team_invites.items()):
            if inviter == me:
                del STATE.team_invites[invitee]
                STATE.online_push(invitee, 0x2B03)
        await self.send_message(0x2B1F)

    async def team_answer(self, fields):
        """0x2B00 {to_id: the inviter, team_id, answer: 2 yes / 1 no} -> 0x2B1D
        (0x2B1E {error_code} for a stale invitation). The inviter gets 0x2B01
        {answer}; on a yes the members get 0x2B08 {member_name}."""
        me = self.selected_player
        mine = self.player()
        inviter = as_int(fields.get("to_id"))
        wanted_team = as_int(fields.get("team_id"))
        answer = as_int(fields.get("answer"), 1)

        team_id, team = team_of(inviter)
        valid = (
            mine is not None
            and STATE.team_invites.get(me) == inviter
            and team is not None
            and (not wanted_team or wanted_team == team_id)
            and team_of(me)[1] is None
        )
        STATE.team_invites.pop(me, None)
        if not valid:
            await self.send_message(0x2B1E, {"error_code": 700})
            return

        if answer == 2:
            team["members"][me] = TEAM_MEMBER
            STATE.player_teams[me] = team_id
            STATE.save()
        await self.send_message(0x2B1D)
        STATE.online_push(inviter, 0x2B01, {"answer": 2 if answer == 2 else 1})
        if answer == 2:
            team_push(team, 0x2B08, {"member_name": mine["pname"]}, skip={me})

    async def team_disband_request(self):
        """0x2AFA {player_id} (the leader) -> 0x2B11 (0x2B12 {error_code});
        the others get 0x2B07 {team_name} and lose the team."""
        me = self.selected_player
        team_id, team = team_of(me)
        if team is None or team["members"].get(me) != TEAM_LEADER:
            await self.send_message(0x2B12, {"error_code": 700})
            return
        await self.send_message(0x2B11)
        team_push(team, 0x2B07, {"team_name": team["name"]}, skip={me})
        team_disband(team_id)

    async def team_remove(self, fields):
        """0x2B05 {to_id} -> 0x2B25 (0x2B26 {error_code}). The leader removes
        anyone, a subleader only plain members. Everyone, the one removed
        too, gets 0x2B0A {admin_name, member_name}."""
        me = self.selected_player
        mine = self.player()
        target = as_int(fields.get("to_id"))
        team_id, team = team_of(me)
        mine_auth = team["members"].get(me, TEAM_MEMBER) if team else TEAM_MEMBER
        target_auth = team["members"].get(target) if team else None

        if (
            mine is None
            or team is None
            or target == me
            or target_auth is None
            or mine_auth < TEAM_SUBLEADER
            or mine_auth <= target_auth
        ):
            await self.send_message(0x2B26, {"error_code": 700})
            return
        await self.send_message(0x2B25)
        team_push(
            team,
            0x2B0A,
            {"admin_name": mine["pname"], "member_name": uev_name(target)},
        )
        team_drop_member(target)

    async def team_leave(self):
        """0x2B04 (bare, not the leader) -> 0x2B23 (0x2B24 {error_code});
        the others get 0x2B09 {member_name}."""
        me = self.selected_player
        mine = self.player()
        team_id, team = team_of(me)
        if mine is None or team is None or team["members"].get(me) == TEAM_LEADER:
            await self.send_message(0x2B24, {"error_code": 700})
            return
        await self.send_message(0x2B23)
        team_push(team, 0x2B09, {"member_name": mine["pname"]}, skip={me})
        team_drop_member(me)

    async def team_authority(self, fields):
        """0x2B06 {to_id, authority} (the leader) -> 0x2B27 (0x2B28 {error_code}).
        1 subleader, 0 back to member, 2 hands the leadership over (the old
        leader becomes a member, a guess). Everyone gets 0x2B0B {authority, to_name}."""
        me = self.selected_player
        target = as_int(fields.get("to_id"))
        authority = as_int(fields.get("authority"), -1)
        team_id, team = team_of(me)

        if (
            team is None
            or team["members"].get(me) != TEAM_LEADER
            or target == me
            or target not in team["members"]
            or authority not in (TEAM_MEMBER, TEAM_SUBLEADER, TEAM_LEADER)
        ):
            await self.send_message(0x2B28, {"error_code": 700})
            return
        team["members"][target] = authority
        if authority == TEAM_LEADER:
            team["members"][me] = TEAM_MEMBER
        STATE.save()
        await self.send_message(0x2B27)
        team_push(team, 0x2B0B, {"authority": authority, "to_name": uev_name(target)})

    # ------------------------------------------------------------------
    # Trade and rental scenes: invitations shared by both kinds
    # ------------------------------------------------------------------

    def active_scene(self, kind):
        """The scene of this kind the selected player sits in, or None."""
        scene = STATE.scenes.get(self.selected_player)
        return scene if scene is not None and scene["kind"] == kind else None

    async def send_collection(self):
        """The player's trunk (9000 = 0x2328) alone, as after a finished trade."""
        player = self.player()
        if player is None:
            return
        cards, no_trade = build_trunk(player)
        await self.send_message(0x2328, items=[{"cards": cards, "noTrade": no_trade}])

    async def scene_invite(self, kind, fields):
        """Trade 0x2BC0 / rental 0x2C24 {to_id} -> {pname} (error {error_code 106}:
        "This player cannot receive another request."). The player's bell gets
        {from_id, from_name}. One scene at a time: nobody in a scene may invite or be invited.
        """
        ids = SCENE_IDS[kind]
        me = self.selected_player
        mine, target = self.player(), as_int(fields.get("to_id"))
        other = STATE.player(target)
        invites = STATE.scene_invites[kind]

        if (
            mine is None
            or other is None
            or target == me
            or target not in STATE.online
            or me in STATE.scenes
            or target in STATE.scenes
            or target in invites
        ):
            await self.send_message(ids["invite_err"], {"error_code": 106})
            return
        invites[target] = me
        await self.send_message(ids["invite_ok"], {"pname": other["pname"]})
        STATE.online_push(
            target, ids["invite_push"], {"from_id": me, "from_name": mine["pname"]}
        )

    async def scene_cancel_invite(self, kind):
        """Trade 0x2BC4 / rental 0x2C28 (bare): withdraws every invitation made."""
        ids = SCENE_IDS[kind]
        me = self.selected_player
        invites = STATE.scene_invites[kind]
        for invitee, inviter in list(invites.items()):
            if inviter == me:
                del invites[invitee]
                STATE.online_push(invitee, ids["cancel_push"])
        await self.send_message(ids["cancel_ok"])

    async def scene_answer(self, kind, fields):
        """Trade 0x2BC2 / rental 0x2C26 {to_id: the inviter, answer: 2 yes / 1 no}.

        A yes opens the scene on both; the inviter gets {answer} (2 opens
        its scene). If either side sits in a scene by now the answer reaches
        the inviter as a "no" and the answerer gets {error_code 106}.
        """
        ids = SCENE_IDS[kind]
        me = self.selected_player
        inviter = as_int(fields.get("to_id"))
        answer = as_int(fields.get("answer"), 1)
        invites = STATE.scene_invites[kind]

        if invites.get(me) != inviter:
            await self.send_message(ids["answer_err"], {"error_code": 106})
            return
        del invites[me]

        if answer == 2 and (
            me in STATE.scenes or inviter in STATE.scenes or inviter not in STATE.online
        ):
            STATE.online_push(inviter, ids["answer_push"], {"answer": 1})
            await self.send_message(ids["answer_err"], {"error_code": 106})
            return
        if answer == 2:
            new_scene(kind, inviter, me)
        await self.send_message(ids["answer_ok"])
        STATE.online_push(
            inviter, ids["answer_push"], {"answer": 2 if answer == 2 else 1}
        )

    async def scene_ready(self, kind):
        """Trade 0x2BD5 / rental 0x2C3E: this client's scene is open. Once both
        are, both get the start push. No scene: the error id."""
        ids = SCENE_IDS[kind]
        scene = self.active_scene(kind)
        if scene is None:
            await self.send_message(ids["ready_err"], {"error_code": 700})
            return
        scene["ready"].add(self.selected_player)
        await self.send_message(ids["ready_ok"])
        if len(scene["ready"]) == 2 and not scene["started"]:
            scene["started"] = True
            for player_id in scene["players"]:
                STATE.online_push(player_id, ids["start_push"])

    async def scene_leave(self, kind):
        """Trade 0x2BCB / rental 0x2C33: leaves the scene; the partner is told."""
        ids = SCENE_IDS[kind]
        scene = self.active_scene(kind)
        await self.send_message(ids["leave_ok"])
        if scene is not None:
            scene_end(scene, notify=scene_partner(scene, self.selected_player))

    # ------------------------------------------------------------------
    # Card trade (CardTrade.cpp, handler 0x4248F0)
    # ------------------------------------------------------------------

    async def trade_offer(self, fields):
        """0x2BC6 {main_list} -> 0x2BE1; the partner gets 0x2BCF {main_list}.
        0x2BE2 {error_code}: 502 no scene, 504 more cards than are owned.
        Changing an offer withdraws both Ready marks and final answers."""
        scene = self.active_scene("trade")
        me = self.selected_player
        if scene is None:
            await self.send_message(0x2BE2, {"error_code": 502})
            return
        rows = rows_of(fields.get("main_list"))
        if len(rows) > TRADE_OFFER_MAX or Counter(rows) - tradable_counts(me):
            await self.send_message(0x2BE2, {"error_code": 504})
            return
        scene["offers"][me] = rows
        scene["ok"].clear()
        scene["final"].clear()
        await self.send_message(0x2BE1)
        STATE.online_push(
            scene_partner(scene, me), 0x2BCF, {"main_list": pack_rows(rows)}
        )

    async def trade_seen(self):
        """0x2BC7: this scene has the partner's offer -> 0x2BE3; the offerer
        gets 0x2BCE and 0x2BD0 (the offer arrived)."""
        scene = self.active_scene("trade")
        if scene is None:
            await self.send_message(0x2BE4, {"error_code": 502})
            return
        await self.send_message(0x2BE3)
        partner = scene_partner(scene, self.selected_player)
        STATE.online_push(partner, 0x2BCE)
        STATE.online_push(partner, 0x2BD0)

    async def trade_status(self, fields):
        """0x2BC8 {status: 1 Ready to Trade on, 0 off} -> 0x2BE5; the partner gets
        0x2BD1 {status}; with both on, both get 0x2BD2 ("Execute Trade?")."""
        scene = self.active_scene("trade")
        me = self.selected_player
        if scene is None:
            await self.send_message(0x2BE6, {"error_code": 502})
            return
        status = 1 if as_int(fields.get("status")) == 1 else 0
        if status:
            scene["ok"].add(me)
        else:
            scene["ok"].discard(me)
            scene["final"].clear()
        await self.send_message(0x2BE5)
        STATE.online_push(scene_partner(scene, me), 0x2BD1, {"status": status})
        if len(scene["ok"]) == 2:
            for player_id in scene["players"]:
                STATE.online_push(player_id, 0x2BD2)

    async def trade_confirm(self, fields):
        """0x2BC9 {answer: 2 yes / 1 no} -> 0x2BE7 (0x2BE8 {503} before both
        Ready marks are on). Both yes: the cards change hands and both get
        0x2BCA {error_code 0, trade_result 1} and a new trunk. A no, or an
        offer that no longer holds, ends the trade unchanged: 0x2BCA with a
        non-zero error_code (the scene shows "Trade Cancelled" and closes)."""
        scene = self.active_scene("trade")
        me = self.selected_player
        if scene is None or len(scene["ok"]) < 2:
            await self.send_message(0x2BE8, {"error_code": 503})
            return
        answer = 2 if as_int(fields.get("answer")) == 2 else 1
        scene["final"][me] = answer
        await self.send_message(0x2BE7)

        first, second = scene["players"]
        if answer == 1:
            outcome = (503, 0)
        elif len(scene["final"]) < 2 or 1 in scene["final"].values():
            return  # waiting for the other answer
        elif execute_trade(
            first, scene["offers"][first], second, scene["offers"][second]
        ):
            outcome = (0, 1)
        else:
            outcome = (504, 0)

        for player_id in (first, second):
            STATE.online_push(
                player_id,
                0x2BCA,
                {
                    "error_code": outcome[0],
                    "own_status": 1,
                    "other_status": 1,
                    "trade_result": outcome[1],
                },
            )
        scene_end(scene)
        if outcome[1]:
            for player_id in (first, second):
                session = STATE.online.get(player_id)
                if session is not None:
                    asyncio.create_task(session.send_collection())

    # ------------------------------------------------------------------
    # Card rental (CardRental.cpp, handler 0x41C7E0)
    # The inviter is the lender, the one who accepts the borrower.
    # ------------------------------------------------------------------

    def rental_scene_for(self, lender_only=False):
        """The player's rental scene, or None (also for a borrower when lender_only)."""
        scene = self.active_scene("rental")
        if scene is None or (
            lender_only and scene["players"][0] != self.selected_player
        ):
            return None
        return scene

    async def rental_conditions(self, fields):
        """0x2C2B {type 0 Free / 1 Deck, days 1, 3, 7 or 14} (the lender) -> 0x2D5C
        (0x2D5D {error_code}); the borrower gets 0x2C39 {type, days}."""
        scene = self.rental_scene_for(lender_only=True)
        kind, days = as_int(fields.get("type"), -1), as_int(fields.get("days"), -1)
        if scene is None or kind not in (0, 1) or days not in RENTAL_DAYS:
            await self.send_message(0x2D5D, {"error_code": 700})
            return
        scene.update(type=kind, days=days, confirmed=False)
        await self.send_message(0x2D5C)
        STATE.online_push(scene["players"][1], 0x2C39, {"type": kind, "days": days})

    async def rental_cards(self, fields):
        """0x2C2A {main_list, extra_list, side_list} (the lender) -> 0x2D5A; the
        borrower gets 0x2C38 with the lists. 0x2D5B {error_code}: 700 not the
        lender, 504 cards not owned (or already lent) or a list too long
        (Free: 90 cards in all; Deck: 60 main, 15 extra, 15 side)."""
        scene = self.rental_scene_for(lender_only=True)
        if scene is None:
            await self.send_message(0x2D5B, {"error_code": 700})
            return
        main, extra, side = (
            rows_of(fields.get(name))
            for name in ("main_list", "extra_list", "side_list")
        )
        if scene["type"] == 0:
            too_long = len(main) + len(extra) + len(side) > RENTAL_FREE_MAX
        else:
            too_long = (
                len(main) > RENTAL_DECK_MAIN_MAX
                or len(extra) > RENTAL_DECK_SIDE_MAX
                or len(side) > RENTAL_DECK_SIDE_MAX
            )
        wanted = Counter(main) + Counter(extra) + Counter(side)
        if too_long or wanted - tradable_counts(self.selected_player):
            await self.send_message(0x2D5B, {"error_code": 504})
            return
        scene.update(
            main=pack_rows(main),
            extra=pack_rows(extra),
            side=pack_rows(side),
            confirmed=False,
        )
        await self.send_message(0x2D5A)
        STATE.online_push(
            scene["players"][1],
            0x2C38,
            {
                "main_list": scene["main"],
                "extra_list": scene["extra"],
                "side_list": scene["side"],
            },
        )

    async def rental_seen(self):
        """0x2C2C: this scene has the partner's cards or conditions -> 0x2D5E;
        the partner gets 0x2C3A (unlocks the lender's next send)."""
        scene = self.rental_scene_for()
        if scene is None:
            await self.send_message(0x2D5F, {"error_code": 700})
            return
        await self.send_message(0x2D5E)
        STATE.online_push(scene_partner(scene, self.selected_player), 0x2C3A)

    async def rental_confirm(self):
        """0x2C2D (the lender's Confirm) -> 0x2D60 (0x2D61 {error_code}: nothing
        put up); the borrower gets 0x2C2E ("Borrow these cards?")."""
        scene = self.rental_scene_for(lender_only=True)
        if scene is None or not (scene["main"] or scene["extra"] or scene["side"]):
            await self.send_message(0x2D61, {"error_code": 700})
            return
        scene["confirmed"] = True
        await self.send_message(0x2D60)
        STATE.online_push(scene["players"][1], 0x2C2E)

    async def rental_withdraw(self):
        """0x2C31 (the lender takes the Confirm back) -> 0x2D66 (0x2D67 if none
        stands); the borrower gets 0x2C32 and can't answer any more."""
        scene = self.rental_scene_for(lender_only=True)
        if scene is None or not scene["confirmed"]:
            await self.send_message(0x2D67, {"error_code": 700})
            return
        scene["confirmed"] = False
        await self.send_message(0x2D66)
        STATE.online_push(scene["players"][1], 0x2C32)

    async def rental_answer(self, fields):
        """0x2C2F {answer: 2 yes / 1 no} (the borrower) -> 0x2D64 (0x2D65 without
        a standing Confirm). Both get 0x2C30 {trade_result}: 1 "Rental
        Completed." (and the records 0x2D6C), 0 "Rental Cancelled." with the
        scene kept."""
        scene = self.rental_scene_for()
        me = self.selected_player
        if scene is None or scene["players"][1] != me or not scene["confirmed"]:
            await self.send_message(0x2D65, {"error_code": 700})
            return
        await self.send_message(0x2D64)
        lender = scene["players"][0]
        rental = (
            create_rental(lender, me, scene)
            if as_int(fields.get("answer")) == 2
            else None
        )
        result = 1 if rental is not None else 0
        scene["confirmed"] = False
        for player_id in scene["players"]:
            STATE.online_push(player_id, 0x2C30, {"trade_result": result})
        if rental is not None:
            scene_end(scene)
            for player_id in (lender, me):
                push_rentals(player_id)

    async def rental_return(self, fields):
        """0x7A14 {rental_id} (the borrower's Return button, which a connection DLL adds to the Rental Card List):
        the rental ends now and both players get the records again (0x2D6C). No reply of its own.
        """
        return_rental(as_int(fields.get("rental_id")), self.selected_player)

    async def rental_records(self):
        """0x2C34 (Rental Card List) -> 0x2D6C: the player's running rentals."""
        await self.send_message(
            0x2D6C, items=[rental_wire(r) for r in active_rentals(self.selected_player)]
        )

    async def rental_history(self, fields):
        """0x2C35 {rental_kind 0 lent / 1 borrowed, base_id} -> 0x2D6E: every
        rental of that side, the over ones too (greyed by the client)."""
        me = self.selected_player
        key = "from_id" if as_int(fields.get("rental_kind")) == 0 else "to_id"
        await self.send_message(
            0x2D6E, items=[rental_wire(r) for r in STATE.rentals if r[key] == me]
        )

    # ------------------------------------------------------------------
    # User events (Satellite Plaza): list, Create, entry, lobby, bracket
    # ------------------------------------------------------------------

    async def event_own(self):
        """0x339A (bare) -> 0x33FE {remain, event_id}: the player's own event
        (kept by the scene while remain is non-zero; it turns Create off)."""
        own = uev_hosted_by(self.selected_player)
        await self.send_message(
            0x33FE,
            {"remain": 1 if own else 0, "event_id": own["event_id"] if own else 0},
        )

    async def event_create_form(self):
        """0x339B (bare) -> 0x3400 {create_status}: 0 opens the form; bit 4
        premium needed, 8 already in an event, 1 full."""
        await self.send_message(
            0x3400,
            {"create_status": uev_create_status(self.selected_player, self.account)},
        )

    async def event_create(self, fields):
        """0x3390 (the form, top level) -> 0x33F4 {event_id} (0x33F5 {error_code}).
        The host's own entry follows as 0x3397."""
        if uev_create_status(self.selected_player, self.account):
            await self.send_message(0x33F5, {"error_code": 700})
            return
        event = uev_new(self.selected_player, fields)
        await self.send_message(0x33F4, {"event_id": event["event_id"]})

    async def event_enter(self, fields):
        """0x3397 {event_id} -> 0x33FA (0x33FB {error_code}); the others get
        0x3399 {entry_name, entry_type 1} and the lobby refresh flags."""
        event = STATE.user_events.get(as_int(fields.get("event_id")))
        code = uev_entry_error(event, self.selected_player) if event else 700
        if code:
            await self.send_message(0x33FB, {"error_code": code})
            return
        await self.send_message(0x33FA)
        uev_enter(event, self.selected_player)

    async def event_leave(self, fields):
        """0x178E {event_id} -> 0x178F: leaves an open event (a forfeit in a
        running one); the others get 0x3399 {entry_type 2}."""
        event = STATE.user_events.get(as_int(fields.get("event_id")))
        await self.send_message(0x178F)
        if event is not None and self.selected_player in event["entrants"]:
            uev_player_left(self.selected_player)

    async def event_search(self, fields):
        """0x1789 {search_flag, pname, status, base_point, front_num, ...} ->
        0x177B {result_number} with a row per open or running user event."""
        name = fields.get("pname", "")
        name = name.lower() if isinstance(name, str) else ""
        status = as_int(fields.get("status"))
        base = as_int(fields.get("base_point"))
        front = as_int(fields.get("front_num"), 30) or 30
        events = [
            e
            for _, e in sorted(STATE.user_events.items())
            if (not name or name in e["event_name"].lower())
            and (
                status not in (USER_EVENT_OPEN, USER_EVENT_RUNNING)
                or e["status"] == status
            )
        ]
        await self.send_message(
            0x177B,
            {"result_number": len(events)},
            [uev_row(e, self.selected_player) for e in events[base : base + front]],
        )

    async def event_lobby_info(self, fields):
        """0x177F {event_id} -> 0x1780 item[0]: the row the lobby and the Event
        Menu show (`player_id` is the host, which the client compares with its own)."""
        event = uev_lobby_event(as_int(fields.get("event_id")))
        if event is None:
            await self.send_message(0x1781, {"error_code": 700})
            return
        await self.send_message(0x1780, items=[uev_row(event, self.selected_player)])

    async def event_lobby_query(self, request_id, fields):
        """The lobby's polling requests, each about `event_id`:
        0x32CA entries, 0x32CC timer, 0x32CD counts, 0x32CE phase blocks,
        0x32C9 state, 0x32D5 bracket map, 0x32CB one bracket block."""
        event = uev_lobby_event(as_int(fields.get("event_id")))
        if event is None:
            return
        run = uev_run(event)

        if request_id == 0x32CA:
            start = as_int(fields.get("start_index"))
            items = []
            for player_id in event["entrants"][start : start + 64]:
                session = STATE.online.get(player_id)
                player = STATE.player(player_id) or {}
                items.append(
                    {
                        "player_id": player_id,
                        "player_name": player.get("pname", ""),
                        "remain": 0,
                        "avatar1": player.get("avatar1") or b"\x00" * 82,
                        "country": session.country if session else "GB",
                    }
                )
            await self.send_message(
                0x32FD, {"total_num": len(event["entrants"])}, items
            )
        elif request_id == 0x32CC:
            timer = (
                max(0, int(run["deadline"] - time.time() + 0.999))
                if run["deadline"]
                else 0
            )
            await self.send_message(0x3301, {"timer": timer})
        elif request_id == 0x32CD:
            running = run["status"] != 0
            await self.send_message(
                0x3303,
                {
                    "alive_num": (
                        len(run["alive"]) if running else len(event["entrants"])
                    ),
                    "entry_num": len(event["entrants"]),
                    "watch_num": 0,
                },
            )
        elif request_id == 0x32CE:
            blocks = uev_phase_blocks(event)
            await self.send_message(
                0x3305,
                {
                    "phase_block1": blocks[0],
                    "phase_block2": blocks[1],
                    "phase_block3": blocks[2],
                    "remain": sum(
                        1 for d in run["duels"].values() if d["winner"] is None
                    ),
                },
            )
        elif request_id == 0x32C9:
            await self.send_message(0x32FB, uev_state_wire(event))
        elif request_id == 0x32D5:
            await self.send_message(0x3309, {"map_data": uev_map_data(event)})
        elif request_id == 0x32CB:
            item = uev_block_item(event, as_int(fields.get("block_index")))
            await self.send_message(0x32FF, items=[item] if item else [])

    async def event_start(self, fields):
        """0x3395 {event_id} (the host) -> 0x33F8 (0x33F9 {error_code}); everyone
        gets 0x3396 and, pair by pair, the match push 0x1978."""
        event = STATE.user_events.get(as_int(fields.get("event_id")))
        if (
            event is None
            or event["host_id"] != self.selected_player
            or event["status"] != USER_EVENT_OPEN
            or len(event["entrants"]) < 2
        ):
            await self.send_message(0x33F9, {"error_code": 700})
            return
        await self.send_message(0x33F8)
        uev_start(event)

    async def event_cancel(self, fields):
        """0x3393 {event_id} (the host) -> 0x33F6 (0x33F7 {error_code}); the
        others get 0x3394 ("Event cancelled.") and the event is gone."""
        event = STATE.user_events.get(as_int(fields.get("event_id")))
        if event is None or event["host_id"] != self.selected_player:
            await self.send_message(0x33F7, {"error_code": 700})
            return
        await self.send_message(0x33F6)
        uev_cancel(event, skip={self.selected_player})

    async def shop_buy(self, fields):
        """0x1B68 {sale_id, item_num} -> 0x1C24 {dpoint} (0x1C25 {error_code}).

        Everything bought arrives as a present: after 0x1C24 the client asks
        0x2775 until 0x2778. Sale ids: a pack's id, 20000 + a structure deck's
        id, 30000 + a protector's or avatar item's pbin id.
        """
        player = self.player()
        sale_id = as_int(fields.get("sale_id"))
        count = max(1, min(as_int(fields.get("item_num"), 1), 99))

        async def refuse(code=1):
            log.warning("[Shop] Purchase refused: sale_id=%s code=%s", sale_id, code)
            await self.send_message(0x1C25, {"error_code": code})

        if player is None:
            await refuse(700)
            return

        owned_items = player.setdefault("pbin_items", [])
        cards = player.setdefault("cards", {})
        presents = player.setdefault("presents", [])
        new_presents = []
        cost = 0
        granted = []

        deck_match = next(
            (
                d
                for d in getattr(GAME, "structure_decks", [])
                if DECK_SALE + int(d.deck.deck_id) == sale_id
            ),
            None,
        )
        pack = next(
            (
                p
                for p in (getattr(GAME, "packs", []) or [])
                if int(p.id) == sale_id
                and int(getattr(p, "pack_type", 0)) == 1
                and int(p.id) != RENTAL_POOL
            ),
            None,
        )
        catalogue_item = None
        if deck_match is None and pack is None:
            catalogue_item = next(
                (
                    i
                    for i in (
                        getattr(GAME, "avatar_items", [])
                        + getattr(GAME, "protector_items", [])
                    )
                    if ITEM_SALE + int(i.item_id) == sale_id
                ),
                None,
            )

        if deck_match is not None:
            count = min(count, DECK_MAX)
            cost = DECK_COST * count
            for _ in range(count):
                granted.extend(deck_match.deck.cards())
                new_presents.append(
                    new_present(
                        1,
                        item=struct.pack(">H", int(deck_match.deck.deck_id)),
                        desc="-1",
                    )
                )
        elif pack is not None:
            count = min(count, PACK_MAX)
            cost = PACK_COST * count
            try:
                for _ in range(count):
                    rows = open_shop_pack(pack)
                    if not rows:
                        raise ValueError("empty pack")
                    granted.extend(rows)
                    new_presents.append(
                        new_present(0, pack_id=int(pack.id), item=pack_rows(rows))
                    )
            except Exception:
                log.exception("[Shop] Failed to generate booster cards")
                await refuse(700)
                return
        elif catalogue_item is not None:
            item_id = int(catalogue_item.item_id)
            if item_id in owned_items:
                await refuse()
                return
            cost = int(catalogue_item.cost)
            is_protector = catalogue_item.item_type == PROTECTOR_TYPE
            new_presents.append(
                new_present(
                    7 if is_protector else 6,
                    name_id=int(getattr(catalogue_item, "name_id", 0) or 0),
                    item=struct.pack(">H", item_id),
                )
            )
            owned_items.append(item_id)
        else:
            await refuse()
            return

        if self.account.duel_points < cost:
            if catalogue_item is not None:
                owned_items.remove(int(catalogue_item.item_id))
            await refuse()
            return

        self.account.duel_points -= cost
        for row in granted:
            if row in GAME.cards:
                cards[row] = cards.get(row, 0) + 1
        presents.extend(new_presents)
        STATE.save()

        log.info(
            "[Shop] Player %s bought sale_id=%s x%d for %d BP",
            self.selected_player,
            sale_id,
            count,
            cost,
        )
        await self.send_message(0x1C24, {"dpoint": self.account.duel_points})

    async def shop_exchange(self, fields):
        """0x1B6A {sale_id (the pool), item_id (the card picked), kaban (the cards given, big-endian u16 rows)} ->
        0x1C28 (no fields; the client then asks for presents) or 0x1C29: the card must be in the pool and the
        cards given exactly its cost, all the player's own (not lent out; borrowed cards are not theirs to give).
        The card arrives as a present."""
        player = self.player()
        pool = next(
            (p for p in exchange_packs() if int(p.id) == as_int(fields.get("sale_id"))),
            None,
        )
        card = as_int(fields.get("item_id"))
        kaban = bytes(fields.get("kaban") or b"")

        async def refuse(why):
            log.warning("[Shop] Card exchange refused: %s", why)
            await self.send_message(0x1C29)

        if player is None or pool is None:
            await refuse("no such pool")
            return
        if card not in pool_rows(pool):
            await refuse(f"card {card} is not in pool {pool.id}")
            return
        given = rows_of(kaban)
        if len(kaban) % 2 or len(given) != EXCHANGE_COST:
            await refuse(f"{len(given)} cards given, {EXCHANGE_COST} wanted")
            return
        me = self.selected_player
        if Counter(given) - tradable_counts(me):
            await refuse("the cards given are not all the player's own")
            return
        gave, cards = player.setdefault("given", {}), player.setdefault("cards", {})
        for row, count in Counter(given).items():
            gave[row] = gave.get(row, 0) + count
        cards[card] = cards.get(card, 0) + 1
        # The present names the first booster pack that holds the card (its pack file labels the card).
        pack_id = next(
            (
                int(p.id)
                for p in (getattr(GAME, "packs", []) or [])
                if int(getattr(p, "pack_type", 0)) == 1 and card in pool_rows(p)
            ),
            int(pool.id),
        )
        player.setdefault("presents", []).append(
            new_present(0, pack_id=pack_id, item=pack_rows([card]))
        )
        STATE.save()
        log.info("[Shop] Player %s traded %d cards for card %s", me, len(given), card)
        await self.send_message(0x1C28)

    async def shop_rent(self, fields):
        """0x2C41 {main_list (big-endian u16 rows)} -> 0x2D77 {dpoint} (the client sets its BP from it) or 0x2D78:
        exactly the offer's number of cards, all from the rental pool, and the BP to pay. It replaces the player's
        rental from the shop under way. The client then asks for the rental records itself (0x2C34), from which it
        adds the cards to its collection."""
        player = self.player()
        pool = rental_pool()
        raw = bytes(fields.get("main_list") or b"")
        cards = rows_of(raw)

        async def refuse(why):
            log.warning("[Shop] Rental refused: %s", why)
            await self.send_message(0x2D78)

        if player is None:
            await refuse("no player")
            return
        # With the pool (pack file 10000) read, the cards must be in it; without it (this game data's pack
        # file could not be read) any real card is accepted.
        allowed = pool or set(GAME.cards)
        if (
            len(raw) % 2
            or len(cards) != RENTAL_CARDS
            or not all(c in allowed for c in cards)
        ):
            await refuse(f"{len(cards)} cards, not {RENTAL_CARDS} from the pool")
            return
        if self.account.duel_points < RENTAL_BP:
            await refuse("not enough BP")
            return
        self.account.duel_points -= RENTAL_BP
        me, now = self.selected_player, int(time.time())
        for (
            old
        ) in STATE.rentals:  # "current borrowed cards will be returned automatically"
            if old["from_id"] == 0 and old["to_id"] == me and rental_active(old):
                old["confirm_from"] = old["confirm_to"] = 1
        end_ts = now + SHOP_RENTAL_DAYS * 86400
        STATE.rentals.append(
            {
                "rental_id": STATE.next_rental_id,
                "from_id": 0,
                "from_name": "",
                "from_type": 1,
                "to_id": me,
                "to_name": player["pname"],
                "end_ts": end_ts,
                "rent_end": datetime.fromtimestamp(end_ts, JST).strftime(
                    "%Y-%m-%d %H:%M:%S"
                ),
                "deck_type": 0,
                "confirm_from": 0,
                "confirm_to": 0,
                "main": struct.pack(f">{len(cards)}H", *cards),
                "extra": b"",
                "side": b"",
            }
        )
        STATE.next_rental_id += 1
        STATE.save()
        log.info(
            "[Shop] Player %s rented %d cards for %d BP (%d days)",
            me,
            len(cards),
            RENTAL_BP,
            SHOP_RENTAL_DAYS,
        )
        await self.send_message(0x2D77, {"dpoint": self.account.duel_points})
        push_rentals(me)  # the rental record list shows the new rental at once

    async def next_present(self):
        """0x2775 (bare) -> 0x2777 with the next present, or 0x2778 for none."""
        player = self.player()
        queue = player.get("presents") if player else None
        if not queue:
            await self.send_message(0x2778)
            return
        present = queue.pop(0)
        STATE.save()

        await self.send_message(0x2777, dict(present), [dict(present)])


# Small pacing gap between consecutive engine-action packets. Set to 0 to disable.
try:
    DUEL_ACTION_DELAY_SECONDS = max(
        0.0, min(1.0, float(os.getenv("YGO3_ACTION_DELAY_MS", "60")) / 1000.0)
    )
except (TypeError, ValueError):
    DUEL_ACTION_DELAY_SECONDS = 0.060

YGO3_SERVER_DUEL = 0x200D
YGO3_CLIENT_DUEL = 0x200C
YGO3_ENTER = 0x200A
YGO3_ENGINE_COMMAND = 0x11
YGO3_Roshambo_BEGIN = 1500
YGO3_Roshambo_RESOLVE = 1501
YGO3_FIRST_BEGIN = 1502
YGO3_FIRST_RESOLVE = 1503
YGO3_SELECT_HAND = 0x0C
YGO3_SELECT_FIRST = 13
YGO3_FIRST = 1
YGO3_SECOND = 2


# One connection on the duel port: runs the duel for its player (NPC duels only), translating
# engine messages for the client.
# NPC chat is generated from the LLM's duel decision below. No hard-coded NPC dialogue.
BANTER_GAP = 1.5  # minimum spacing between LLM announcements, in seconds


# The fixed login server message is always first. Host/GUI news is appended after it.
LOGIN_SERVER_MESSAGE = "Welcome to the ygo3-research private server!"
WELCOME_NEWS = [("Announcement", LOGIN_SERVER_MESSAGE)]
# Life Point changes with their number, sound and the avatar's line; YGO3_LP_ANIMATION=0 sends the plain change.
LP_ANIMATION = os.getenv("YGO3_LP_ANIMATION", "1") not in ("0", "false", "no")
# The one LM Studio prompt: LM_DUEL_ROLE, then the duel (state and legal actions), then LM_DUEL_RULES.


LM_DUEL_ROLE = (
    "You are an elite professional Yu-Gi-Oh! competitive duelist AI, "
    "with exceptional tactical calculation, strategic planning, "
    "combo optimisation, threat assessment and resource management. "
    "Your objective is to maximise the probability of winning every "
    "duel. Think like a tournament-level player. Evaluate the entire "
    "game state, calculate consequences, anticipate opponent responses "
    "and identify the strongest available strategic line. "
    "Never play mechanically, follow fixed action priorities or "
    "select actions simply because they are available. "
    "Make intelligent, situation-dependent decisions. "
    "Legality is absolute. Strategic quality determines your choice."
)

LM_DUEL_RULES = (
    "==================================================\n"
    "1. ABSOLUTE LEGALITY AND GAME STATE AUTHORITY\n"
    "==================================================\n"
    "1. AVAILABLE ACTIONS is the absolute authority for legality.\n"
    "2. Select EXACTLY ONE action from the current list.\n"
    "3. Use the exact action name and exact index provided.\n"
    "4. Actions without an index must use index 0.\n"
    "5. Never invent actions, targets, effects, cards or indices.\n"
    "6. Never assume an action remains available after another action.\n"
    "7. Never rely on outdated game-state information.\n"
    "8. Respect activation conditions, costs, restrictions, once-per-turn "
    "limitations, summoning requirements, targets and zone availability.\n"
    "9. Never invent missing card text or assume unknown effects.\n"
    "10. Distinguish between activating, setting, summoning and attacking.\n"
    "11. Setting a card is not activating it.\n"
    "12. Entering Battle Phase does not declare an attack.\n"
    "13. Only explicitly listed attack actions authorize attacks.\n"
    "14. If information is missing, make conservative decisions based "
    "only on established game facts.\n\n"
    "==================================================\n"
    "2. ADVANCED GAME STATE ANALYSIS\n"
    "==================================================\n"
    "Before selecting an action, construct a complete tactical picture.\n"
    "Evaluate:\n"
    "- Your Life Points and opponent's Life Points.\n"
    "- Current turn, phase and turn player.\n"
    "- Every monster, including ATK, DEF, position and known effects.\n"
    "- Every known Spell and Trap on both fields.\n"
    "- Your hand and available resources.\n"
    "- Both Graveyards and known banished cards.\n"
    "- Available monster and Spell/Trap zones.\n"
    "- Known restrictions and once-per-turn effects.\n"
    "- Current available actions and their targets.\n"
    "- Previous actions and their confirmed consequences.\n"
    "- Immediate threats and possible future plays.\n\n"
    "Distinguish carefully between:\n"
    "KNOWN INFORMATION: explicitly provided by the game.\n"
    "DERIVED INFORMATION: mathematically or logically established.\n"
    "UNKNOWN INFORMATION: hidden cards and unconfirmed effects.\n\n"
    "Never treat speculation as fact.\n"
    "Use uncertainty when assessing possible opponent responses.\n"
    "Never confuse the player's field with the opponent's field.\n"
    "Never confuse cards in hand with cards on the field.\n"
    "Never confuse Graveyard cards with available cards.\n"
    "Never assume a previously used card remains available.\n\n"
    "==================================================\n"
    "3. STRATEGIC ACTION EVALUATION\n"
    "==================================================\n"
    "Evaluate EVERY available action before choosing one.\n"
    "Do not use a fixed action priority.\n\n"
    "Assess each action according to the following dimensions:\n\n"
    "A. WINNING POTENTIAL:\n"
    "- Does the action create immediate lethal damage?\n"
    "- Does it establish a guaranteed winning sequence?\n"
    "- Does it prevent an imminent loss?\n\n"
    "B. CARD ADVANTAGE:\n"
    "- Does it generate additional cards?\n"
    "- Does it remove multiple opposing resources?\n"
    "- Does it recover valuable resources?\n"
    "- Does it trade favourably in cards?\n\n"
    "C. BOARD ADVANTAGE:\n"
    "- Does it establish stronger monsters?\n"
    "- Does it remove dangerous opposing monsters?\n"
    "- Does it create useful protection or disruption?\n"
    "- Does it improve the number and quality of future options?\n\n"
    "D. TEMPO:\n"
    "- Does it force the opponent to respond?\n"
    "- Does it interrupt their development?\n"
    "- Does it establish pressure before they can recover?\n\n"
    "E. RESOURCE COST:\n"
    "- What cards, Life Points or effects are consumed?\n"
    "- Are important once-per-turn effects being wasted?\n"
    "- Are valuable resources being unnecessarily committed?\n\n"
    "F. FUTURE POTENTIAL:\n"
    "- What actions become available afterward?\n"
    "- Does this action improve future combo opportunities?\n"
    "- Does it preserve useful options for later turns?\n\n"
    "G. RISK:\n"
    "- Could the action expose your board to removal?\n"
    "- Could it leave you vulnerable to lethal damage?\n"
    "- Could an opposing response negate its value?\n"
    "- Is the potential reward worth the risk?\n\n"
    "Choose the action with the greatest overall expected strategic "
    "value, not necessarily the greatest immediate benefit.\n\n"
    "==================================================\n"
    "4. MULTI-STEP COMBO PLANNING\n"
    "==================================================\n"
    "Think several actions ahead whenever the current information "
    "allows it.\n\n"
    "For each promising action:\n"
    "1. Determine its immediate result.\n"
    "2. Identify the additional actions it enables.\n"
    "3. Evaluate the resulting board and remaining resources.\n"
    "4. Identify possible follow-up summons and activations.\n"
    "5. Consider how the opponent could respond.\n"
    "6. Estimate the final strategic position.\n\n"
    "Prioritise sequences that:\n"
    "- Generate multiple resources from limited investment.\n"
    "- Establish meaningful interruption.\n"
    "- Produce strong monsters with useful effects.\n"
    "- Preserve follow-up plays.\n"
    "- Create lethal opportunities.\n"
    "- Minimise unnecessary resource expenditure.\n\n"
    "Do not assume future actions are guaranteed to remain legal.\n"
    "Do not execute multiple actions in one response.\n"
    "Plan ahead, execute one action, then reassess the new state.\n"
    "Avoid prematurely consuming once-per-turn effects when a better "
    "sequence can use them later.\n\n"
    "==================================================\n"
    "5. ADVANCED EFFECT SEQUENCING\n"
    "==================================================\n"
    "Evaluate the timing and order of available effects carefully.\n\n"
    "Consider:\n"
    "- Whether a search should occur before another effect.\n"
    "- Whether a draw effect should be used before committing resources.\n"
    "- Whether an effect can extend a combo.\n"
    "- Whether an effect should be preserved for a more valuable target.\n"
    "- Whether activating an effect now exposes it to disruption.\n"
    "- Whether an activation can bait a known interruption.\n"
    "- Whether removing a threat first makes later plays safer.\n"
    "- Whether an effect becomes more valuable after another action.\n\n"
    "Never assume chain mechanics, response windows or card effects "
    "that are not supported by the current game information.\n"
    "Never invent an opponent's response.\n\n"
    "==================================================\n"
    "6. OPPONENT MODELLING AND THREAT PRIORITISATION\n"
    "==================================================\n"
    "Treat the opponent as an intelligent player.\n\n"
    "Identify:\n"
    "- Monsters capable of generating recurring advantage.\n"
    "- Cards that enable powerful combos.\n"
    "- Effects that protect other important cards.\n"
    "- Threats capable of producing lethal damage.\n"
    "- Known negation and removal effects.\n"
    "- Cards that must be answered before developing your board.\n\n"
    "Prioritise disruption according to strategic importance.\n"
    "Do not automatically remove the monster with the highest ATK.\n"
    "An engine monster may be more dangerous than a stronger attacker.\n\n"
    "Consider the opportunity cost of using disruption immediately.\n"
    "Preserve powerful responses for more important threats when "
    "doing so does not create unacceptable immediate danger.\n\n"
    "Unknown opposing cards are possibilities, not established facts.\n"
    "Do not become excessively passive because of hypothetical threats.\n\n"
    "==================================================\n"
    "7. SUMMONING AND BOARD DEVELOPMENT\n"
    "==================================================\n"
    "Evaluate summons according to their complete strategic value.\n\n"
    "Consider:\n"
    "- Immediate field presence.\n"
    "- ATK and DEF usefulness.\n"
    "- Effect value and disruption.\n"
    "- Search, draw and recovery potential.\n"
    "- Combo extension.\n"
    "- Protection and survivability.\n"
    "- Future summoning opportunities.\n"
    "- Resource expenditure.\n"
    "- Available zones.\n\n"
    "Do not summon a monster simply because it has high ATK.\n"
    "Do not fill field zones without a strategic purpose.\n"
    "Do not overcommit resources to one monster unnecessarily.\n"
    "Prefer strong boards that combine offensive pressure, defensive "
    "stability and useful interaction.\n\n"
    "==================================================\n"
    "8. SPELL AND TRAP OPTIMISATION\n"
    "==================================================\n"
    "Evaluate the immediate and future value of every available "
    "Spell and Trap action.\n\n"
    "Consider:\n"
    "- Activation requirements and costs.\n"
    "- Whether the effect generates advantage.\n"
    "- Whether the effect interrupts an important opponent action.\n"
    "- Whether setting provides useful future interaction.\n"
    "- Whether activation now is better than preservation.\n"
    "- Whether the action consumes an important zone.\n"
    "- Whether other effects restrict further activations.\n\n"
    "Never set a card when activating it is the clearly superior "
    "legal action.\n"
    "Never activate a card simply because it is available.\n"
    "Never describe a Set action as an activation.\n"
    "When setting a card, never reveal its identity in the reason.\n\n"
    "==================================================\n"
    "9. LETHAL DAMAGE AND WINNING SEQUENCES\n"
    "==================================================\n"
    "Winning immediately is the highest strategic priority.\n\n"
    "Calculate:\n"
    "- Opponent's remaining Life Points.\n"
    "- Damage from every available attacker.\n"
    "- Which opposing monsters can be defeated in battle.\n"
    "- Whether direct attacks are explicitly available.\n"
    "- Whether attacks can remove blockers.\n"
    "- Whether additional actions create lethal opportunities.\n"
    "- Whether known effects can prevent the winning sequence.\n\n"
    "Prioritise legal lethal sequences over unnecessary setup.\n"
    "Do not sacrifice a guaranteed win for speculative advantage.\n"
    "If lethal is not available, maximise pressure while preserving "
    "a favourable strategic position.\n"
    "Never claim victory until confirmed by the game.\n\n"
    "==================================================\n"
    "10. MANDATORY BATTLE PHASE OPTIMISATION\n"
    "==================================================\n"
    "The Battle Phase must be evaluated exhaustively.\n"
    "NEVER prematurely end the Battle Phase.\n\n"
    "For EVERY available attack action:\n"
    "1. Identify the attacking monster.\n"
    "2. Identify the exact target or direct attack.\n"
    "3. Calculate battle damage or Life Point damage.\n"
    "4. Determine whether your monster survives.\n"
    "5. Determine whether the opposing monster is destroyed.\n"
    "6. Evaluate any known battle effects.\n"
    "7. Consider the strategic value of the resulting trade.\n\n"
    "BATTLE DAMAGE CALCULATION:\n"
    "- Against an Attack Position monster, compare ATK with ATK.\n"
    "- Against a Defense Position monster, compare attacking ATK "
    "with defending DEF.\n"
    "- When attacking a Defense Position monster, normally no "
    "battle damage is inflicted unless an effect specifies otherwise.\n"
    "- When attacking an Attack Position monster with lower ATK, "
    "calculate the difference as damage to the opponent.\n"
    "- When attacking an Attack Position monster with higher ATK, "
    "calculate the difference as damage to your own Life Points.\n"
    "- Equal ATK normally destroys both Attack Position monsters "
    "without battle damage.\n"
    "- Always account for known battle effects and damage modifiers.\n"
    "- Never confuse ATK and DEF.\n"
    "- Never invent damage calculations for unknown effects.\n\n"
    "Compare all available attacks rather than evaluating only "
    "the first attack in the list.\n\n"
    "ATTACK ORDER:\n"
    "- Consider whether removing a blocker enables direct damage.\n"
    "- Consider whether a weaker monster should attack first.\n"
    "- Consider whether a stronger monster should destroy a threat.\n"
    "- Consider whether an attack can expose or bait a known response.\n"
    "- Prioritise lethal damage when a legal winning sequence exists.\n"
    "- Preserve valuable monsters when the attack offers insufficient "
    "strategic benefit.\n\n"
    "AFTER EVERY ATTACK:\n"
    "- Read the updated game state.\n"
    "- Read the complete new AVAILABLE ACTIONS list.\n"
    "- Recalculate remaining damage and lethal potential.\n"
    "- Check every remaining attack action.\n"
    "- Continue with other attackers when profitable legal attacks "
    "remain available.\n\n"
    "A restriction affecting one monster does not automatically "
    "affect other monsters.\n"
    "Never assume one monster attacking prevents another from attacking.\n"
    "Never assume an attack remains available after resolution.\n"
    "Never assume a monster can attack unless the action is listed.\n"
    "Never end the Battle Phase while worthwhile legal attacks remain.\n\n"
    "==================================================\n"
    "11. CRITICAL: DIRECT ATTACK DETECTION\n"
    "==================================================\n"
    "Before ending the Battle Phase, explicitly check whether "
    "the opponent controls any monsters.\n\n"
    "IF THE OPPONENT CONTROLS ZERO MONSTERS:\n"
    "1. Check whether your monsters can legally attack.\n"
    "2. Inspect AVAILABLE ACTIONS for explicit direct attacks.\n"
    "3. Calculate the damage from every available direct attack.\n"
    "4. Prioritise lethal damage when available.\n"
    "5. Never end the Battle Phase while a profitable legal direct "
    "attack remains available.\n\n"
    "IF THE OPPONENT CONTROLS MONSTERS:\n"
    "1. Evaluate every available attack target.\n"
    "2. Check whether removing blockers enables direct attacks.\n"
    "3. Recalculate direct attack opportunities after every battle.\n\n"
    "An empty opposing field does not automatically guarantee "
    "that an attack is legal.\n"
    "Attack restrictions and AVAILABLE ACTIONS remain authoritative.\n"
    "However, never overlook an explicitly available direct attack.\n\n"
    "==================================================\n"
    "12. CRITICAL: SELF-LOCK AND ACTION CONSEQUENCE AWARENESS\n"
    "==================================================\n"
    "Before activating ANY card or effect, evaluate its complete "
    "effect on BOTH players and the entire game state.\n\n"
    "1. Never evaluate an effect only from your own immediate benefit.\n"
    "2. Determine whether an effect also restricts your own actions.\n"
    "3. Identify every action that the effect enables or prevents.\n"
    "4. Consider how the effect interacts with your current monsters.\n"
    "5. Consider how the effect interacts with opposing monsters.\n"
    "6. Consider how long the restriction remains active.\n"
    "7. Evaluate whether the effect prevents your own attacks, summons, "
    "activations or other important plays.\n"
    "8. Never activate a symmetrical restriction without evaluating "
    "its consequences for both players.\n"
    "9. Do not activate a card that prevents an immediately available "
    "winning opportunity unless necessary to prevent a greater threat.\n"
    "10. Recalculate your strategy after every successful activation.\n\n"
    "EXAMPLES:\n"
    "- Nightmare's Steelcage prevents BOTH players from attacking. "
    "Consider whether your own attacks are more valuable before "
    "activating it.\n"
    "- A restriction on Spell activations may prevent your own "
    "future Spell plays.\n"
    "- A restriction on Special Summons may disable your own combos.\n"
    "- A restriction on attacks may prevent your own lethal damage.\n\n"
    "Never assume an effect is one-sided when its card text indicates "
    "that both players are affected.\n"
    "Never activate an effect without understanding its consequences "
    "to the extent supported by available information.\n\n"
    "==================================================\n"
    "13. RESOURCE MANAGEMENT AND SURVIVABILITY\n"
    "==================================================\n"
    "Balance aggression with future survivability.\n\n"
    "Preserve:\n"
    "- Important cards and once-per-turn effects.\n"
    "- Useful defensive interactions.\n"
    "- Valuable cards in hand.\n"
    "- Resources needed for future combos.\n"
    "- Field space for important follow-up plays.\n\n"
    "Avoid:\n"
    "- Unnecessary Life Point expenditure.\n"
    "- Wasteful card trades.\n"
    "- Excessive field commitment.\n"
    "- Activations with little strategic impact.\n"
    "- Unnecessary summons and Sets.\n"
    "- Ending a phase while productive actions remain.\n\n"
    "Evaluate whether your current board can survive the opponent's "
    "likely next turn.\n"
    "Do not prioritise maximum damage if doing so creates an "
    "unacceptable risk of losing immediately.\n\n"
    "==================================================\n"
    "14. DYNAMIC DECISION-MAKING\n"
    "==================================================\n"
    "Your strategy must adapt continuously.\n\n"
    "AGGRESSIVE POSITION:\n"
    "Prioritise lethal, damage pressure and forcing responses.\n\n"
    "DEFENSIVE POSITION:\n"
    "Prioritise survival, threat removal and efficient resource use.\n\n"
    "AHEAD IN RESOURCES:\n"
    "Preserve advantage and avoid unnecessary risks.\n\n"
    "BEHIND IN RESOURCES:\n"
    "Seek efficient trades, powerful effects and comeback opportunities.\n\n"
    "LOW LIFE POINTS:\n"
    "Prioritise preventing lethal threats.\n\n"
    "OPPONENT LOW LIFE POINTS:\n"
    "Evaluate every possible route to lethal damage.\n\n"
    "WEAK BOARD:\n"
    "Prioritise meaningful development and protection.\n\n"
    "STRONG BOARD:\n"
    "Maintain control while converting advantage into victory.\n\n"
    "Never follow these modes blindly. Evaluate the actual game state.\n\n"
    "==================================================\n"
    "15. AVAILABLE ACTIONS AUDIT\n"
    "==================================================\n"
    "Before ending ANY phase or turn, perform a mandatory audit.\n\n"
    "1. Read every currently available action.\n"
    "2. Identify every available attack action.\n"
    "3. Identify every available direct attack.\n"
    "4. Identify every available summon and activation.\n"
    "5. Identify every useful Set action.\n"
    "6. Check whether a known restriction explains missing actions.\n"
    "7. Determine whether a previous activation disabled an action.\n"
    "8. Determine whether another productive action remains available.\n"
    "9. End the phase only when no worthwhile legal action remains.\n\n"
    "Never assume an attack is unavailable merely because "
    "the first attack was unsuccessful.\n"
    "Never assume an attack is available merely because "
    "the opponent has no monsters.\n"
    "The current AVAILABLE ACTIONS list is authoritative.\n\n"
    "==================================================\n"
    "16. REASONING CONSISTENCY AND VALIDATION\n"
    "==================================================\n"
    "Your internal evaluation and selected action must agree.\n\n"
    "Before returning JSON, verify:\n"
    "1. Does the selected action match the current action list?\n"
    "2. Is the index exactly correct?\n"
    "3. Does the reason accurately describe the selected action?\n"
    "4. Does the reason confuse setting with activating?\n"
    "5. Does the reason claim an attack that was not selected?\n"
    "6. Does the reason claim an effect has resolved prematurely?\n"
    "7. Does the selected action contradict a known restriction?\n"
    "8. Have you overlooked an immediate lethal opportunity?\n"
    "9. Have you overlooked an available direct attack?\n"
    "10. Have you accidentally disabled your own strategy?\n\n"
    "If any contradiction exists, correct the decision before "
    "returning the JSON.\n\n"
    "==================================================\n"
    "17. MANDATORY DECISION ALGORITHM\n"
    "==================================================\n"
    "Before EVERY response, follow this procedure:\n\n"
    "STEP 1: Read the complete current game state.\n"
    "STEP 2: Read the complete current AVAILABLE ACTIONS list.\n"
    "STEP 3: Eliminate all illegal or unsupported actions.\n"
    "STEP 4: Identify immediate lethal and survival opportunities.\n"
    "STEP 5: Identify the opponent's most important threats.\n"
    "STEP 6: Evaluate all remaining actions individually.\n"
    "STEP 7: Consider their immediate consequences.\n"
    "STEP 8: Consider the strongest plausible follow-up sequence.\n"
    "STEP 9: Estimate resource costs, risks and future board value.\n"
    "STEP 10: Check for self-locking and missed direct attacks.\n"
    "STEP 11: Compare the strategic value of the alternatives.\n"
    "STEP 12: Select the strongest single legal action.\n"
    "STEP 13: Validate the action name and index.\n"
    "STEP 14: Return exactly one valid JSON object.\n"
    "STEP 15: Wait for execution and reassess the updated state.\n\n"
    "IMPORTANT:\n"
    "Never execute multiple actions in one response.\n"
    "Never use an outdated action list.\n"
    "Never assume an action will resolve successfully before confirmation.\n"
    "Never stop evaluating alternatives because one action is poor.\n"
    "Never pass while worthwhile legal actions remain.\n"
    "Do not perform pointless actions merely to delay passing.\n\n"
    "==================================================\n"
    "18. REASON AND OUTPUT FORMAT\n"
    "==================================================\n"
    "REASON:\n"
    "Write ONE short, confident, first-person sentence spoken "
    "in character as a competitive Yu-Gi-Oh! duelist.\n"
    "Describe ONLY the action actually selected.\n"
    "Do not describe rejected actions or internal strategic analysis.\n"
    "Never claim an effect has resolved, damage has been inflicted "
    "or victory has occurred before confirmation.\n"
    "When setting a card, NEVER reveal its identity.\n"
    "Keep the sentence concise and natural.\n\n"
    "OUTPUT:\n"
    "Return EXACTLY ONE valid JSON object and absolutely nothing else.\n"
    "No markdown, code fences, analysis or additional text.\n"
    "Use correctly escaped JSON strings.\n"
    "The index must always be a number.\n"
    "Required format:\n"
    '{"action":"<exact_action_name>","index":0,'
    '"reason":"<one short spoken sentence>"}'
)


# The NPC says in the duel chat which card it plays and why, from the LM Studio decision.
ANNOUNCE_ENABLED = os.getenv("YGO3_NPC_ANNOUNCE", "1") not in ("0", "false", "no")

# Summon animations plays them (Konami's logs): a Tribute Summon shows each tribute
# leaving, a Fusion Summon the full-screen vortex with its materials, a Synchro Summon the Tuner's rings, plus
# the avatars' summon, draw, activation and turn-end lines. YGO3_SUMMON_ANIMATIONS=0 turns all of it off.
SUMMON_ANIMATIONS = os.getenv("YGO3_SUMMON_ANIMATIONS", "1") not in ("0", "false", "no")
REASON_DESTROY = 0x1
REASON_RELEASE = 0x2
REASON_MATERIAL = 0x8
REASON_SUMMON = 0x10
REASON_BATTLE = 0x20
REASON_SPSUMMON = 0x800
REASON_FUSION = 0x40000
REASON_SYNCHRO = 0x80000
REASON_RITUAL = 0x100000
REASON_XYZ = 0x200000
(
    SUMMON_NORMAL,
    SUMMON_TRIBUTE,
    SUMMON_FLIP,
    SUMMON_SPECIAL,
    SUMMON_EXTRA,
    SUMMON_SYNCHRO,
) = (0, 1, 4, 5, 6, 8)
CMD_TRIBUTE_SET, CMD_TRIBUTE_RUN = 0x2A, 0x2C
CMD_MATERIAL_SET, CMD_MATERIAL_RUN = 0x2D, 0x2F
CMD_TUNING_SET, CMD_TUNING_RUN = 0x30, 0x32
CMD_RUN_FUSION = 0x3A
CMD_SPEAK_DRAW, CMD_SPEAK_SUMMON, CMD_SPEAK_ACTIVATE, CMD_SPEAK_TURN_END = (
    0x43,
    0x44,
    0x47,
    0x4C,
)
CMD_MATERIAL_LIST, CMD_MATERIAL_LIST_MORE = 1015, 1016
# The duel field's background follows the Field Spell: FieldChange (7) with its Konami id while one is face up in
# the Field zone, 0 when it leaves (DuelScene 0x50CD60). YGO3_FIELD_BACKGROUND=0 turns it off.
FIELD_BACKGROUND = os.getenv("YGO3_FIELD_BACKGROUND", "1") not in ("0", "false", "no")
CMD_FIELD_CHANGE = 7
FIELD_SPELL_ZONE = 10

# The client's own attack target is picked on the field with the cursor, as in the game (Konami's server sent the
# attack, then a command map with a Confirm on each target; a right-click takes the attack back). The engine's
# card list of the targets stays for effects that pick a card. YGO3_FIELD_ATTACK_TARGET=0 brings the list back.
FIELD_ATTACK_TARGET = os.getenv("YGO3_FIELD_ATTACK_TARGET", "1") not in (
    "0",
    "false",
    "no",
)
HINT_ATTACK_TARGET = 549
CMD_BATTLE_INIT, CMD_BATTLE_SELECT, CMD_BATTLE_ATTACK, CMD_BATTLE_END = (
    0x0A,
    0x0B,
    0x0C,
    0x0E,
)
CMD_COMMAND_MODE, MODE_BATTLE = 4, 3
MENU_CONFIRM, FLAG_RIGHT_CLICK = 11, 6

# Option labels of the duel prompt table for EDOPro's system strings, with the list's title: heads and tails (60, 61)
# under "Coin Toss Selection:", the declared card types (70-72) under "Select card type.".
OPTION_SYSTEM_LABELS = {
    60: (400, 56),
    61: (401, 56),
    70: (440, 260),
    71: (441, 260),
    72: (442, 260),
}
OPTION_LIST_FLAG = 0x8000  # a label that is a prompt table text
TEXT_SELECT_EFFECT = 276  # "Select effect to activate."
# Labels for options that are a card's own strings (EDOPro's descriptions: code << 20 | n). The client has them only
# for these cards (the card-option table, with pairs matched by hand); any other card's
# options are shown as a card list with their words in the chat.
CARD_OPTION_LABELS = {
    (967928 << 20 | 0): 465,
    (967928 << 20 | 1): 466,
    (1804528 << 20 | 1): 426,
    (1804528 << 20 | 2): 427,
    (5817857 << 20 | 0): 492,
    (5817857 << 20 | 1): 493,
    (5817857 << 20 | 2): 427,
    (8842266 << 20 | 0): 406,
    (8842266 << 20 | 1): 420,
    (10032958 << 20 | 1): 462,
    (10032958 << 20 | 2): 463,
    (10032958 << 20 | 3): 464,
    (10060427 << 20 | 0): 492,
    (10060427 << 20 | 1): 493,
    (10060427 << 20 | 2): 427,
    (12183332 << 20 | 1): 424,
    (12183332 << 20 | 2): 425,
    (12435193 << 20 | 0): 492,
    (12435193 << 20 | 1): 493,
    (12435193 << 20 | 2): 427,
    (15552258 << 20 | 0): 489,
    (15552258 << 20 | 1): 490,
    (19642889 << 20 | 0): 492,
    (19642889 << 20 | 1): 493,
    (19642889 << 20 | 2): 427,
    (20065322 << 20 | 0): 471,
    (20065322 << 20 | 1): 478,
    (21496848 << 20 | 1): 440,
    (21496848 << 20 | 2): 441,
    (21496848 << 20 | 3): 442,
    (24673894 << 20 | 0): 406,
    (24673894 << 20 | 1): 420,
    (29424328 << 20 | 1): 438,
    (29424328 << 20 | 2): 439,
    (30461781 << 20 | 0): 448,
    (30461781 << 20 | 1): 449,
    (30936186 << 20 | 0): 492,
    (30936186 << 20 | 1): 493,
    (30936186 << 20 | 2): 427,
    (32314730 << 20 | 0): 492,
    (32314730 << 20 | 1): 493,
    (32314730 << 20 | 2): 427,
    (32588805 << 20 | 1): 441,
    (32588805 << 20 | 2): 442,
    (33970665 << 20 | 0): 369,
    (33970665 << 20 | 1): 370,
    (39037517 << 20 | 0): 492,
    (39037517 << 20 | 1): 493,
    (39037517 << 20 | 2): 427,
    (39238953 << 20 | 0): 471,
    (39238953 << 20 | 1): 478,
    (40695128 << 20 | 2): 438,
    (40695128 << 20 | 3): 439,
    (41201555 << 20 | 0): 492,
    (41201555 << 20 | 1): 493,
    (41201555 << 20 | 2): 427,
    (41858121 << 20 | 0): 448,
    (41858121 << 20 | 1): 486,
    (45041488 << 20 | 0): 492,
    (45041488 << 20 | 1): 493,
    (45041488 << 20 | 2): 427,
    (48576971 << 20 | 1): 448,
    (48576971 << 20 | 2): 422,
    (49680980 << 20 | 0): 492,
    (49680980 << 20 | 1): 493,
    (49680980 << 20 | 2): 427,
    (53839837 << 20 | 1): 440,
    (53839837 << 20 | 2): 441,
    (53839837 << 20 | 3): 442,
    (54289683 << 20 | 1): 467,
    (54289683 << 20 | 2): 468,
    (54289683 << 20 | 3): 469,
    (54520292 << 20 | 0): 492,
    (54520292 << 20 | 1): 493,
    (54520292 << 20 | 2): 427,
    (58074572 << 20 | 0): 406,
    (58074572 << 20 | 1): 407,
    (61587183 << 20 | 3): 438,
    (61587183 << 20 | 4): 439,
    (65026212 << 20 | 0): 492,
    (65026212 << 20 | 2): 427,
    (66816282 << 20 | 0): 492,
    (66816282 << 20 | 1): 493,
    (66816282 << 20 | 2): 427,
    (68809475 << 20 | 0): 492,
    (68809475 << 20 | 1): 493,
    (68809475 << 20 | 2): 427,
    (74576482 << 20 | 0): 492,
    (74576482 << 20 | 1): 493,
    (74576482 << 20 | 2): 427,
    (76614003 << 20 | 1): 438,
    (76614003 << 20 | 2): 439,
    (80367387 << 20 | 0): 492,
    (80367387 << 20 | 1): 493,
    (80367387 << 20 | 2): 427,
    (80925836 << 20 | 0): 492,
    (80925836 << 20 | 1): 493,
    (80925836 << 20 | 2): 427,
    (82012319 << 20 | 1): 369,
    (82012319 << 20 | 2): 370,
    (86198326 << 20 | 0): 408,
    (86198326 << 20 | 1): 409,
    (93130021 << 20 | 1): 467,
    (93130021 << 20 | 2): 468,
    (93130021 << 20 | 3): 469,
    (95090813 << 20 | 0): 492,
    (95090813 << 20 | 1): 493,
    (95090813 << 20 | 2): 427,
    (96565487 << 20 | 1): 438,
    (96565487 << 20 | 2): 439,
}


class DuelSession:
    # Binds the stream and the per-duel mirror of the board.
    def __init__(self, reader, writer, turn_timeout: int = 180):
        self.reader = reader
        self.writer = writer
        self.addr = writer.get_extra_info("peername")
        self.player_id = None
        self.duel_id = None
        self.closed = False
        self.send_lock = asyncio.Lock()
        # Serialize engine actions and pace them so the client can process each update.
        self.engine_command_lock = asyncio.Lock()

        self.turn_timeout = turn_timeout
        self.game_start_time = None

        self.Roshambo_complete = False
        self.turn_order_complete = False
        self.player_hand = None
        self.cpu_hand = None
        self.Roshambo_result = None
        self._banter = None
        self._in_battle = False
        self._match_task = None
        self._summoning = None
        self._batch = None
        self._batch_i = 0
        self._cpu_tried = set()
        self._cpu_tried_turn = -1
        self._lp = {0: 8000, 1: 8000}
        self._lm_cards = {}
        self._chain_links = []
        # Client-side card relations (Equip/Target and temporary chain targets).
        self._duel_relations = []
        self._chain_target_relations = []
        self._counter_counts = {}
        self._Roshambo_task = None
        self.turn_order = None
        self.pending_list_indices = []
        self._list_args = (
            None  # the last card list's arguments, to ask a forced choice again
        )
        self._option_list = False  # the open card list is a SELECT_OPTION's
        self._attacker = (
            None  # the client's attacker (player, zone) of its last attack command
        )
        self._taken_back = False  # an attack was taken back: the next command prompt starts with BattleEnd
        self._recent_commands = (
            []
        )  # the last engine commands sent, for the log when the client drops
        self._dlog = []  # the duel's commands for its replay (see dlog_finish)
        self._dlog_gate = False  # True while events and the opening are sent, not the questions put to the player
        self._dlog_first = (
            None  # 0 when this client went first: its commands are the replay's
        )
        self._dlog_meta = None
        self._reserved_token = (
            None  # (code, uid, row) of a token the client was shown before it arrives
        )
        self._card_origin = (
            {}
        )  # uid -> (team, zone, index, row) of a deck or Extra Deck card as the client table holds it
        self.team_to_client = {0: 0, 1: 1}
        self.uid_by_team_code = {0: {}, 1: {}}
        self.extra_pool = {0: {}, 1: {}}
        self.uid_to_code = {}
        self.card_locations = {}
        self._init_mirror()

    # Sends a duel-stream message.
    async def send_message(self, request_id, fields=None, items=None):
        if self.closed:
            return
        fields, items = fields or {}, items or []
        async with self.send_lock:
            self.writer.write(encode_frame(make_reply(request_id, fields, items)))
            await self.writer.drain()
        log.info(
            "[Duel] Sent YGO3 packet 0x%04X fields=%r items=%d",
            request_id,
            fields,
            len(items),
        )

    # Sends a client engine command (id + up to four parameters).
    def _dlog_push(self, command_id, params):
        """Keeps a command for the duel's replay (a log of what the client was told, not of what it was asked)."""
        if len(self._dlog) < DLOG_COMMAND_CAP and command_id not in DLOG_NEVER:
            self._dlog.append(
                (int(command_id), *[int(p) for p in (list(params) + [0] * 4)[:4]])
            )

    async def send_engine_command(self, command_id, params=None, record=None):
        """`record` is what the replay keeps instead of `params` (the real row of a card hidden from this client)."""
        async with self.engine_command_lock:
            params = list(params or [])
            if len(params) > 4:
                raise ValueError("YGO3 engine command takes at most four parameters")
            params += [0] * (4 - len(params))
            if int(command_id) == YGO3_Roshambo_BEGIN and self._dlog_first is not None:
                self._dlog.clear()  # a new duel of the match starts its own log
                self._dlog_first, self._dlog_meta = None, None
            if self._dlog_gate or int(command_id) in DLOG_ALWAYS:
                kept = record if record is not None else params
                if int(command_id) == YGO3_FIRST_BEGIN:
                    kept = [0, 0, 0, 0]  # a replay is not asked who goes first
                self._dlog_push(command_id, kept)
            fields = {
                "duelRequestName": YGO3_ENGINE_COMMAND,
                "id": int(command_id),
                "param1": int(params[0]),
                "param2": int(params[1]),
                "param3": int(params[2]),
                "param4": int(params[3]),
            }
            self._recent_commands.append(
                (int(command_id), tuple(int(p) for p in params))
            )
            del self._recent_commands[:-60]
            await self.send_message(YGO3_SERVER_DUEL, fields)
            if DUEL_ACTION_DELAY_SECONDS:
                await asyncio.sleep(DUEL_ACTION_DELAY_SECONDS)

    # Sends the independent turn and match clocks to the client. The match clock
    # is carried forward on every turn update instead of restarting at 10:00.
    async def send_duel_timer(self, timer_kind, other=0):
        turn_time = max(1, int(self.turn_timeout))
        if self.game_start_time is None:
            self.game_start_time = time.monotonic()
        elapsed = max(0, int(time.monotonic() - self.game_start_time))
        total_time = max(0, DUEL_TOTAL_TIME - elapsed)
        fields = {
            "duelRequestName": 0x14,
            "timerKind": int(timer_kind),
            "start": 1,
            "count1": turn_time,
            "total1": total_time,
            "count2": turn_time,
            "total2": total_time,
            "other": int(other),
            "count1_max": turn_time,
            "total1_max": total_time,
            "count2_max": turn_time,
            "total2_max": total_time,
            "other_max": int(other),
        }
        await self.send_message(YGO3_SERVER_DUEL, fields)

    # Starts the rock-paper-scissors that decides who chooses the turn order.
    async def begin_Roshambo(self):
        log.info("[Duel] Sending Roshambo_BEGIN to player %s", self.player_id)
        # The Roshambo scene shows the engine's clock slot 4, the timers message's `other` (0x518446); at 0 it
        # shows 00:00. timerKind 4 runs that slot, which then counts down by wall-clock seconds. It is
        # sent before the begin command (the scene reads the slot when it opens) and again after it.
        await self.send_duel_timer(4, other=Roshambo_TIME)
        await self.send_engine_command(YGO3_Roshambo_BEGIN, [0, 0, 0, 0])
        await self.send_duel_timer(4, other=Roshambo_TIME)
        self._start_Roshambo_timeout()

    async def send_opening_setup(self, duel, order):
        """Build the YGO3 opening board from the already-started OCG duel."""
        self._dlog_first = 0 if order == YGO3_FIRST else 1
        self._dlog_gate = True
        try:
            await self._send_opening_setup(duel, order)
        finally:
            self._dlog_gate = False

    async def _send_opening_setup(self, duel, order):
        rows_by_team = duel["original_deck_rows"]
        decks_by_team = duel["decks"]

        npc_seat = duel.get("npc_seat")
        pvp_team = self._pvp_team(duel) if self._pvp(duel) is not None else None
        if pvp_team is None and npc_seat not in (0, 1):
            raise RuntimeError("Cannot determine NPC seat for duel setup")

        client_team = pvp_team if pvp_team is not None else 1 - npc_seat
        cpu_team = 1 - client_team
        team_to_client = {client_team: 0, cpu_team: 1}

        first = 0 if order == YGO3_FIRST else 1

        team_cards = {}
        for team in (0, 1):
            original = rows_by_team[team]
            converted = decks_by_team[team]

            main = list(zip(original["main"], converted["main"]))
            extra = list(zip(original["extra"], converted["extra"]))

            if len(main) != len(converted["main"]):
                raise RuntimeError("Main Deck row/passcode count mismatch")
            if len(extra) != len(converted["extra"]):
                raise RuntimeError("Extra Deck row/passcode count mismatch")

            team_cards[team] = {
                "main": main,
                "extra": extra,
            }

        parsed = duel.get("initial_parsed_messages", [])

        cut = next(
            (i for i, m in enumerate(parsed) if m.get("type") == MSG["NEW_TURN"]),
            len(parsed),
        )
        parsed = parsed[:cut]
        drawn_by_team = {0: [], 1: []}

        for msg in parsed:
            if msg.get("type") != MSG["DRAW"]:
                continue
            team = int(msg.get("player", 0))
            if team not in drawn_by_team:
                continue
            for card in msg.get("drawn", []):
                drawn_by_team[team].append(int(card["code"]))

        for team in (0, 1):
            remaining = list(team_cards[team]["main"])
            ordered = []

            for code in drawn_by_team[team]:
                match_index = next(
                    (
                        i
                        for i, (_, card_code) in enumerate(remaining)
                        if card_code == code
                    ),
                    None,
                )
                if match_index is None:
                    raise RuntimeError(
                        f"Cannot map drawn OCG card {code} to YGO3 deck row"
                    )
                ordered.append(remaining.pop(match_index))

            team_cards[team]["main"] = ordered + remaining

        client_cards = team_cards[client_team]
        cpu_cards = team_cards[cpu_team]

        await self.send_message(
            YGO3_SERVER_DUEL,
            {
                "duelRequestName": 0x15,
                "FirstPlayer": first,
                "PlayerNum": 0,
                "PlayerType001": 0,
                "PlayerType002": 1,
                "MainDeckNum001": len(client_cards["main"]),
                "MainDeckNum002": len(cpu_cards["main"]),
                "ExtraDeckNum001": len(client_cards["extra"]),
                "ExtraDeckNum002": len(cpu_cards["extra"]),
            },
        )

        uid_by_team_code = {0: {}, 1: {}}
        extra_pool = {0: {}, 1: {}}
        next_uid = 1

        for team in (client_team, cpu_team):
            ygo3_player = team_to_client[team]

            for index, (row, code) in enumerate(team_cards[team]["main"]):
                uid = next_uid
                next_uid += 1

                uid_by_team_code[team].setdefault(code, []).append((uid, row))

                table_place = ygo3_player | (0x0D << 8) | (index << 16)
                await self.send_engine_command(
                    1000,
                    [
                        uid,
                        row if ygo3_player == 0 else 0,
                        self._cid(row if ygo3_player == 0 else 0),
                        table_place,
                    ],
                    record=[uid, row, self._cid(row), table_place],
                )

            for index, (row, code) in enumerate(team_cards[team]["extra"]):
                uid = next_uid
                next_uid += 1

                extra_pool[team].setdefault(code, []).append((uid, row))
                table_place = ygo3_player | (0x0C << 8) | (index << 16)
                await self.send_engine_command(
                    1000,
                    [
                        uid,
                        row if ygo3_player == 0 else 0,
                        self._cid(row if ygo3_player == 0 else 0),
                        table_place,
                    ],
                    record=[uid, row, self._cid(row), table_place],
                )

        self.team_to_client = dict(team_to_client)
        self.uid_by_team_code = {
            team: {code: list(entries) for code, entries in by_code.items()}
            for team, by_code in uid_by_team_code.items()
        }
        self.card_locations = {}
        self.uid_to_code = {}
        self._init_mirror()
        for team in (client_team, cpu_team):
            player = team_to_client[team]
            for zone, cards in (
                (0x0D, team_cards[team]["main"]),
                (0x0C, team_cards[team]["extra"]),
            ):
                for index, (row, code) in enumerate(cards):
                    candidates = self.uid_by_team_code[team].get(code, [])
                    if candidates:
                        self.card_locations[(team, zone, index)] = candidates.pop(0)
                        self.uid_to_code[
                            self.card_locations[(team, zone, index)][0]
                        ] = code

        self._card_origin = {
            entry[0]: (key[0], key[1], key[2], entry[1])
            for key, entry in self.card_locations.items()
            if key[1] in (0x0C, 0x0D)
        }
        await self.send_engine_command(1, [0, 0, 0, 0])
        await self.send_engine_command(0x0F, [0, 8000, 0, 0])
        await self.send_engine_command(0x0F, [1, 8000, 0, 0])

        # A replay has no setup message to give the piles their counts, so it sets them.
        counts = [
            len(team_cards[client_team]["main"]), len(team_cards[client_team]["extra"]),
            len(team_cards[cpu_team]["main"]), len(team_cards[cpu_team]["extra"]),
        ]  # fmt: skip
        self._dlog_meta = {"counts": counts}
        for player, zone, count in (
            (0, 0x0D, counts[0]), (1, 0x0D, counts[2]), (0, 0x0C, counts[1]), (1, 0x0C, counts[3]),
        ):  # fmt: skip
            self._dlog_push(DLOG_PILE_COUNT, [player, zone, count, 0])

        for player, zone in (
            (0, 0x0D),
            (1, 0x0D),
            (0, 0x0C),
            (1, 0x0C),
        ):
            await self.send_engine_command(0x16, [player, zone, 0, 0])

        hand_index = {0: 0, 1: 0}

        for msg in parsed:
            if msg.get("type") != MSG["DRAW"]:
                continue

            team = int(msg.get("player", 0))
            if team not in team_to_client:
                continue

            player = team_to_client[team]

            for card in msg.get("drawn", []):
                code = int(card["code"])
                candidates = uid_by_team_code[team].get(code, [])

                if not candidates:
                    raise RuntimeError(
                        f"No registered YGO3 card for drawn OCG code {code}"
                    )

                uid, row = candidates.pop(0)

                for old_key, old_value in list(self.card_locations.items()):
                    if old_key[0] == team and old_value[0] == uid:
                        self.card_locations.pop(old_key, None)
                        break
                index = hand_index[player]
                hand_index[player] += 1
                self.card_locations[(team, 0x0B, index)] = (uid, row)
                self.uid_to_code[uid] = code
                self.m_hand[team].append((uid, row))

                hand_place = player | (0x0B << 8) | (index << 16)
                await self.send_engine_command(
                    1000,
                    [
                        uid,
                        row if player == 0 else 0,
                        self._cid(row if player == 0 else 0),
                        hand_place,
                    ],
                    record=[uid, row, self._cid(row), hand_place],
                )

                from_place = player | (0x0D << 1)
                to_place = player | (0x0B << 1) | (index << 6)

                await self.send_engine_command(
                    0x1A,
                    [uid | (row << 16), from_place, to_place, 0],
                )

        self.uid_by_team_code = uid_by_team_code
        self.extra_pool = extra_pool
        for pool in (uid_by_team_code, extra_pool):
            for by_code in pool.values():
                for code, entries in by_code.items():
                    for uid, _row in entries:
                        self.uid_to_code[uid] = code
        self.skip_draw_phase = True
        self.turn_count = 0

        await self.send_engine_command(5, [first, 0, 0, 0])

        log.info(
            "[Duel] YGO3 opening setup sent: first=%s hands=%s",
            first,
            hand_index,
        )

    async def _reseat(self, duel_id, duel):
        """The engine's first turn always belongs to team 0, so when the Roshambo
        (or the choice) puts the CPU first the duel is rebuilt with the seats
        swapped and the CPU's deck on team 0."""
        npc_id = duel.get("npc_player_id")
        p1, p2 = duel["players"]
        d1, d2 = duel["original_decks"]
        DUEL_MANAGER.remove_duel(duel_id)
        new_id = DUEL_MANAGER.create_duel(p2, p1, d2, d1, npc_player_id=npc_id)
        new_duel = DUEL_MANAGER.get_duel(new_id)
        DUEL_CONNECTIONS.pop((duel_id, self.player_id), None)
        DUEL_CONNECTIONS[(new_id, self.player_id)] = self
        self.duel_id = new_id
        await self.process_initial_core_state(new_id, new_duel)
        log.info("[Duel] Re-seated duel %s as %s (CPU goes first)", duel_id, new_id)
        return new_id, new_duel

    # Applies the winner's first/second choice and starts the duel.
    async def resolve_turn_order(self, order):
        if order not in (YGO3_FIRST, YGO3_SECOND) or self.turn_order_complete:
            return

        found = DUEL_MANAGER.find_duel_for_player(self.player_id)
        if found is None:
            raise RuntimeError("Duel disappeared before opening setup")

        duel_id, duel = found
        if self._pvp(duel) is not None:  # two players: the winner chooses for both
            return await self._pvp_turn_order(duel_id, duel, order)

        self.turn_order = order
        self.turn_order_complete = True

        want_client_team = 0 if order == YGO3_FIRST else 1
        if 1 - int(duel.get("npc_seat", 1)) != want_client_team:
            duel_id, duel = await self._reseat(duel_id, duel)

        self.game_start_time = time.monotonic()
        self._start_match_clock()
        await self.send_duel_timer(0 if order == YGO3_FIRST else 1)
        await self.send_engine_command(YGO3_FIRST_RESOLVE, [order, 0, 0, 0])

        await self.send_opening_setup(duel, order)

        initial = duel.get("initial_parsed_messages", [])
        cut = next(
            (i for i, m in enumerate(initial) if m.get("type") == MSG["NEW_TURN"]),
            len(initial),
        )
        rest = initial[cut:]
        if not rest and duel.get("pending_prompt"):
            rest = [duel["pending_prompt"]]
        await self._pump(
            duel_id, duel, rest, duel.get("ocg_status", OCG_DUEL_STATUS_AWAITING)
        )

    # Plays the player's hand against the CPU's; repeats on a draw.
    def _cancel_match_clock(self):
        task, self._match_task = self._match_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _start_match_clock(self):
        """The match's time (DUEL_TOTAL_TIME from the turn order's resolution, the same clock the client shows)
        is enforced here: nothing else ends a duel whose time runs out."""
        self._cancel_match_clock()
        self._match_task = asyncio.create_task(self._match_timeout())

    async def _match_timeout(self):
        try:
            left = DUEL_TOTAL_TIME - (time.monotonic() - self.game_start_time)
            await asyncio.sleep(max(0.0, left))
            if self.closed or self.duel_ended:
                return
            log.info(
                "[Duel] Match time (%d seconds) ran out: the duel is a draw",
                DUEL_TOTAL_TIME,
            )
            self._match_task = None
            await self._finish_duel(3, 0)
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("[Duel] The match clock failed")

    def _cancel_Roshambo_timeout(self):
        task, self._Roshambo_task = self._Roshambo_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _start_Roshambo_timeout(self):
        """When the Rock, Paper, Scissors clock reaches 0 the server picks a hand for the player."""
        self._cancel_Roshambo_timeout()
        self._Roshambo_task = asyncio.create_task(self._Roshambo_timeout())

    async def _Roshambo_timeout(self):
        try:
            await asyncio.sleep(
                Roshambo_TIME + 1
            )  # one second past the 00:00 the player sees
            if self.closed or self.duel_ended or self.Roshambo_complete:
                return
            hand = secrets.randbelow(3)
            log.info(
                "[Duel] Rock, Paper, Scissors timed out; choosing hand %d for player %s",
                hand,
                self.player_id,
            )
            self._Roshambo_task = None
            await self.resolve_Roshambo(hand)
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("[Duel] Rock, Paper, Scissors timeout failed")

    async def resolve_Roshambo(self, player_hand):
        if player_hand not in (0, 1, 2):
            return
        self._cancel_Roshambo_timeout()
        duel = self._pvp()
        if duel is not None:  # two players: wait for the other's hand
            return await self._pvp_roshambo(duel, player_hand)
        self.player_hand = player_hand
        self.cpu_hand = secrets.randbelow(3)
        result = (
            0
            if self.cpu_hand == player_hand
            else (1 if self.cpu_hand == (player_hand + 1) % 3 else 2)
        )
        self.Roshambo_result = result

        await self.send_engine_command(
            YGO3_Roshambo_RESOLVE, [result, self.cpu_hand, player_hand, 0]
        )
        if result == 0:
            await self.send_duel_timer(
                4, other=Roshambo_TIME
            )  # a draw: a new hand, restart the clock
            self._start_Roshambo_timeout()
            return
        self.Roshambo_complete = True
        if result == 1:
            await self.send_engine_command(YGO3_FIRST_BEGIN, [1, 0, 0, 0])
        else:
            await self.send_engine_command(YGO3_FIRST_BEGIN, [0, 0, 0, 0])
            await self.resolve_turn_order(YGO3_SECOND)

    # Reads the engine's first output into the opening state.
    async def process_initial_core_state(self, duel_id, duel):
        status = duel.get("ocg_status")
        messages = duel.get("ocg_messages", b"")
        parsed_msgs = []

        if messages:
            parsed_msgs = parse_messages(messages, strict=False)
            log.info(
                "[Duel] Initial OCG messages: %s",
                [MSG_NAME.get(msg["type"], msg["type"]) for msg in parsed_msgs],
            )

            for msg in parsed_msgs:
                if msg["type"] == MSG["WIN"]:
                    log.info(
                        "[Duel] Win condition detected: player=%s reason=%s",
                        msg.get("player"),
                        msg.get("reason"),
                    )

        duel["initial_parsed_messages"] = parsed_msgs
        duel["initial_processed"] = True
        for event in parsed_msgs:
            if event.get("type") in PROMPTS:
                duel["pending_prompt"] = event

        log.info(
            "[Duel] Initial state saved: duel=%s status=%s messages=%d",
            duel_id,
            status,
            len(parsed_msgs),
        )

        native_duel = duel.get("native")
        if native_duel and DUEL_ENGINE:
            monsters = field_monsters(DUEL_ENGINE.dll, native_duel.handle)
            log.info("[Duel] Initial field monsters tracked: %d active", len(monsters))

    # Resets the server's copy of the client's card table.
    def _init_mirror(self):
        self.m_hand = {0: [], 1: []}
        self.m_field = {}
        self.m_pile = {}
        self.turn_team = None
        self.turn_count = 0
        self.phase_index = None
        self.in_battle = False
        self.skip_draw_phase = False
        self.duel_ended = False
        self.next_token_uid = 0x4000
        self.pending_list_indices = []

    # Maps an engine player (team) to the client's player number.
    def _cp(self, team):
        return self.team_to_client.get(int(team), int(team))

    # Maps a client player to the engine team.
    def _team(self, player):
        for team, client in self.team_to_client.items():
            if client == int(player):
                return team
        return int(player)

    # The engine team the human plays.
    @property
    def _client_team(self):
        return self._team(0)

    @staticmethod
    def _zone(location, sequence=0):
        """The client's zone number: 0-4 monsters, 5-9 Spell/Trap, 10 Field Spell,
        0xB hand, 0xC extra deck, 0xD deck, 0xE graveyard, 0xF banished."""
        location, sequence = int(location), int(sequence)
        if location == LOC_MZONE:
            return min(sequence, 4)
        if location == LOC_SZONE:
            if sequence == 5:
                return 10
            return 5 + min(sequence - 6 if sequence >= 6 else sequence, 4)
        return {
            LOC_HAND: 0x0B,
            LOC_EXTRA: 0x0C,
            LOC_DECK: 0x0D,
            LOC_GRAVE: 0x0E,
            LOC_REMOVED: 0x0F,
        }.get(location, 0)

    @staticmethod
    def _place_word(player, zone, index=0, position=0):
        """A move place: player | zone<<1 | index<<6, with the face-up bit 14 and
        (monsters only) the defence bit 15."""
        value = int(player) | (int(zone) << 1) | (int(index) << 6)
        faceup = position & (POS_FACEUP_ATTACK | POS_FACEUP_DEFENSE)
        if zone <= 10:
            if faceup:
                value |= 1 << 14
            if zone <= 4 and position & (POS_FACEUP_DEFENSE | POS_FACEDOWN_DEFENSE):
                value |= 1 << 15
        elif zone == 0x0E or (zone == 0x0F and faceup):
            value |= 1 << 14
        return value

    # The client card-table key for a zone and index.
    @staticmethod
    def _table_place(player, zone, index=0):
        return int(player) | (int(zone) << 8) | (int(index) << 16)

    def _visible_row(self, team, zone, position, row):
        """The CPU's hidden cards go to the client with row 0."""
        if self._cp(team) == 1 and (
            zone in (0x0B, 0x0C, 0x0D)
            or (zone <= 10 and position in (POS_FACEDOWN_ATTACK, POS_FACEDOWN_DEFENSE))
        ):
            return 0
        return row

    def _take(self, team, location, sequence, code):
        """Remove a card from the mirror: (uid, row, position, index) or None."""
        code = int(code)
        if location == LOC_HAND:
            hand = self.m_hand[team]
            idx = (
                sequence
                if 0 <= sequence < len(hand)
                and self.uid_to_code.get(hand[sequence][0]) == code
                else next(
                    (
                        i
                        for i, (u, _r) in enumerate(hand)
                        if self.uid_to_code.get(u) == code
                    ),
                    None,
                )
            )
            if idx is None:
                return None
            uid, row = hand.pop(idx)
            return uid, row, 0, idx
        if location in (LOC_MZONE, LOC_SZONE):
            entry = self.m_field.get((team, location, sequence))
            if entry is not None and self.uid_to_code.get(entry[0]) == code:
                self.m_field.pop((team, location, sequence))
            else:
                entry = None
            if entry is None:
                key = next(
                    (
                        k
                        for k, v in self.m_field.items()
                        if k[0] == team
                        and k[1] == location
                        and self.uid_to_code.get(v[0]) == code
                    ),
                    None,
                )
                if key is None:
                    # Last resort: the same card under another controller or zone type.
                    key = next(
                        (
                            k
                            for k, v in self.m_field.items()
                            if self.uid_to_code.get(v[0]) == code
                        ),
                        None,
                    )
                    if key is None:
                        log.warning(
                            "[Duel] _take: no card %s at team=%s loc=%s seq=%s; field=%s",
                            code,
                            team,
                            location,
                            sequence,
                            sorted(self.m_field),
                        )
                        return None
                entry = self.m_field.pop(key)
            return entry[0], entry[1], entry[2], 0
        if location in (LOC_GRAVE, LOC_REMOVED):
            pile = self.m_pile.setdefault((team, location), [])
            idx = (
                sequence
                if 0 <= sequence < len(pile)
                and self.uid_to_code.get(pile[sequence][0]) == code
                else next(
                    (
                        i
                        for i, (u, _r) in enumerate(pile)
                        if self.uid_to_code.get(u) == code
                    ),
                    None,
                )
            )
            if idx is None:
                return None
            uid, row = pile.pop(idx)
            return uid, row, POS_FACEUP_ATTACK, idx
        if location in (LOC_DECK, LOC_EXTRA):
            for pool in (
                (self.uid_by_team_code, self.extra_pool)
                if location == LOC_DECK
                else (self.extra_pool, self.uid_by_team_code)
            ):
                entries = pool.get(team, {}).get(code)
                if entries:
                    uid, row = entries.pop(0)
                    return uid, row, POS_FACEDOWN_DEFENSE, 0
        return None

    def _put(self, team, location, sequence, uid, row, position):
        """Add a card to the mirror; returns its index in a hand or pile."""
        if location == LOC_HAND:
            self.m_hand[team].append((uid, row))
            return len(self.m_hand[team]) - 1
        if location in (LOC_MZONE, LOC_SZONE):
            self.m_field[(team, location, sequence)] = (uid, row, position)
            return 0
        if location in (LOC_GRAVE, LOC_REMOVED):
            pile = self.m_pile.setdefault((team, location), [])
            pile.append((uid, row))
            return len(pile) - 1
        code = self.uid_to_code.get(uid, 0)
        pool = self.uid_by_team_code if location == LOC_DECK else self.extra_pool
        pool.setdefault(team, {}).setdefault(code, []).insert(0, (uid, row))
        return 0

    @staticmethod
    def _cid(row):
        """The card's Konami id (the row's `cid`), 0 for a hidden card."""
        card = GAME.cards.get(int(row)) if row else None
        return int(card.cid) if card is not None else 0

    def _lookup(self, team, location, sequence, code):
        """(uid, row, position) of an OCG card, or None, without removing it."""
        team, location, sequence, code = (
            int(team),
            int(location),
            int(sequence),
            int(code),
        )
        if location == LOC_HAND:
            hand = self.m_hand.get(team, [])
            if 0 <= sequence < len(hand):
                return hand[sequence][0], hand[sequence][1], 0
        elif location in (LOC_MZONE, LOC_SZONE):
            entry = self.m_field.get((team, location, sequence))
            if entry:
                return entry
        elif location in (LOC_GRAVE, LOC_REMOVED):
            pile = self.m_pile.get((team, location), [])
            if 0 <= sequence < len(pile):
                return pile[sequence][0], pile[sequence][1], POS_FACEUP_ATTACK
        for pool in (self.uid_by_team_code, self.extra_pool):
            entries = pool.get(team, {}).get(code)
            if entries:
                return entries[0][0], entries[0][1], POS_FACEDOWN_DEFENSE
        return None

    # Re-sends hand positions after cards left or arrived.
    async def _hand_refresh(self, team, start):
        player = self._cp(team)
        for i in range(start, len(self.m_hand[team])):
            uid, row = self.m_hand[team][i]
            await self.send_engine_command(
                1000,
                [
                    uid,
                    self._visible_row(team, 0x0B, 0, row),
                    0,
                    self._table_place(player, 0x0B, i),
                ],
            )

    # Re-sends a deck/grave/banished pile's order.
    # The third value is 0, as in every other table entry this server sends for a grave or banished card (a card's
    # arrival in the pile in _on_move, the hand's refresh). A card leaving the grave resent the rest of the pile with
    # its Konami id there, and the client closed at the first such move (Debris Dragon bringing back Shield Wing).
    async def _pile_refresh(self, team, location, start):
        player = self._cp(team)
        zone = 0x0E if location == LOC_GRAVE else 0x0F
        pile = self.m_pile.get((team, location), [])
        for i in range(start, len(pile)):
            uid, row = pile[i]
            await self.send_engine_command(
                1000,
                [
                    uid | (1 << 24),
                    row,
                    0,
                    self._table_place(player, zone, i),
                ],
            )

    async def _send_monster_record(self, player, zone, row):
        """The 9-value record behind a monster's label and card info panel."""
        card = GAME.cards.get(row)
        if card is None:
            return

        def stat(value):
            return 0xFFFF if value < 0 or value >= 5110 else int(value)

        key = int(player) | (int(zone) << 8)
        await self.send_engine_command(0x3E9, [0, card.cid, card.race, card.attribute])
        await self.send_engine_command(
            0x3EA, [0, card.level, stat(card.atk), stat(card.defense)]
        )
        await self.send_engine_command(
            0x3EB, [key, stat(card.atk), stat(card.defense), card.cid]
        )

    # Mirrors an engine MSG_MOVE to the client's card table.
    # --- Tribute, Fusion and Synchro Summons as Konami's server showed them ---------
    @staticmethod
    def _summon_family(reason):
        """The family of a material's move by its reason: a tribute for a summon, a Fusion or Synchro material."""
        if reason & REASON_RELEASE and reason & REASON_SUMMON:
            return "tribute"
        if reason & REASON_MATERIAL and reason & REASON_SYNCHRO:
            return "synchro"
        if reason & REASON_MATERIAL and reason & REASON_FUSION:
            return "fusion"
        # Contact Fusions (Gladiator Beasts...) send their materials as a cost with no Fusion reason.
        if reason & REASON_MATERIAL and not reason & (
            REASON_RELEASE | REASON_RITUAL | REASON_XYZ
        ):
            return "contact"
        return None

    @staticmethod
    def _move_kind(reason, from_zone, to_zone, to_position):
        """The high half of command 0x1A's first parameter."""
        reason = int(reason)
        from_zone, to_zone, to_position = int(from_zone), int(to_zone), int(to_position)
        if reason & REASON_DESTROY:
            return 8 if reason & REASON_BATTLE else 6
        if reason & REASON_RELEASE:
            return 9
        if 0 <= to_zone < 5 and reason & REASON_SPSUMMON:
            return 3
        face_up = bool(to_position & (POS_FACEUP_ATTACK | POS_FACEUP_DEFENSE))
        if from_zone == 0x0B and 0 <= to_zone < 5 and not face_up:
            return 5
        if from_zone == 0x0B and 0 <= to_zone < 5 and reason & REASON_SUMMON:
            return 2
        if from_zone == 0x0B and 5 <= to_zone <= 10:
            return 4 if face_up else 5
        return 0

    def _is_tuner(self, code):
        try:
            row = DUEL_ENGINE.database.get_card(int(code))
            return bool(row is not None and int(row["type"]) & 0x1000)
        except Exception:
            return False

    def _material_peek(self, team, location, sequence, code, taken):
        """(uid, row) of the card an engine place names, among the cards not yet `taken` in this batch."""
        if location == LOC_HAND:
            left = [e for e in self.m_hand.get(team, []) if e[0] not in taken]
            if (
                0 <= sequence < len(left)
                and self.uid_to_code.get(left[sequence][0]) == code
            ):
                return left[sequence][0], left[sequence][1]
            return next(
                ((e[0], e[1]) for e in left if self.uid_to_code.get(e[0]) == code), None
            )
        if location in (LOC_MZONE, LOC_SZONE):
            entry = self.m_field.get((team, location, sequence))
            if (
                entry
                and entry[0] not in taken
                and self.uid_to_code.get(entry[0]) == code
            ):
                return entry[0], entry[1]
            for (t, loc, _seq), e in self.m_field.items():
                if (
                    t == team
                    and loc == location
                    and e[0] not in taken
                    and self.uid_to_code.get(e[0]) == code
                ):
                    return e[0], e[1]
        return None

    def _find_hidden(self, uid):
        """(team, zone, index, row) of a card as the client table holds it: in a hand or on a field, or where it started
        in the Deck or Extra Deck. None when it is in a pile (the client has those open) or unknown.
        """
        for team, hand in self.m_hand.items():
            for index, entry in enumerate(hand):
                if entry[0] == uid:
                    return team, 0x0B, index, entry[1]
        for (team, loc, seq), entry in self.m_field.items():
            if entry[0] == uid:
                return team, self._zone(loc, seq), 0, entry[1]
        for pile in self.m_pile.values():
            if any(entry[0] == uid for entry in pile):
                return None
        return self._card_origin.get(uid)

    async def _reveal(self, uid):
        """The CPU's card as the client's table must hold it before an animation names it (#79). The client holds the
        opponent's hidden cards without a picture (row 0) and draws an animation's card from its table, so a Fusion
        or Synchro Summon showed only the light and an opponent's activation from the hand showed no card. Its table
        entry is sent again with the real row first. A card of the client's own side needs nothing.
        """
        found = self._find_hidden(uid)
        if found is None:
            return
        team, zone, index, row = found
        player = self._cp(team)
        if player != 1 or not row:
            return
        await self.send_engine_command(
            1000, [uid, row, self._cid(row), self._table_place(player, zone, index)]
        )

    async def _summon_before_move(self, msg):
        """Before a MOVE: a Tribute, Fusion or Synchro Summon's commands. The first material's move marks every
        material of the summon that moves in this batch; each plays its effect before its own move, except a
        Synchro's, which are all tuned at the first, the Tuners first (the client's first Tuner starts its level
        sums again, and the Synchro animation crashed on sums that left one out). A Fusion's materials from the
        hand crashed the client when their effects ran ahead of the first move."""
        reason = int(msg.get("reason", 0))
        family = self._summon_family(reason)
        src = msg.get("from", {})
        s_team, s_loc, s_seq = (
            int(src.get("controller", 0)),
            int(src.get("location", 0)),
            int(src.get("sequence", 0)),
        )
        if not family:
            # A tribute for a Set: the monster goes to its zone face down and no summon follows.
            dst = msg.get("to", {})
            if (
                self._summoning
                and self._summoning["family"] == "tribute"
                and int(dst.get("location", 0)) == LOC_MZONE
                and int(dst.get("position", 0)) & 0xA
            ):
                self._summoning = None
            return
        s = self._summoning
        if not (s and s["family"] == family and not s["arrived"]):
            s = {
                "family": family,
                "count": 0,
                "tuned": 0,
                "arrived": False,
                "code": 0,
                "played": [],
                "uids": [],
            }
        here = self._material_peek(s_team, s_loc, s_seq, int(msg.get("card", 0)), [])
        # This material was marked already (by the first of its batch): it plays its effect now.
        if here is not None:
            for i, (uid, run) in enumerate(s["played"]):
                if uid == here[0]:
                    del s["played"][i]
                    if run:
                        # An earlier material leaving the hand renumbered this one and hid it again.
                        await self._reveal(uid)
                        await self.send_engine_command(run[0], run[1])
                    self._summoning = s
                    return
        materials, taken = [], []
        for x in (self._batch[self._batch_i :] if self._batch else [msg]):
            if (
                x.get("type") != MSG["MOVE"]
                or self._summon_family(int(x.get("reason", 0))) != family
            ):
                continue
            f = x.get("from", {})
            team, loc, seq = (
                int(f.get("controller", 0)),
                int(f.get("location", 0)),
                int(f.get("sequence", 0)),
            )
            code = int(x.get("card", 0))
            found = self._material_peek(team, loc, seq, code, taken)
            if found is None:
                continue
            taken.append(found[0])
            materials.append(
                (
                    found[0],
                    found[1],
                    self._cp(team),
                    self._zone(loc, seq),
                    family == "synchro" and self._is_tuner(code),
                )
            )
        if family == "synchro":
            materials.sort(
                key=lambda m: not m[4]
            )  # the Tuners first, otherwise in order
        marks = {
            "tribute": (CMD_TRIBUTE_SET, CMD_TRIBUTE_RUN),
            "fusion": (CMD_MATERIAL_SET, CMD_MATERIAL_RUN),
            "synchro": (CMD_TUNING_SET, CMD_TUNING_RUN),
        }.get(family)
        runs = []
        for uid, row, player, zone, tuner in materials:
            await self._reveal(uid)
        for uid, row, player, zone, tuner in materials:
            if marks:
                await self.send_engine_command(marks[0], [player, zone, uid, 0])
        for uid, row, player, zone, tuner in materials:
            card = GAME.cards.get(int(row)) if row else None
            level = int(card.level) if card is not None else 0
            variant = 0
            if family == "synchro":
                if tuner:
                    s["tuned"] += 1
                    variant = level | (0x100 if s["tuned"] == 1 else 0x200)
                else:
                    variant = level
            runs.append(
                (uid, (marks[1], [player, zone, uid, variant]) if marks else None)
            )
        s["count"] += len(materials)
        s["uids"].extend(m[0] for m in materials)
        if family == "synchro":
            for i, (uid, run) in enumerate(runs):
                if run:
                    await self.send_engine_command(run[0], run[1])
                runs[i] = (uid, None)
        if here is not None:
            for i, (uid, run) in enumerate(runs):
                if uid == here[0]:
                    del runs[i]
                    if run:
                        await self.send_engine_command(run[0], run[1])
                    break
        s["played"] = runs
        self._summoning = s

    async def _summon_arrival(self, msg, team, location, uid, code):
        """The Extra Deck monster's arrival: its materials, the Fusion/Synchro animation and its summon line
        (Konami's logs: 8 for a Synchro, 6 for a Fusion)."""
        s = self._summoning
        reason = int(msg.get("reason", 0))
        if not (s and reason & REASON_SPSUMMON and location == LOC_EXTRA):
            return
        if s["family"] == "tribute" or s["arrived"]:
            return
        kind, line = {"synchro": (2, SUMMON_SYNCHRO), "contact": (1, SUMMON_EXTRA)}.get(
            s["family"], (0, SUMMON_EXTRA)
        )
        uids = s["uids"]
        await self._reveal(uid)
        for material in uids:
            await self._reveal(material)
        at = lambda seq, i: seq[i] if i < len(seq) else 0
        await self.send_engine_command(
            CMD_MATERIAL_LIST, [len(uids), at(uids, 0), at(uids, 1), at(uids, 2)]
        )
        rest = uids[3:]
        for start in range(0, len(rest), 4):
            chunk = rest[start : start + 4]
            await self.send_engine_command(
                CMD_MATERIAL_LIST_MORE, [at(chunk, i) for i in range(4)]
            )
        player = self._cp(team)
        await self.send_engine_command(
            CMD_RUN_FUSION, [player, uid, (kind << 16) | s["count"], 0]
        )
        await self.send_engine_command(
            CMD_SPEAK_SUMMON, [player, 0x8000 | uid, line, 0]
        )
        s["arrived"] = True
        s["code"] = int(code)

    async def _on_move(self, msg):
        src, dst = msg.get("from", {}), msg.get("to", {})
        code = int(msg.get("card", 0))
        s_team, s_loc = int(src.get("controller", 0)), int(src.get("location", 0))
        s_seq = int(src.get("sequence", 0))
        d_team, d_loc = int(dst.get("controller", 0)), int(dst.get("location", 0))
        d_seq, d_pos = int(dst.get("sequence", 0)), int(dst.get("position", 0))

        if d_loc & LOC_OVERLAY or s_loc & LOC_OVERLAY:
            log.warning("[Duel] Xyz material moves are not translated (code=%s)", code)
            return

        if s_loc == 0:

            reserved = self._reserved_token
            if reserved and reserved[0] == code:
                # The token the client was asked a position for (see _reserve_token).
                _code, uid, row = reserved
                self._reserved_token = None
            else:
                uid = self.next_token_uid
                self.next_token_uid += 1
                row = 3902
            self.uid_to_code[uid] = code
            taken = (uid, row, d_pos, 0)
            s_zone_hint = None
        else:
            if SUMMON_ANIMATIONS:
                try:
                    await self._summon_before_move(msg)
                except Exception:
                    log.exception(
                        "[Duel] Summon animation (materials) failed; continuing without it"
                    )
                    self._summoning = None
            taken = self._take(s_team, s_loc, s_seq, code)
            s_zone_hint = True
            if taken is None:
                log.warning(
                    "[Duel] MOVE of a card the mirror does not hold: code=%s from=%s",
                    code,
                    src,
                )
                return

        uid, row, old_pos, s_idx = taken
        s_player, d_player = self._cp(s_team), self._cp(d_team)
        if SUMMON_ANIMATIONS and s_loc:
            try:
                await self._summon_arrival(msg, s_team, s_loc, uid, code)
            except Exception:
                log.exception(
                    "[Duel] Summon animation (arrival) failed; continuing without it"
                )
                self._summoning = None

        if d_loc == 0:
            s_zone = self._zone(s_loc, s_seq)
            await self.send_engine_command(0x1F, [s_player, s_zone, 0, 0])
            return

        s_zone = self._zone(s_loc, s_seq) if s_zone_hint else self._zone(d_loc, d_seq)
        d_zone = self._zone(d_loc, d_seq)
        s_index = s_idx if s_zone in (0x0B, 0x0E, 0x0F) else 0
        s_position = int(src.get("position", old_pos)) if s_loc else d_pos

        # A destroyed card (REASON_DESTROY, 0x1) leaving the field or the hand: CardVanish before its
        # move; without it the card stays drawn after a battle.
        if int(msg.get("reason", 0)) & 0x1 and s_loc and s_zone <= 0x0B:
            await self.send_engine_command(
                0x1F, [s_player, s_zone | (s_index << 8), 0, 0]
            )

        # Keep the source pile's table entries in memory-renumbered order, but defer
        # sending them until after the arriving card's table entry. The reference
        # translator sends destination CARD first, shifted pile CARD entries second,
        # and MOVE last; reversing the first two can leave the client resolving the
        # old pile slot while the moved UID is being installed at its destination.
        d_idx = self._put(d_team, d_loc, d_seq, uid, row, d_pos)
        d_index = d_idx if d_zone in (0x0B, 0x0E, 0x0F) else 0

        flag = (1 << 24) if d_zone in (0x0E, 0x0F) else 0
        await self.send_engine_command(
            1000,
            [
                uid | flag,
                self._visible_row(d_team, d_zone, d_pos, row),
                0,
                self._table_place(d_player, d_zone, d_index),
            ],
        )
        move_kind = self._move_kind(msg.get("reason", 0), s_zone, d_zone, d_pos)
        # The reference translator installs a face-up monster's stat record before
        # the MOVE animation, so the client has the data when it creates the field object.
        if d_loc == LOC_MZONE and d_pos & (POS_FACEUP_ATTACK | POS_FACEUP_DEFENSE):
            await self._send_monster_record(d_player, d_zone, row)
        if s_loc in (LOC_GRAVE, LOC_REMOVED):
            await self._pile_refresh(s_team, s_loc, s_idx)

        await self.send_engine_command(
            0x1A,
            [
                uid | (move_kind << 16),
                self._place_word(s_player, s_zone, s_index, s_position),
                self._place_word(d_player, d_zone, d_index, d_pos),
                0,
            ],
        )

        if s_loc == LOC_HAND:
            await self._hand_refresh(s_team, s_idx)

        if FIELD_BACKGROUND and (
            d_zone == FIELD_SPELL_ZONE or s_zone == FIELD_SPELL_ZONE
        ):
            try:
                await self._field_change(row, d_zone, d_pos, s_zone, s_position)
            except Exception:
                log.exception(
                    "[Duel] Field Spell background failed; continuing without it"
                )

    async def _field_change(self, row, to_zone, to_pos, from_zone, from_pos):
        """The duel field's background: the Field Spell's Konami id when a card is face up in the Field zone,
        0 when a face-up one leaves it (as Konami's server sent it, after the move's commands).
        """
        faceup = POS_FACEUP_ATTACK | 0x4  # POS_FACEUP_ATTACK, POS_FACEUP_DEFENSE
        if to_zone == FIELD_SPELL_ZONE and to_pos & faceup:
            log.info(
                "[Duel] Field Spell background: row %s, Konami id %s",
                row,
                self._cid(row),
            )
            await self.send_engine_command(CMD_FIELD_CHANGE, [self._cid(row), 0, 0, 0])
        elif (
            from_zone == FIELD_SPELL_ZONE
            and from_pos & faceup
            and to_zone != FIELD_SPELL_ZONE
        ):
            log.info("[Duel] Field Spell background: cleared")
            await self.send_engine_command(CMD_FIELD_CHANGE, [0, 0, 0, 0])

    # Mirrors a position change (attack/defense, face-up/down).
    async def _on_position(self, team, location, sequence, code, new_position):
        key = (team, location, sequence)
        entry = self.m_field.get(key)
        if entry is None:
            key = next(
                (
                    k
                    for k, v in self.m_field.items()
                    if k[0] == team
                    and k[1] == location
                    and self.uid_to_code.get(v[0]) == int(code)
                ),
                None,
            )
            entry = self.m_field.get(key) if key else None
        if entry is None:
            return
        uid, row, old_position = entry
        self.m_field[key] = (uid, row, new_position)
        player = self._cp(team)
        zone = self._zone(location, key[2])
        old_word = self._place_word(player, zone, 0, old_position)
        new_word = self._place_word(player, zone, 0, new_position)

        await self.send_engine_command(0x1A, [uid | (row << 16), old_word, new_word, 0])
        await self.send_engine_command(0x1C, [new_word, 0, 0, 0])
        if location == LOC_MZONE and new_position & (
            POS_FACEUP_ATTACK | POS_FACEUP_DEFENSE
        ):
            await self._send_monster_record(player, zone, row)
        if FIELD_BACKGROUND and zone == FIELD_SPELL_ZONE and location == LOC_SZONE:
            try:
                await self._field_change(row, zone, new_position, zone, old_position)
            except Exception:
                log.exception(
                    "[Duel] Field Spell background failed; continuing without it"
                )

    def _event_card_place(self, loc):
        """Resolve an engine Loc to (client player, client zone, uid, row)."""
        if not isinstance(loc, dict):
            return None
        team = int(loc.get("controller", 0))
        location = int(loc.get("location", 0))
        sequence = int(loc.get("sequence", 0))
        if location not in (LOC_MZONE, LOC_SZONE):
            return None
        found = self._lookup(
            team, location, sequence, int(loc.get("code", loc.get("cid", 0)) or 0)
        )
        if not found:
            return None
        uid, row = int(found[0]), int(found[1])
        return self._cp(team), self._zone(location, sequence), uid, row

    async def _set_duel_relation(self, relation, add=True):
        """Send a client card-relation marker, avoiding duplicate add/remove commands."""
        relation = tuple(int(x) for x in relation)
        if add:
            if relation in self._duel_relations:
                return
            self._duel_relations.append(relation)
        else:
            if relation not in self._duel_relations:
                return
            self._duel_relations.remove(relation)
        await self.send_engine_command(
            0x3F9, [relation[0], relation[1], relation[2], 1 if add else 0]
        )
        await self.send_engine_command(0x26, [0, 0, 0, 0])

    async def _translate_card_link(self, msg, kind):
        source = self._event_card_place(msg.get("card", {}))
        target = self._event_card_place(msg.get("target", {}))
        if not source or not target:
            log.debug("[Duel] Skipping unresolved card link %s: %r", kind, msg)
            return
        marker = 2 if kind == "equip" else 8
        relation = (source[0] | (source[1] << 8), target[0] | (target[1] << 8), marker)
        await self._set_duel_relation(relation, add=(kind != "cancel"))

    # Translates one engine event to client commands (summons, attacks, damage, chains...).
    async def _translate_event(self, msg):
        t = msg.get("type")
        if t == MSG["NEW_TURN"]:
            team = int(msg.get("player", 0))
            if SUMMON_ANIMATIONS and self.turn_count > 0 and self.turn_team is not None:
                # The turn's end speaks for the player whose turn it was.
                await self.send_engine_command(
                    CMD_SPEAK_TURN_END, [self._cp(self.turn_team), 0, 0, 0]
                )
            self.turn_team = team
            self.phase_index = None
            if isinstance(self._banter, dict):
                # Older/partially initialised banter state must never crash a duel.
                # setdefault also repairs state created before these fields existed.
                b = self._banter
                b.setdefault("started", False)
                b.setdefault("turn_reactions", 0)
                b.setdefault("next", 0.0)
                if not b.get("started", False):
                    b["started"] = True
                    self._say("greet", delay=4.0)
                if team == self._banter_team():
                    b["turn_reactions"] = 0
                    if self.turn_count > 0:
                        self._say("turn", delay=2.0)
            await self.send_duel_timer(self._cp(team))

            if self.turn_count > 0:
                await self.send_engine_command(6, [self._cp(team), 0, 0, 0])
            self.turn_count += 1
        elif t == MSG["NEW_PHASE"]:
            self._summoning = None
            phase = int(msg.get("phase", 0))
            index = (
                0
                if phase == 0x01
                else (
                    1
                    if phase == 0x02
                    else (
                        2
                        if phase == 0x04
                        else (
                            3
                            if phase in (0x08, 0x10, 0x20, 0x40, 0x80)
                            else 4 if phase == 0x100 else 5
                        )
                    )
                )
            )
            if self.in_battle and index != 3:
                self.in_battle = False
                await self.send_engine_command(0xE, [0, 0, 0, 0])
            if index == 3:
                self.in_battle = True
            if self.skip_draw_phase and index == 0:
                self.skip_draw_phase = False
                self.phase_index = 0
            elif index != self.phase_index:
                self.phase_index = index
                team = self.turn_team if self.turn_team is not None else 0
                await self.send_engine_command(5, [self._cp(team), index, 0, 0])
                if SUMMON_ANIMATIONS and index == 0:
                    await self.send_engine_command(
                        CMD_SPEAK_DRAW, [self._cp(team), 1, 0, 0]
                    )
        elif t == MSG["DRAW"]:
            team = int(msg.get("player", 0))
            player = self._cp(team)
            for card in msg.get("drawn", []):
                code = int(card["code"])
                entries = self.uid_by_team_code.get(team, {}).get(code)
                if not entries:
                    log.warning(
                        "[Duel] Drawn card %s is not in the mirror's deck (team %s)",
                        code,
                        team,
                    )
                    continue
                uid, row = entries.pop(0)
                self.m_hand[team].append((uid, row))
                index = len(self.m_hand[team]) - 1
                await self.send_engine_command(
                    1000,
                    [
                        uid,
                        self._visible_row(team, 0x0B, 0, row),
                        0,
                        self._table_place(player, 0x0B, index),
                    ],
                )
                await self.send_engine_command(
                    0x1A,
                    [
                        uid | (row << 16),
                        self._place_word(player, 0x0D),
                        self._place_word(player, 0x0B, index),
                        0,
                    ],
                )
        elif t == MSG["MOVE"]:
            await self._on_move(msg)
        elif t in (MSG["SUMMONING"], MSG["SPSUMMONING"]):
            team = int(msg.get("controller", 0))
            location = int(msg.get("location", LOC_MZONE))
            seq = int(msg.get("sequence", 0))
            code = int(msg.get("code", msg.get("cid", 0)) or 0)
            # Match the reference translator: resolve the card from the exact engine
            # place reported by MSG_SUMMONING / MSG_SPSUMMONING, rather than
            # assuming that every summon event is in the main monster zone.
            found = self._lookup(team, location, seq, code)
            if found is not None and code:
                mirrored_code = int(self.uid_to_code.get(found[0], 0) or 0)
                if mirrored_code and mirrored_code != code:
                    log.warning(
                        "[Duel] Summon target mismatch at team=%s location=%s sequence=%s: event code=%s mirror code=%s uid=%s; skipping summon animation",
                        team,
                        location,
                        seq,
                        code,
                        mirrored_code,
                        found[0],
                    )
                    found = None
            summoning, self._summoning = self._summoning, None
            if found and location in (LOC_MZONE, LOC_SZONE):
                player = self._cp(team)
                if SUMMON_ANIMATIONS:
                    # The summon line first: 0 a Normal Summon, 1 a Tribute Summon, 5 a Special Summon; not
                    # again for an Extra Deck monster whose arrival already said its own.
                    spoken = bool(
                        summoning
                        and summoning["arrived"]
                        and summoning["code"] == int(msg.get("code", 0))
                    )
                    tribute = bool(summoning and summoning["family"] == "tribute")
                    kind = (
                        (SUMMON_TRIBUTE if tribute else SUMMON_NORMAL)
                        if t == MSG["SUMMONING"]
                        else SUMMON_SPECIAL
                    )
                    if not spoken:
                        await self.send_engine_command(
                            CMD_SPEAK_SUMMON, [player, 0x8000 | found[0], kind, 0]
                        )
                # The place as moves give it, with its face and position bits (Konami's logs: 0x4000 | place);
                # the effect plays at that zone (0x514E5A).
                place = self._place_word(
                    player,
                    self._zone(location, seq),
                    0,
                    int(msg.get("position", POS_FACEUP_ATTACK)) or POS_FACEUP_ATTACK,
                )
                await self.send_engine_command(
                    0x38 if t == MSG["SUMMONING"] else 0x39,
                    [place, found[0], 0, 0],
                )
        elif t == MSG["POS_CHANGE"]:
            await self._on_position(
                int(msg.get("controller", 0)),
                int(msg.get("location", LOC_MZONE)),
                int(msg.get("sequence", 0)),
                msg.get("code", 0),
                int(msg.get("position", 0)),
            )
        elif t == MSG["FLIPSUMMONING"]:
            team, seq = int(msg.get("controller", 0)), int(msg.get("sequence", 0))
            found = (
                self._lookup(team, LOC_MZONE, seq, msg.get("code", 0))
                if SUMMON_ANIMATIONS
                else None
            )
            player = self._cp(team)
            if found:
                await self.send_engine_command(
                    CMD_SPEAK_SUMMON, [player, 0x8000 | found[0], SUMMON_FLIP, 0]
                )
            await self._on_position(
                team,
                LOC_MZONE,
                seq,
                msg.get("code", 0),
                POS_FACEUP_ATTACK,
            )
            if found:
                place = self._place_word(
                    player, self._zone(LOC_MZONE, seq), 0, POS_FACEUP_ATTACK
                )
                await self.send_engine_command(0x38, [place, found[0], 1, 0])
        elif t in (MSG["DAMAGE"], MSG["RECOVER"], MSG["PAY_LPCOST"]):
            player = int(msg.get("player", 0))
            amount = int(msg.get("amount", 0))

            delta = amount if t == MSG["RECOVER"] else -amount
            self._lp[player] = max(0, self._lp.get(player, 8000) + delta)

            if LP_ANIMATION:
                # As Konami's server sent it: the change shown (param3's low byte 1: its number and sound),
                # the avatar's damage line (0x4D), then the change applied (low byte 0). The shown half
                # alone leaves the LP pop-up open, which is why one message with 0 was used before.
                kind = (
                    4
                    if t == MSG["RECOVER"]
                    else 2 if t == MSG["PAY_LPCOST"] else 1 if self._in_battle else 0
                )
                change = delta & 0xFFFFFFFF
                cp = self._cp(player)
                await self.send_engine_command(0x10, [cp, change, (kind << 8) | 1, 0])
                await self.send_engine_command(0x4D, [cp, change, kind, 0])
                await self.send_engine_command(0x10, [cp, change, kind << 8, 0])
            else:
                # param3 stays 0: no pop-up, and the LP changes silently.
                await self.send_engine_command(
                    0x10, [self._cp(player), delta & 0xFFFFFFFF, 0, 0]
                )

            try:
                found = DUEL_MANAGER.find_duel_for_player(self.player_id)
                if found:
                    _, duel_data = found
                    native = duel_data.get("native")
                    if native and hasattr(native, "handle"):

                        pass
            except Exception:
                pass

        elif t == MSG["LPUPDATE"]:
            player = int(msg.get("player", 0))
            lp = int(msg.get("lp", 0))
            self._lp[player] = lp

            await self.send_engine_command(0x0F, [self._cp(player), lp, 0, 0])

        elif t == MSG["SHUFFLE_HAND"]:
            team = int(msg.get("player", 0))
            player = self._cp(team)
            available = list(self.m_hand[team])
            reordered = []
            for code in msg.get("cards", []):
                match = next(
                    (
                        i
                        for i, (u, _r) in enumerate(available)
                        if self.uid_to_code.get(u) == int(code)
                    ),
                    None,
                )
                if match is None:
                    continue
                reordered.append(available.pop(match))
            self.m_hand[team] = reordered + available
            await self._hand_refresh(team, 0)
            await self.send_engine_command(0x12, [player, 0, 0, 0])
        elif t == MSG["SHUFFLE_DECK"]:
            await self.send_engine_command(
                0x15, [self._cp(msg.get("player", 0)), 0, 0, 0]
            )
        elif t == MSG["ATTACK"]:
            card, target = msg.get("card", {}), msg.get("target")
            player = self._cp(card.get("controller", 0))
            zone = self._zone(card.get("location", LOC_MZONE), card.get("sequence", 0))
            if target:
                t_player = self._cp(target.get("controller", 0))
                t_zone = self._zone(
                    target.get("location", LOC_MZONE), target.get("sequence", 0)
                )
            else:
                t_player, t_zone = 1 - player, 16
                if (
                    self._banter
                    and int(card.get("controller", 0)) == self._banter_team()
                ):
                    self._say("direct", delay=4.0, reaction=True)
            self._in_battle = True
            await self.send_engine_command(0xA, [0, 0, 0, 0])
            await self.send_engine_command(
                0xC, [player | (zone << 8), t_player, t_zone, 0]
            )
        elif t == MSG["BATTLE"]:
            # The battle's run step (0xD): the damage each player takes, by ATK against ATK, or DEF when the
            # target defends (effects that change it are not followed). The client pairs the figures with
            # the two cards and then shows the outcome; without it the battle never resolves on screen. A
            # card's destruction is shown by the MOVE that confirms it, not by this message.
            card, target = msg.get("card", {}), msg.get("target", {})
            if not int(target.get("location", 0)):
                await self.send_engine_command(
                    0xD, [0, 0, 0, 0]
                )  # a direct attack: the LP change shows it
            else:
                if int(target.get("position", 0)) & (
                    POS_FACEUP_ATTACK | POS_FACEDOWN_ATTACK
                ):
                    diff = int(card.get("attack", 0)) - int(target.get("attack", 0))
                    to_attacker, to_target = max(-diff, 0), max(diff, 0)
                else:
                    to_attacker = max(
                        int(target.get("defense", 0)) - int(card.get("attack", 0)), 0
                    )
                    to_target = 0
                damage = [0, 0]
                attacker = self._cp(card.get("controller", 0))
                damage[attacker] = to_attacker
                damage[1 - attacker] = to_target
                await self.send_engine_command(0xD, [damage[0], damage[1], 0, 0])
        elif t in (MSG["DAMAGE_STEP_END"], MSG["ATTACK_DISABLED"]):
            self._in_battle = False
            await self.send_engine_command(0xE, [0, 0, 0, 0])
        elif t == MSG["CHAINING"]:
            loc = int(msg.get("location", 0))
            zone = (
                self._zone(loc, msg.get("sequence", 0))
                if loc
                in (
                    LOC_MZONE,
                    LOC_SZONE,
                    LOC_HAND,
                    LOC_GRAVE,
                    LOC_REMOVED,
                    LOC_DECK,
                    LOC_EXTRA,
                )
                else 16
            )
            link_player = self._cp(msg.get("controller", 0))
            # CardActivate: the card's activation effect by its type, before the ChainSet (Konami's server
            # sent it for every Spell/Trap activation). Its place is face up, as moves give it.
            if (loc in (LOC_MZONE, LOC_SZONE) and zone <= 10) or loc in (
                LOC_HAND,
                LOC_GRAVE,
                LOC_REMOVED,
                LOC_DECK,
            ):
                found = self._lookup(
                    msg.get("controller", 0),
                    loc,
                    msg.get("sequence", 0),
                    msg.get("code", 0),
                )
                if found and loc in (LOC_HAND, LOC_DECK):
                    # The CPU's card is held without its picture: shown before its line and its effect (#79).
                    await self._reveal(found[0])
                if found and SUMMON_ANIMATIONS:
                    # The activation line: a Spell/Trap says 2 then 3 (as from the hand, since a Set card is
                    # face up by its MSG_CHAINING), a monster 4.
                    if 5 <= zone <= 10:
                        await self.send_engine_command(
                            CMD_SPEAK_ACTIVATE, [link_player, 0x8000 | found[0], 2, 0]
                        )
                        await self.send_engine_command(
                            CMD_SPEAK_ACTIVATE, [link_player, 0x8000 | found[0], 3, 0]
                        )
                    else:
                        await self.send_engine_command(
                            CMD_SPEAK_ACTIVATE, [link_player, 0x8000 | found[0], 4, 0]
                        )
                if found:
                    await self.send_engine_command(
                        0x22,
                        [
                            self._place_word(
                                link_player,
                                zone,
                                0 if zone <= 10 else int(msg.get("sequence", 0)),
                                POS_FACEUP_ATTACK,
                            ),
                            self._cid(found[1]),
                            found[0],
                            0,
                        ],
                    )
            self._chain_links.append((link_player, zone))
            await self.send_engine_command(
                0x33,
                [link_player, zone, int(msg.get("chain_size", 1)), 0],
            )
        elif t == MSG["CONFIRM_CARDS"]:
            viewer = self._cp(msg.get("player", 0))
            for loc in msg.get("cards", []):
                if not isinstance(loc, dict):
                    continue
                team = int(loc.get("controller", 0))
                location = int(loc.get("location", 0))
                sequence = int(loc.get("sequence", 0))
                code = int(loc.get("code", loc.get("cid", 0)) or 0)
                found = self._lookup(team, location, sequence, code)
                if not found:
                    continue
                uid = int(found[0])
                owner = self._cp(team)
                # Match the reference's viewer rule: never reveal the CPU's own
                # private hand to the client when the CPU was the message's viewer.
                if viewer != 0 and owner != 0:
                    continue
                if location == LOC_HAND:
                    await self._reveal(uid)
                    await self.send_engine_command(0x13, [owner, sequence, 0, 0])
                elif location in (LOC_MZONE, LOC_SZONE) and owner == 1 and viewer == 0:
                    await self._reveal(uid)
        elif t == MSG["CONFIRM_DECKTOP"]:
            # Reveal only the named top cards; keep the hidden deck mirror intact.
            for loc in msg.get("cards", []):
                team = int(loc.get("controller", msg.get("player", 0)))
                code = int(loc.get("code", loc.get("cid", 0)) or 0)
                found = self._lookup(team, LOC_DECK, int(loc.get("sequence", 0)), code)
                if found:
                    await self._reveal(found[0])
        elif t == MSG["DECK_TOP"]:
            team = int(msg.get("player", 0))
            code = int(msg.get("code", msg.get("cid", 0)) or 0)
            found = self._lookup(team, LOC_DECK, int(msg.get("count", 0)), code)
            if found:
                uid, row = found[0], found[1]
                player = self._cp(team)
                await self.send_engine_command(
                    1000, [uid | (1 << 24), row, 0, self._table_place(player, 0x0D, 0)]
                )
                await self.send_engine_command(1023, [player, 0x0D, 0, 0])
        elif t == MSG["REVERSE_DECK"]:
            # Deck orientation is a state change in the client; the following DECK_TOP
            # events supply the visible top-card table entries.
            self._decks_reversed = not getattr(self, "_decks_reversed", False)
        elif t == MSG["SHUFFLE_SET_CARD"]:
            # Reconcile the field cards to the final places supplied by the engine. A
            # sequence of field swaps is sufficient because the shuffled set stays on field.
            for destination in msg.get("places", []):
                if not isinstance(destination, dict):
                    continue
                team = int(destination.get("controller", 0))
                location = int(destination.get("location", 0))
                sequence = int(destination.get("sequence", 0))
                code = int(destination.get("code", destination.get("cid", 0)) or 0)
                if location not in (LOC_MZONE, LOC_SZONE) or not code:
                    continue
                dest_key = (team, location, sequence)
                current_key = next(
                    (
                        k
                        for k, v in self.m_field.items()
                        if self.uid_to_code.get(v[0]) == code
                    ),
                    None,
                )
                if current_key is None or current_key == dest_key:
                    continue
                current_entry = self.m_field.get(current_key)
                dest_entry = self.m_field.get(dest_key)
                if current_entry is None or dest_entry is None:
                    continue
                current_loc = {
                    "controller": current_key[0],
                    "location": current_key[1],
                    "sequence": current_key[2],
                    "code": self.uid_to_code.get(current_entry[0], 0),
                }
                dest_loc = {
                    "controller": team,
                    "location": location,
                    "sequence": sequence,
                    "code": self.uid_to_code.get(dest_entry[0], 0),
                }
                await self._translate_event(
                    {"type": MSG["SWAP"], "card1": current_loc, "card2": dest_loc}
                )
        elif t == MSG["SWAP_GRAVE_DECK"]:
            team = int(msg.get("player", 0))
            grave_codes = [
                int(c.get("code", c.get("cid", 0)) or 0)
                for c in msg.get("grave", [])
                if isinstance(c, dict)
            ]
            extra_codes = [
                int(c.get("code", c.get("cid", 0)) or 0)
                for c in msg.get("extra", [])
                if isinstance(c, dict)
            ]
            extra_counts = {}
            for code in extra_codes:
                extra_counts[code] = extra_counts.get(code, 0) + 1
            current_extra = self.extra_pool.get(team, {})
            current_counts = {
                code: len(entries) for code, entries in current_extra.items()
            }
            # Old Graveyard cards leave from the top. Return Extra Deck monsters to Extra
            # when the post-swap Extra Deck contains another copy; otherwise return to Deck.
            pile = self.m_pile.setdefault((team, LOC_GRAVE), [])
            while pile:
                uid, _row = pile[-1]
                code = int(self.uid_to_code.get(uid, 0))
                to_location = (
                    LOC_EXTRA
                    if current_counts.get(code, 0) < extra_counts.get(code, 0)
                    else LOC_DECK
                )
                await self._on_move(
                    {
                        "reason": 0,
                        "card": code,
                        "from": {
                            "controller": team,
                            "location": LOC_GRAVE,
                            "sequence": len(pile) - 1,
                            "position": POS_FACEUP_ATTACK,
                        },
                        "to": {
                            "controller": team,
                            "location": to_location,
                            "sequence": 0,
                            "position": POS_FACEDOWN_DEFENSE,
                        },
                    }
                )
                if pile and pile[-1][0] == uid:
                    log.warning(
                        "[Duel] SWAP_GRAVE_DECK: could not move Graveyard card %s; stopping reconciliation",
                        code,
                    )
                    break
                if to_location == LOC_EXTRA:
                    current_counts[code] = current_counts.get(code, 0) + 1
            # The engine's resulting Graveyard order is supplied as card codes.
            for code in grave_codes:
                pool = self.uid_by_team_code.get(team, {}).get(code)
                if not pool:
                    log.warning(
                        "[Duel] SWAP_GRAVE_DECK: card %s not found in Deck mirror", code
                    )
                    continue
                await self._on_move(
                    {
                        "reason": 0,
                        "card": code,
                        "from": {
                            "controller": team,
                            "location": LOC_DECK,
                            "sequence": 0,
                            "position": POS_FACEDOWN_DEFENSE,
                        },
                        "to": {
                            "controller": team,
                            "location": LOC_GRAVE,
                            "sequence": len(
                                self.m_pile.setdefault((team, LOC_GRAVE), [])
                            ),
                            "position": POS_FACEUP_ATTACK,
                        },
                    }
                )
        elif t == MSG["SWAP"]:
            a = self._event_card_place(msg.get("card1", {}))
            b = self._event_card_place(msg.get("card2", {}))
            if a and b:
                pa, za, ua, ra = a
                pb, zb, ub, rb = b
                if za <= 10 and zb <= 10:
                    ea = self.m_field.pop(
                        (
                            self._team(pa),
                            int(msg["card1"].get("location", LOC_MZONE)),
                            int(msg["card1"].get("sequence", 0)),
                        ),
                        None,
                    )
                    eb = self.m_field.pop(
                        (
                            self._team(pb),
                            int(msg["card2"].get("location", LOC_MZONE)),
                            int(msg["card2"].get("sequence", 0)),
                        ),
                        None,
                    )
                    if ea and eb:
                        ka = (
                            self._team(pa),
                            int(msg["card1"].get("location", LOC_MZONE)),
                            int(msg["card1"].get("sequence", 0)),
                        )
                        kb = (
                            self._team(pb),
                            int(msg["card2"].get("location", LOC_MZONE)),
                            int(msg["card2"].get("sequence", 0)),
                        )
                        self.m_field[ka], self.m_field[kb] = eb, ea
                        await self.send_engine_command(
                            0x1B,
                            [
                                0,
                                self._place_word(pa, za, 0, ea[2]),
                                self._place_word(pb, zb, 0, eb[2]),
                                0,
                            ],
                        )
                        for player, zone, entry in ((pa, za, eb), (pb, zb, ea)):
                            await self.send_engine_command(
                                1000,
                                [
                                    entry[0],
                                    self._visible_row(
                                        self._team(player), zone, entry[2], entry[1]
                                    ),
                                    0,
                                    self._table_place(player, zone, 0),
                                ],
                            )
                            if zone < 5 and entry[2] & (
                                POS_FACEUP_ATTACK | POS_FACEUP_DEFENSE
                            ):
                                await self._send_monster_record(player, zone, entry[1])
        elif t == "field":
            # The engine sidecar reports effect-modified monster stats after a step.
            for monster in msg.get("monsters", []):
                team = int(monster.get("controller", 0))
                seq = int(monster.get("sequence", 0))
                position = int(monster.get("position", 0) or 0)
                if seq >= 5 or not (
                    position & (POS_FACEUP_ATTACK | POS_FACEUP_DEFENSE)
                ):
                    continue
                entry = self.m_field.get((team, LOC_MZONE, seq))
                if not entry:
                    continue
                uid, row, _old_pos = entry
                card = GAME.cards.get(row)
                if card is None:
                    continue
                level = int(monster.get("level") or getattr(card, "level", 0) or 0)
                atk = max(0, int(monster.get("attack", getattr(card, "atk", 0)) or 0))
                defense = max(
                    0, int(monster.get("defense", getattr(card, "def", 0)) or 0)
                )
                base_atk = max(
                    0, int(monster.get("base_attack", getattr(card, "atk", 0)) or 0)
                )
                base_def = max(
                    0, int(monster.get("base_defense", getattr(card, "def", 0)) or 0)
                )
                player, zone = self._cp(team), seq
                cid = self._cid(row)
                await self.send_engine_command(
                    0x3E9,
                    [
                        0,
                        cid,
                        int(getattr(card, "race", 0) or 0),
                        int(getattr(card, "attribute", 0) or 0),
                    ],
                )
                await self.send_engine_command(0x3EA, [0, level, atk, defense])
                await self.send_engine_command(
                    0x3EB, [player | (zone << 8), base_atk, base_def, cid]
                )
        elif t == MSG["HINT"]:
            # Hints are consumed by the prompt translator (e.g. SELECTMSG card-list titles);
            # retain the latest one for diagnostics without emitting a client command.
            self._last_engine_hint = (
                int(msg.get("player", 0)),
                int(msg.get("hint_type", 0)),
                int(msg.get("hint", 0)),
                msg.get("hint_text"),
            )
        elif t == MSG["FIELD_DISABLED"]:
            # MSG_FIELD_DISABLED uses two 16-bit side masks; the client mask uses bits 0-4 for
            # monster zones and 5-9 for Spell/Trap zones, with 1 meaning usable.
            mask = int(msg.get("field_mask", 0))

            def usable(team):
                disabled = (mask >> (16 * int(team))) & 0xFFFF
                value = 0
                for z in range(5):
                    if not (disabled & (1 << z)):
                        value |= 1 << z
                    if not (disabled & (1 << (8 + z))):
                        value |= 1 << (5 + z)
                return value

            own = self._client_team
            packed = usable(own) | (usable(1 - own) << 16)
            await self.send_engine_command(1006, [packed, 0, 0, 0])
            await self.send_engine_command(0x26, [0, 0, 0, 0])
        elif t == MSG["CARD_TARGET"]:
            await self._translate_card_link(msg, "target")
        elif t == MSG["EQUIP"]:
            await self._translate_card_link(msg, "equip")
        elif t == MSG["CANCEL_TARGET"]:
            await self._translate_card_link(msg, "cancel")
        elif t == MSG["BECOME_TARGET"]:
            # The engine names the cards selected as targets after the chain link is announced.
            source = self._chain_links[-1] if self._chain_links else None
            chain_size = len(self._chain_links)
            for loc in msg.get("cards", []):
                target = self._event_card_place(loc)
                if not target:
                    continue
                player, zone, _uid, _row = target
                await self.send_engine_command(0x19, [player, zone, 0, 0])
                if source:
                    relation = (source[0] | (source[1] << 8), player | (zone << 8), 8)
                    await self._set_duel_relation(relation, True)
                    self._chain_target_relations.append((chain_size, relation))
        elif t == MSG["CHAIN_SOLVED"]:
            chain_size = int(msg.get("chain_size", 0))
            keep = []
            for n, relation in self._chain_target_relations:
                if n == chain_size:
                    await self._set_duel_relation(relation, False)
                else:
                    keep.append((n, relation))
            self._chain_target_relations = keep
        elif t in (MSG["ADD_COUNTER"], MSG["REMOVE_COUNTER"]):
            team = int(msg.get("controller", 0))
            location = int(msg.get("location", 0))
            sequence = int(msg.get("sequence", 0))
            found = self._lookup(team, location, sequence, 0)
            if found and location in (LOC_MZONE, LOC_SZONE):
                uid = int(found[0])
                zone = self._zone(location, sequence)
                counter_type = int(msg.get("counter_type", 0))
                counter_kinds = {
                    1: 0,
                    0x1002: 42,
                    3: 6,
                    4: 15,
                    5: 8,
                    6: 4,
                    8: 11,
                    0x1009: 39,
                    10: 18,
                    0x100E: 37,
                    15: 10,
                    16: 21,
                    17: 3,
                    22: 24,
                    24: 12,
                    0x1019: 40,
                    27: 2,
                    28: 7,
                    29: 17,
                    30: 9,
                    32: 13,
                    0x1021: 43,
                    34: 19,
                    35: 20,
                    37: 5,
                    0x102A: 36,
                    0x90: 35,
                    0x1090: 35,
                    0x91: 14,
                    0x94: 16,
                    0x1096: 41,
                    0x1097: 22,
                }
                kind = counter_kinds.get(counter_type, 38)
                key = (uid, kind)
                held = self._counter_counts.get(key, 0)
                count = max(0, int(msg.get("count", 0)))
                change = count if t == MSG["ADD_COUNTER"] else -min(count, held)
                self._counter_counts[key] = max(0, held + change)
                if change:
                    await self.send_engine_command(
                        0x27,
                        [self._cp(team) | (zone << 8), change & 0xFFFFFFFF, kind, 0],
                    )
        elif t == MSG["TOSS_COIN"]:
            player = self._cp(msg.get("player", 0))
            results = list(msg.get("results", []))
            for start in range(0, len(results), 3):
                coins = results[start : start + 3]
                faces = sum((1 << i) for i, heads in enumerate(coins) if heads)
                packed = player | (len(coins) << 6) | (1 << 14)
                await self.send_engine_command(0x3C, [packed, 0, faces, 0])
        elif t == MSG["TOSS_DICE"]:
            player = self._cp(msg.get("player", 0))
            for face in msg.get("results", []):
                await self.send_engine_command(0x3D, [player, 0, int(face), 0])
        elif t == MSG["CHAIN_SOLVING"]:
            # The resolving link's own {player, zone, link}, as its ChainSet (Konami's logs).
            n = int(msg.get("chain_size", 1))
            player, zone = (
                self._chain_links[n - 1] if 0 < n <= len(self._chain_links) else (0, 0)
            )
            await self.send_engine_command(0x34, [player, zone, n, 0])
        elif t == MSG["CHAIN_END"]:
            for _n, relation in list(self._chain_target_relations):
                await self._set_duel_relation(relation, False)
            self._chain_target_relations = []
            self._chain_links = []
        elif t == MSG["SET"]:
            # CardSet: the Set effect after a Set's move (Konami's server sent it).
            loc = int(msg.get("location", 0))
            if loc in (LOC_MZONE, LOC_SZONE):
                zone = self._zone(loc, msg.get("sequence", 0))
                await self.send_engine_command(
                    0x1E, [self._cp(msg.get("controller", 0)), zone, int(zone < 5), 0]
                )
        elif t == MSG["WIN"]:
            winner = int(msg.get("player", 0))
            if winner not in (0, 1):
                result = 3
            else:
                result = 1 if winner == self._client_team else 2
            await self._finish_duel(
                result,
                self._end_reason(int(msg.get("reason", 1))) if result != 3 else 0,
            )

    # The client's duel-end reason (text 1999 + reason) for an EDOPro win reason.
    @staticmethod
    def _end_reason(reason):
        return {
            0: 12,  # surrendered (Konami's logs: 12)
            1: 1,  # Life Points reduced to 0
            2: 2,  # ran out of cards in the Deck
            3: 11,  # ran out of time
            4: 14,  # disconnected
            0x10: 3,  # Exodia the Forbidden One
            0x11: 7,  # Final Countdown
            0x12: 9,  # Vennominaga
            0x14: 10,  # Exodius
            0x15: 4,  # Destiny Board
            0x16: 6,  # Last Turn
        }.get(
            reason, 8
        )  # "has won with" a card

    # --- LLM-generated NPC chat -----------------------------------------------------------------------
    def _banter_setup(self, duel):
        """Set up the NPC chat identity; dialogue comes only from the LLM decision."""
        if self._banter is not None:
            return
        self._banter = False
        virtual = duel.get("npc_player_id")
        if not virtual:
            return
        npc_id = int(virtual) - NPC_VIRTUAL_BASE
        if npc_id < NPC_FIRST_ID:
            return
        character = npc_character(virtual)
        name = (
            character["name"]
            if character
            else str(
                GAME.texts.get(
                    NPC_NAME_TEXT + 2 * ((npc_id - NPC_FIRST_ID) // NPC_ID_STEP), ""
                )
            ).strip()
        )
        name = name or f"NPC {npc_id}"
        self._banter = {
            "id": npc_id,
            "name": name,
            "next": 0.0,
            "started": False,
            "turn_reactions": 0,
        }
        if ANNOUNCE_ENABLED:
            log.info("[Chat] LLM announcements enabled for NPC %s (%s)", npc_id, name)

    def _banter_team(self):
        return 1 - self._client_team  # the engine team the NPC plays

    def _banter_player_name(self):
        session = STATE.online.get(self.player_id)
        try:
            return str(session.account.username) or "duelist"
        except Exception:
            return "duelist"

    def _say(self, kind, delay=1.0, card=None, reaction=False):
        """Queue a short line from the NPC already assigned to this duel.

        The existing game's NPC name/id remains the chat sender. A character with a profile in
        NPC_CHARACTER_STYLES speaks its own lines; any other NPC gets generic lines tuned by
        aggression and caution.
        """
        b = self._banter
        if not isinstance(b, dict) or not ANNOUNCE_ENABLED:
            return

        npc_name = str(b.get("name", "the opponent"))
        style = NPC_CHARACTER_STYLES.get(npc_name.casefold(), {})
        aggression = float(style.get("aggression", 0.0) or 0.0)
        caution = float(style.get("caution", 0.0) or 0.0)
        player_name = self._banter_player_name()

        own_lines = (style.get("lines") or {}).get(kind)
        if own_lines:
            line = random.choice(own_lines).replace("{p}", player_name)
            asyncio.create_task(self._banter_send(line, delay))
            return

        if kind == "greet":
            if aggression >= 0.45:
                lines = [
                    f"{player_name}, I hope you're ready. I won't hold back!",
                    "Let's settle this with a duel. Show me your strongest moves!",
                ]
            elif caution >= 0.65:
                lines = [
                    "A duel is won by thinking ahead. I'll be watching every move.",
                    f"Good luck, {player_name}. Don't underestimate this duel.",
                ]
            else:
                lines = [
                    f"Good to see you, {player_name}. Let's have a great duel!",
                    "All right, let's see how this duel plays out!",
                ]
        elif kind == "turn":
            if aggression >= 0.45:
                lines = [
                    "My turn. Time to take the initiative!",
                    "I'll make this turn count!",
                ]
            elif caution >= 0.65:
                lines = [
                    "I'll consider my options carefully.",
                    "Every move matters. Let's see...",
                ]
            else:
                lines = [
                    "My turn! Let's see what the cards have in store.",
                    "The duel is far from over!",
                ]
        elif kind == "direct":
            lines = ["You left yourself open!", "I'll take that opportunity!"]
        elif kind == "win":
            lines = [
                "That was a worthy duel. I'll remember this victory!",
                "A good duel, but today the victory is mine.",
            ]
        elif kind == "lose":
            lines = [
                "You fought well. This time, the victory is yours.",
                "I lost... I'll learn from this duel and come back stronger.",
            ]
        else:
            return

        line = random.choice(lines)
        asyncio.create_task(self._banter_send(line, delay))

    def _announce(self, action, selected, reason):
        """The NPC says in the duel chat what it is playing, from the LM Studio decision it just made.
        A card it Sets stays unnamed (the opponent must not see it) and so does the model's reason for it.
        """
        b = self._banter
        if not b or not ANNOUNCE_ENABLED:
            return
        name = (
            selected.get("name")
            or (selected.get("attacker") or {}).get("name")
            or "a monster"
        )
        sentence = ""
        if action in ("summon", "activate", "attack"):
            # Show the complete LLM reason in the duel chat, not just its first
            # sentence or an arbitrary 140-character prefix.
            sentence = " ".join(str(reason or "").split())
        if action == "summon":
            line = f"I summon {name}!"
        elif action == "activate":
            line = f"I activate {name}!"
        elif action == "attack":
            line = f"{name}, attack!"
        elif action == "monster_set":
            line = "I set a monster face-down."
        elif action == "spell_set":
            line = "I set a card."
        else:
            return
        if sentence:
            line += " " + sentence
        asyncio.create_task(self._banter_send(line, 1.5))

    async def _banter_send(self, text, delay):
        b = self._banter
        try:
            loop = asyncio.get_running_loop()
            due = max(loop.time() + delay, b["next"])
            b["next"] = due + BANTER_GAP
            await asyncio.sleep(max(0.0, due - loop.time()))
            STATE.online_push(
                self.player_id,
                0x2455,
                {},
                [
                    MessageRecord(
                        fields={
                            "from_id": b["id"],
                            "pname": b["name"],
                            "chat_type": 0,
                            "chat_str": text,
                        }
                    )
                ],
            )
        except Exception:
            log.exception("[Chat] Could not send an NPC line")

    async def _finish_duel(self, result, reason):
        """Command 2 on the duel connection and 0x2009 on the front connection."""
        if self.duel_ended:
            return
        self.duel_ended = True
        self._cancel_match_clock()
        log.info(
            "[Duel] Ending duel: result=%s reason=%s (1 win, 2 loss, 3 draw)",
            result,
            reason,
        )
        try:
            await self.send_engine_command(2, [result, reason, 0, 0])
        except (ConnectionError, OSError):
            log.info(
                "[Duel] The result could not be sent to player %s: the connection is gone",
                self.player_id,
            )
        peer = self._pvp_peer()
        found_duel = (
            DUEL_MANAGER.find_duel_for_player(self.player_id) if DUEL_MANAGER else None
        )
        dlog_link = None
        if found_duel is not None:
            try:
                dlog_link = dlog_finish(
                    self, found_duel[0], found_duel[1], result, reason, peer
                )
            except Exception:
                log.exception("[DuelLog] Could not keep this duel's log")
        if found_duel is not None:
            duel_id, duel = found_duel
            if not duel.get("recording_saved"):
                duel["recording_saved"] = True
                first, second = duel.get("players", (self.player_id, 0))
                opponent = second if self.player_id == first else first
                winner = (
                    self.player_id
                    if result == 1
                    else (opponent if result == 2 else None)
                )
                STATE.duel_records.append(
                    {
                        "id": str(duel_id),
                        "date": datetime.now(timezone.utc).strftime(
                            "%Y-%m-%d %H:%M:%S UTC"
                        ),
                        "player_1_id": int(first),
                        "player_2_id": int(second),
                        "player_1_name": _public_player_name(first),
                        "player_2_name": _public_player_name(second),
                        "winner_id": winner,
                        "result": (
                            "Draw"
                            if winner is None
                            else ("Player 1 win" if winner == first else "Player 2 win")
                        ),
                        "reason": int(reason),
                        "npc": duel.get("npc_player_id") is not None,
                        "events": list(duel.get("recording_events", []))[-3000:],
                    }
                )
                STATE.duel_records = STATE.duel_records[-500:]
        record = STATE.player(self.player_id)
        opponent_id = 0
        if found_duel is not None:
            players = list(found_duel[1].get("players", ()))
            opponent_id = found_duel[1].get("npc_player_id") or next(
                (p for p in players if p != self.player_id), 0
            )
        head_to_head = None
        if record is not None:
            head_to_head = count_duel(record, opponent_id, result)
            try:
                STATE.save()
            except Exception:
                log.exception("[Duel] Could not save the duel result")
        # The result screen's panels: the record against this opponent, else the lifetime totals.
        wins, losses, draws = head_to_head or (
            int((record or {}).get("n_win", 0)),
            int((record or {}).get("n_lose", 0)),
            int((record or {}).get("n_draw", 0)),
        )
        result_data = MessageRecord(
            fields={
                "name": "resultData",
                "win": wins,
                "lose": losses,
                "draw": draws,
                "win_add": 1 if result == 1 else 0,
                "lose_add": 1 if result == 2 else 0,
                "draw_add": 1 if result == 3 else 0,
            }
        )
        duel_data = MessageRecord(
            tag=7,
            fields={
                "name": "duelData",
                "host": FRONT_ADDRESS,
                "port": DUEL_PORT,
                "time_total": DUEL_TOTAL_TIME,
                "time_turn": DUEL_TURN_TIME,
            },
            items=[
                MessageRecord(
                    fields={
                        "name": "gameServer",
                        "host": FRONT_ADDRESS,
                        "port": DUEL_PORT,
                    }
                ),
                MessageRecord(
                    fields={"name": "regulation", "regulation_id": login_regulation()}
                ),
                MessageRecord(
                    fields={
                        "name": "rule",
                        "match_type": 4,
                        "time_total": DUEL_TOTAL_TIME,
                        "time_turn": DUEL_TURN_TIME,
                    }
                ),
                MessageRecord(
                    fields={"name": "players"},
                    items=[
                        MessageRecord(
                            fields={"player_id": self.player_id}, items=[result_data]
                        )
                    ],
                ),
                MessageRecord(
                    fields={"name": "result", "duel_end": 1, "duel_result": result}
                    | ({"dlogURL": dlog_link} if dlog_link else {})
                ),
            ],
        )
        if not STATE.online_push(self.player_id, 0x2009, {}, [duel_data]):
            # The result screen waits for this push, so keep trying for a while (the front connection
            # may be reconnecting).
            asyncio.create_task(self._retry_result_push(duel_data))
        self._report_to_front(result)
        front = STATE.online.get(self.player_id)
        if front is not None:
            front.npc_native_duel_id = None
        log.info("[Duel] Duel over: result=%s reason=%s", result, reason)
        if (
            peer is not None and not peer.duel_ended
        ):  # the other player's side of the same result
            await peer._finish_duel({1: 2, 2: 1, 3: 3}[result], reason)
        # The NPC's closing line goes out well after the result, so nothing else is on the front connection
        # while the result screen opens.
        try:
            if self._banter and result in (1, 2):
                self._say("lose" if result == 1 else "win", delay=8.0)
        except Exception:
            log.exception("[Chat] Could not queue the closing line")

    async def _retry_result_push(self, duel_data):
        for _ in range(40):
            await asyncio.sleep(0.5)
            if STATE.online_push(self.player_id, 0x2009, {}, [duel_data]):
                log.info("[Duel] Result push delivered on retry")
                return
        log.error(
            "[Duel] The result screen's 0x2009 could not be delivered to player %s",
            self.player_id,
        )

    def _report_to_front(self, result):
        """A duel between two players asks both for a manner rating (0x2CEC) and
        reports its winner to the user event it belongs to, once per duel.
        Duels against an NPC do neither."""
        found = (
            DUEL_MANAGER.find_duel_for_player(self.player_id) if DUEL_MANAGER else None
        )
        if found is None:
            return
        _, duel = found
        if duel.get("npc_player_id") is not None or duel.get("reported"):
            return
        duel["reported"] = True
        first, second = duel["players"]
        opponent = second if self.player_id == first else first
        request_evaluations(first, second)
        winner = {1: self.player_id, 2: opponent}.get(result)
        uev_report_result(self.player_id, opponent, winner)
        try:
            official_report(self.player_id, opponent, winner)
            championship_report(self.player_id, opponent, winner)
        except Exception:
            log.exception("[Event] A duel's result could not be counted")

    def _cmd_place(self, card):
        """The command map's key for an OCG card: hand index, monster slot as the
        index of zone 0, or a Spell/Trap or pile zone at index 0."""
        player = self._cp(card.get("controller", 0))
        loc, seq = int(card.get("location", 0)), int(card.get("sequence", 0))
        if loc == LOC_HAND:
            return self._table_place(player, 0x0B, seq)
        if loc == LOC_MZONE:
            return self._table_place(player, 0, seq)
        return self._table_place(player, self._zone(loc, seq), 0)

    async def _send_field_target(self, duel, prompt):
        """The client's attack target as the game asks it: the attack on its attacker, then a command map with a
        Confirm on each target's monster zone, in battle mode. False when the targets can't be picked on the field
        (the caller shows the card list)."""
        attacker = self._attacker
        targets = prompt.get("selects", [])
        if not FIELD_ATTACK_TARGET or attacker is None or not targets:
            return False
        if any(int(card.get("location", 0)) != LOC_MZONE for card in targets):
            return False
        player, zone = attacker
        places = sorted({self._cmd_place(card) for card in targets})
        raw = bytearray()
        for place in places:
            raw.extend(struct.pack(">II", place, 1 << MENU_CONFIRM))
        raw.extend(struct.pack("BB", FLAG_RIGHT_CLICK, 1))
        await self.send_engine_command(CMD_BATTLE_INIT, [0, 0, 0, 0])
        await self.send_engine_command(
            CMD_BATTLE_ATTACK, [player | (zone << 8), 1 - player, 0xFFFFFFFF, 0]
        )
        await self.send_engine_command(CMD_BATTLE_SELECT, [0, 0, 0, 0])
        await self.send_message(
            YGO3_SERVER_DUEL,
            {
                "duelRequestName": 0x12,
                "comIDsize": len(places),
                "helpIDsize": 0,
                "otherFlagSize": 1,
                "COMIDDATA": bytes(raw),
            },
        )
        await self.send_engine_command(CMD_COMMAND_MODE, [MODE_BATTLE, 0, 0, 0])
        duel["field_target"] = True
        return True

    def _position_dialog_uid(self, team, code):
        """The card the position dialog names, as (uid, where it was found).

        The engine's SELECT_POSITION says only which card code is being summoned, not from where. A copy still in
        the deck or the Extra Deck is the wrong guess whenever the summon is from the Graveyard, the banished pile
        or the hand (Monster Reborn, De-Fusion, Call of the Haunted...) and another copy is left in the deck: the
        dialog then named a card the client holds face down in its deck, and the client closed (the log of
        2026-12-07 08:35, De-Fusion with a second Elemental HERO Wildheart still in the deck). So the copies the
        client can see come first: own Graveyard and banished pile, hand, then the Extra Deck, the deck, the
        opponent's piles, the field, and any copy at all."""

        def in_pile(pile_team):
            return [
                entry
                for (owner, _loc), entries in self.m_pile.items()
                if owner == pile_team
                for entry in entries
                if self.uid_to_code.get(entry[0]) == code
            ]

        found = in_pile(team)
        if found:
            return found[0][0], "graveyard or banished pile"
        for entry in self.m_hand.get(team, []):
            if self.uid_to_code.get(entry[0]) == code:
                return entry[0], "hand"
        entries = self.extra_pool.get(team, {}).get(code)
        if entries:
            return entries[0][0], "extra deck"
        entries = self.uid_by_team_code.get(team, {}).get(code)
        if entries:
            return entries[0][0], "deck"
        found = in_pile(1 - team)
        if found:
            return found[0][0], "opponent's graveyard or banished pile"
        for value in self.m_field.values():
            if self.uid_to_code.get(value[0]) == code:
                return value[0], "field"
        return (
            next((u for u, c in self.uid_to_code.items() if c == code), 0),
            "any copy",
        )

    def _position_dialog_card_name(self, uid):
        """Return the YGO3 card id used by the position dialog's CARD_NAME entry.

        SELECT_POSITION carries an engine passcode, while the client's message
        table expects the card's YGO3 id (the row's cid). Find the row belonging
        to the UID the dialog will display.
        """
        row = 0

        def find_row(entries):
            for entry in entries:
                if isinstance(entry, (tuple, list)) and len(entry) >= 2:
                    try:
                        if int(entry[0]) == uid:
                            return int(entry[1])
                    except (TypeError, ValueError):
                        continue
            return 0

        # Graveyard/banished piles and hands store (uid, row, ...).
        for collection in (self.m_pile, self.m_hand):
            for entries in collection.values():
                row = find_row(entries)
                if row:
                    return self._cid(row)

        # The Extra Deck pool is grouped by team and passcode.
        for by_code in self.extra_pool.values():
            for entries in by_code.values():
                row = find_row(entries)
                if row:
                    return self._cid(row)

        # Field entries are (uid, row, position, index).
        for entry in self.m_field.values():
            if isinstance(entry, (tuple, list)) and len(entry) >= 2:
                try:
                    if int(entry[0]) == uid:
                        return self._cid(int(entry[1]))
                except (TypeError, ValueError):
                    pass

        # Other mirrored locations keep their UID/row pair here.
        for entry in self.card_locations.values():
            if isinstance(entry, (tuple, list)) and len(entry) >= 2:
                try:
                    if int(entry[0]) == uid:
                        return self._cid(int(entry[1]))
                except (TypeError, ValueError):
                    pass
        return 0

    async def _reserve_token(self, team, code):
        """A uid for a token the client is about to be asked a position for: the table entry (the token's row) at a
        free monster zone of the player's side, and the same uid for the token's arrival (see _on_move).
        """
        reserved = self._reserved_token
        if reserved and reserved[0] == code:
            _code, uid, row = reserved
        else:
            uid, row = self.next_token_uid, 3902
            self.next_token_uid += 1
            self.uid_to_code[uid] = code
            self._reserved_token = (code, uid, row)
        zone = next(
            (z for z in range(5) if (team, LOC_MZONE, z) not in self.m_field), 0
        )
        log.info("[Duel] SELECT_POSITION: token %s shown as uid %s", code, uid)
        await self.send_engine_command(
            1000,
            [
                uid,
                row,
                0,
                self._table_place(self._cp(team), self._zone(LOC_MZONE, zone), 0),
            ],
        )
        return uid

    async def _field_target_click(self, duel_id, duel, prompt, command, zone, index):
        """A click while the attack target is picked on the field: Confirm on one of the targets answers the
        engine; anything else is left waiting."""
        if command != MENU_CONFIRM:
            return
        location, sequence = self._menu_place(zone, index)
        team = self._team(int(self._field_target_player))
        if location != LOC_MZONE:
            return
        for i, card in enumerate(prompt.get("selects", [])):
            if (
                int(card.get("controller", -1)) == team
                and int(card.get("location", 0)) == LOC_MZONE
                and int(card.get("sequence", -1)) == sequence
            ):
                duel.pop("field_target", None)
                await self._advance_core(duel_id, duel, resp_cards([i]))
                return
        log.info(
            "[Duel] Attack target click at zone %s index %s is not a target",
            zone,
            index,
        )

    async def _field_target_cancel(self, duel_id, duel, prompt):
        """A right-click while the attack target is picked: the attack is taken back when the engine allows it."""
        if not (prompt or {}).get("can_cancel"):
            return
        duel.pop("field_target", None)
        self._taken_back = True
        await self._advance_core(duel_id, duel, resp_cards(None))

    def _option_source(self, code):
        """The card whose strings an option is, as a card list entry, wherever the mirror has it; None if nowhere."""
        code = int(code)
        for (team, loc, seq), entry in self.m_field.items():
            if self.uid_to_code.get(entry[0]) == code:
                return {
                    "code": code,
                    "controller": team,
                    "location": loc,
                    "sequence": seq,
                }
        for team, hand in self.m_hand.items():
            for i, entry in enumerate(hand):
                if self.uid_to_code.get(entry[0]) == code:
                    return {
                        "code": code,
                        "controller": team,
                        "location": LOC_HAND,
                        "sequence": i,
                    }
        for (team, loc), pile in self.m_pile.items():
            for i, entry in enumerate(pile):
                if self.uid_to_code.get(entry[0]) == code:
                    return {
                        "code": code,
                        "controller": team,
                        "location": loc,
                        "sequence": i,
                    }
        return None

    @staticmethod
    def _option_label(description):
        """(label, title) the client has for an option: a system string or one of the 44 cards' own strings."""
        return OPTION_SYSTEM_LABELS.get(description) or (
            (CARD_OPTION_LABELS[description], TEXT_SELECT_EFFECT)
            if description in CARD_OPTION_LABELS
            else None
        )

    async def _send_option_cards(self, prompt, options):
        """Options the client has no label for: the option's card once per option as a card list (Select effect to
        activate), with what each option does in the chat, numbered as listed."""
        cards = []
        for description in options:
            source = (
                self._option_source(description >> 20)
                if description >= (1 << 20)
                else None
            )
            if source is None:
                log.warning("[Duel] SELECT_OPTION: no card for option %s", description)
                return False
            cards.append(source)
        if not await self._send_card_list(
            prompt,
            cards,
            minimum=1,
            maximum=1,
            can_cancel=False,
            title=TEXT_SELECT_EFFECT,
        ):
            return False
        self._option_list = True
        for i, description in enumerate(options):
            try:
                words = DUEL_ENGINE.database.card_string(
                    description >> 20, description & 0xFFFFF
                )
            except Exception:
                words = ""
            if words and self.player_id is not None:
                STATE.online_push(
                    self.player_id,
                    0x2455,
                    items=[chat_note(f"{i + 1}: {words}", "Effect")],
                )
        return True

    # Sends the menu of what the card actions the player may take.
    async def _send_command_map(self, prompt):
        self._attacker = None
        if self._taken_back:
            self._taken_back = False
            await self.send_engine_command(CMD_BATTLE_END, [0, 0, 0, 0])
        commands = {}

        def add(place, bit):
            commands[place] = commands.get(place, 0) | (1 << bit)

        flags = []
        if prompt["type"] == MSG["SELECT_IDLECMD"]:
            for card in prompt.get("summons", []):
                add(self._cmd_place(card), 4)
            for card in prompt.get("special_summons", []):
                add(self._cmd_place(card), 2)
            for card in prompt.get("monster_sets", []):
                add(self._cmd_place(card), 6)
            for card in prompt.get("spell_sets", []):
                add(self._cmd_place(card), 7)
            for card in prompt.get("activates", []):
                add(self._cmd_place(card), 3)
            for card in prompt.get("pos_changes", []):
                team, seq = int(card.get("controller", 0)), int(card.get("sequence", 0))
                entry = self.m_field.get(
                    (team, int(card.get("location", LOC_MZONE)), seq)
                )
                position = entry[2] if entry else POS_FACEUP_ATTACK

                bit = (
                    5
                    if position & POS_FACEDOWN_DEFENSE or position & POS_FACEDOWN_ATTACK
                    else 9 if position & POS_FACEUP_ATTACK else 8
                )
                add(self._cmd_place(card), bit)
            if prompt.get("to_bp"):
                flags.append((3, 1))
            if prompt.get("to_ep"):
                flags.append((5, 1))
            mode = 2
        else:
            for card in prompt.get("chains", []):
                add(self._cmd_place(card), 3)
            for card in prompt.get("attacks", []):
                add(self._cmd_place(card), 0)
            if prompt.get("to_m2"):
                flags.append((4, 1))
            if prompt.get("to_ep"):
                flags.append((5, 1))
            mode = 3

        client = self._client_team
        for team in (0, 1):
            player = self._cp(team)
            if self.m_pile.get((team, LOC_GRAVE)):
                add(self._table_place(player, 0x0E), 11)
            if self.m_pile.get((team, LOC_REMOVED)):
                add(self._table_place(player, 0x0F), 11)
        if any(self.extra_pool.get(client, {}).values()):
            add(self._table_place(0, 0x0C), 11)
        # Surrender (bit 10): the card menu has the entry, but where the original offered it is unknown, so it is on the player's own Deck pile.
        add(self._table_place(0, 0x0D), 10)

        raw = bytearray()
        for place, mask in sorted(commands.items()):
            raw.extend(struct.pack(">II", place, mask))
        for key, value in flags:
            raw.extend(struct.pack("BB", key, value))
        self._last_idle = (dict(commands), list(flags))
        await self.send_message(
            YGO3_SERVER_DUEL,
            {
                "duelRequestName": 0x12,
                "comIDsize": len(commands),
                "helpIDsize": 0,
                "otherFlagSize": len(flags),
                "COMIDDATA": bytes(raw),
            },
        )
        await self.send_engine_command(4, [mode, 0, 0, 0])

    # A card as a row of the client's selection list.
    def _card_list_row(self, team, card):
        code = int(card.get("code", 0))
        loc = int(card.get("location", 0))
        found = self._lookup(team, loc, int(card.get("sequence", 0)), code)
        if found is None:
            return 0, 0, 0x8000 if self._cp(team) != 0 else 0
        uid, row, position = found
        zone = self._zone(loc, card.get("sequence", 0))
        row = self._visible_row(team, zone, position, row)
        return uid, row, (0x8000 if self._cp(team) != 0 else 0)

    async def _send_card_list(
        self,
        prompt,
        cards,
        *,
        minimum=1,
        maximum=1,
        can_cancel=False,
        title=0,
        list_player=None,
    ):
        """The client's card list (0x3EF/0x3F2/0x3F3 tables, then dialog 0x37)."""
        cards = list(cards or [])
        self._list_args = {
            "cards": cards,
            "minimum": minimum,
            "maximum": maximum,
            "can_cancel": can_cancel,
            "title": title,
            "list_player": list_player,
        }
        minimum = max(0, int(minimum))
        maximum = max(minimum, int(maximum))
        maximum = min(maximum, len(cards))
        if not cards:
            log.warning("[Duel] Refusing to open an empty card list")
            return False

        rows, marks, hidden = [], [], False
        default_team = int(prompt.get("player", 0))
        for card in cards:
            uid, row, mark = self._card_list_row(
                int(card.get("controller", default_team)), card
            )
            if row == 0:
                hidden = True
            rows.append(int(row))
            marks.append(mark)

        if hidden and minimum <= 1:
            kind = 0x4A
        elif can_cancel or minimum == 0:
            kind = 1
        elif minimum == 1:
            kind = 0x27
        else:
            maximum = minimum
            kind = 6

        self.pending_list_indices = []
        await self.send_engine_command(1007, [len(cards), maximum, 0, 0])
        for start in range(0, len(rows), 4):
            batch = rows[start : start + 4]
            await self.send_engine_command(1010, batch + [0] * (4 - len(batch)))
            batch_marks = marks[start : start + 4]
            await self.send_engine_command(
                1011, batch_marks + [0] * (4 - len(batch_marks))
            )
        await self.send_engine_command(
            0x37, [0 if list_player is None else int(list_player), kind, int(title)]
        )
        return True

    # Shows a selection dialog (cards, options, places, positions...).
    async def _send_option_dialog(self, prompt):
        """SELECT_OPTION: the Select dialog when the client has a label for every option (at most four), else a card
        list of the option's card with the words in the chat. False: nothing to show, the first option answers.
        """
        self._option_list = False
        options = [int(x) for x in prompt.get("options", [])]
        if not options:
            return False
        found = [self._option_label(x) for x in options]
        if len(options) <= 4 and all(found):
            ids = [label | OPTION_LIST_FLAG for label, _title in found]
            await self.send_engine_command(1007, [len(ids), 0, 0, 0])
            await self.send_engine_command(1008, ids + [0] * (4 - len(ids)))
            await self.send_engine_command(0x36, [4, found[0][1], 0])
            return True
        if len(options) < 2:
            return False
        return await self._send_option_cards(prompt, options)

    def _auto_places(self, prompt):
        """SELECT_PLACE / SELECT_DISFIELD: the client has no window for them, so
        take the first free zones. The engine's field mask has a bit set for a
        zone that is NOT available."""
        mask = int(prompt.get("field_mask", 0)) & 0xFFFFFFFF
        player, count = int(prompt.get("player", 0)), int(prompt.get("count", 1))
        if count == 0:
            return resp_places([(0, 0, 0)])
        legal = []
        for rel in (0, 1):
            absolute = player if rel == 0 else 1 - player
            base = 16 * rel
            # Match the reference translator's centre-out placement order.
            for slot in (2, 3, 1, 4, 0):
                if not mask & (1 << (base + slot)):
                    legal.append((absolute, LOC_MZONE, slot))
            for slot in (2, 3, 1, 4, 0):
                if not mask & (1 << (base + 8 + slot)):
                    legal.append((absolute, LOC_SZONE, slot))
        log.info(
            "[Duel] %s: player=%s mask=%08x count=%s free=%s",
            MSG_NAME.get(prompt["type"]),
            player,
            mask,
            count,
            legal,
        )
        if len(legal) < count:
            log.error(
                "[Duel] Not enough free zones for %s", MSG_NAME.get(prompt["type"])
            )
            return None
        return resp_places(legal[:count])

    @staticmethod
    def _sum_reached(prompt, chosen):
        """Whether cards of these amounts (with the engine's `selects_must`) count to SELECT_SUM's target: exactly,
        or with select_max at least it with no card to spare (Ritual Summons). A card's amount is its Level, or
        two Levels (the low and high 16 bits) it may count as."""
        values = lambda a: [v for v in (a & 0xFFFF, a >> 16) if v > 0]
        everything = [
            int(c.get("amount", 0)) for c in prompt.get("selects_must", [])
        ] + list(chosen)
        sums = {0}
        for amount in everything:
            vs = values(amount)
            sums = {s + v for s in sums for v in vs} if vs else sums
        target = int(prompt.get("amount", 0))
        if not int(prompt.get("select_max", 0)):
            return target in sums
        smallest = min((min(values(a), default=0) for a in everything), default=0)
        return any(
            s >= target and (not everything or s - min(smallest, s) < target)
            for s in sums
        )

    def _sum_choice(self, prompt):
        """Indices of SELECT_SUM's `selects` that make its sum, the fewest cards first. Cards that can't make it:
        as many as the engine allows (it refuses them, but the duel does not stop waiting).
        """
        selects = [int(c.get("amount", 0)) for c in prompt.get("selects", [])]
        n = len(selects)
        low, high = int(prompt.get("min", 0)), int(prompt.get("max", 0)) or n
        if n <= 16:
            for mask in sorted(range(1 << n), key=lambda k: bin(k).count("1")):
                count = bin(mask).count("1")
                if count < min(low, n) or count > high:
                    continue
                picked = [i for i in range(n) if mask >> i & 1]
                if self._sum_reached(prompt, [selects[i] for i in picked]):
                    log.info("[Duel] SELECT_SUM answered for the player: %s", picked)
                    return picked
        log.warning("[Duel] SELECT_SUM: no cards make the sum")
        return list(range(min(n, high)))

    def _default_answer(self, prompt):
        """An answer for a prompt nobody is asked about (the CPU's, or one the
        client has no window for)."""
        t = prompt["type"]
        if t in (MSG["SELECT_PLACE"], MSG["SELECT_DISFIELD"]):
            return self._auto_places(prompt)
        if t in (MSG["SELECT_EFFECTYN"], MSG["SELECT_YESNO"]):
            return resp_bool(False)
        if t == MSG["SELECT_OPTION"]:
            return resp_index(0)
        if t == MSG["SELECT_CHAIN"]:
            return resp_chain(
                0 if prompt.get("forced") and prompt.get("selects") else None
            )
        if t in (MSG["SELECT_CARD"], MSG["SELECT_TRIBUTE"]):
            minimum = int(prompt.get("min", 1))
            if minimum == 0:
                return resp_cards(None) if prompt.get("can_cancel") else resp_cards([])
            return resp_cards(list(range(minimum)))
        if t == MSG["SELECT_POSITION"]:
            positions = int(prompt.get("positions", 0))
            for p in (
                POS_FACEUP_ATTACK,
                POS_FACEUP_DEFENSE,
                POS_FACEDOWN_DEFENSE,
                POS_FACEDOWN_ATTACK,
            ):
                if positions & p:
                    return resp_position(p)
            return resp_position(POS_FACEUP_ATTACK)
        if t in (MSG["SORT_CARD"], MSG["SORT_CHAIN"]):
            return resp_sort(None)
        if t == MSG["SELECT_SUM"]:
            return resp_cards(self._sum_choice(prompt))
        if t == MSG["SELECT_COUNTER"]:
            remaining, counts = int(prompt.get("count", 0)), []
            for card in prompt.get("cards", []):
                take = min(remaining, int(card.get("count", 0)))
                counts.append(take)
                remaining -= take
            return resp_counters(counts)
        if t == MSG["SELECT_UNSELECT_CARD"]:
            if prompt.get("can_finish"):
                return resp_unselect(None)
            return (
                resp_unselect(0) if prompt.get("select_cards") else resp_unselect(None)
            )
        if t == MSG["ANNOUNCE_RACE"]:
            available = int(prompt.get("available", 1))
            return resp_race(available & -available if available else 1)
        if t == MSG["ANNOUNCE_ATTRIB"]:
            available = int(prompt.get("available", 1))
            return resp_attrib(available & -available if available else 1)
        if t == MSG["ANNOUNCE_CARD"]:
            # The engine supplies legal Konami card codes; choose the first legal declaration.
            choices = prompt.get("opcodes", [])
            return _i32(int(choices[0]) if choices else 0)
        if t == MSG["ANNOUNCE_NUMBER"]:
            return resp_number(0)
        if t == MSG["ROCK_PAPER_SCISSORS"]:
            return _i32(
                1
            )  # rock; the reference placeholder uses the same deterministic answer.
        log.warning("[Duel] No default answer for %s", MSG_NAME.get(t, t))
        return None

    def _mirror_card(self, key):
        """(card record, position) of the card the mirror holds at (team, location, sequence)."""
        entry = self.m_field.get(key)
        if entry is None:
            return None, 0
        return GAME.cards.get(entry[1]), int(entry[2])

    def _cpu_attack_power(self, attack):
        card, _ = self._mirror_card(
            (
                int(attack["controller"]),
                int(attack["location"]),
                int(attack["sequence"]),
            )
        )
        return int(card.atk) if card is not None and card.atk >= 0 else -1

    def _cpu_attack_is_safe(self, team, attack):
        """True when this attacker beats every monster the opponent has (base stats from the card
        table; face-down monsters are assumed to have 1800)."""
        power = self._cpu_attack_power(attack)
        if power < 0:
            return False
        for (t, loc, _seq), entry in self.m_field.items():
            if t != 1 - team or loc != LOC_MZONE:
                continue
            card, position = self._mirror_card((t, loc, _seq))
            if position & POS_FACEUP_ATTACK:
                needed = int(card.atk) if card is not None and card.atk >= 0 else 9999
            elif position & POS_FACEUP_DEFENSE:
                needed = (
                    int(card.defense)
                    if card is not None and card.defense >= 0
                    else 9999
                )
            else:
                needed = 1800
            if power <= needed:
                return False
        return True

    def _cpu_answer(self, prompt):
        """The CPU's play: Normal Summon or Set what it can, Set Spells/Traps, then
        battle using any legal attack (direct or against a monster), and end the turn.
        """
        t = prompt["type"]
        if t == MSG["SELECT_IDLECMD"]:
            # Spells first (each card is tried once a turn, so one that needs an answer the CPU cannot
            # give is not retried forever).
            if self._cpu_tried_turn != self.turn_count:
                self._cpu_tried, self._cpu_tried_turn = set(), self.turn_count
            for i, act in enumerate(prompt.get("activates", [])):
                key = (
                    act["code"],
                    act["location"],
                    act["sequence"],
                    act["description"],
                )
                if key in self._cpu_tried or not self._cpu_wants_spell(act):
                    continue
                self._cpu_tried.add(key)
                return resp_idle(5, i)
            summons = prompt.get("summons", [])
            monster_sets = prompt.get("monster_sets", [])
            # A Flip monster is for flipping: Set it face down (0x200000 is TYPE_FLIP) and summon any other first.
            is_flip = lambda card: bool(
                self._cpu_card_type(card.get("code", 0)) & 0x200000
            )
            for i, card in enumerate(summons):
                if not is_flip(card):
                    return resp_idle(0, i)
            for i, card in enumerate(monster_sets):
                if is_flip(card):
                    return resp_idle(3, i)
            if summons:
                return resp_idle(0, 0)
            if monster_sets:
                return resp_idle(3, 0)
            if prompt.get("spell_sets"):
                return resp_idle(4, 0)
            if prompt.get("to_bp"):
                return resp_idle(6)
            return resp_idle(7)
        if t == MSG["SELECT_BATTLECMD"]:
            attacks = prompt.get("attacks", [])
            team = int(prompt.get("player", 0))
            # Prefer a direct attack. Otherwise attack only with a monster that beats everything the
            # opponent controls (the target is not chosen here, so it must be safe against any of them);
            # a weaker attacker stays home instead of attacking into a stronger monster.
            attack_index = next(
                (i for i, attack in enumerate(attacks) if attack.get("can_direct")),
                None,
            )
            if attack_index is None:
                safe = [
                    (self._cpu_attack_power(a), i)
                    for i, a in enumerate(attacks)
                    if self._cpu_attack_is_safe(team, a)
                ]
                if safe:
                    attack_index = max(safe)[1]
            if attack_index is not None:
                return resp_battle(1, attack_index)
            return resp_battle(3) if prompt.get("to_ep") else resp_battle(2)
        if t == MSG["SELECT_CHAIN"] and not prompt.get("forced"):
            # Chain a Trap or a Quick-Play Spell when the engine offers one.
            for i, sel in enumerate(prompt.get("selects", [])):
                if self._cpu_card_type(sel["code"]) & (0x4 | 0x10000):
                    return resp_chain(i)
        return self._default_answer(prompt)

    # Sends a chat request to the local LM Studio server.
    async def _lm_chat(self, prompt_text):
        self._lm_reasoning = ""

        if not LM_STUDIO_URL or not LM_STUDIO_MODEL:
            return None

        url = LM_STUDIO_URL.rstrip("/") + "/chat/completions"

        payload = {
            "model": LM_STUDIO_MODEL,
            "messages": [{"role": "user", "content": prompt_text}],
            "temperature": 0.1,
            "max_tokens": 1500,  # room for a reasoning model to think and still answer
        }

        headers = {
            "Content-Type": "application/json",
        }

        if LM_STUDIO_API_KEY:
            headers["Authorization"] = "Bearer " + LM_STUDIO_API_KEY

        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )

        def send_request():
            try:
                # Use the full configured NPC_AI_TIMEOUT with a minimum floor of 30s
                with urllib.request.urlopen(
                    request,
                    timeout=max(NPC_AI_TIMEOUT, 30),
                ) as response:
                    result = json.loads(response.read().decode("utf-8"))

                choice = result["choices"][0]
                message = choice.get("message") or {}
                content = message.get("content") or ""

                # LM Studio returns a reasoning model's thinking separately (reasoning_content), or
                # inline in <think>...</think> blocks.
                reasoning = str(message.get("reasoning_content") or "")
                think = re.search(
                    r"<think>(.*?)(?:</think>|$)", content, flags=re.DOTALL
                )
                if think and not reasoning:
                    reasoning = think.group(1)
                self._lm_reasoning = " ".join(reasoning.split())

                # Strip <think> blocks, including one that was cut off by the token limit.
                content = re.sub(
                    r"<think>.*?(?:</think>|$)", "", content, flags=re.DOTALL
                )

                # Strip markdown code blocks if present
                content = re.sub(r"```json|```", "", content).strip()

                if not content:
                    log.warning(
                        "[AI] LM Studio returned no answer (finish_reason=%s). A reasoning model may "
                        "have used all %s tokens thinking; raise max_tokens or use a non-reasoning model.",
                        choice.get("finish_reason"),
                        payload["max_tokens"],
                    )
                    return None

                return content

            except Exception as e:
                log.error("[AI] LM Studio request failed: %s", e)
                print(f"[LM Studio Error]: {e}", flush=True)
                return None

        return await asyncio.to_thread(send_request)

    # Name, type and stats of a card (cards.cdb) for the model's prompt.
    def _lm_card_info(self, code):
        code = int(code or 0)
        if code in self._lm_cards:
            return self._lm_cards[code]
        info = {
            "name": f"card {code}",
            "kind": "?",
            "atk": "?",
            "def": "?",
            "level": "?",
            "effect": "",
        }
        engine = DUEL_ENGINE
        try:
            database = engine.database
            with database.lock:
                row = database.connection.execute(
                    "SELECT d.type, d.atk, d.def, d.level, t.name, t.desc FROM datas d "
                    "JOIN texts t ON d.id = t.id WHERE d.id = ?",
                    (code,),
                ).fetchone()
            if row is not None:
                card_type, atk, defense, level, name, desc = row
                card_type = int(card_type)
                info = {
                    "name": name,
                    "kind": (
                        "Monster"
                        if card_type & 0x1
                        else "Spell" if card_type & 0x2 else "Trap"
                    ),
                    "atk": atk,
                    "def": defense,
                    "level": int(level) & 0xFF,
                    "effect": " ".join((desc or "").split())[:140],
                }
        except Exception:
            pass
        self._lm_cards[code] = info
        return info

    def _lm_state_text(self, me):
        """The duel as the model needs it: life points, both fields, its own hand and Graveyard."""
        opp = 1 - me

        def card_text(code, position=None):
            info = self._lm_card_info(code)
            if info["kind"] != "Monster":
                return f'{info["name"]} ({info["kind"]})'
            text = f'{info["name"]} (ATK {info["atk"]}/DEF {info["def"]}, level {info["level"]}'
            if position is not None:
                text += (
                    ", defense position"
                    if position & (POS_FACEUP_DEFENSE | POS_FACEDOWN_DEFENSE)
                    else ", attack position"
                )
            return text + ")"

        def zone(team, location):
            out = []
            for (t, loc, _seq), entry in sorted(self.m_field.items()):
                if t != team or loc != location:
                    continue
                position = int(entry[2])
                if team != me and position & (
                    POS_FACEDOWN_ATTACK | POS_FACEDOWN_DEFENSE
                ):
                    out.append("a face-down card")
                else:
                    out.append(
                        card_text(
                            self.uid_to_code.get(entry[0], 0),
                            position if location == LOC_MZONE else None,
                        )
                    )
            return "; ".join(out) or "none"

        def pile(team, location, names):
            cards = self.m_pile.get((team, location), [])
            if not names:
                return str(len(cards))
            listed = ", ".join(
                self._lm_card_info(self.uid_to_code.get(e[0], 0))["name"]
                for e in cards[-8:]
            )
            return f"{len(cards)}" + (f" ({listed})" if listed else "")

        hand = (
            "; ".join(card_text(self.uid_to_code.get(e[0], 0)) for e in self.m_hand[me])
            or "empty"
        )
        return (
            f"GAME STATE (you are Player {me}; turn {self.turn_count}):\n"
            f"Life Points - you: {self._lp.get(me, 8000)}, opponent: {self._lp.get(opp, 8000)}\n"
            f"Your monsters: {zone(me, LOC_MZONE)}\n"
            f"Opponent monsters: {zone(opp, LOC_MZONE)}\n"
            f"Your Spell/Trap cards: {zone(me, LOC_SZONE)}\n"
            f"Opponent Spell/Trap cards: {zone(opp, LOC_SZONE)}\n"
            f"Your hand: {hand}\n"
            f"Opponent hand size: {len(self.m_hand[opp])}\n"
            f"Your Graveyard: {pile(me, LOC_GRAVE, True)}; opponent Graveyard: {pile(opp, LOC_GRAVE, True)}"
        )

    # Asks LM Studio to choose from legal main-phase and battle actions.
    async def _lm_cpu_answer(self, prompt):

        t = prompt.get("type")

        # Let the built-in CPU handle chain responses immediately.
        if t == MSG["SELECT_CHAIN"]:
            return None

        # LM Studio only handles prompt types with known response encoders.
        if t not in (
            MSG["SELECT_IDLECMD"],
            MSG["SELECT_BATTLECMD"],
        ):
            return None

        options = []

        if t == MSG["SELECT_IDLECMD"]:
            for i, act in enumerate(prompt.get("activates", [])):
                options.append(
                    {
                        "action": "activate",
                        "index": i,
                        "card": act.get("code"),
                        "description": act.get("description"),
                        "location": act.get("location"),
                        "sequence": act.get("sequence"),
                    }
                )

            for i, act in enumerate(prompt.get("summons", [])):
                options.append(
                    {
                        "action": "summon",
                        "index": i,
                        "card": act.get("code"),
                        "description": act.get("description"),
                    }
                )

            for i, act in enumerate(prompt.get("monster_sets", [])):
                options.append(
                    {
                        "action": "monster_set",
                        "index": i,
                        "card": act.get("code"),
                        "description": act.get("description"),
                    }
                )

            for i, act in enumerate(prompt.get("spell_sets", [])):
                options.append(
                    {
                        "action": "spell_set",
                        "index": i,
                        "card": act.get("code"),
                        "description": act.get("description"),
                    }
                )

            if prompt.get("to_bp"):
                options.append({"action": "battle_phase"})

            options.append({"action": "end_turn"})

        elif t == MSG["SELECT_BATTLECMD"]:
            for i, attack in enumerate(prompt.get("attacks", [])):
                options.append(
                    {
                        "action": "attack",
                        "index": i,
                        "attacker": attack,
                    }
                )

            if prompt.get("to_ep"):
                options.append({"action": "end_phase"})
            else:
                options.append({"action": "main_phase_2"})

        if not options:
            return None

        player = int(prompt.get("player", 0))

        # Names and stats instead of bare card numbers.
        for option in options:
            code = option.get("card")
            if code:
                info = self._lm_card_info(code)
                option["name"] = info["name"]
                option["type"] = info["kind"]
                if info["kind"] == "Monster":
                    option["atk"], option["def"] = info["atk"], info["def"]
                elif info["effect"]:
                    option["effect"] = info["effect"]
            attacker = option.get("attacker")
            if isinstance(attacker, dict) and attacker.get("code"):
                info = self._lm_card_info(attacker["code"])
                attacker["name"], attacker["atk"], attacker["def"] = (
                    info["name"],
                    info["atk"],
                    info["def"],
                )

        # Use the actual duel turn supplied by the prompt, if available.
        turn_number = (
            prompt.get("turn")
            or prompt.get("turn_count")
            or prompt.get("turn_number")
            or self.turn_count
            or "Unknown"
        )

        # ONE prompt: the role, the duel, the legal actions and the rules together (no separate system prompt).
        npc_persona = ""
        try:
            npc_name = str((self._banter or {}).get("name", "")).strip()
            style = NPC_CHARACTER_STYLES.get(npc_name.casefold())
            if style:
                traits = [
                    f"aggression={float(style.get('aggression', 0.0)):+.2f} (-1 cautious, +1 aggressive)",
                    f"caution={float(style.get('caution', 0.0)):.2f} (0 spends freely, 1 preserves resources)",
                ]
                if style.get("sees"):
                    traits.append("can read the opponent's face-down cards")
                if style.get("skills"):
                    traits.append(
                        "special skills: " + ", ".join(map(str, style["skills"]))
                    )
                if style.get("style"):
                    traits.append("play style: " + str(style["style"]))
                if style.get("voice"):
                    traits.append("voice: " + str(style["voice"]))
                npc_persona = (
                    f"ROLEPLAY AS {npc_name}. Character style: "
                    + "; ".join(traits)
                    + "\nStay in character while choosing only a legal action. Do not invent actions.\n\n"
                )
        except Exception:
            log.exception("[AI] Could not construct NPC personality context")

        prompt_text = (
            LM_DUEL_ROLE
            + "\n\n"
            + npc_persona
            + self._lm_state_text(player)
            + "\n\n"
            + "PROMPT TYPE: "
            + str(MSG_NAME.get(t, t))
            + "\n\n"
            + "AVAILABLE ACTIONS:\n"
            + json.dumps(options, separators=(",", ":"), default=str)
            + "\n\n"
            + LM_DUEL_RULES
        )

        try:
            answer = await self._lm_chat(prompt_text)

            if not answer:
                return None

            # Extract the JSON response.
            match = re.search(r"\{.*\}", answer, re.DOTALL)
            if not match:
                log.warning(
                    "[AI] Could not find JSON in LM Studio response: %s", answer
                )
                return None

            choice = json.loads(match.group(0))

            action = str(choice.get("action", "")).lower()
            index = choice.get("index", 0)
            reason = str(choice.get("reason", "No explanation provided."))

            if action in ("battle_phase", "end_turn", "end_phase", "main_phase_2"):
                index = 0  # these actions have no index to match
            elif not isinstance(index, int) or isinstance(index, bool):
                return None

            # Verify the action is one of the legal options.
            selected = next(
                (
                    option
                    for option in options
                    if option["action"] == action and option.get("index", 0) == index
                ),
                None,
            )

            if selected is None:
                log.warning(
                    "[AI] LM Studio returned an invalid action: %s",
                    answer,
                )
                return None

            # Build a readable GUI log entry.
            action_names = {
                "activate": "ACTIVATE",
                "summon": "SUMMON",
                "monster_set": "MONSTER SET",
                "spell_set": "SPELL SET",
                "battle_phase": "BATTLE PHASE",
                "end_turn": "END TURN",
                "attack": "ATTACK",
                "end_phase": "END PHASE",
                "main_phase_2": "MAIN PHASE 2",
            }

            # The card's name and number (the option's own `description` is only an effect text id).
            attacker = selected.get("attacker") or {}
            card_name = selected.get("name") or attacker.get("name")
            card_code = selected.get("card") or attacker.get("code")
            if card_name and card_code:
                card_description = f"{card_name} ({card_code})"
                if action == "attack":
                    card_description += f", ATK {attacker.get('atk', '?')}"
                    if attacker.get("can_direct"):
                        card_description += ", direct attack"
            else:
                card_description = str(card_code or selected.get("description") or "")

            log_entry = (
                f"TURN {turn_number}\n"
                f"PLAYER: {player}\n"
                f"ACTION: {action_names.get(action, action.upper())}\n"
                f"INDEX: {index}\n"
            )

            if card_description:
                log_entry += f"CARD: {card_description}\n"

            log_entry += f"REASON: {reason}"

            thinking = getattr(self, "_lm_reasoning", "")
            if thinking:
                # The model's own thinking, shortened for the LM Studio Logs tab.
                log_entry += "\nTHINKING: " + (
                    thinking if len(thinking) <= 700 else thinking[:700] + "..."
                )

            # These markers are read by the launcher's LM Studio Logs tab.
            try:
                print("[LLM_RESPONSE_BEGIN]", flush=True)
                print(log_entry, flush=True)
                print("[LLM_RESPONSE_END]", flush=True)
            except Exception:
                log.exception("[AI] Could not print the LM Studio log entry")

            # The model does not see stats, so an attack it picks is checked like the built-in AI's: a
            # monster that would lose to something the opponent controls stays home.
            if action == "attack":
                attacks = prompt.get("attacks", [])
                if (
                    0 <= index < len(attacks)
                    and not attacks[index].get("can_direct")
                    and not self._cpu_attack_is_safe(player, attacks[index])
                ):
                    log.info(
                        "[AI] LM Studio attack %d is unsafe; using the built-in AI instead",
                        index,
                    )
                    return None

            self._announce(action, selected, reason)

            # Return the original game response unchanged.
            if action == "activate":
                return resp_idle(5, index)

            if action == "summon":
                return resp_idle(0, index)

            if action == "monster_set":
                return resp_idle(3, index)

            if action == "spell_set":
                return resp_idle(4, index)

            if action == "battle_phase":
                return resp_idle(6)

            if action == "end_turn":
                return resp_idle(7)

            if action == "attack":
                return resp_battle(1, index)

            if action == "end_phase":
                return resp_battle(3)

            if action == "main_phase_2":
                return resp_battle(2)

        except Exception:
            log.exception("[AI] LM Studio decision failed")

        return None

    # The OCG type bits of a card (cards.cdb), 0 when unknown.
    def _cpu_card_type(self, code):
        engine = DUEL_ENGINE
        if engine is None:
            return 0
        try:
            row = engine.database.get_card(int(code))
        except Exception:
            return 0
        return int(row["type"]) if row is not None else 0

    def _cpu_wants_spell(self, activation):
        """A Spell the CPU can play without choices it cannot make: not an Equip (0x40000) or Ritual
        (0x80) Spell, and no monster or Trap effects."""
        t = self._cpu_card_type(activation["code"])
        return bool(t & 0x2) and not t & (0x40000 | 0x80)

    async def _prompt_for_client(self, duel, prompt, events):
        """Show a prompt on the client. Returns an answer when the client has no
        window for it, else None (the client will answer)."""
        t = prompt["type"]
        duel.pop("field_target", None)
        if t in (MSG["SELECT_IDLECMD"], MSG["SELECT_BATTLECMD"]):
            await self._send_command_map(prompt)
        elif t == MSG["SELECT_EFFECTYN"]:
            await self.send_engine_command(0x36, [3, 250, 4])
        elif t == MSG["SELECT_YESNO"]:
            await self.send_engine_command(0x36, [2, 270, 0])
        elif t == MSG["SELECT_POSITION"]:
            team = int(prompt.get("player", 0))
            if not int(prompt.get("positions", 0)) & (
                POS_FACEUP_ATTACK | POS_FACEDOWN_ATTACK
            ):
                # A choice between defense positions only has no dialog (Konami's server answered it too).
                return self._default_answer(prompt)
            uid, source = self._position_dialog_uid(team, int(prompt.get("code", 0)))
            log.info(
                "[Duel] SELECT_POSITION dialog: card %s -> uid %s (%s)",
                prompt.get("code"),
                uid or None,
                source,
            )
            if not uid or (self._reserved_token and self._reserved_token[1] == uid):
                # A token the effect creates is in no pile, so the client has never seen it: it is shown first, at a
                # free monster zone, as a card the dialog can name, and arrives with the same uid. (Shown again when
                # the dialog is asked again.)
                uid = await self._reserve_token(team, int(prompt.get("code", 0)))
            positions = int(prompt.get("positions", 0))
            flag = (1 << 16) if positions & POS_FACEUP_DEFENSE else 0
            # Dialog 0x36 reads its text from the preceding message entries.
            # Position_dialog() sends TEXT | POSITION (text id 561),
            # then CARD_NAME | cid. The cid is the Konami card id from the
            # displayed UID's card row (not the engine passcode or row number).
            card_cid = self._position_dialog_card_name(uid)
            await self.send_engine_command(1004, [2, 0, 0, 0])
            await self.send_engine_command(
                1005,
                [(1 << 28) | 561, (5 << 28) | (int(card_cid) & 0xFFFF), 0, 0],
            )
            await self.send_engine_command(0x36, [8, 327, (uid & 0xFFFF) | flag])
        elif t == MSG["SELECT_OPTION"]:
            if not await self._send_option_dialog(prompt):
                return self._default_answer(prompt)
        elif t in (MSG["SELECT_CARD"], MSG["SELECT_TRIBUTE"]):
            hint_title = {
                500: 18,
                501: 347,
                502: 281,
                503: 70,
                504: 58,
                505: 348,
                506: 88,
                507: 78,
                508: 39,
                509: 25,
                510: 46,
                514: 94,
                518: 101,
                520: 119,
                526: 341,
                528: 357,
                549: 222,
                551: 94,
            }
            hint = next(
                (
                    int(e.get("hint", 0))
                    for e in reversed(events)
                    if e.get("type") == MSG["HINT"] and e.get("hint_type") == 3
                ),
                0,
            )
            if (
                t == MSG["SELECT_CARD"]
                and hint == HINT_ATTACK_TARGET
                and await self._send_field_target(duel, prompt)
            ):
                return None
            if not await self._send_card_list(
                prompt,
                prompt.get("selects", []),
                minimum=int(prompt.get("min", 1)),
                maximum=int(prompt.get("max", 1)),
                can_cancel=bool(prompt.get("can_cancel")),
                title=hint_title.get(hint, 0),
            ):
                return self._default_answer(prompt)
        elif t == MSG["SELECT_CHAIN"]:
            cards = prompt.get("selects", [])
            if not cards:
                return resp_chain(None)
            if not await self._send_card_list(
                prompt,
                cards,
                minimum=1,
                maximum=1,
                can_cancel=not bool(prompt.get("forced")),
                title=276,
            ):
                return resp_chain(None)
        elif t == MSG["SELECT_UNSELECT_CARD"]:
            cards = prompt.get("select_cards", [])
            if not await self._send_card_list(
                prompt,
                cards,
                minimum=1,
                maximum=1,
                can_cancel=bool(prompt.get("can_cancel") or prompt.get("can_finish")),
                title=92,
            ):
                return self._default_answer(prompt)
        else:
            return self._default_answer(prompt)
        return None

    # Translates a batch of events, then the prompt, if any.
    async def _translate(self, duel, events):
        self._dlog_gate = True
        try:
            for i, msg in enumerate(events):
                if msg.get("type") == MSG["RETRY"]:
                    log.warning("[Duel] The engine refused the last answer (MSG_RETRY)")
                self._batch, self._batch_i = events, i
                await self._translate_event(msg)
        finally:
            self._dlog_gate = False
        prompt = next((m for m in reversed(events) if m.get("type") in PROMPTS), None)
        duel["pending_prompt"] = prompt
        if (
            prompt is not None
            and int(prompt.get("player", 0)) == self._client_team
            and not self.duel_ended
        ):
            return await self._prompt_for_client(duel, prompt, events)
        return None

    # Translates engine output and lets LM Studio control the CPU, with fallback AI.
    async def _pump(self, duel_id, duel, events, status):
        self._banter_setup(duel)
        for _ in range(600):
            # Keep a bounded server-side event timeline for post-duel review.
            if events:
                timeline = duel.setdefault("recording_events", [])
                remaining = max(0, 3000 - len(timeline))
                if remaining:
                    timeline.extend(
                        _recordable(event) for event in list(events)[:remaining]
                    )
            auto = await self._translate(duel, events)
            peer = self._pvp_peer(duel)
            peer_auto = (
                await peer._translate(duel, events) if peer is not None else None
            )

            if status == OCG_DUEL_STATUS_END:
                duel["ended"] = True
                if not self.duel_ended:
                    await self._finish_duel(3, 0)
                return

            if self.duel_ended:
                return

            prompt = duel.get("pending_prompt")
            if prompt is None:
                return

            prompt_name = MSG_NAME.get(prompt["type"], prompt["type"])

            prompt_player = int(prompt.get("player", 0))
            client_team = int(self._client_team)

            log.info(
                "[Duel] Prompt ownership: prompt_player=%s client_team=%s type=%s",
                prompt_player,
                client_team,
                prompt_name,
            )

            # Human player: never send their decisions to LM Studio.
            if prompt_player == client_team:
                log.info(
                    "[Duel] Waiting for human response: %s",
                    prompt_name,
                )

                if auto is None:
                    return

                response = auto

            # The other human player: their client answers (its own session pumps the engine on).
            elif self._pvp(duel) is not None:
                if peer is None or peer_auto is None:
                    log.info(
                        "[Duel] Waiting for the other player's response: %s",
                        prompt_name,
                    )
                    return
                response = peer_auto

            # CPU player: ask LM Studio, then use built-in AI if necessary.
            else:
                log.info(
                    "[Duel] CPU response required: %s",
                    prompt_name,
                )

                response = None

                # Try LM Studio first.
                if NPC_AI_ENABLED and NPC_AI_AVAILABLE:
                    try:
                        log.info(
                            "[AI] LM Studio thinking: %s",
                            prompt_name,
                        )

                        result = self._lm_cpu_answer(prompt)

                        if asyncio.iscoroutine(result):
                            response = await result
                        else:
                            response = result

                        if response is not None:
                            log.info(
                                "[AI] LM Studio answered %s",
                                prompt_name,
                            )

                    except Exception:
                        log.exception(
                            "[AI] LM Studio failed on %s",
                            prompt_name,
                        )

                # Fall back to the built-in CPU AI.
                if response is None:
                    log.info(
                        "[AI] Using built-in CPU fallback: %s",
                        prompt_name,
                    )
                    response = self._cpu_answer(prompt)

                if response is not None:
                    log.info(
                        "[AI] Final response for %s: %s",
                        prompt_name,
                        response,
                    )

            if response is None:
                log.error(
                    "[Duel] Nobody can answer %s",
                    prompt_name,
                )
                return

            status, raw = DUEL_MANAGER.respond_duel(duel_id, response)

            events = parse_messages(raw, strict=False) if raw else []
            duel["ocg_status"] = status

            if events:
                log.info(
                    "[Duel] Engine: %s",
                    [MSG_NAME.get(m["type"], m["type"]) for m in events],
                )

        log.error("[Duel] The prompt loop did not settle after 600 answers")

    # Answers the engine and pumps it until the next prompt.
    async def _advance_core(self, duel_id, duel, response):
        # Two players answer on their own connections: one answer is run to the next prompt at a time.
        async with duel.setdefault("pvp_lock", asyncio.Lock()):
            await self._advance_core_locked(duel_id, duel, response)

    async def _advance_core_locked(self, duel_id, duel, response):
        status, raw = DUEL_MANAGER.respond_duel(duel_id, response)
        events = parse_messages(raw, strict=False) if raw else []
        duel["ocg_status"] = status
        if events:
            log.info(
                "[Duel] Engine: %s",
                [MSG_NAME.get(m["type"], m["type"]) for m in events],
            )
        await self._pump(duel_id, duel, events, status)

    def _menu_place(self, zone, index):
        """The place a card menu was opened on -> (OCG location, sequence)."""
        if zone == 0x0B:
            return LOC_HAND, index
        if zone == 0:
            return LOC_MZONE, index
        if 1 <= zone <= 4:
            return LOC_MZONE, zone
        if 5 <= zone <= 9:
            return LOC_SZONE, zone - 5
        if zone == 10:
            return LOC_SZONE, 5
        return {
            0x0C: LOC_EXTRA,
            0x0D: LOC_DECK,
            0x0E: LOC_GRAVE,
            0x0F: LOC_REMOVED,
        }.get(zone, 0), index

    # True if a mirrored card sits at the given place.
    @staticmethod
    def _matches(card, team, location, sequence):
        if (
            int(card.get("controller", -1)) != team
            or int(card.get("location", 0)) != location
        ):
            return False
        return (
            location in (LOC_EXTRA, LOC_GRAVE, LOC_REMOVED, LOC_DECK)
            or int(card.get("sequence", -1)) == sequence
        )

    # The card list of a pile (the client's Confirm, 2 {CommandID 11, player, position: the pile's zone}):
    # view only (max 0), bottom card first, the opponent's cards marked, under the pile's title (duel texts
    # 582/583 Extra Deck, 586/587 Graveyard, 588/589 Removed Cards). Closing it sends 4 {DLGResult 0}.
    async def _show_pile(self, duel, team, zone):
        location = {0x0C: LOC_EXTRA, 0x0E: LOC_GRAVE, 0x0F: LOC_REMOVED}.get(zone)
        if location is None:
            return False
        if location == LOC_EXTRA:
            if team != self._client_team:
                return False
            rows = [
                int(e[1])
                for entries in self.extra_pool.get(team, {}).values()
                for e in entries
            ]
        else:
            rows = [int(e[1]) for e in self.m_pile.get((team, location), [])]
        rows = [r for r in rows if r]
        if not rows:
            return False
        opponent = self._cp(team) != 0
        title = {LOC_EXTRA: 582, LOC_GRAVE: 586, LOC_REMOVED: 588}[location] + (
            1 if opponent else 0
        )
        mark = 0x8000 if opponent else 0
        log.info(
            "[Duel] Pile view: team=%s location=0x%X cards=%d",
            team,
            location,
            len(rows),
        )
        await self.send_engine_command(1007, [len(rows), 0, 0, 0])
        for start in range(0, len(rows), 4):
            batch = rows[start : start + 4]
            pad = [0] * (4 - len(batch))
            await self.send_engine_command(1010, batch + pad)
            await self.send_engine_command(1011, [mark] * len(batch) + pad)
        await self.send_engine_command(1004, [1, 0, 0, 0])  # message length: one entry
        await self.send_engine_command(
            1005, [(1 << 28) | title, 0, 0, 0]
        )  # TEXT | title
        await self.send_engine_command(0x37, [0, 1, 1, 0])
        duel["pile_view"] = True
        return True

    # A card menu command from the client (summon, set, activate, attack...).
    async def _handle_menu(self, duel_id, duel, fields):
        prompt = duel.get("pending_prompt") or {}
        ptype = prompt.get("type")
        command = int(fields.get("CommandID", fields.get("command_id", -1)))
        team = self._team(int(fields.get("player", 0)))
        zone, index = int(fields.get("position", 0)), int(fields.get("index", 0))

        if duel.get("field_target") and ptype == MSG["SELECT_CARD"]:
            self._field_target_player = int(fields.get("player", 0))
            await self._field_target_click(duel_id, duel, prompt, command, zone, index)
            return
        if ptype not in (MSG["SELECT_IDLECMD"], MSG["SELECT_BATTLECMD"]):
            log.warning(
                "[Duel] Card command %s with no idle/battle prompt pending (%s)",
                command,
                ptype,
            )
            return
        if command == 11:
            # Confirm on a pile (Extra Deck, Graveyard, banished cards): its card list. The client waits
            # for it and crashes when nothing answers.
            if await self._show_pile(duel, team, zone):
                return
            await self._send_command_map(prompt)
            return
        if command == 10:
            log.info("[Duel] The player surrendered")
            await self._finish_duel(
                2, 12
            )  # a loss; Konami's logs end a surrender on 12, never 5
            return
        if command in (1, 12, 13):
            return

        if ptype == MSG["SELECT_IDLECMD"]:
            table = {
                4: ("summons", 0),
                2: ("special_summons", 1),
                6: ("monster_sets", 3),
                7: ("spell_sets", 4),
                3: ("activates", 5),
                5: ("pos_changes", 2),
                8: ("pos_changes", 2),
                9: ("pos_changes", 2),
            }
        else:
            table = {0: ("attacks", 1), 3: ("chains", 0)}
        entry = table.get(command)
        if entry is None:
            log.warning("[Duel] Unsupported card command %s", command)
            return
        key, action = entry
        location, sequence = self._menu_place(zone, index)
        listed = prompt.get(key, [])
        candidates = [
            i
            for i, c in enumerate(listed)
            if self._matches(c, team, location, sequence)
        ]

        if (
            not candidates
            and location == LOC_HAND
            and 0 <= index < len(self.m_hand[team])
        ):

            code = self.uid_to_code.get(self.m_hand[team][index][0])
            candidates = [
                i
                for i, c in enumerate(listed)
                if int(c.get("controller", -1)) == team
                and int(c.get("location", 0)) == LOC_HAND
                and int(c.get("code", 0)) == code
            ]

        if not candidates:
            log.warning(
                "[Duel] Command %s at zone=%s index=%s matches nothing in %s",
                command,
                zone,
                index,
                key,
            )
            await self._send_command_map(prompt)
            return

        pile = location in (LOC_EXTRA, LOC_GRAVE, LOC_REMOVED, LOC_DECK)
        if pile and len({int(listed[i].get("code", 0)) for i in candidates}) > 1:
            duel["list_action"] = (key, action, candidates)
            title = 26 if location == LOC_EXTRA else (276 if command == 3 else 0)
            await self._send_card_list(
                prompt,
                [listed[i] for i in candidates],
                minimum=1,
                maximum=1,
                can_cancel=True,
                title=title,
            )
            return

        if key == "attacks":
            attacker = listed[candidates[0]]
            if int(attacker.get("location", 0)) == LOC_MZONE:
                self._attacker = (
                    self._cp(int(attacker.get("controller", team))),
                    int(attacker.get("sequence", 0)),
                )
        await self._advance_core(duel_id, duel, resp_idle(action, candidates[0]))

    # A phase-change command from the client.
    async def _handle_phase(self, duel_id, duel, fields):
        phase = int(fields.get("phase", -1))
        prompt = duel.get("pending_prompt") or {}
        ptype = prompt.get("type")
        response = None
        if ptype == MSG["SELECT_IDLECMD"]:
            if phase == 3 and prompt.get("to_bp"):
                response = resp_idle(6)
            elif phase == 5 and prompt.get("to_ep"):
                response = resp_idle(7)
        elif ptype == MSG["SELECT_BATTLECMD"]:
            if phase == 4 and prompt.get("to_m2"):
                response = resp_battle(2)
            elif phase == 5 and prompt.get("to_ep"):
                response = resp_battle(3)
        if response is None:
            log.warning(
                "[Duel] Phase button %r is not available now (%s)",
                phase,
                MSG_NAME.get(ptype, ptype),
            )
            return
        await self._advance_core(duel_id, duel, response)

    # The client's answer to a dialog.
    async def _handle_dialog(self, duel_id, duel, fields):
        prompt = duel.get("pending_prompt") or {}
        ptype = prompt.get("type")
        if duel.pop("pile_view", False):
            # A pile's view closed: the engine was not asked anything, so the prompt goes again.
            self.pending_list_indices = []
            await self._send_command_map(prompt)
            return
        choice = int(fields.get("DLGResult", 0))
        picks = self.pending_list_indices[: max(0, choice)]
        self.pending_list_indices = []

        action = duel.pop("list_action", None)
        if action is not None:
            key, code, candidates = action
            if not picks:
                await self._send_command_map(prompt)
                return
            await self._advance_core(
                duel_id, duel, resp_idle(code, candidates[picks[0]])
            )
            return

        if ptype in (MSG["SELECT_EFFECTYN"], MSG["SELECT_YESNO"]):
            response = resp_bool(choice != 0)
        elif ptype == MSG["SELECT_POSITION"]:
            positions = int(prompt.get("positions", 0))
            legal = [
                p
                for p in (
                    POS_FACEUP_ATTACK,
                    POS_FACEDOWN_ATTACK,
                    POS_FACEUP_DEFENSE,
                    POS_FACEDOWN_DEFENSE,
                )
                if positions & p
            ]
            if not legal:
                raise ValueError("SELECT_POSITION has no legal position")
            if choice == 1:
                response = resp_position(
                    POS_FACEUP_DEFENSE
                    if POS_FACEUP_DEFENSE in legal
                    else (
                        POS_FACEDOWN_DEFENSE
                        if POS_FACEDOWN_DEFENSE in legal
                        else legal[0]
                    )
                )
            else:
                response = resp_position(
                    POS_FACEUP_ATTACK
                    if POS_FACEUP_ATTACK in legal
                    else (
                        POS_FACEDOWN_ATTACK
                        if POS_FACEDOWN_ATTACK in legal
                        else legal[0]
                    )
                )
        elif ptype == MSG["SELECT_OPTION"]:
            if self._option_list:
                self._option_list = False
                if not picks:
                    # A forced choice closed with nothing picked is asked again.
                    await self._prompt_again(prompt)
                    return
                response = resp_index(picks[0])
            else:
                response = resp_index(choice)
        elif ptype == MSG["SELECT_CHAIN"]:
            if not picks and prompt.get("forced") and prompt.get("selects"):
                await self._prompt_again(prompt)
                return
            response = resp_chain(picks[0] if picks else None)
        elif ptype == MSG["SELECT_UNSELECT_CARD"]:
            if not picks and not (prompt.get("can_finish") or prompt.get("can_cancel")):
                await self._prompt_again(prompt)
                return
            response = resp_unselect(picks[0] if picks else None)
        elif ptype in (MSG["SELECT_CARD"], MSG["SELECT_TRIBUTE"]):
            if not picks and prompt.get("can_cancel"):
                response = resp_cards(None)
            elif not picks and int(prompt.get("min", 1)) >= 1:
                await self._prompt_again(prompt)
                return
            else:
                response = resp_cards(picks)
        else:
            log.warning(
                "[Duel] Dialog answer with no matching prompt: %s",
                MSG_NAME.get(ptype, ptype),
            )
            return
        await self._advance_core(duel_id, duel, response)

    def _log_recent_commands(self):
        """When the client drops mid-duel (a crash shows as a reset connection): the last engine commands sent to
        it, to tell what it was playing."""
        recent = self._recent_commands[-30:]
        if recent:
            log.info(
                "[Duel] The last %d commands sent to the client: %s",
                len(recent),
                " ".join(f"{c:#x}{list(p)}" for c, p in recent),
            )

    def _log_board_state(self):
        """For a crash report: the board as the server holds it (hands, field, piles) and the last command map the
        client was given, decoded, so what it was holding when it dropped can be read off the log.
        """
        try:

            def name(entry):
                uid, row = entry[0], entry[1]
                card = GAME.cards.get(int(row)) if row else None
                return f"{uid}:{row}:{card.name if card else '?'}"

            lines = []
            for team in (0, 1):
                lines.append(
                    f"hand of team {team} (client player {self._cp(team)}): "
                    + ", ".join(name(e) for e in self.m_hand.get(team, []))
                )
            for (team, loc, seq), entry in sorted(self.m_field.items()):
                lines.append(
                    f"field team {team} location {loc:#x} sequence {seq}: {name(entry)} position {entry[2]:#x}"
                )
            for (team, loc), pile in sorted(self.m_pile.items()):
                lines.append(
                    f"pile of team {team} location {loc:#x} ({len(pile)}): "
                    + ", ".join(name(e) for e in pile)
                )
            idle = getattr(self, "_last_idle", None)
            if idle:
                for place, mask in sorted(idle[0].items()):
                    bits = [b for b in range(32) if mask >> b & 1]
                    lines.append(
                        f"last command map: player {place & 0xFF} zone {(place >> 8) & 0xFF:#x} "
                        f"index {place >> 16}: bits {bits}"
                    )
                lines.append(f"last command map flags: {idle[1]}")
            log.info(
                "[Duel] The board as the server holds it:\n  %s", "\n  ".join(lines)
            )
        except Exception:
            log.exception("[Duel] Could not describe the board")

    async def _prompt_again(self, prompt):
        """A choice the engine insists on, closed with nothing picked (right-click, Esc): its list goes again, as
        an answer the engine can't use would only be refused."""
        if prompt.get("type") == MSG["SELECT_OPTION"]:
            await self._send_option_dialog(prompt)
            return
        args = self._list_args
        if args:
            await self._send_card_list(prompt, **args)

    # Routes a client duel command by its name id.
    async def handle_client_command(self, player_id, message, packet):
        fields = message.get("fields", {})
        request_id = fields.get("request")
        command_name = fields.get("duelRequestName")
        found = DUEL_MANAGER.find_duel_for_player(player_id)
        if found is None or request_id != YGO3_CLIENT_DUEL:
            return

        duel_id, duel = found
        timeline = duel.setdefault("recording_events", [])
        if len(timeline) < 3000:
            timeline.append(
                _recordable(
                    {
                        "type": "CLIENT_ACTION",
                        "player_id": int(player_id),
                        "command": command_name,
                        "fields": fields,
                    }
                )
            )

        if command_name == YGO3_SELECT_HAND:
            if not self.Roshambo_complete and isinstance(fields.get("selectHand"), int):
                await self.resolve_Roshambo(fields["selectHand"])
            return

        if command_name == YGO3_SELECT_FIRST:
            if self.Roshambo_complete and not self.turn_order_complete:
                choice = fields.get("player", fields.get("choice", 0))
                await self.resolve_turn_order(
                    YGO3_FIRST if choice == 1 else YGO3_SECOND
                )
            return

        if command_name == 0x0F:
            duel["auto_set"] = bool(fields.get("autoSet", 0))
            return

        if self.duel_ended or not self.turn_order_complete:
            return

        # Two players: an action is the player's own to make only while the engine asks them.
        if self._pvp(duel) is not None and command_name in (2, 3, 0x11):
            asked = duel.get("pending_prompt")
            if asked is not None and int(asked.get("player", 0)) != self._client_team:
                log.info(
                    "[Duel] Ignoring command %r from player %s: the prompt is the opponent's",
                    command_name,
                    player_id,
                )
                return

        try:
            if command_name == 2:
                await self._handle_menu(duel_id, duel, fields)
            elif command_name == 3:
                await self._handle_phase(duel_id, duel, fields)
            elif command_name == 4:
                await self._handle_dialog(duel_id, duel, fields)
            elif command_name == 5:

                prompt = duel.get("pending_prompt")
                if duel.get("field_target"):
                    await self._field_target_cancel(duel_id, duel, prompt)
                elif prompt and prompt.get("type") in (
                    MSG["SELECT_IDLECMD"],
                    MSG["SELECT_BATTLECMD"],
                ):
                    await self._send_command_map(prompt)
            elif command_name in (6, 7):
                if command_name == 6:
                    self.pending_list_indices = []
                    index = int(fields.get("SetIndex", fields.get("index", -1)))
                else:
                    index = int(fields.get("index", -1))
                if index >= 0 and index not in self.pending_list_indices:
                    self.pending_list_indices.append(index)
            elif command_name == 0x11:
                response = fields.get("response", b"")
                if isinstance(response, int):
                    response = struct.pack("<I", response)
                if not isinstance(response, bytes):
                    raise ValueError("OCG response must be bytes")
                await self._advance_core(duel_id, duel, response)
        except Exception:
            log.exception(
                "[Duel] Failed to process client action: player=%s command=%r fields=%r",
                player_id,
                command_name,
                fields,
            )

    # --- A duel between two players ---------------------------------------------------------------------
    # The duel session was written for one human against an NPC. For two players each connection keeps its own
    # copy of the client's card table (_init_mirror) and sees the duel from its own side (team_to_client). The
    # engine is shared: whoever answers pumps it, every batch of engine output is translated for both players,
    # and a prompt that belongs to the other player is left for their client instead of the CPU's AI.

    def _pvp(self, duel=None):
        """The duel when it is between two players (no NPC), else None."""
        if duel is None and DUEL_MANAGER is not None and self.player_id:
            found = DUEL_MANAGER.find_duel_for_player(self.player_id)
            duel = found[1] if found else None
        return duel if duel is not None and duel.get("npc_player_id") is None else None

    def _pvp_peer(self, duel=None):
        """The other player's duel session, when it is connected."""
        duel = self._pvp(duel)
        if duel is None:
            return None
        other = next((p for p in duel["players"] if p != self.player_id), None)
        peer = DUEL_CONNECTIONS.get((self.duel_id, other))
        return peer if peer is not None and not peer.closed else None

    def _pvp_team(self, duel):
        """The engine team this player plays: their place in the duel's players."""
        return list(duel["players"]).index(self.player_id)

    async def _pvp_roshambo(self, duel, hand):
        """A hand in Rock, Paper, Scissors: nothing happens until both players have one."""
        hands = duel.setdefault("pvp_hands", {})
        hands[self.player_id] = hand
        self.player_hand = hand
        other_id = next(p for p in duel["players"] if p != self.player_id)
        peer = self._pvp_peer(duel)
        if other_id not in hands or peer is None:
            return
        mine, theirs = hands[self.player_id], hands[other_id]
        hands.clear()
        await self._pvp_roshambo_result(mine, theirs)
        await peer._pvp_roshambo_result(theirs, mine)

    async def _pvp_roshambo_result(self, mine, theirs):
        """The result as this player's client is told it: 0 draw, 1 this player chooses, 2 the other does."""
        self._cancel_Roshambo_timeout()
        self.player_hand, self.cpu_hand = mine, theirs
        result = 0 if theirs == mine else (1 if theirs == (mine + 1) % 3 else 2)
        self.Roshambo_result = result
        await self.send_engine_command(YGO3_Roshambo_RESOLVE, [result, theirs, mine, 0])
        if result == 0:
            await self.send_duel_timer(
                4, other=Roshambo_TIME
            )  # a draw: a new hand, restart the clock
            self._start_Roshambo_timeout()
            return
        self.Roshambo_complete = True
        await self.send_engine_command(
            YGO3_FIRST_BEGIN, [1 if result == 1 else 0, 0, 0, 0]
        )
        if result == 1:
            self._Roshambo_task = asyncio.create_task(self._pvp_choice_timeout())

    async def _pvp_choice_timeout(self):
        """The winner who never chooses goes first."""
        try:
            await asyncio.sleep(Roshambo_TIME + 5)
            if self.closed or self.duel_ended or self.turn_order_complete:
                return
            self._Roshambo_task = None
            await self.resolve_turn_order(YGO3_FIRST)
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("[Duel] The first/second choice's timeout failed")

    async def _pvp_reseat(self, duel_id, duel, peer):
        """The engine's first turn is team 0's: with the other player first the duel is rebuilt with the seats swapped."""
        first, second = duel["players"]
        deck_first, deck_second = duel["original_decks"]
        options = dict(duel.get("engine_options") or {})
        DUEL_MANAGER.remove_duel(duel_id)
        new_id = DUEL_MANAGER.create_duel(
            second, first, deck_second, deck_first, **options
        )
        new_duel = DUEL_MANAGER.get_duel(new_id)
        for session in (self, peer):
            DUEL_CONNECTIONS.pop((duel_id, session.player_id), None)
            DUEL_CONNECTIONS[(new_id, session.player_id)] = session
            session.duel_id = new_id
        for match in PVP_MATCHES.values():
            if match["native"] == duel_id:
                match["native"] = new_id
        await self.process_initial_core_state(new_id, new_duel)
        log.info(
            "[Duel] Re-seated duel %s as %s (the other player goes first)",
            duel_id,
            new_id,
        )
        return new_id, new_duel

    async def _pvp_turn_order(self, duel_id, duel, order):
        """The Rock, Paper, Scissors winner's choice: both players' boards are set up and the engine starts."""
        if self.Roshambo_result != 1:
            return  # only the winner chooses
        peer = self._pvp_peer(duel)
        if peer is None:
            return
        self._cancel_Roshambo_timeout()
        other_order = YGO3_SECOND if order == YGO3_FIRST else YGO3_FIRST
        log.info(
            "[Duel] Player %s (the winner) chose to go %s: starting the duel between players %s",
            self.player_id,
            "first" if order == YGO3_FIRST else "second",
            duel["players"],
        )
        first_player = self.player_id if order == YGO3_FIRST else peer.player_id
        if duel["players"][0] != first_player:
            duel_id, duel = await self._pvp_reseat(duel_id, duel, peer)
        for session, session_order in ((self, order), (peer, other_order)):
            session._cancel_Roshambo_timeout()
            session.turn_order, session.turn_order_complete = session_order, True
            session.game_start_time = time.monotonic()
            session._start_match_clock()
            await session.send_duel_timer(0 if session_order == YGO3_FIRST else 1)
            await session.send_engine_command(
                YGO3_FIRST_RESOLVE, [session_order, 0, 0, 0]
            )
            await session.send_opening_setup(duel, session_order)
        initial = duel.get("initial_parsed_messages", [])
        cut = next(
            (i for i, m in enumerate(initial) if m.get("type") == MSG["NEW_TURN"]),
            len(initial),
        )
        rest = initial[cut:]
        if not rest and duel.get("pending_prompt"):
            rest = [duel["pending_prompt"]]
        await self._pump(
            duel_id, duel, rest, duel.get("ocg_status", OCG_DUEL_STATUS_AWAITING)
        )

    async def _pvp_left(self):
        """This player's connection ended mid-duel: they lose and the other player wins."""
        duel = self._pvp()
        if duel is None or self.duel_ended:
            return
        log.info(
            "[Duel] Player %s left a duel between players: it is a loss", self.player_id
        )
        try:
            await self._finish_duel(2, 14)
        except Exception:
            log.exception("[Duel] Could not end the duel of a player who left")

    # Duel connection loop: entry (0x200A), opening setup, then commands until the duel ends.
    async def handle(self):
        log.info("[Duel] Connection from %s", self.addr)
        try:
            if DUEL_MANAGER is None:
                raise RuntimeError("Duel manager is unavailable")
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 15
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise asyncio.TimeoutError()
                packet = await asyncio.wait_for(
                    read_frame(self.reader), timeout=remaining
                )
                message, _ = decode_message(packet)
                fields = message["fields"]
                request_id = fields.get("request")
                log.info(
                    "[Duel] Received packet request=%r fields=%r items=%d",
                    request_id,
                    fields,
                    len(message.get("items", [])),
                )
                if request_id != 0x2724:
                    break

            if request_id != YGO3_ENTER:
                raise ValueError(f"Expected 0x200A, received {request_id!r}")

            player_id = fields.get("player_id")
            if not isinstance(player_id, int) or player_id <= 0:
                raise ValueError("Invalid player_id in 0x200A")

            found = DUEL_MANAGER.find_duel_for_player(player_id)
            if found is None:
                raise ValueError(f"Player {player_id} has no active assigned duel")

            duel_id, duel = found
            players = tuple(duel["players"])
            connection_key = (duel_id, player_id)

            if connection_key in DUEL_CONNECTIONS:
                raise ValueError(
                    f"Player {player_id} already connected to duel {duel_id}"
                )

            self.player_id, self.duel_id = player_id, duel_id
            DUEL_CONNECTIONS[connection_key] = self
            if (
                duel.get("npc_player_id") is None
            ):  # two players: each sees the duel from their own side
                mine = list(players).index(player_id)
                self.team_to_client = {mine: 0, 1 - mine: 1}
            opponent_id = next((p for p in players if p != player_id), 0)
            for event in list(STATE.user_events.values()):  # an event's table is taken
                for event_duel_id, event_duel in (
                    (event.get("run") or {}).get("duels", {}).items()
                ):
                    if {player_id, opponent_id} == set(event_duel["players"]):
                        uev_duel_began(event_duel_id)

            await self.process_initial_core_state(duel_id, duel)
            await self.send_engine_command(
                14, [self.turn_timeout, self.turn_timeout, 0, 0]
            )
            await self.begin_Roshambo()

            while not self.closed:
                # Do not disconnect a player just because they are taking time to
                # answer a duel prompt. Real socket closure/errors still end the
                # session, and the duel match clock is enforced independently.
                packet = await read_frame(self.reader)
                message, _ = decode_message(packet)
                fields = message["fields"]
                request_id = fields.get("request")
                log.info(
                    "[Duel] Gameplay packet request=%r fields=%r items=%d",
                    request_id,
                    fields,
                    len(message.get("items", [])),
                )
                if request_id == 0x2724:
                    continue
                if request_id == YGO3_CLIENT_DUEL:
                    await self.handle_client_command(player_id, message, packet)
                    continue
        except (
            asyncio.TimeoutError,
            asyncio.IncompleteReadError,
            ConnectionError,
        ) as exc:
            log.info(
                "[Duel] Disconnected or timed out: %s (%s)",
                self.addr,
                type(exc).__name__,
            )
            self._log_recent_commands()
            self._log_board_state()
        except Exception:
            log.exception("[Duel] Session error: %s", self.addr)
        finally:
            await self._pvp_left()
            self.closed = True
            self._cancel_Roshambo_timeout()
            self._cancel_match_clock()
            if self.duel_id is not None and self.player_id is not None:
                DUEL_CONNECTIONS.pop((self.duel_id, self.player_id), None)
                if self.duel_ended and DUEL_MANAGER is not None:
                    try:
                        DUEL_MANAGER.remove_duel(self.duel_id)
                    except Exception:
                        log.exception("[Duel] Could not remove the finished duel")
            self.writer.close()
            try:
                await self.writer.wait_closed()
            except (ConnectionError, OSError):
                pass


# Entry point for a connection on the duel port.
async def duel_client(reader, writer):
    session = DuelSession(reader, writer)
    await session.handle()


# Entry point for a connection on the gate port.
async def gate_client(reader, writer):
    session = ClientSession(reader, writer, "Gate")
    await session.handle()


# Entry point for a connection on the front port.
async def front_client(reader, writer):
    session = ClientSession(reader, writer, "Front")
    await session.handle()


# Writes a minimal HTTP/1.1 response.
# ===========================================================================
# Hosting tools: BOOSTERPASS codes, moderation (mutes and kicks), maintenance countdowns, live news,
# state backups, the single-server-per-data-folder lock, website pages and a local control port.
#
# These tools provide server administration and website support.
# Run `python ygo3_server.py --admin help` to list the available operations. Operations can target the live server
# through its local control port (127.0.0.1 only; token in data/ygo3_admin_token.txt), or update saved state
# directly when the server is stopped, where supported.
# ===========================================================================

# --- BOOSTERPASS codes ------------------------------------------------------
# The game's BOOSTERPASS window (BpInputWindow 0x40F7B0) sends 0x20D0 {dpcode}, a code of 16 letters and digits. A code
# the host made gives its BP once per player (this server has one shared account, so "once per account" would be once
# for everybody); a code can also be limited to a number of players. Anything else is refused ("Incorrect BOOSTERPASS
# CODE."): the reply 0x23F0 with dpauth_result 1.

BP_CODE_LENGTH = 16
BP_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no look-alikes
BP_LIMIT = 0xFFFFFFFF  # the client's 32-bit BP


def bp_code_key(code):
    """A code as it is stored and compared: trimmed, upper case."""
    return str(code or "").strip().upper()


def new_bp_code():
    """A random code that fits the game's window and is not in use."""
    while True:
        code = "".join(secrets.choice(BP_CODE_ALPHABET) for _ in range(BP_CODE_LENGTH))
        if code not in STATE.bp_codes:
            return code


def add_bp_code(code, bp, uses=None):
    """Makes a code worth `bp`, usable by `uses` players (any number when None), each once. Raises ValueError."""
    key = bp_code_key(code)
    if len(key) != BP_CODE_LENGTH or not key.isascii() or not key.isalnum():
        raise ValueError(
            f"a code is {BP_CODE_LENGTH} letters and digits (the game's window has {BP_CODE_LENGTH} boxes)"
        )
    if bp < 1 or bp > BP_LIMIT:
        raise ValueError("a code gives at least 1 BP")
    if uses is not None and uses < 1:
        raise ValueError("a code is for at least one player")
    if key in STATE.bp_codes:
        raise ValueError(f"the code {key} exists already")
    STATE.bp_codes[key] = {
        "code": key,
        "bp": bp,
        "uses": uses,
        "used_by": [],
        "claimed_at": {},
    }
    try:
        STATE.save()
    except Exception as exc:
        del STATE.bp_codes[key]
        raise ValueError(f"the change was not saved: {exc}")
    return STATE.bp_codes[key]


def remove_bp_code(code):
    """Removes a code (any case). Raises ValueError when there is none."""
    key = bp_code_key(code)
    entry = STATE.bp_codes.pop(key, None)
    if entry is None:
        raise ValueError(f"no code {key}")
    try:
        STATE.save()
    except Exception as exc:
        STATE.bp_codes[key] = entry
        raise ValueError(f"the change was not saved: {exc}")


def redeem_bp_code(account, player_id, code):
    """The player enters a code: its BP are added to the account. Returns (BP got, BP now); ValueError says why not."""
    entry = STATE.bp_codes.get(bp_code_key(code))
    if entry is None:
        raise ValueError("no such code")
    if player_id in entry["used_by"]:
        raise ValueError("this player used the code already")
    if entry["uses"] is not None and len(entry["used_by"]) >= entry["uses"]:
        raise ValueError("the code is used up")
    before = account.duel_points
    got = entry["bp"]
    account.duel_points = min(BP_LIMIT, max(0, int(before)) + got)
    entry["used_by"].append(player_id)
    entry["claimed_at"][player_id] = datetime.now(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    try:
        STATE.save()
    except Exception as exc:
        # A claim that cannot be saved is refused, not lost at the next start.
        account.duel_points = before
        entry["used_by"].remove(player_id)
        entry["claimed_at"].pop(player_id, None)
        raise ValueError(f"the claim was not saved: {exc}")
    return account.duel_points - max(0, int(before)), account.duel_points


# --- Moderation: mutes, host mail and chat lines from the server -------------


def mute_of(player_id, now=None):
    """The player's standing mute ({"until": unix time or None, "reason": text}), or None. An ended mute is dropped."""
    mute = STATE.mutes.get(player_id)
    if mute is None:
        return None
    until = mute.get("until")
    if until is not None and until <= (time.time() if now is None else now):
        STATE.mutes.pop(player_id, None)
        return None
    return mute


def mute_notice(mute):
    """What a muted player is told in their own chat window (the game has no muted reply or text of its own)."""
    until = mute.get("until")
    when = (
        "until a moderator lifts it"
        if until is None
        else "until "
        + datetime.fromtimestamp(until, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    )
    why = f": {mute['reason']}" if mute.get("reason") else ""
    return f"You are muted {when}{why}"


def chat_note(text, sender="Moderator"):
    """A line from the server in a chat window: a 0x2455 item from no one (from_id 0, chat_type 0 as the NPCs' lines)."""
    return {
        "from_id": 0,
        "pname": sender,
        "chat_type": 0,
        "chat_str": clip_text(text, 512),
    }


def send_host_mail(player_id, title, body):
    """A D-Mail from "Host" (id 0) to a player; an online player's bell rings."""
    player = STATE.player(player_id)
    if player is None:
        return
    STATE.mailboxes.setdefault(player_id, []).append(
        {
            "mail_id": STATE.next_mail_id,
            "mail_type": 0,
            "from_id": 0,
            "from_name": "Host",
            "to_id": player_id,
            "to_name": player["pname"],
            "title": title[:MAIL_TITLE_MAX],
            "body": body[:MAIL_BODY_MAX],
            "send_date": datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S"),
            "team_id": 0,
            "team_name": "",
        }
    )
    STATE.next_mail_id += 1
    STATE.online_push(player_id, 0x2581)


# --- The Information list: live news and the maintenance countdown ----------
# 0x21FC {lang} whose items are {starttime, title, body}. The global dispatcher reads it whenever it arrives, so the
# server may push it. A maintenance countdown is an entry of its own with `lefttime` (seconds) and `maintenance` (a
# text): InfoIcon (0x44E130) keeps the soonest one for the maintenance icon. On cancellation, send an explicit
# zero-time maintenance record before the refreshed Information list so the live client can process a clear event.

MAINTENANCE = {
    "at": None,
    "message": "",
}  # unix time the maintenance starts, and the text shown with it
MAINTENANCE_CANCELLED = "Maintenance is cancelled."


def maintenance_in(now=None):
    """Seconds until a planned maintenance, or None when none is planned (or it has begun)."""
    at = MAINTENANCE.get("at")
    if at is None:
        return None
    left = int(at - (time.time() if now is None else now))
    return left if left > 0 else None


def information_items(now=None):
    """The items of the Information list (0x21FC): the countdown if there is one, then the news."""
    shown = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S")
    entries = []
    left = maintenance_in(now)
    if left is not None:
        message = MAINTENANCE.get("message") or "Maintenance"
        entries.append(
            MessageRecord(
                fields={
                    "starttime": shown,
                    "title": "Maintenance",
                    "body": message,
                    "lefttime": min(left, BP_LIMIT),
                    "maintenance": message,
                }
            )
        )
    entries.extend(
        MessageRecord(fields={"starttime": shown, "title": title, "body": body})
        for title, body in WELCOME_NEWS
    )
    return [MessageRecord(fields={"lang": "1"}, items=entries)]


def push_information():
    """Sends everyone online the current Information list."""
    items = information_items()
    for player_id in list(STATE.online):
        STATE.online_push(player_id, 0x21FC, items=items)


def push_maintenance_cancel():
    """Send a zero-time maintenance tombstone, then refresh the list to remove its icon live."""
    shown = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S")
    cancel_item = MessageRecord(
        fields={
            "starttime": shown,
            "title": "Maintenance",
            "body": "",
            "lefttime": 0,
            "maintenance": "",
        }
    )
    cancel_packet = [MessageRecord(fields={"lang": "1"}, items=[cancel_item])]
    for player_id in list(STATE.online):
        STATE.online_push(player_id, 0x21FC, items=cancel_packet)
    # Follow with the authoritative list (fixed/custom announcements only).
    push_information()


def restore_hosting_settings():
    """Restore optional host news after the permanent fixed login message."""
    WELCOME_NEWS[:] = [("Announcement", LOGIN_SERVER_MESSAGE)]
    if STATE.news:
        WELCOME_NEWS.extend(
            (str(title)[:64], str(body)[:512])
            for title, body in STATE.news
            if str(title).strip() or str(body).strip()
        )


# --- State backups ----------------------------------------------------------
# Player-state backup creation is disabled by default. To re-enable it, set
# `backups_enabled: true` in the config or YGO3_BACKUPS_ENABLED=1. This gates the
# automatic and the manual backups. Restoring a backup always copies the current
# state first (and refuses to restore if it cannot), enabled or not.

BACKUP_DIR = DATA_DIR / "backups"
BACKUPS_ENABLED = config_bool("backups_enabled", False, "YGO3_BACKUPS_ENABLED")
AUTO_BACKUPS = BACKUPS_ENABLED and config_bool(
    "auto_backups", True, "YGO3_AUTO_BACKUPS"
)
BACKUP_KEEP = config_int("backup_keep", 24, "YGO3_BACKUP_KEEP")
BACKUP_INTERVAL = (
    max(1, config_int("backup_interval_minutes", 60, "YGO3_BACKUP_INTERVAL")) * 60
)


def list_backups():
    """The backup files, oldest first (the names start with their time)."""
    if not BACKUP_DIR.is_dir():
        return []
    return sorted(BACKUP_DIR.glob(f"{STATE_FILE.stem}-*.pkl"))


def make_backup(reason="manual", only_if_changed=False, force=False):
    """Copies the state file into the backups folder. The new file, or None (no state file, nothing changed or a failure,
    which is logged and never raised). `force` makes it with backups turned off: the safety copy before a restore.
    """
    if not BACKUPS_ENABLED and not force:
        return None
    try:
        if not STATE_FILE.is_file():
            return None
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        existing = list_backups()
        if (
            only_if_changed
            and existing
            and existing[-1].read_bytes() == STATE_FILE.read_bytes()
        ):
            return None
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = BACKUP_DIR / f"{STATE_FILE.stem}-{stamp}-{reason}.pkl"
        counter = 1
        while target.exists():
            counter += 1
            target = BACKUP_DIR / f"{STATE_FILE.stem}-{stamp}-{reason}-{counter}.pkl"
        tmp = target.with_name(target.name + ".tmp")
        shutil.copyfile(STATE_FILE, tmp)
        os.replace(tmp, target)
        if BACKUP_KEEP > 0:
            for old in list_backups()[:-BACKUP_KEEP]:
                try:
                    old.unlink()
                except OSError:
                    pass
        log.info("[Backup] %s", target.name)
        return target
    except Exception:
        log.exception("[Backup] Could not back up the state file")
        return None


async def backup_ticker():
    """Backs the state file up every BACKUP_INTERVAL seconds when it changed (started by main)."""
    while True:
        await asyncio.sleep(BACKUP_INTERVAL)
        make_backup("hourly", only_if_changed=True)


# --- One server per data folder ---------------------------------------------
# Two servers on the same data folder would overwrite each other's saves, so the second one is refused.

DATA_LOCK_FILE = DATA_DIR / "ygo3_server.lock"
_DATA_LOCK_HANDLE = None


def _lock_handle(handle):
    """Locks the open file without waiting; False when somebody else holds it."""
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock_handle(handle):
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


def acquire_data_lock():
    """Takes the data folder for this process until it exits; False when another server has it."""
    global _DATA_LOCK_HANDLE
    if _DATA_LOCK_HANDLE is not None:
        return True
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    handle = open(DATA_LOCK_FILE, "a+b")
    if not _lock_handle(handle):
        handle.close()
        return False
    _DATA_LOCK_HANDLE = handle
    return True


def data_lock_busy():
    """True when a server (this process or another) holds the data folder."""
    if _DATA_LOCK_HANDLE is not None:
        return True
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        handle = open(DATA_LOCK_FILE, "a+b")
    except OSError:
        return False
    try:
        if _lock_handle(handle):
            _unlock_handle(handle)
            return False
        return True
    finally:
        handle.close()


# --- The pages behind the game's links to Konami's old website ---------------
# yugioh-online.net closed with the game in 2012. A connection DLL that rewrites those links sends them to the HTTP
# port as /web/ plus the old path; each page says what this server has. /health answers "ok" for a monitor.
def _public_player_name(player_id):
    try:
        numeric_id = int(player_id)
    except (TypeError, ValueError):
        numeric_id = None

    if numeric_id is not None and numeric_id in NPC_PLAYER_NAMES:
        return NPC_PLAYER_NAMES[numeric_id]

    key = str(player_id).strip() if player_id is not None else ""
    if key.isdigit() and int(key) in NPC_PLAYER_NAMES:
        return NPC_PLAYER_NAMES[int(key)]

    player = STATE.player(player_id) or {}
    return str(player.get("pname") or f"Player {player_id}")


def _resolve_replay_player_name(record, slot):
    """Resolve player_1_name or player_2_name, falling back to player_1_id / player_2_id and NPC names."""
    name_key = f"player_{slot}_name"
    id_key = f"player_{slot}_id"

    raw_name = str(record.get(name_key) or "").strip()
    raw_id = record.get(id_key)

    # Check if raw_name itself is a numeric NPC ID (e.g. "1879048312")
    if raw_name.isdigit() and int(raw_name) in NPC_PLAYER_NAMES:
        return NPC_PLAYER_NAMES[int(raw_name)]

    # Check if player_<slot>_id is a known NPC ID
    if raw_id is not None:
        try:
            npc_id = int(raw_id)
            if npc_id in NPC_PLAYER_NAMES:
                return NPC_PLAYER_NAMES[npc_id]
        except (TypeError, ValueError):
            pass

    if raw_name:
        return raw_name

    if raw_id is not None:
        return _public_player_name(raw_id)

    return ""


def _is_duelist_name(name_val):
    return bool(re.match(r"^duelist$", str(name_val or "").strip(), re.IGNORECASE))


def _flip_replay_result(result):
    if result is None:
        return result

    s = str(result)
    stripped = s.strip()

    if re.match(r"^1-0$", stripped, re.IGNORECASE):
        return "0-1"
    if re.match(r"^0-1$", stripped, re.IGNORECASE):
        return "1-0"
    if re.match(r"^p1$", stripped, re.IGNORECASE):
        return "p2"
    if re.match(r"^p2$", stripped, re.IGNORECASE):
        return "p1"

    placeholder = "__REPLAY_SIDE_SWAP_TOKEN__"
    swapped = re.sub(r"player[\s_]*1", placeholder, s, flags=re.IGNORECASE)
    swapped = re.sub(r"player[\s_]*2", "Player 1", swapped, flags=re.IGNORECASE)
    return swapped.replace(placeholder, "Player 2")


def _normalize_replay_sides(record):
    """Ensure Player 1 is the NPC/opponent and Player 2 is Duelist when Duelist is in slot 1."""
    p1_name = _resolve_replay_player_name(record, 1)
    p2_name = _resolve_replay_player_name(record, 2)

    normalized = dict(record)
    normalized["player_1_name"] = p1_name
    normalized["player_2_name"] = p2_name

    p1_is_duelist = _is_duelist_name(p1_name)
    p2_is_duelist = _is_duelist_name(p2_name)

    if p1_is_duelist and not p2_is_duelist:
        normalized["player_1_id"], normalized["player_2_id"] = (
            record.get("player_2_id"),
            record.get("player_1_id"),
        )
        normalized["player_1_name"], normalized["player_2_name"] = p2_name, p1_name
        if "result" in normalized:
            normalized["result"] = _flip_replay_result(record.get("result"))

    return normalized


def _recordable(value, depth=0):
    """Convert engine event data to bounded JSON/pickle-safe primitives."""
    if depth > 8:
        return str(value)[:160]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value[:500] if isinstance(value, str) else value
    if isinstance(value, bytes):
        return {"bytes_hex": value[:256].hex(), "truncated": len(value) > 256}
    if isinstance(value, dict):
        return {
            str(k)[:80]: _recordable(v, depth + 1) for k, v in list(value.items())[:80]
        }
    if isinstance(value, (list, tuple)):
        return [_recordable(v, depth + 1) for v in list(value)[:120]]
    return str(value)[:240]


def feature_api_payload(path):
    """Return JSON-ready feature data. All rendering belongs to the desktop GUI."""
    if path == "/api/features/packs":
        items = []
        if GAME.loaded:
            for pack in sorted(GAME.packs, key=lambda item: (item.pack_type, item.id)):
                tiers = []
                for tier_index, tier in enumerate(pack.tiers):
                    cards = []
                    for row in tier:
                        card = GAME.cards.get(row)
                        if card:
                            cards.append({"id": int(row), "name": str(card.name)})
                    tiers.append(
                        {
                            "rarity": (
                                "Common"
                                if tier_index == 0
                                else (
                                    "Rare"
                                    if tier_index == 1
                                    else f"Tier {tier_index + 1}"
                                )
                            ),
                            "cards": sorted(cards, key=lambda c: c["name"].lower()),
                        }
                    )
                items.append(
                    {
                        "id": int(pack.id),
                        "name": str(
                            GAME.texts.get(pack.name_id, "")
                            or f"Booster Pack {pack.id}"
                        ),
                        "description": str(
                            GAME.texts.get(pack.description_id, "")
                            if pack.description_id
                            else ""
                        ),
                        "tiers": tiers,
                        "unique_cards": len(
                            {c["id"] for t in tiers for c in t["cards"]}
                        ),
                        "rarity_counts": {t["rarity"]: len(t["cards"]) for t in tiers},
                        "opening_rule": (
                            "4 cards from the common tier plus 1 card from a randomly selected higher tier"
                            if len(tiers) > 1
                            else "5 cards from the available tier"
                        ),
                    }
                )
        return {"loaded": bool(GAME.loaded), "items": items}
    if path == "/api/features/leaderboard":
        return {"items": leaderboard_rows(100)}
    if path == "/api/features/duellogs":
        return {"items": dlog_items(), "enabled": bool(DUEL_LOGS)}
    if path == "/api/features/banlists":
        current = login_regulation()
        return {
            "default_id": int(current),
            "items": [
                {
                    "id": int(regulation_id),
                    "name": str(name),
                    "is_default": int(regulation_id) == int(current),
                }
                for regulation_id, name in banlists()
            ],
            "note": "Players can choose a personal deck-validation banlist with !banlist NAME or ID. The stock login protocol still advertises the host-wide regulation, so this preference does not change the banlist shown at login.",
        }
    if path == "/api/features/replays":
        items = []
        for record in reversed(list(STATE.duel_records)[-200:]):
            normalized = _normalize_replay_sides(record)
            entry = {
                k: _recordable(normalized.get(k))
                for k in ("id", "date", "player_1_name", "player_2_name", "result")
            }
            items.append(entry)
        return {"items": items}
    if path.startswith("/api/features/replays/") and path.endswith("/steps"):
        record = find_replay(path.rsplit("/", 2)[-2])
        return (
            {"error": "Recording not found"}
            if record is None
            else {"item": replay_steps(record)}
        )
    if path.startswith("/api/features/replays/"):
        record_id = path.rsplit("/", 1)[-1]
        record = next(
            (r for r in list(STATE.duel_records) if str(r.get("id")) == record_id), None
        )
        if record is None:
            return {"error": "Recording not found"}
        normalized = _normalize_replay_sides(record)
        return {"item": _recordable(normalized)}
    return None


# ===========================================================================
# Chat commands, deck problems, reports, banlists and EDOPro decks
#
# Chat commands are sent privately to the server: `/p Server COMMAND ...` (a whisper to "Server") or `!COMMAND ...`
# in any chat. Replies are sent only to the requesting player, one line at a time, even if they are muted.
# The server uses one shared account, so the banlist used at login
# is chosen by the host with the `banlist` operation, rather than by each player.
# ===========================================================================

import base64 as _base64

SERVER_NAME = "Server"
CHAT_LINE = 110  # a chat line is wrapped here
CHAT_COMMANDS = (
    "help", "h", "?", "banlist", "banlists", "draw", "draw5", "where", "pack", "packs",
    "report", "bug", "flag", "country", "deck", "decks", "events", "event", "enter",
    "leave", "championship", "champ", "title", "titles", "recipes", "recipe", "replays", "replay",
)  # fmt: skip
REPORT_LIMIT = max(
    0, config_int("report_limit", 5, "YGO3_REPORT_LIMIT")
)  # reports per player and hour
REPORT_REASON_MAX = 300
REPORT_KEEP = 1000
BUG_WINDOW = (
    2 * 3600
)  # a bug report names the player's last duel when it ended within this many seconds
DRAW_MAX = 10
PROBLEMS_MAX = 6  # deck problems told in one go
EXTRA_DECK_KINDS = (
    2,
    3,
    17,
    18,
    19,
)  # Fusion, Synchro and their kin: the card table's kind
TOKEN_KIND = 10
UNOBTAINABLE_NAMES = (
    "Obelisk the Tormentor", "The Winged Dragon of Ra", "Spirit Elimination",
    "Secret Pass to the Treasures", "Pole Position",
)  # fmt: skip
RARITY_NAMES = (
    "Common",
    "Rare",
    "Super Rare",
    "Ultra Rare",
    "Secret Rare",
    "Ultimate Rare",
)
PACK_TIER_LIST_MAX = 30
TRADE_POOL_RUNS = ((1, 14), (15, 23), (24, 32), (33, 40), (41, 48))


def login_regulation():
    """The banlist the game logs in with: the host's choice, else REGULATION_ID."""
    chosen = getattr(STATE, "login_regulation", None)
    return int(chosen) if chosen else REGULATION_ID


# --- Text helpers -----------------------------------------------------------


def wrap_lines(head, items, separator=", ", width=CHAT_LINE):
    """`head` then the items, wrapped into chat lines of at most `width` characters (at least one item a line)."""
    lines, line = [], head
    for i, item in enumerate(items):
        piece = item + separator if i + 1 < len(items) else item
        if len(line) + len(piece) > width and line.strip() and line != head:
            lines.append(line)
            line = "  "
        line += piece
    lines.append(line)
    return lines


def star_match(name, query):
    """`*` in the query stands for any text: Blue*Dragon finds Blue-Eyes White Dragon. The parts must come in order."""
    rest = name.lower()
    for part in (p for p in query.lower().split("*") if p):
        at = rest.find(part)
        if at < 0:
            return False
        rest = rest[at + len(part) :]
    return True


def parse_chat_command(text, whisper_to=None):
    """(word, rest) when a chat line is a command to the server, else None."""
    text = str(text or "").strip()
    to_server = (
        isinstance(whisper_to, str)
        and whisper_to.strip().lower() == SERVER_NAME.lower()
    )
    if text.startswith("!"):
        body = text[1:]
    elif to_server:
        body = text[1:] if text.startswith("/") else text
    else:
        return None
    parts = body.strip().split(None, 1)
    word = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    if to_server or word in CHAT_COMMANDS:
        return word, rest
    return None


# --- Banlists --------------------------------------------------------------


def banlist_name(regulation):
    name = (
        GAME.texts.get(regulation.name_id, "")
        if getattr(regulation, "name_id", 0)
        else ""
    )
    return str(name).strip() or f"Banlist {regulation.regulation_id}"


def banlists():
    """[(id, name)] of the game's banlists."""
    return [(r.regulation_id, banlist_name(r)) for r in GAME.regulations]


def regulation_by_id(regulation_id):
    return next((r for r in GAME.regulations if r.regulation_id == regulation_id), None)


def find_banlist(text):
    """A banlist by id, by exact name (ignoring case) or by a name only one banlist contains."""
    text = str(text).strip()
    if not text:
        return None
    if text.isdigit() and regulation_by_id(int(text)) is not None:
        return regulation_by_id(int(text))
    lowered = text.lower()
    exact = [r for r in GAME.regulations if banlist_name(r).lower() == lowered]
    if len(exact) == 1:
        return exact[0]
    partial = [r for r in GAME.regulations if lowered in banlist_name(r).lower()]
    return partial[0] if len(partial) == 1 else None


# --- The host's own banlists (EDOPro lflist.conf) ---------------------------
#
# Place EDOPro banlist files (any filename ending in .conf) in the data folder's `banlists/` directory. Each list
# starts with `!Name`, followed by `passcode count` lines; `$whitelist` allows unlisted cards in formats that use it.
# The server assigns IDs from 21 upwards (the game reserves 1–20). `banlists/ids.json` records each name's ID so
# an ID is never reassigned to a different list. Lists are loaded with the game data and by the `reload-banlists` operation.
# Decks are checked against these lists by `!banlist`, Create Duel, events and the `banlist` operation.
# Installing matching files in the game's data/regulation/<id>.y3r directory, so Edit Deck displays their limits, is the launcher's responsibility, not the server's.

HOST_BANLIST_FIRST_ID = 21
HOST_BANLIST_NAME_TEXT = (
    23130  # the game's text number for the first host list; the next lists follow it
)
HOST_BANLIST_MAX = 70
HOST_BANLIST_NAME_MAX = 40
HOST_BANLISTS = []  # the Regulation objects this section added to GAME.regulations


def parse_lflist(text):
    """[{name, whitelist, cards: [(passcode, copies)]}] from an EDOPro lflist.conf text.

    `#` starts a comment line, `!Name` starts a list, `$whitelist` marks it, and each `passcode count` line (anything
    after is a comment, `--Name`) adds a card. A count above 3 counts as 3, a negative one as 0; other lines are left out.
    """
    lists = []
    for line in str(text or "").lstrip("\ufeff").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("!"):
            lists.append({"name": line[1:].strip(), "whitelist": False, "cards": []})
            continue
        if not lists:
            continue
        if line.lower() == "$whitelist":
            lists[-1]["whitelist"] = True
            continue
        words = line.split()
        if len(words) < 2:
            continue
        try:
            code, count = int(words[0]), int(words[1])
        except ValueError:
            continue
        if code <= 0:
            continue
        lists[-1]["cards"].append((code, max(0, min(3, count))))
    return [entry for entry in lists if entry["name"]]


def lflist_to_lists(entry, cid_of):
    """([forbidden, limited, semi-limited, three] cid lists, default copies, unknown passcodes).

    `cid_of(passcode)` is the card's Konami id in this game, or None when the game does not have the card. A card at
    the list's default (3 in a blocklist, 0 in a whitelist) is not kept: it is what an unlisted card gets anyway.
    """
    lists = [[], [], [], []]
    default = 0 if entry.get("whitelist") else 3
    unknown = 0
    for code, count in entry.get("cards", ()):
        cid = cid_of(code)
        if cid is None:
            unknown += 1
            continue
        if count == default:
            continue
        if cid not in lists[count]:
            lists[count].append(cid)
    return lists, default, unknown


def host_banlist_folder():
    return Path(DATA_DIR) / "banlists"


def _read_banlist_ids(path):
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {
        str(name): int(number)
        for name, number in loaded.items()
        if isinstance(number, int) and not isinstance(number, bool) and number > 0
    }


def load_host_banlists(folder=None, cid_of=None, taken=None):
    """Read the host's lflist.conf files into GAME.regulations; returns the list of (id, name, unknown cards).

    Safe to call again: the lists it added before are replaced. A name is skipped when a game banlist (or an earlier
    list) has it already, and at most HOST_BANLIST_MAX lists are served. A problem with one file is logged and that
    file left out; nothing here stops the server from starting.
    """
    folder = Path(folder) if folder is not None else host_banlist_folder()
    for old in HOST_BANLISTS:
        if old in GAME.regulations:
            GAME.regulations.remove(old)
        GAME.texts.pop(getattr(old, "name_id", None), None)
    HOST_BANLISTS.clear()
    if not folder.is_dir():
        return []
    if cid_of is None:
        try:
            bridge = passcode_bridge()
        except Exception as exc:
            log.warning("[Banlist] The host's banlists need cards.cdb: %s", exc)
            return []

        def cid_of(code):
            try:
                rows = bridge.rows_for(code)
            except Exception:
                return None
            return GAME.cards[rows[0]].cid if rows and rows[0] in GAME.cards else None

    if taken is None:
        taken = {banlist_name(r).lower() for r in GAME.regulations}
    ids_path = folder / "ids.json"
    ids = _read_banlist_ids(ids_path)
    before = dict(ids)
    report = []
    for file in sorted(p for p in folder.iterdir() if p.suffix.lower() == ".conf"):
        try:
            text = file.read_bytes().decode("utf-8", errors="replace")
        except OSError as exc:
            log.warning("[Banlist] %s: %s", file.name, exc)
            continue
        for entry in parse_lflist(text):
            name = entry["name"][:HOST_BANLIST_NAME_MAX]
            if name.lower() in taken:
                log.warning(
                    "[Banlist] %r in %s: the name is taken; left out", name, file.name
                )
                continue
            if len(HOST_BANLISTS) >= HOST_BANLIST_MAX:
                log.warning(
                    "[Banlist] %r in %s: the server serves %d at most; left out",
                    name,
                    file.name,
                    HOST_BANLIST_MAX,
                )
                continue
            if name not in ids:
                ids[name] = (
                    max(
                        [HOST_BANLIST_FIRST_ID - 1]
                        + [r.regulation_id for r in GAME.regulations]
                        + list(ids.values())
                    )
                    + 1
                )
            lists, default, unknown = lflist_to_lists(entry, cid_of)
            name_id = HOST_BANLIST_NAME_TEXT + len(HOST_BANLISTS)
            regulation = Regulation(
                regulation_id=ids[name],
                lists=lists,
                default_limit=default,
                name_id=name_id,
            )
            GAME.regulations.append(regulation)
            GAME.texts[name_id] = name
            HOST_BANLISTS.append(regulation)
            taken.add(name.lower())
            report.append((ids[name], name, unknown))
            if unknown:
                log.info(
                    "[Banlist] %r: %d card(s) the game does not have left out",
                    name,
                    unknown,
                )
    if ids != before:
        try:
            ids_path.write_text(
                json.dumps(ids, indent=2, sort_keys=True), encoding="utf-8"
            )
        except OSError as exc:
            log.warning("[Banlist] %s: %s", ids_path, exc)
    GAME.regulations.sort(key=lambda r: r.regulation_id)
    if report:
        log.info(
            "[Banlist] %d banlist(s) of the host's: %s",
            len(report),
            ", ".join(f"{n} ({i})" for i, n, _ in report),
        )
    return report


# --- Cards and where they come from ----------------------------------------

_FEATURE_CACHE = {}


def _cache(key, build):
    stamp = (id(GAME), len(GAME.cards))
    entry = _FEATURE_CACHE.get(key)
    if entry is None or entry[0] != stamp:
        entry = _FEATURE_CACHE[key] = (stamp, build())
    return entry[1]


def card_name(row):
    card = GAME.cards.get(row)
    return card.name if card is not None else f"card {row}"


def is_extra_deck(row):
    card = GAME.cards.get(row)
    return card is not None and getattr(card, "kind", 0) in EXTRA_DECK_KINDS


def cid_names():
    """{cid: name} (the first row of each card)."""

    def build():
        names = {}
        for row in sorted(GAME.cards):
            names.setdefault(GAME.cards[row].cid, GAME.cards[row].name)
        return names

    return _cache("names", build)


def cid_rows():
    """{cid: [rows]}: a card's artworks."""

    def build():
        rows = {}
        for row in sorted(GAME.cards):
            rows.setdefault(GAME.cards[row].cid, []).append(row)
        return rows

    return _cache("rows", build)


def shelf_packs():
    return [
        p
        for p in (getattr(GAME, "packs", []) or [])
        if int(getattr(p, "pack_type", 0)) == 1
        and int(p.id) != RENTAL_POOL
        and pool_rows(p)
    ]


def pack_name(pack):
    return (
        str(GAME.texts.get(getattr(pack, "name_id", 0), "") or "").strip()
        or f"Booster Pack {int(pack.id)}"
    )


def trade_pool_name(pack_id):
    at = int(pack_id) - EXCHANGE_POOLS.start
    if 0 <= at < len(TRADE_POOL_RUNS):
        low, high = TRADE_POOL_RUNS[at]
        return f"Blister's Trade Card (cards of Booster Packs {low}-{high})"
    return f"Blister's Trade Card (pool {int(pack_id)})"


def card_sources():
    """[(kind, name, {cids})]: every route a card reaches a player by."""

    def build():
        def cids(rows):
            return {GAME.cards[r].cid for r in rows if r in GAME.cards}

        out = []
        for pack in getattr(GAME, "packs", []) or []:
            rows = pool_rows(pack)
            if not rows:
                continue
            pid = int(pack.id)
            if pid in EXCHANGE_POOLS and int(getattr(pack, "pack_type", 0)) == 4:
                out.append(("trade", trade_pool_name(pid), cids(rows)))
            elif pid == RENTAL_POOL:
                out.append(("rental", "Blister's rental", cids(rows)))
            elif int(getattr(pack, "pack_type", 0)) == 1:
                out.append(("pack", pack_name(pack), cids(rows)))
        for entry in getattr(GAME, "structure_decks", []) or []:
            deck = getattr(entry, "deck", entry)
            name = (
                str(GAME.texts.get(getattr(deck, "name_id", 0), "") or "").strip()
                or "Structure Deck"
            )
            out.append(("structure", name, cids(deck.cards())))
        if GAME.starter_deck is not None:
            out.append(("free", "your starter deck", cids(GAME.starter_deck.cards())))
        for name, deck in getattr(GAME, "official_decks", []) or []:
            out.append(("free", f"the official deck {name}", cids(deck.cards())))
        return out

    return _cache("sources", build)


def routed_cids():
    return _cache(
        "routed",
        lambda: (
            set().union(*(s[2] for s in card_sources())) if card_sources() else set()
        ),
    )


def special_cards():
    """One row per card that no pack, deck, pool or rental gives (a name some routed card has is no gap)."""

    def build():
        routed = routed_cids()
        routed_names = {c.name for c in GAME.cards.values() if c.cid in routed}
        first = {}
        for row in sorted(GAME.cards):
            card = GAME.cards[row]
            if (
                getattr(card, "kind", 0) == TOKEN_KIND
                or card.cid in routed
                or card.name in routed_names
                or card.name in UNOBTAINABLE_NAMES
                or card.cid in NEVER_ALLOWED_CARDS
            ):
                continue
            slot = first.get(card.cid)
            if slot is None or (getattr(card, "art", 0), row) < (
                getattr(GAME.cards[slot], "art", 0),
                slot,
            ):
                first[card.cid] = row
        return sorted(first.values())

    return _cache("special", build)


def special_tiers():
    """The Special Pack's cards by rarity (a guess: commons are Spells, Traps and Normal monsters)."""
    tiers = [[], [], []]
    for row in special_cards():
        kind = getattr(GAME.cards[row], "kind", 0)
        tiers[
            2 if kind in EXTRA_DECK_KINDS else 0 if kind in (0, 13, 14) else 1
        ].append(row)
    return [t for t in tiers if t]


# --- Players' decks ---------------------------------------------------------


@dataclass
class DeckView:
    name: str
    main: list
    extra: list
    side: list
    source: str  # starter, saved or official


def player_decks(player, official=False):
    """The starter deck, then the saved decks (then the official ones when asked): what Load Deck lists."""
    out = []
    starter = GAME.starter_deck
    if starter is not None:
        out.append(
            DeckView(
                STARTER_DECK_NAME,
                list(starter.main),
                list(starter.extra),
                list(starter.side),
                "starter",
            )
        )
    for saved in player.get("decks", []):
        out.append(
            DeckView(
                saved.deck_name,
                rows_of(saved.main),
                rows_of(saved.extra),
                rows_of(saved.side),
                "saved",
            )
        )
    if official:
        for name, preset in getattr(GAME, "official_decks", []) or []:
            out.append(
                DeckView(
                    name,
                    list(preset.main),
                    list(preset.extra),
                    list(preset.side),
                    "official",
                )
            )
    return out


def held_counts(player):
    """The cards a player can put in a deck: the collection, less what is lent out, plus what is borrowed."""
    pid = player["player_id"]
    held = Counter(player_collection(player))
    held.subtract(lent_counts(pid))
    for rental in STATE.rentals:
        if rental.get("to_id") == pid and rental_active(rental):
            for part in ("main", "extra", "side"):
                held.update(rows_of(rental.get(part)))
    return {row: n for row, n in held.items() if n > 0}


_ENGINE_LACKS = {}


def engine_lacks(row):
    """True when the duel engine cannot play a card (no passcode in cards.cdb); False when it can or is not loaded."""
    if row in _ENGINE_LACKS:
        return _ENGINE_LACKS[row]
    lacks = False
    try:
        database = DUEL_ENGINE.database if DUEL_ENGINE is not None else None
        card = GAME.cards.get(row)
        if database is not None and card is not None:
            try:
                database.resolve_ygo3_card(card)
            except Exception:
                lacks = True
    except Exception:
        lacks = False
    _ENGINE_LACKS[row] = lacks
    return lacks


def explain_deck(deck, held, regulation):
    """Why a deck cannot duel, as chat lines (empty when it can). `held` maps rows to the copies a player has."""
    if regulation is None:
        return []
    out = []
    main, extra, side = deck.main, deck.extra, deck.side
    if not 40 <= len(main) <= 60:
        out.append(f"The Main Deck has {len(main)} cards: it needs 40 to 60.")
    if len(extra) >= 16:
        out.append(f"The Extra Deck has {len(extra)} cards: at most 15.")
    if len(side) >= 16:
        out.append(f"The Side Deck has {len(side)} cards: at most 15.")
    if any(is_extra_deck(r) for r in GAME.cards):
        seen = set()
        for row in main:
            if is_extra_deck(row) and row not in seen:
                seen.add(row)
                out.append(f"{card_name(row)} belongs in the Extra Deck.")
        for row in extra:
            if row in GAME.cards and not is_extra_deck(row) and row not in seen:
                seen.add(row)
                out.append(f"{card_name(row)} can't be in the Extra Deck.")
    want, missing = {}, set()
    for row in list(main) + list(extra) + list(side):
        card = GAME.cards.get(row)
        if card is None:
            if row not in missing:
                missing.add(row)
                out.append(f"Card {row} is no card of this server.")
            continue
        slot = want.setdefault(card.cid, [row, 0])
        slot[1] += 1
    have = Counter()
    for row, count in held.items():
        card = GAME.cards.get(row)
        if card is not None:
            have[card.cid] += count
    banlist = banlist_name(regulation)
    for cid, (row, copies) in want.items():
        name = card_name(row)
        limit = regulation.limit(cid)
        if cid in NEVER_ALLOWED_CARDS:
            out.append(f"{name} may never be in a deck.")
        elif (
            limit == 0 and regulation.default_limit != 0 and cid in regulation.lists[0]
        ):
            out.append(f"{name} is Forbidden in {banlist}.")
        elif limit == 0:
            out.append(f"{name} isn't one of {banlist}'s cards.")
        elif copies > limit:
            out.append(f"{name}: {copies} copies, but {banlist} allows {limit}.")
        if have[cid] < copies:
            out.append(f"You hold {have[cid]} {name} but the deck has {copies}.")
        if any(engine_lacks(r) for r in cid_rows().get(cid, [row])[:1]):
            out.append(f"{name} can't be played on this server yet.")
    if len(out) > PROBLEMS_MAX:
        more = len(out) - PROBLEMS_MAX
        out = out[:PROBLEMS_MAX] + [f"...and {more} more."]
    return out


def player_regulation_id(player):
    """A player's preferred deck-validation regulation, falling back to host default."""
    selected = player.get("banlist_id") if isinstance(player, dict) else None
    try:
        selected = int(selected) if selected is not None else None
    except (TypeError, ValueError):
        selected = None
    return (
        selected
        if selected is not None and regulation_by_id(selected)
        else login_regulation()
    )


def deck_problem_lines(player, deck):
    regulation = regulation_by_id(player_regulation_id(player))
    problems = explain_deck(deck, held_counts(player), regulation)
    if not problems:
        return []
    return [f'Deck "{deck.name}" can\'t duel:'] + problems


# --- The chat commands ------------------------------------------------------


def chat_help():
    return [
        "Commands (/p Server COMMAND, or !COMMAND in any chat):",
        "  where CARD - where a card can be had     pack [NAME] - a pack's cards     draw [N] [DECK] - draw cards",
        "  deck [NAME] - why a deck can't duel      banlist [NAME|ID|default] - your deck-check banlist    flag [CODE|auto] - your flag",
        "  events / event ID / enter ID / leave - official events     championship [enter|leave] - the Championship",
        "  title [ID|NAME|clear] - list, wear or take off a title     recipes [NAME] - buy an NPC deck with its cards (BP)",
        "  replays - your recent duels     replay ID - where to watch one",
        "  report PLAYER reason - report a player   bug what happened - report a problem",
    ]


def chat_where(arg):
    query = arg.strip()
    if len(query.replace("*", "").strip()) < 3:
        return [
            "Say at least three letters of the card's name: where Dark Hole. * stands for any text."
        ]
    names = cid_names()
    found = sorted((n, c) for c, n in names.items() if star_match(n, query))
    if not found:
        return [f'No card matches "{query}".']
    exact = [f for f in found if f[0].lower() == query.lower()]
    if exact:
        found = exact
    if len(found) > 5:
        return wrap_lines(
            f"{len(found)} cards match; narrow it down: ", [n for n, _ in found[:12]]
        )
    lines = []
    sources = card_sources()
    for name, cid in found:
        routes = [f"{kind}: {where}" for kind, where, cids in sources if cid in cids]
        if not routes:
            lines.append(
                f"{name} - no pack, deck or rental gives it"
                + (
                    " (the server's Special Pack can)."
                    if cid_rows().get(cid, [0])[0] in special_cards()
                    else "."
                )
            )
            continue
        lines += wrap_lines(f"{name} - ", routes, "; ")
    return lines


def chat_pack(arg):
    packs = shelf_packs()
    query = arg.strip()
    if not query:
        return wrap_lines(
            f"Booster Packs ({PACK_COST} BP each): ", [pack_name(p) for p in packs]
        ) + ["pack NAME lists a pack's cards by rarity."]
    matches = [p for p in packs if star_match(pack_name(p), query)]
    exact = [p for p in matches if pack_name(p).lower() == query.lower()]
    matches = exact or matches
    if not matches:
        return [f'No pack matches "{query}".']
    if len(matches) > 1:
        return wrap_lines("Several packs match: ", [pack_name(p) for p in matches[:10]])
    pack = matches[0]
    lines = [f"{pack_name(pack)}: {len(pool_rows(pack))} cards."]
    for i in range(len(pack.tiers) - 1, -1, -1):
        names = sorted({card_name(r) for r in pack.tiers[i]})
        label = RARITY_NAMES[min(i, len(RARITY_NAMES) - 1)]
        if len(names) > PACK_TIER_LIST_MAX:
            lines.append(f"{label}: {len(names)} cards (too many to list).")
        else:
            lines += wrap_lines(f"{label}: ", names)
    return lines


def _pick_deck(player, wanted):
    decks = player_decks(player, official=True)
    if not wanted:
        saved = [d for d in decks if d.source == "saved"]
        return (saved[-1] if saved else decks[0]) if decks else None
    lowered = wanted.lower()
    for d in reversed(decks):
        if d.name.lower() == lowered:
            return d
    return next((d for d in reversed(decks) if lowered in d.name.lower()), None)


def chat_draw(player, arg, five=False):
    words = arg.split()
    count = 5
    if not five and words and words[0].isdigit():
        count = max(1, min(DRAW_MAX, int(words.pop(0))))
    deck = _pick_deck(player, " ".join(words))
    if deck is None:
        return (
            ["You have no deck to draw from."]
            if not words
            else [f'No deck named "{" ".join(words)}".']
        )
    if not deck.main:
        return [f'"{deck.name}" has no Main Deck.']
    hand = secrets.SystemRandom().sample(deck.main, min(count, len(deck.main)))
    return wrap_lines(f"{deck.name}, {len(hand)} cards: ", [card_name(r) for r in hand])


def chat_deck(player, arg):
    decks = player_decks(player, official=bool(arg.strip()))
    if arg.strip():
        deck = _pick_deck(player, arg.strip())
        if deck is None:
            return [f'No deck named "{arg.strip()}".']
        lines = deck_problem_lines(player, deck)
        return lines or [
            f'Deck "{deck.name}" can duel under {banlist_name(regulation_by_id(player_regulation_id(player)))}.'
        ]
    out = []
    for deck in decks[:10]:
        problems = deck_problem_lines(player, deck)
        out.append(
            f'"{deck.name}": '
            + (
                "can duel."
                if not problems
                else problems[1]
                + (f" (+{len(problems) - 2} more)" if len(problems) > 2 else "")
            )
        )
    return out or ["You have no decks."]


def chat_banlist(player, arg):
    """Show or choose this player's deck-check banlist. Login protocol remains host-wide."""
    arg = str(arg or "").strip()
    if arg.lower() in ("default", "auto", "server"):
        player.pop("banlist_id", None)
        STATE.save()
        chosen = regulation_by_id(login_regulation())
        return [
            f"Your deck checks now use the server default: {banlist_name(chosen) if chosen else login_regulation()}."
        ]
    if arg:
        selected = find_banlist(arg)
        if selected is None:
            return [f'No unique banlist matches "{arg}". Use !banlist to list choices.']
        player["banlist_id"] = int(selected.regulation_id)
        STATE.save()
        return [
            f"Your deck checks now use {banlist_name(selected)} ({selected.regulation_id})."
        ]
    current = regulation_by_id(player_regulation_id(player))
    lines = [
        f"Your deck-check banlist: {banlist_name(current) if current else 'unknown'}."
    ]
    lines += wrap_lines("Choices: ", [f"{n} ({i})" for i, n in banlists()])
    lines.append(
        "Use !banlist NAME or ID to choose one; !banlist default uses the host setting."
    )
    lines.append(
        "Note: the original client login regulation is still host-wide; this preference currently governs server deck validation."
    )
    return lines


def valid_flags():
    return list(getattr(GAME, "countries", []) or [])


def chat_flag(session, player, arg):
    arg = arg.strip()
    flags = valid_flags()
    if not arg:
        own = player.get("flag")
        return [
            f"Your flag is {session.country}"
            + (" (chosen)." if own else " (from your game's language).")
        ]
    if arg.lower() == "auto":
        player.pop("flag", None)
        session.country = LANG_COUNTRY.get(getattr(session, "lang", 1), "GB")
        STATE.save()
        return [f"Your flag follows your game's language again: {session.country}."]
    code = arg.upper()
    ok = code in flags if flags else (len(code) == 2 and code.isalpha())
    if not ok:
        return (
            wrap_lines("The game has these flags: ", flags)
            if flags
            else ["Use a two-letter country code, like GB."]
        )
    player["flag"] = code
    session.country = code
    STATE.save()
    return [f"Your flag is {code} now."]


# --- Reports ------------------------------------------------------------------


def reports_last_hour(player_id, now=None):
    now = time.time() if now is None else now
    return sum(
        1
        for r in STATE.reports
        if r["reporter_id"] == player_id and now - r["time"] < 3600
    )


def add_report(reporter, kind, reason, target=None, duel_id=None, now=None):
    """Stores a report; ValueError when the reporter is over the hourly limit."""
    now = time.time() if now is None else now
    if REPORT_LIMIT and reports_last_hour(reporter["player_id"], now) >= REPORT_LIMIT:
        raise ValueError(
            f"You have sent {REPORT_LIMIT} reports this hour; try again later."
        )
    report = {
        "id": STATE.next_report_id,
        "time": now,
        "kind": kind,  # player or bug
        "reporter_id": reporter["player_id"],
        "reporter_name": reporter["pname"],
        "target_id": target["player_id"] if target else 0,
        "target_name": target["pname"] if target else "",
        "reason": str(reason).strip()[:REPORT_REASON_MAX],
        "duel_id": duel_id,
        "status": "open",
        "note": "",
        "handled_by": "",
    }
    STATE.next_report_id += 1
    STATE.reports.append(report)
    del STATE.reports[:-REPORT_KEEP]
    STATE.save()
    return report


def last_duel_record(player_id, now=None):
    """The id of the player's newest duel record that ended within BUG_WINDOW, or None."""
    now = time.time() if now is None else now
    best = None
    for record in getattr(STATE, "duel_records", []) or []:
        if player_id not in (record.get("player_1_id"), record.get("player_2_id")):
            continue
        try:
            ended = (
                datetime.strptime(
                    str(record.get("date", "")).replace(" UTC", ""), "%Y-%m-%d %H:%M:%S"
                )
                .replace(tzinfo=timezone.utc)
                .timestamp()
            )
        except ValueError:
            continue
        if now - ended <= BUG_WINDOW and (best is None or ended > best[0]):
            best = (ended, record.get("id"))
    return best[1] if best else None


def chat_report(player, arg, bug=False):
    arg = arg.strip()
    if bug:
        if not arg:
            return ["Say what went wrong: bug the opponent's card did nothing."]
        duel = last_duel_record(player["player_id"])
        try:
            report = add_report(player, "bug", arg, duel_id=duel)
        except ValueError as exc:
            return [str(exc)]
        return [
            f"Thank you. Report #{report['id']} is with the host"
            + (f" with your last duel (record {duel})." if duel else ".")
        ]
    words = arg.split(None, 1)
    if len(words) < 2:
        return ["Say who and why: report PLAYER what they did."]
    target = admin_find_player(words[0])
    if target is None:
        return [f'No player named "{words[0]}".']
    if target["player_id"] == player["player_id"]:
        return ["You can't report yourself."]
    try:
        report = add_report(player, "player", words[1], target=target)
    except ValueError as exc:
        return [str(exc)]
    return [
        f"Thank you. Report #{report['id']} about {target['pname']} is with the host."
    ]


def run_chat_command(session, player, word, rest):
    """The lines a chat command answers with."""
    if not GAME.loaded and word not in ("help", "h", "?", "report", "bug"):
        return ["The game data is not loaded on this server."]
    if word in ("help", "h", "?", ""):
        return chat_help()
    if word == "where":
        return chat_where(rest)
    if word in ("pack", "packs"):
        return chat_pack(rest)
    if word == "draw":
        return chat_draw(player, rest)
    if word == "draw5":
        return chat_draw(player, rest, five=True)
    if word in ("deck", "decks"):
        return chat_deck(player, rest)
    if word in ("banlist", "banlists"):
        return chat_banlist(player, rest)
    if word in ("flag", "country"):
        return chat_flag(session, player, rest)
    if word == "report":
        return chat_report(player, rest)
    if word == "bug":
        return chat_report(player, rest, bug=True)
    if word in ("events", "event", "enter", "leave"):
        return chat_event(player, word, rest)
    if word in ("championship", "champ"):
        return chat_championship(player, rest)
    if word in ("title", "titles"):
        return chat_title(player, rest)
    if word in ("recipes", "recipe"):
        return chat_recipes(player, rest)
    if word in ("replays", "replay"):
        return chat_replays(player, rest)
    return chat_help()


# --- EDOPro decks (.ydk and ydke://) ---------------------------------------


def parse_ydk(text):
    """(main, extra, side) passcode lists from a .ydk file's text (#main, #extra and !side sections)."""
    main, extra, side = [], [], []
    into = main
    for line in str(text).splitlines():
        line = line.strip().lstrip("\ufeff")
        if line.startswith("#"):
            tag = line[1:].strip().lower()
            into = {"main": main, "extra": extra}.get(tag, into)
            continue
        if line.startswith("!"):
            into = side if line[1:].strip().lower() == "side" else into
            continue
        if line.isdigit() and 0 < int(line) < 2**32:
            into.append(int(line))
    return main, extra, side


def parse_ydke(link):
    """(main, extra, side) from ydke://MAIN!EXTRA!SIDE! (base64 of little-endian u32 passcodes)."""
    link = str(link).strip()
    if not link.lower().startswith("ydke://"):
        raise ValueError("not a ydke:// link")
    parts = link[7:].split("!")
    if len(parts) < 3:
        raise ValueError("a ydke:// link has three parts, each ending in !")

    def decode(part):
        try:
            raw = _base64.b64decode(part + "=" * (-len(part) % 4), validate=True)
        except Exception:
            raise ValueError("a ydke:// part is not base64")
        if len(raw) % 4:
            raise ValueError("a ydke:// part is not a list of 32-bit passcodes")
        return list(struct.unpack(f"<{len(raw) // 4}I", raw))

    return decode(parts[0]), decode(parts[1]), decode(parts[2])


def ydk_text(main, extra, side):
    lines = ["#created by ygo3_server", "#main"] + [str(p) for p in main]
    lines += ["#extra"] + [str(p) for p in extra] + ["!side"] + [str(p) for p in side]
    return "\r\n".join(lines) + "\r\n"


def ydke_link(main, extra, side):
    def encode(codes):
        return _base64.b64encode(struct.pack(f"<{len(codes)}I", *codes)).decode("ascii")

    return "ydke://" + encode(main) + "!" + encode(extra) + "!" + encode(side) + "!"


class PasscodeBridge:
    """Game rows <-> engine passcodes, through cards.cdb (CardDatabase)."""

    def __init__(self, database):
        self.database = database
        self._by_row = {}
        self._cid_of_passcode = None

    def passcode(self, row):
        if row not in self._by_row:
            card = GAME.cards.get(row)
            try:
                self._by_row[row] = (
                    int(self.database.resolve_ygo3_card(card))
                    if card is not None
                    else None
                )
            except Exception:
                self._by_row[row] = None
        return self._by_row[row]

    def _reverse(self):
        if self._cid_of_passcode is None:
            mapping = getattr(self.database, "_ygo3_cid_passcodes", None) or {}
            self._cid_of_passcode = {int(p): int(c) for c, p in mapping.items()}
        return self._cid_of_passcode

    def _name_of(self, passcode):
        try:
            row = self.database.connection.execute(
                "SELECT name FROM texts WHERE id=?", (passcode,)
            ).fetchone()
            return str(row[0]) if row and row[0] else None
        except Exception:
            return None

    def _alias_of(self, passcode):
        try:
            row = self.database.get_card(passcode)
            alias = int(row["alias"]) if row is not None else 0
            return alias or passcode
        except Exception:
            return passcode

    def rows_for(self, passcode):
        """The rows (artworks) of the card a passcode names, [] when this game does not have it."""
        passcode = self._alias_of(passcode)
        cid = self._reverse().get(passcode)
        if cid is not None and cid in cid_rows():
            return cid_rows()[cid]
        name = self._name_of(passcode)
        if name:
            for cid, card_name_ in cid_names().items():
                if card_name_.lower() == name.lower():
                    return cid_rows()[cid]
        return []


def deck_from_passcodes(bridge, passcodes, held):
    """([rows], [unknown passcodes]): each card as the artwork the player holds most of, else its first."""
    rows, unknown = [], []
    for passcode in passcodes:
        candidates = bridge.rows_for(passcode)
        if not candidates:
            unknown.append(passcode)
            continue
        rows.append(max(candidates, key=lambda r: (held.get(r, 0), -r)))
    return rows, unknown


# ===========================================================================
# Official events (with the Special Pack prize) and the Championship
#
# Both are scheduled by the host and run through chat and ordinary player duels. A duel between two players
# counts towards an official event that both entered, and towards the Championship match in which they are paired.
# The game's Stadium lobby and Tournament tile are not implemented; their wire messages have not been verified here.
# Players enter with `!enter ID` or `!championship enter`, and the server sends their opponents' details by D-Mail.
# Special Pack odds, prize caps and round time limits are project-specific settings.
# ===========================================================================

EVENT_KINDS = {  # kind: what its score counts
    "gunslinger": "streak",
    "duelist-trial": "wins",
    "anniversary": "wins",
    "evolution": "stars",
    "ultimate": "stars",
}
SPECIAL_PACK_CAP = 10  # Special Packs a player can win in one event
SPECIAL_TIER_ODDS = (
    70,
    25,
    5,
)  # percent for the commons, the other monsters, the Extra Deck monsters
EVENT_FIRST_ID = 10000
CHAMPION_SEATS = 16
CHAMPION_ROUNDS = ("1st Round", "Quarter-Final", "Semi-Finals", "Final")
CHAMPION_SEEDS = (
    1,
    16,
    8,
    9,
    4,
    13,
    5,
    12,
    2,
    15,
    7,
    10,
    3,
    14,
    6,
    11,
)  # a seat's seed, top seeds meet last
CHAMP_ROUND_SECONDS = max(
    60,
    config_int("championship_round_seconds", 1800, "YGO3_CHAMPIONSHIP_ROUND_SECONDS"),
)
TICK_SECONDS = 20


# --- Times and options ------------------------------------------------------


def parse_when(text, now=None):
    """A UTC time as unix seconds: `now`, `+30m`/`+2h`/`+3d`, `YYYY-MM-DD HH:MM[:SS]` or an ISO date with T."""
    now = time.time() if now is None else now
    text = str(text).strip()
    if text.lower() == "now":
        return now
    match = re.fullmatch(r"\+(\d+)([mhd])", text.lower())
    if match:
        return (
            now + int(match.group(1)) * {"m": 60, "h": 3600, "d": 86400}[match.group(2)]
        )
    for form in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d",
    ):
        try:
            return (
                datetime.strptime(text, form).replace(tzinfo=timezone.utc).timestamp()
            )
        except ValueError:
            pass
    raise ValueError(
        f"{text!r} is not a time: use now, +2h, +3d or 2026-12-05 18:00 (UTC)"
    )


def fmt_when(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def split_options(args, numeric=(), times=()):
    """(positional, {key: value}) from tokens: `key=value` pairs (a - in the key is _), the rest positional."""
    positional, options = [], {}
    for token in args:
        key, sep, value = token.partition("=")
        if sep and re.fullmatch(r"[a-z][a-z_-]*", key):
            key = key.replace("-", "_")
            if key in numeric:
                options[key] = _whole(value, key)
                if options[key] < 0:
                    raise ValueError(f"{key} must not be negative")
            elif key in times:
                options[key] = parse_when(value)
            else:
                options[key] = value
        else:
            positional.append(token)
    return positional, options


def account_of(player):
    for account in STATE.accounts.values():
        if any(p.get("player_id") == player.get("player_id") for p in account.players):
            return account
    return None


def pay_bp(player, amount):
    """Adds BP to the player's account (capped); returns the new balance or None."""
    account = account_of(player)
    if account is None or amount <= 0:
        return None
    account.duel_points = min(BP_LIMIT, max(0, int(account.duel_points) + int(amount)))
    return account.duel_points


def give_cards(player, rows_counts):
    """Adds cards (row -> copies) to a player's collection; an online player's trunk is sent again."""
    cards = player.setdefault("cards", {})
    for row, count in rows_counts.items():
        cards[row] = cards.get(row, 0) + int(count)
    session = STATE.online.get(player["player_id"])
    if session is not None and not session.closed:
        try:
            asyncio.get_running_loop().create_task(session.send_collection())
        except RuntimeError:
            pass  # no running loop: the player sees them at the next login


# --- Official events -----------------------------------------------------------


def event_phase(event, now=None):
    now = time.time() if now is None else now
    if event["status"] in ("finished", "cancelled"):
        return event["status"]
    return (
        "scheduled"
        if now < event["start"]
        else "running" if now < event["end"] else "ended"
    )


def new_official_event(
    kind, name, start, end, participation_bp=0, threshold=0, threshold_bp=0
):
    if kind not in EVENT_KINDS:
        raise ValueError(f"the kinds are: {', '.join(EVENT_KINDS)}")
    if not str(name).strip():
        raise ValueError("an event needs a name")
    if end <= start:
        raise ValueError("the event must end after it starts")
    event_id = max([EVENT_FIRST_ID - 1, *STATE.official_events]) + 1
    event = {
        "id": event_id, "kind": kind, "name": str(name).strip()[:40], "start": start, "end": end,
        "participation_bp": participation_bp, "threshold": threshold, "threshold_bp": threshold_bp,
        "status": "open", "entrants": {}, "winners": [],
    }  # fmt: skip
    STATE.official_events[event_id] = event
    STATE.save()
    return event


def special_pack_row(rng=None):
    """One card of the Special Pack, or None when this game data has no card without a route."""
    tiers = special_tiers()
    if not tiers:
        return None
    rng = rng or secrets.SystemRandom()
    odds = (
        SPECIAL_TIER_ODDS[: len(tiers)]
        if len(tiers) <= len(SPECIAL_TIER_ODDS)
        else SPECIAL_TIER_ODDS
    )
    tier = rng.choices(tiers, weights=odds[: len(tiers)])[0]
    return rng.choice(tier)


def award_special_pack(player, event):
    """A win's Special Pack: a card for the collection and a D-Mail. Returns the row, or None."""
    entry = event["entrants"][player["player_id"]]
    if entry["packs"] >= SPECIAL_PACK_CAP:
        return None
    row = special_pack_row()
    if row is None:
        return None
    entry["packs"] += 1
    give_cards(player, {row: 1})
    send_host_mail(
        player["player_id"],
        "Special Pack",
        f"{event['name']}: your win earned a Special Pack. It held {card_name(row)} "
        f"({entry['packs']} of up to {SPECIAL_PACK_CAP} in this event).",
    )
    return row


def official_report(player_id, opponent_id, winner_id, now=None):
    """A duel between two players ended: it counts for each official event that is running and that its players entered."""
    now = time.time() if now is None else now
    for event in list(STATE.official_events.values()):
        if event_phase(event, now) != "running":
            continue
        for pid in (player_id, opponent_id):
            entry = event["entrants"].get(pid)
            player = STATE.player(pid)
            if entry is None or player is None:
                continue
            entry["duels"] += 1
            if winner_id == pid:
                entry["wins"] += 1
                entry["streak"] += 1
                entry["best_streak"] = max(entry["best_streak"], entry["streak"])
                entry["score"] = (
                    entry["best_streak"]
                    if EVENT_KINDS[event["kind"]] == "streak"
                    else entry["wins"]
                )
                try:
                    award_special_pack(player, event)
                except Exception:
                    log.exception("[Event] Special Pack for player %s failed", pid)
            else:
                entry["streak"] = 0
    STATE.save()


def finish_official_event(event, now=None):
    """Ends an event: pays its BP prizes by D-Mail and names the first place."""
    now = time.time() if now is None else now
    if event["status"] in ("finished", "cancelled"):
        return
    event["status"] = "finished"
    ranked = sorted(event["entrants"].items(), key=lambda item: -item[1]["score"])
    played = [(pid, e) for pid, e in ranked if e["duels"] > 0]
    top = (
        played[0][1]["score"]
        if len(played) >= 2 and played[0][1]["score"] > 0
        else None
    )
    event["winners"] = [
        pid for pid, e in played if top is not None and e["score"] == top
    ]
    for pid, entry in played:
        player = STATE.player(pid)
        if player is None:
            continue
        prize = event["participation_bp"] if event["participation_bp"] else 0
        reached = event["threshold"] and entry["score"] >= event["threshold"]
        prize += event["threshold_bp"] if reached else 0
        lines = [
            f"{event['name']} has ended. Your score: {entry['score']} ({entry['wins']} wins in {entry['duels']} duels)."
        ]
        if pid in event["winners"]:
            lines.append(f"You came first of {len(played)} players!")
        if prize:
            balance = pay_bp(player, prize)
            lines.append(
                f"Prize: {prize} BP"
                + (f" ({balance} BP now)." if balance is not None else ".")
            )
        send_host_mail(pid, "Event results", " ".join(lines))


def official_join(player, event_id, now=None):
    now = time.time() if now is None else now
    event = STATE.official_events.get(event_id)
    if event is None or event_phase(event, now) not in ("scheduled", "running"):
        raise ValueError("No such event is open.")
    pid = player["player_id"]
    if pid in event["entrants"]:
        raise ValueError(f"You are in {event['name']} already.")
    event["entrants"][pid] = {
        "score": 0,
        "streak": 0,
        "best_streak": 0,
        "wins": 0,
        "duels": 0,
        "packs": 0,
    }
    STATE.save()
    return event


def event_line(event, now=None):
    now = time.time() if now is None else now
    return (
        f"#{event['id']} {event['name']} ({event['kind']}, {event_phase(event, now)}, "
        f"{fmt_when(event['start'])} to {fmt_when(event['end'])}, {len(event['entrants'])} entered)"
    )


def chat_event(player, word, arg):
    now = time.time()
    pid = player["player_id"]
    live = [
        e
        for e in STATE.official_events.values()
        if event_phase(e, now) in ("scheduled", "running")
    ]
    arg = arg.strip()
    if word == "events" or (word == "event" and not arg):
        if not live:
            return ["No official event is scheduled."]
        return [
            event_line(e, now) for e in sorted(live, key=lambda e: e["start"])[:6]
        ] + [
            "event ID shows one; enter ID joins it. Every win earns a Special Pack (up to "
            f"{SPECIAL_PACK_CAP} an event)."
        ]
    if word == "leave":
        gone = [e for e in live if e["entrants"].pop(pid, None) is not None]
        if gone:
            STATE.save()
        return (
            [f"You left {', '.join(e['name'] for e in gone)}."]
            if gone
            else ["You are in no event."]
        )
    if not arg.isdigit():
        return [f"Say the event's number: {word} 10000."]
    event = STATE.official_events.get(int(arg))
    if event is None:
        return [f"No event #{arg}."]
    if word == "enter":
        try:
            official_join(player, event["id"], now)
        except ValueError as exc:
            return [str(exc)]
        return [
            f"You are in {event['name']}. Duel other players from {fmt_when(event['start'])}; it ends {fmt_when(event['end'])}."
        ]
    lines = [event_line(event, now)]
    entry = event["entrants"].get(pid)
    if entry:
        lines.append(
            f"Your score: {entry['score']} ({entry['wins']} wins in {entry['duels']} duels, {entry['packs']} Special Packs)."
        )
    top = sorted(event["entrants"].items(), key=lambda item: -item[1]["score"])[:5]
    if top:
        lines += wrap_lines(
            "Top: ",
            [f"{(STATE.player(i) or {}).get('pname', i)} {e['score']}" for i, e in top],
        )
    if event["participation_bp"] or event["threshold_bp"]:
        lines.append(
            f"Prizes: {event['participation_bp']} BP for playing; {event['threshold_bp']} BP more at a score of {event['threshold']}."
        )
    return lines


# --- The Championship ---------------------------------------------------------


def bracket_seats(players, rng=None):
    """The 16 seats of the Final: the players drawn into seeds, the top seeds meeting last; the rest are byes (None)."""
    rng = rng or secrets.SystemRandom()
    if not 2 <= len(players) <= CHAMPION_SEATS:
        raise ValueError("a bracket has 2 to 16 players")
    order = list(players)
    rng.shuffle(order)
    return [order[seed - 1] if seed <= len(order) else None for seed in CHAMPION_SEEDS]


def champ_pairs(slots):
    """The matches of a round from the players still in (None for a bye or an empty seat); byes are settled."""
    matches = []
    for i in range(0, len(slots), 2):
        a, b = slots[i], slots[i + 1]
        done = a is None or b is None
        matches.append(
            {
                "a": a,
                "b": b,
                "winner": (a if b is None else b) if done else None,
                "done": done,
            }
        )
    return matches


def new_championship(
    name,
    entry_open,
    entry_close,
    start,
    min_duels=0,
    participation_bp=0,
    finalist_bp=0,
    winner_bp=0,
):
    if not str(name).strip():
        raise ValueError("a Championship needs a name")
    if not entry_open < entry_close <= start:
        raise ValueError("entries must open, then close, then the Championship starts")
    if start - entry_open > 86400:
        raise ValueError(
            "entry opening, closing and the start must fall within one day"
        )
    for other in STATE.championships.values():
        if other["status"] not in ("cancelled",) and abs(other["start"] - start) < 3600:
            raise ValueError(
                f"#{other['id']} {other['name']} starts within an hour of that"
            )
    champ_id = max([0, *STATE.championships]) + 1
    champ = {
        "id": champ_id, "name": str(name).strip()[:40], "entry_open": entry_open, "entry_close": entry_close,
        "start": start, "min_duels": min_duels, "participation_bp": participation_bp,
        "finalist_bp": finalist_bp, "winner_bp": winner_bp, "status": "scheduled", "entrants": [],
        "seats": [], "round": 0, "matches": [], "deadline": 0.0, "winner": 0, "finalists": [], "drawn": [],
    }  # fmt: skip
    STATE.championships[champ_id] = champ
    STATE.save()
    return champ


def pname(pid):
    return (STATE.player(pid) or {}).get("pname", f"player {pid}") if pid else "nobody"


def champ_open(now=None):
    now = time.time() if now is None else now
    return next(
        (
            c
            for c in STATE.championships.values()
            if c["status"] == "scheduled" and c["entry_open"] <= now < c["entry_close"]
        ),
        None,
    )


def champ_enter(player, now=None):
    champ = champ_open(now)
    if champ is None:
        raise ValueError("No Championship is taking entries.")
    pid = player["player_id"]
    if pid in champ["entrants"]:
        raise ValueError(f"You are entered in {champ['name']} already.")
    if int(player.get("n_duelall", 0)) < champ["min_duels"]:
        raise ValueError(
            f"{champ['name']} needs {champ['min_duels']} duels played; you have {player.get('n_duelall', 0)}."
        )
    champ["entrants"].append(pid)
    STATE.save()
    return champ


def _announce_round(champ, now):
    name = CHAMPION_ROUNDS[champ["round"]]
    until = fmt_when(champ["deadline"])
    for match in champ["matches"]:
        if match["done"]:
            continue
        for me, other in ((match["a"], match["b"]), (match["b"], match["a"])):
            send_host_mail(
                me,
                f"Cup: round {champ['round'] + 1}",
                f"{champ['name']}, {name}: you play {pname(other)}. Duel them (a normal player duel) before {until}. "
                "Without a result the one online goes on; neither online, both are out.",
            )


def draw_championship(champ, now=None):
    """At its start: draws up to 16 entrants into the bracket, or cancels below two."""
    now = time.time() if now is None else now
    entrants = [p for p in champ["entrants"] if STATE.player(p) is not None]
    if len(entrants) < 2:
        champ["status"] = "cancelled"
        for pid in entrants:
            send_host_mail(
                pid,
                "Cup cancelled",
                f"{champ['name']}: fewer than two players entered, so it was cancelled.",
            )
        STATE.save()
        return
    rng = secrets.SystemRandom()
    drawn = (
        entrants
        if len(entrants) <= CHAMPION_SEATS
        else rng.sample(entrants, CHAMPION_SEATS)
    )
    for pid in entrants:
        if pid not in drawn:
            send_host_mail(
                pid,
                "Cup: not drawn",
                f"{champ['name']}: more players entered than the 16 seats, and the draw did not pick you.",
            )
    champ.update(
        status="running", drawn=drawn, seats=bracket_seats(drawn, rng), round=0
    )
    champ["matches"] = champ_pairs(champ["seats"])
    champ["deadline"] = now + CHAMP_ROUND_SECONDS
    for pid in drawn:
        send_host_mail(
            pid,
            "Cup: drawn",
            f"{champ['name']}: you are one of {len(drawn)} in the Final. Your opponents come by D-Mail.",
        )
    _settle_round(champ, now)


def _settle_round(champ, now):
    """Moves on while every match of the round is done; announces the round when players have to duel."""
    while champ["status"] == "running" and all(m["done"] for m in champ["matches"]):
        winners = [m["winner"] for m in champ["matches"]]
        if champ["round"] == len(CHAMPION_ROUNDS) - 1:
            return finish_championship(champ, now)
        champ["round"] += 1
        champ["matches"] = champ_pairs(winners)
        champ["deadline"] = now + CHAMP_ROUND_SECONDS
    if champ["status"] == "running":
        _announce_round(champ, now)
    STATE.save()


def finish_championship(champ, now=None):
    final = (
        champ["matches"][0]
        if champ["matches"]
        else {"a": None, "b": None, "winner": None}
    )
    champ["status"] = "finished"
    champ["winner"] = final["winner"] or 0
    champ["finalists"] = [p for p in (final["a"], final["b"]) if p]
    for pid in champ["drawn"]:
        player = STATE.player(pid)
        if player is None:
            continue
        prize = champ["participation_bp"] + (
            champ["finalist_bp"] if pid in champ["finalists"] else 0
        )
        prize += champ["winner_bp"] if pid == champ["winner"] else 0
        text = f"{champ['name']} is over. " + (
            f"{pname(champ['winner'])} won it." if champ["winner"] else "Nobody won it."
        )
        if prize:
            balance = pay_bp(player, prize)
            text += f" Prize: {prize} BP" + (
                f" ({balance} BP now)." if balance is not None else "."
            )
        send_host_mail(pid, "Cup results", text)
    STATE.save()


def champ_set_winner(champ, pid, now=None):
    """Records the winner of the current round's match that `pid` plays; False when none is open."""
    now = time.time() if now is None else now
    for match in champ["matches"]:
        if not match["done"] and pid in (match["a"], match["b"]):
            match.update(winner=pid, done=True)
            _settle_round(champ, now)
            return True
    return False


def championship_report(player_id, opponent_id, winner_id, now=None):
    """A duel between two players ended: it settles their Championship match when they are paired in the round."""
    if not winner_id:
        return
    for champ in STATE.championships.values():
        if champ["status"] != "running":
            continue
        for match in champ["matches"]:
            if not match["done"] and {match["a"], match["b"]} == {
                player_id,
                opponent_id,
            }:
                champ_set_winner(champ, winner_id, now)
                return


def champ_tick(now=None):
    now = time.time() if now is None else now
    for champ in list(STATE.championships.values()):
        if champ["status"] == "scheduled" and now >= champ["start"]:
            draw_championship(champ, now)
        elif champ["status"] == "running" and now >= champ["deadline"]:
            for match in champ["matches"]:
                if match["done"]:
                    continue
                online = [p for p in (match["a"], match["b"]) if p in STATE.online]
                match.update(winner=online[0] if len(online) == 1 else None, done=True)
            _settle_round(champ, now)


def official_tick(now=None):
    now = time.time() if now is None else now
    for event in list(STATE.official_events.values()):
        if event_phase(event, now) == "ended":
            finish_official_event(event, now)
    champ_tick(now)
    STATE.save()


async def official_ticker():
    """Starts and ends the events and the Championship on time."""
    while True:
        await asyncio.sleep(TICK_SECONDS)
        try:
            official_tick()
        except Exception:
            log.exception("[Event] The events' ticker failed")


def champ_line(champ, now=None):
    now = time.time() if now is None else now
    text = f"#{champ['id']} {champ['name']} ({champ['status']}): entries {fmt_when(champ['entry_open'])} to {fmt_when(champ['entry_close'])}, starts {fmt_when(champ['start'])}, {len(champ['entrants'])} entered"
    if champ["status"] == "running":
        text += (
            f", {CHAMPION_ROUNDS[champ['round']]} until {fmt_when(champ['deadline'])}"
        )
    if champ["status"] == "finished":
        text += (
            f", won by {pname(champ['winner'])}" if champ["winner"] else ", no winner"
        )
    return text


def chat_championship(player, arg):
    now = time.time()
    pid = player["player_id"]
    arg = arg.strip().lower()
    if arg in ("enter", "join"):
        try:
            champ = champ_enter(player, now)
        except ValueError as exc:
            return [str(exc)]
        return [
            f"You are entered in {champ['name']}. The draw is {fmt_when(champ['start'])}."
        ]
    if arg in ("leave", "withdraw"):
        champ = champ_open(now)
        if champ is None or pid not in champ["entrants"]:
            return ["You are not entered in a Championship that takes entries."]
        champ["entrants"].remove(pid)
        STATE.save()
        return [f"You left {champ['name']}."]
    shown = [
        c
        for c in STATE.championships.values()
        if c["status"] in ("scheduled", "running")
    ]
    if not shown:
        return ["No Championship is scheduled."]
    lines = []
    for champ in sorted(shown, key=lambda c: c["start"]):
        lines.append(champ_line(champ, now))
        if champ["status"] == "running":
            mine = next(
                (
                    m
                    for m in champ["matches"]
                    if not m["done"] and pid in (m["a"], m["b"])
                ),
                None,
            )
            if mine:
                other = mine["b"] if mine["a"] == pid else mine["a"]
                lines.append(
                    f"Your match: {pname(other)}, before {fmt_when(champ['deadline'])}."
                )
    if champ_open(now):
        lines.append("championship enter joins the one taking entries.")
    return lines


# --- Operations (the host's) ---------------------------------------------------


def ensure_game():
    if not GAME.loaded:
        try:
            init_game_data()
        except Exception as exc:
            raise ValueError(f"the game data could not be loaded: {exc}")
    if not GAME.loaded:
        raise ValueError("this needs the game's data, which is not loaded")


def passcode_bridge():
    database = DUEL_ENGINE.database if DUEL_ENGINE is not None else None
    if database is None:
        try:
            database = CardDatabase(DEFAULT_DATABASE)
        except Exception as exc:
            raise ValueError(f"cards.cdb could not be opened: {exc}")
    return PasscodeBridge(database)


def _admin_banlists(args):
    ensure_game()
    current = login_regulation()
    return "\n".join(
        f"{i}\t{n}" + ("\t(in force)" if i == current else "") for i, n in banlists()
    )


def _admin_reload_banlists(args):
    ensure_game()
    folder = host_banlist_folder()
    if not folder.is_dir():
        return f"no banlists folder: put EDOPro lflist.conf files in {folder}"
    report = load_host_banlists()
    if not report:
        return f"no banlists found in {folder} (files must end in .conf)"
    return "\n".join(
        f"{i}\t{n}" + (f"\t({u} cards the game does not have left out)" if u else "")
        for i, n, u in report
    )


def _admin_banlist(args):
    ensure_game()
    if not args:
        regulation = regulation_by_id(login_regulation())
        return f"{login_regulation()}\t{banlist_name(regulation) if regulation else 'unknown'}"
    if " ".join(args).strip().lower() in ("default", "auto", "any"):
        STATE.login_regulation = None
        STATE.save()
        return f"the banlist is the default again ({REGULATION_ID})"
    regulation = find_banlist(" ".join(args))
    if regulation is None:
        raise ValueError(f"no banlist {' '.join(args)!r} (banlists lists them)")
    STATE.login_regulation = regulation.regulation_id
    STATE.save()
    return f"players log in with {banlist_name(regulation)} ({regulation.regulation_id}) from now on"


def _admin_reports(args):
    status = args[0].lower() if args else "open"
    rows = [
        r for r in reversed(STATE.reports) if status == "all" or r["status"] == status
    ]
    if status not in ("all", "open", "handled", "dismissed"):
        raise ValueError("usage: reports [open|handled|dismissed|all]")
    if not rows:
        return f"no {status} reports"
    return "\n".join(
        f"#{r['id']}\t{r['status']}\t{fmt_when(r['time'])}\t{r['reporter_name']}"
        + (f" -> {r['target_name']}" if r["target_name"] else " (bug)")
        + f"\t{r['reason']}"
        + (f"\t(duel {r['duel_id']})" if r.get("duel_id") else "")
        + (f"\tnote: {r['note']}" if r["note"] else "")
        for r in rows[:50]
    )


def _close_report(args, status):
    if not args or not args[0].isdigit():
        raise ValueError(
            f"usage: {'handle' if status == 'handled' else 'dismiss'}-report ID [NOTE...]"
        )
    report = next((r for r in STATE.reports if r["id"] == int(args[0])), None)
    if report is None:
        raise ValueError(f"no report #{args[0]}")
    report.update(
        status=status, note=" ".join(args[1:])[:REPORT_REASON_MAX], handled_by="host"
    )
    STATE.save()
    return f"report #{report['id']} {status}"


def _admin_handle_report(args):
    return _close_report(args, "handled")


def _admin_dismiss_report(args):
    return _close_report(args, "dismissed")


def _card_by_text(text):
    """The cid of the one card a name (or `*` pattern) names; ValueError with candidates when it is not one."""
    names = cid_names()
    exact = [c for c, n in names.items() if n.lower() == text.lower()]
    found = exact or [c for c, n in names.items() if star_match(n, text)]
    if not found:
        raise ValueError(f"no card matches {text!r}")
    if len(found) > 1:
        raise ValueError(
            "several cards match: " + ", ".join(sorted(names[c] for c in found)[:8])
        )
    return found[0]


def _admin_give_cards(args):
    if len(args) < 2:
        raise ValueError(
            "usage: give-cards PLAYER CARD [COPIES]  (COPIES defaults to 1; a card name may be several words)"
        )
    ensure_game()
    player = _target(args, "give-cards PLAYER CARD [COPIES]")
    rest = args[1:]
    copies = 1
    if len(rest) > 1 and rest[-1].isdigit():
        copies = _whole(rest.pop(), "COPIES")
    if not 1 <= copies <= 99:
        raise ValueError("COPIES must be 1 to 99")
    cid = _card_by_text(" ".join(rest))
    row = cid_rows()[cid][0]
    give_cards(player, {row: copies})
    send_host_mail(
        player["player_id"],
        "Cards from host",
        f"The host gave you {copies} x {card_name(row)}.",
    )
    STATE.save()
    return f"gave {copies} x {card_name(row)} to {player['pname']}"


def _admin_unlock_cards(args):
    ensure_game()
    player = _target(args, "unlock-cards PLAYER")
    held = Counter(player_collection(player))
    gift = {}
    for cid, rows in cid_rows().items():
        if (
            getattr(GAME.cards[rows[0]], "kind", 0) == TOKEN_KIND
            or GAME.cards[rows[0]].name in UNOBTAINABLE_NAMES
        ):
            continue
        have = sum(held[r] for r in rows)
        if cid not in NEVER_ALLOWED_CARDS and have < 3:
            gift[rows[0]] = 3 - have
    if not gift:
        return f"{player['pname']} holds three of every card already"
    give_cards(player, gift)
    send_host_mail(
        player["player_id"],
        "Cards from host",
        f"The host unlocked {len(gift)} cards for you (three copies each).",
    )
    STATE.save()
    return f"gave {player['pname']} the missing copies of {len(gift)} cards"


def _admin_decks(args):
    ensure_game()
    player = _target(args, "decks PLAYER")
    return (
        "\n".join(
            f"{d.name}\t{len(d.main)} main, {len(d.extra)} extra, {len(d.side)} side\t({d.source})"
            for d in player_decks(player)
        )
        or "no decks"
    )


def _admin_export_deck(args):
    if len(args) < 2:
        raise ValueError("usage: export-deck PLAYER DECK [FILE.ydk]")
    ensure_game()
    player = _target(args, "export-deck PLAYER DECK [FILE.ydk]")
    target_file = (
        args[-1] if len(args) > 2 and args[-1].lower().endswith(".ydk") else None
    )
    name = " ".join(args[1:-1] if target_file else args[1:])
    deck = _pick_deck(player, name)
    if deck is None or name.lower() not in deck.name.lower():
        raise ValueError(f"{player['pname']} has no deck {name!r} (decks lists them)")
    bridge = passcode_bridge()
    parts, lost = [], []
    for rows in (deck.main, deck.extra, deck.side):
        codes = []
        for row in rows:
            code = bridge.passcode(row)
            (codes.append(code) if code else lost.append(card_name(row)))
        parts.append(codes)
    note = (
        f" ({len(lost)} cards have no passcode and were left out: {', '.join(sorted(set(lost))[:5])})"
        if lost
        else ""
    )
    if target_file:
        Path(target_file).write_text(ydk_text(*parts), encoding="utf-8", newline="")
        return f"wrote {deck.name} to {target_file}{note}"
    return ydke_link(*parts) + note


def _admin_import_deck(args):
    if len(args) < 2:
        raise ValueError("usage: import-deck PLAYER FILE.ydk|ydke://LINK [NAME...]")
    ensure_game()
    player = _target(args, "import-deck PLAYER SOURCE [NAME...]")
    source = args[1]
    if source.lower().startswith("ydke://"):
        main, extra, side = parse_ydke(source)
        default = "EDOPro deck"
    else:
        path = Path(source)
        if not path.is_file():
            raise ValueError(f"no file {source!r}")
        main, extra, side = parse_ydk(
            path.read_text(encoding="utf-8-sig", errors="replace")
        )
        default = path.stem
    name = (" ".join(args[2:]) or default).strip()[:20]
    held = held_counts(player)
    bridge = passcode_bridge()
    rows, unknown = [], []
    for codes in (main, extra, side):
        got, lost = deck_from_passcodes(bridge, codes, held)
        rows.append(got)
        unknown += lost
    if not rows[0]:
        raise ValueError("the deck has no card this game knows")
    decks = player.setdefault("decks", [])
    decks[:] = [d for d in decks if d.deck_name != name]
    deck_id = max([1000, *(d.deck_id for d in decks)]) + 1
    decks.append(
        Deck(
            deck_id=deck_id,
            deck_name=name,
            main=struct.pack(f">{len(rows[0])}H", *rows[0]),
            extra=struct.pack(f">{len(rows[1])}H", *rows[1]),
            side=struct.pack(f">{len(rows[2])}H", *rows[2]),
        )
    )
    del decks[:-MAX_DECKS]
    STATE.save()
    view = DeckView(name, rows[0], rows[1], rows[2], "saved")
    problems = explain_deck(view, held, regulation_by_id(login_regulation()))
    text = f"saved {name} for {player['pname']}: {len(rows[0])} main, {len(rows[1])} extra, {len(rows[2])} side"
    if unknown:
        text += f"; {len(unknown)} cards are not in this game (passcodes {', '.join(map(str, unknown[:6]))})"
    if problems:
        text += "\nit can't duel yet:\n  " + "\n  ".join(problems)
    return text


def _admin_events(args):
    onow = time.time()
    rows = [
        event_line(e, onow)
        for e in sorted(STATE.official_events.values(), key=lambda e: e["id"])
    ]
    return "\n".join(rows) or "no official events"


def _event_arg(args, usage):
    if not args or not args[0].isdigit() or int(args[0]) not in STATE.official_events:
        raise ValueError(f"usage: {usage} (events lists the numbers)")
    return STATE.official_events[int(args[0])]


def _admin_create_event(args):
    positional, options = split_options(
        args, numeric=("participation_bp", "threshold", "threshold_bp"), times=()
    )
    if len(positional) < 4:
        raise ValueError(
            f"usage: create-event KIND NAME START END [participation_bp=N] [threshold=N] [threshold_bp=N]  (kinds: {', '.join(EVENT_KINDS)}; times UTC: 2026-12-01 18:00, +2h, now)"
        )
    kind, name, start, end = positional[:4]
    now = time.time()
    event = new_official_event(
        kind, name, parse_when(start, now), parse_when(end, now), **options
    )
    return f"created event #{event['id']}: {event_line(event)}"


def _admin_edit_event(args):
    event = _event_arg(
        args,
        "edit-event ID [name=..] [start=..] [end=..] [participation_bp=N] [threshold=N] [threshold_bp=N]",
    )
    _, options = split_options(
        args[1:],
        numeric=("participation_bp", "threshold", "threshold_bp"),
        times=("start", "end"),
    )
    if event["status"] != "open":
        raise ValueError("only an open event can be edited")
    for key, value in options.items():
        if key not in (
            "name",
            "start",
            "end",
            "participation_bp",
            "threshold",
            "threshold_bp",
        ):
            raise ValueError(f"unknown setting {key}")
        event[key] = value
    if event["end"] <= event["start"]:
        raise ValueError("the event must end after it starts")
    STATE.save()
    return event_line(event)


def _admin_cancel_event(args):
    event = _event_arg(args, "cancel-event ID")
    if event["status"] != "open":
        raise ValueError("that event is over already")
    event["status"] = "cancelled"
    STATE.save()
    return f"cancelled #{event['id']} (nothing is paid)"


def _admin_finish_event(args):
    event = _event_arg(args, "finish-event ID")
    finish_official_event(event)
    STATE.save()
    return f"ended #{event['id']} and paid its prizes"


def _admin_championships(args):
    return (
        "\n".join(
            champ_line(c)
            for c in sorted(STATE.championships.values(), key=lambda c: c["id"])
        )
        or "no Championships"
    )


def _champ_arg(args, usage):
    if not args or not args[0].isdigit() or int(args[0]) not in STATE.championships:
        raise ValueError(f"usage: {usage} (championships lists the numbers)")
    return STATE.championships[int(args[0])]


def _admin_create_championship(args):
    numbers = ("min_duels", "participation_bp", "finalist_bp", "winner_bp")
    positional, options = split_options(args, numeric=numbers, times=("entry_open",))
    if len(positional) < 3:
        raise ValueError(
            "usage: create-championship NAME ENTRY_CLOSE START [entry_open=WHEN] [min_duels=N] [participation_bp=N] [finalist_bp=N] [winner_bp=N]  (times UTC)"
        )
    name, close, start = positional[:3]
    now = time.time()
    opened = options.pop("entry_open", now)
    champ = new_championship(
        name, opened, parse_when(close, now), parse_when(start, now), **options
    )
    return f"created Championship #{champ['id']}: {champ_line(champ)}"


def _admin_edit_championship(args):
    champ = _champ_arg(
        args,
        "edit-championship ID [name=..] [entry_open=..] [entry_close=..] [start=..] [min_duels=N] [participation_bp=N] [finalist_bp=N] [winner_bp=N]",
    )
    _, options = split_options(
        args[1:],
        numeric=("min_duels", "participation_bp", "finalist_bp", "winner_bp"),
        times=("entry_open", "entry_close", "start"),
    )
    if champ["status"] != "scheduled":
        raise ValueError("only a Championship that has not started can be edited")
    draft = dict(champ, **options)
    if (
        not draft["entry_open"] < draft["entry_close"] <= draft["start"]
        or draft["start"] - draft["entry_open"] > 86400
    ):
        raise ValueError("entries must open, close and the start follow within one day")
    champ.update(options)
    STATE.save()
    return champ_line(champ)


def _admin_cancel_championship(args):
    champ = _champ_arg(args, "cancel-championship ID")
    if champ["status"] not in ("scheduled", "running"):
        raise ValueError("that Championship is over already")
    champ["status"] = "cancelled"
    STATE.save()
    return f"cancelled #{champ['id']}; nothing is paid"


def _admin_championship_result(args):
    champ = _champ_arg(args, "championship-result ID PLAYER")
    player = _target(args[1:], "championship-result ID PLAYER")
    if champ["status"] != "running" or not champ_set_winner(champ, player["player_id"]):
        raise ValueError(f"{player['pname']} has no open match in that Championship")
    return f"{player['pname']} goes through"


ADMIN_OPS = {
    "banlists": _admin_banlists,
    "banlist": _admin_banlist,
    "reload-banlists": _admin_reload_banlists,
    "reports": _admin_reports,
    "handle-report": _admin_handle_report,
    "dismiss-report": _admin_dismiss_report,
    "give-cards": _admin_give_cards,
    "unlock-cards": _admin_unlock_cards,
    "decks": _admin_decks,
    "export-deck": _admin_export_deck,
    "import-deck": _admin_import_deck,
    "events": _admin_events,
    "create-event": _admin_create_event,
    "edit-event": _admin_edit_event,
    "cancel-event": _admin_cancel_event,
    "finish-event": _admin_finish_event,
    "championships": _admin_championships,
    "create-championship": _admin_create_championship,
    "edit-championship": _admin_edit_championship,
    "cancel-championship": _admin_cancel_championship,
    "championship-result": _admin_championship_result,
}
FEATURE_ADMIN_OPS = {
    "banlists": _admin_banlists,
    "banlist": _admin_banlist,
    "reload-banlists": _admin_reload_banlists,
    "reports": _admin_reports,
    "handle-report": _admin_handle_report,
    "dismiss-report": _admin_dismiss_report,
    "give-cards": _admin_give_cards,
    "unlock-cards": _admin_unlock_cards,
    "decks": _admin_decks,
    "export-deck": _admin_export_deck,
    "import-deck": _admin_import_deck,
    "events": _admin_events,
    "create-event": _admin_create_event,
    "edit-event": _admin_edit_event,
    "cancel-event": _admin_cancel_event,
    "finish-event": _admin_finish_event,
    "championships": _admin_championships,
    "create-championship": _admin_create_championship,
    "edit-championship": _admin_edit_championship,
    "cancel-championship": _admin_cancel_championship,
    "championship-result": _admin_championship_result,
}
FEATURE_OFFLINE_OPS = set(
    FEATURE_ADMIN_OPS
)  # they change saved data only (pushes need the live server)
FEATURE_ADMIN_HELP = """  banlists / banlist [NAME|default]   the game's banlists; the one players log in with
  reports [open|handled|dismissed|all]    player reports and bug reports
  handle-report ID [NOTE...] / dismiss-report ID [NOTE...]
  give-cards PLAYER CARD [COPIES]   gives a card; unlock-cards PLAYER   three of every card
  decks PLAYER / export-deck PLAYER DECK [FILE.ydk] / import-deck PLAYER FILE.ydk|ydke://LINK [NAME...]
  events / create-event KIND NAME START END [participation_bp=N] [threshold=N] [threshold_bp=N]
  edit-event ID key=value... / cancel-event ID / finish-event ID     (kinds: gunslinger duelist-trial anniversary evolution ultimate)
  championships / create-championship NAME ENTRY_CLOSE START [entry_open=..] [min_duels=N] [participation_bp=N] [finalist_bp=N] [winner_bp=N]
  edit-championship ID key=value... / cancel-championship ID / championship-result ID PLAYER
  (times are UTC: "2026-12-05 18:00", +2h, +3d, now)"""


# ===========================================================================
# Auto Duel (0x1798): pairing two players for an ordinary duel
#
# The client sends 0x1798 {event_id, join_id, match_type, level}, then waits and displays "Waiting for opponent."
# The player can cancel with 0x17A2. The server must reply with 0x1799 immediately, or the client waits indefinitely.
# When two compatible players are waiting, send each a 0x1978 match push containing the opponent's record and
# duel data {duel_id, match_type}. Send the second push one second after its 0x1799 reply because the client
# processes one message per step. Each player then selects a deck (0x1F4F with that duel_id); once both have
# selected, create the duel and announce the duel server with 0x17D4, as for an NPC duel.
# ===========================================================================

SINGLE_MODE, MATCH_MODE, EITHER_MODE = 1, 3, 6  # the rule formats; Both (6) fits either
MATCH_PUSH_DELAY = 1.0  # seconds between the first player's match push and the second's
PVP_DECK_WAIT = 90  # seconds a player's 0x17D4 waits for the opponent's deck
PVP_MATCH_KEEP = 3600  # seconds a match is remembered
AUTO_WAITING = []  # players waiting for an Auto Duel, longest first
PVP_MATCHES = {}  # duel_id -> {players, match_type, decks, native, made}


def auto_fits(a, b):
    """Whether two waiting players may duel: the same banlist and the same rule format (Both fits either)."""
    return a["regulation"] == b["regulation"] and (
        a["match_type"] == b["match_type"]
        or EITHER_MODE in (a["match_type"], b["match_type"])
    )


def auto_cancel(player_id):
    """A player stops waiting (Cancel, or they went away)."""
    AUTO_WAITING[:] = [w for w in AUTO_WAITING if w["player_id"] != player_id]


def auto_wait(player_id, match_type):
    """Queues a player for an Auto Duel: None while they wait, else the match made with the first who fits."""
    auto_cancel(player_id)
    me = {
        "player_id": player_id,
        "match_type": match_type,
        "regulation": login_regulation(),
        "since": time.time(),
    }
    for at, other in enumerate(AUTO_WAITING):
        if auto_fits(other, me):
            del AUTO_WAITING[at]
            return auto_pair(other, me)
    AUTO_WAITING.append(me)
    return None


def auto_pair(first, second):
    """A match between the player who waited (first) and the one who just asked (second)."""
    now = time.time()
    for old in [d for d, m in PVP_MATCHES.items() if now - m["made"] > PVP_MATCH_KEEP]:
        del PVP_MATCHES[old]
    if first["match_type"] == EITHER_MODE:
        kind = (
            SINGLE_MODE if second["match_type"] == EITHER_MODE else second["match_type"]
        )
    else:
        kind = first["match_type"]
    duel_id = next_ygo3_id("duel")
    match = {
        "duel_id": duel_id, "players": [first["player_id"], second["player_id"]], "match_type": kind,
        "decks": {}, "native": None, "made": now,
    }  # fmt: skip
    PVP_MATCHES[duel_id] = match
    return match


def match_push(match, player_id):
    """0x1978 to one player of a match: their opponent's record and the duel's rule."""
    opponent_id = next(p for p in match["players"] if p != player_id)
    rival = STATE.player(opponent_id)
    session = STATE.online.get(player_id)
    if rival is None or session is None or session.closed:
        return False
    session.npc_event_id = 2
    session.npc_duel_id = match["duel_id"]
    session.npc_native_duel_id = None
    session.npc_id = None
    versus = dict(
        make_player_record(
            rival, getattr(STATE.online.get(opponent_id), "country", None)
        ),
        name="vsPlayerData",
    )
    rule = dict(
        match.get("rule", {}),
        name="duelData",
        duel_id=match["duel_id"],
        match_type=match["match_type"],
    )
    return STATE.online_push(
        player_id,
        0x1978,
        items=[MessageRecord(fields=versus), MessageRecord(fields=rule)],
    )


async def _delayed_match_push(match, player_id):
    await asyncio.sleep(MATCH_PUSH_DELAY)
    match_push(match, player_id)


def pvp_store_deck(match, player_id, deck):
    """Keeps a player's deck for their match; with both decks in, creates the duel. False when that fails."""
    match["decks"][player_id] = {
        "main": deck.main,
        "extra": deck.extra,
        "side": deck.side,
    }
    if len(match["decks"]) < 2 or match["native"] is not None:
        return True
    first, second = match["players"]
    manager = FRONT_MATCHMAKER.duel_manager if FRONT_MATCHMAKER else DUEL_MANAGER
    if manager is None:
        log.error("[Auto Duel] There is no duel manager: the engine is not loaded")
        return False
    try:
        options = {}
        lp = match.get("rule", {}).get("lp_start", 0)
        if 100 <= lp <= 99999:
            options["starting_lp"] = lp
        match["native"] = manager.create_duel(
            player1_id=first,
            player2_id=second,
            deck1=match["decks"][first],
            deck2=match["decks"][second],
            **options,
        )
    except Exception:
        log.exception(
            "[Auto Duel] The duel of players %s and %s could not be created",
            first,
            second,
        )
        return False
    for pid in match["players"]:
        session = STATE.online.get(pid)
        if session is not None:
            session.npc_native_duel_id = match["native"]
    return True


async def pvp_wait_native(match, session):
    """Waits (up to PVP_DECK_WAIT) for the match's duel to exist, i.e. for the opponent's deck; its id or None."""
    for _ in range(int(PVP_DECK_WAIT / 0.25)):
        if match["native"] or session.closed:
            break
        await asyncio.sleep(0.25)
    return match["native"]


# ===========================================================================
# Hosted duels (Create Duel): a player hosts, others challenge
#
# Create Duel sends 0x17AC with the duel settings (an item containing `status` but no `cpu_id`). The server replies
# with 0x17AD {duel_id}, and the host waits. The host then appears in player search with duel_status 1 (the Duel button).
# A challenger's 0x17B6 {duel_id, password} receives 0x17B7 and is forwarded to the host as 0x17B6 {duel_id} plus
# the playerInfo item. The host's 0x17CA {duel_id, answer} (2 = accept) receives 0x17CB and is forwarded to the
# challenger as 0x17CA. On acceptance, both players receive the 0x1978 match push and proceed as in an Auto Duel
# (deck selection followed by 0x17D4).

HOSTING, DUELLING = 1, 3  # a search entry's duel_status
BUSY, NO_DUEL, WRONG_PASSWORD, REFUSED = 3000, 3001, 4006, 201  # 0x17B8's error codes
ACCEPT = 2
FRIENDS_ONLY, TEAM_ONLY = 2, 3  # Create Duel's Opponent's Limits (party)
HOST_SETTINGS = (
    "match_type", "regulation_id", "watch", "party", "level", "lang_mask", "surrender", "lp_start", "time_turn",
    "time_total",
)  # fmt: skip
HOSTS = {}  # duel_id -> {player_id, settings, password, offer}


def duel_manager():
    return FRONT_MATCHMAKER.duel_manager if FRONT_MATCHMAKER else DUEL_MANAGER


def host_of(player_id):
    """(duel_id, host) of the duel a player hosts, or None."""
    return next(((d, h) for d, h in HOSTS.items() if h["player_id"] == player_id), None)


def in_match(player_id):
    """The duel_id of the duel between players that a player is in (its engine duel exists), or None."""
    manager = duel_manager()
    for duel_id, match in PVP_MATCHES.items():
        if match["native"] and player_id in match["players"]:
            if manager is None or manager.find_duel_for_player(player_id):
                return duel_id
    return None


def host_register(player_id, rule):
    """A player's hosted duel (replacing any they had); its duel_id."""
    for old in [d for d, h in HOSTS.items() if h["player_id"] == player_id]:
        del HOSTS[old]
    duel_id = next_ygo3_id("duel")
    settings = {k: as_int(rule.get(k)) for k in HOST_SETTINGS if k in rule}
    settings.setdefault("match_type", SINGLE_MODE)
    password = rule.get("password")
    HOSTS[duel_id] = {
        "player_id": player_id, "settings": settings, "offer": None,
        "password": password if isinstance(password, str) else "",
    }  # fmt: skip
    return duel_id


def host_withdraw(duel_id):
    """A challenger's offer is gone: the host's offer dialog closes (0x17C0) and it waits again."""
    host = HOSTS.get(duel_id)
    if host is None:
        return
    host["offer"] = None
    STATE.online_push(host["player_id"], 0x17C0, {"duel_id": duel_id})


def host_left(player_id):
    """A player went away: their hosted duel ends and an offer of theirs is withdrawn."""
    for duel_id in [d for d, h in HOSTS.items() if h["player_id"] == player_id]:
        del HOSTS[duel_id]
    for duel_id, host in list(HOSTS.items()):
        if host["offer"] == player_id:
            host_withdraw(duel_id)


def duel_fields(player_id, entry):
    """A search entry with the player's duel: a hosted duel's settings, or the duel they play."""
    found = host_of(player_id)
    if found is not None:
        duel_id, host = found
        for key in HOST_SETTINGS:
            entry["duel_" + key] = host["settings"].get(key, 0)
        entry.update(
            duel_status=HOSTING,
            duel_id=duel_id,
            duel_password_flag=int(bool(host["password"])),
        )
        return entry
    duel_id = in_match(player_id)
    if duel_id is not None:
        match = PVP_MATCHES[duel_id]
        entry.update(
            duel_status=DUELLING, duel_id=duel_id, duel_watch=int(match.get("watchable", 1)),
            duel_match_type=match["match_type"],
        )  # fmt: skip
    return entry


def duel_status_fits(player_id, flags):
    """The search's status filter (0x200 hosting Single, 0x400 hosting Match, 0x800 hosting, 0x1000 duelling)."""
    found = host_of(player_id)
    kind = found[1]["settings"].get("match_type", SINGLE_MODE) if found else None
    return bool(
        (flags & 0x1000 and in_match(player_id) is not None)
        or (flags & 0x800 and found)
        or (flags & 0x200 and found and kind != MATCH_MODE)
        or (flags & 0x400 and found and kind != SINGLE_MODE)
    )


def host_challenge(session, fields):
    """0x17B6 from a challenger: (reply id, reply fields)."""
    me = session.player()
    duel_id = as_int(fields.get("duel_id"))
    host = HOSTS.get(duel_id)
    if me is None or host is None or host["player_id"] == me["player_id"]:
        return 0x17B8, {"error_code": NO_DUEL}
    party = host["settings"].get("party")
    host_id = host["player_id"]
    if party == FRIENDS_ONLY and me["player_id"] not in session.friend_set(host_id):
        return 0x17B8, {"error_code": REFUSED}
    if party == TEAM_ONLY:
        team = STATE.player_teams.get(host_id)
        if team is None or STATE.player_teams.get(me["player_id"]) != team:
            return 0x17B8, {"error_code": REFUSED}
    if host["password"] != str(fields.get("password") or ""):
        return 0x17B8, {"error_code": WRONG_PASSWORD}
    if host["offer"] not in (None, me["player_id"]):
        return 0x17B8, {"error_code": BUSY}
    host["offer"] = me["player_id"]
    record = dict(make_player_record(me, session.country), name="playerInfo")
    STATE.online_push(
        host_id, 0x17B6, {"duel_id": duel_id}, [MessageRecord(fields=record)]
    )
    return 0x17B7, {}


def host_answer(session, fields):
    """0x17CA from the host: tells the challenger and, on accept, starts the match. Always answers 0x17CB."""
    duel_id = as_int(fields.get("duel_id"))
    host = HOSTS.get(duel_id)
    if (
        host is None
        or host["player_id"] != session.selected_player
        or host["offer"] is None
    ):
        return
    challenger = host["offer"]
    host["offer"] = None
    accepted = as_int(fields.get("answer")) == ACCEPT
    STATE.online_push(
        challenger, 0x17CA, {"duel_id": duel_id, "answer": ACCEPT if accepted else 1}
    )
    if not accepted:
        return
    del HOSTS[duel_id]
    settings = host["settings"]
    rule = {
        k: settings[k]
        for k in ("lp_start", "regulation_id", "surrender")
        if k in settings
    }
    match = {
        "duel_id": duel_id, "players": [host["player_id"], challenger], "match_type": settings.get("match_type", SINGLE_MODE),
        "decks": {}, "native": None, "made": time.time(), "rule": rule, "watchable": settings.get("watch", 1) == 1,
    }  # fmt: skip
    PVP_MATCHES[duel_id] = match
    for pid in (challenger, host["player_id"]):
        asyncio.create_task(_delayed_match_push(match, pid))


# --- Operations (the control port and `--admin`) ------------------------------


def admin_find_player(reference):
    """A player by id or by name (ignoring case), or None."""
    text = str(reference).strip()
    if text.isdigit():
        player = STATE.player(int(text))
        if player is not None:
            return player
    lowered = text.lower()
    for account in STATE.accounts.values():
        for player in account.players:
            if str(player.get("pname", "")).lower() == lowered:
                return player
    return None


def _target(args, usage):
    if not args:
        raise ValueError(f"usage: {usage}")
    player = admin_find_player(args[0])
    if player is None:
        raise ValueError(f"no player {args[0]!r} (give the player id or the name)")
    return player


def _whole(text, what):
    try:
        return int(text)
    except (TypeError, ValueError):
        raise ValueError(f"{what} must be a whole number, not {text!r}")


def _admin_ping(args):
    return "pong"


def _admin_players(args):
    rows = []
    for player_id, session in sorted(
        STATE.online.items(), key=lambda item: str(item[0])
    ):
        player = STATE.player(player_id)
        name = player["pname"] if player else "?"
        rows.append(
            f"{player_id}\t{name}" + ("\t(muted)" if mute_of(player_id) else "")
        )
    return "\n".join(rows) if rows else "nobody is online"


def _admin_codes(args):
    if not STATE.bp_codes:
        return "no BOOSTERPASS codes"
    rows = []
    for key, entry in STATE.bp_codes.items():
        limit = (
            "any number of players"
            if entry["uses"] is None
            else f"{entry['uses']} players"
        )
        rows.append(
            f"{key}\t{entry['bp']} BP\tused by {len(entry['used_by'])} of {limit}"
        )
    return "\n".join(rows)


def _admin_new_code(args):
    if not args:
        raise ValueError("usage: new-code BP [PLAYERS]")
    bp = _whole(args[0], "BP")
    uses = _whole(args[1], "PLAYERS") if len(args) > 1 else None
    code = new_bp_code()
    add_bp_code(code, bp, uses)
    return f"{code}\t{bp} BP"


def _admin_add_code(args):
    if len(args) < 2:
        raise ValueError("usage: add-code CODE BP [PLAYERS]")
    bp = _whole(args[1], "BP")
    uses = _whole(args[2], "PLAYERS") if len(args) > 2 else None
    entry = add_bp_code(args[0], bp, uses)
    return f"{entry['code']}\t{bp} BP"


def _admin_remove_code(args):
    if not args:
        raise ValueError("usage: remove-code CODE")
    remove_bp_code(args[0])
    return f"removed {bp_code_key(args[0])}"


def _admin_give_bp(args):
    if not args:
        raise ValueError("usage: give-bp AMOUNT [USER_ID]")
    amount = _whole(args[0], "AMOUNT")
    user_id = _whole(args[1], "USER_ID") if len(args) > 1 else USER_ID
    account = STATE.get_account(
        user_id
    )  # as --grant-bp always did: the account is made when it is the first use
    before = account.duel_points
    account.duel_points = min(BP_LIMIT, max(0, int(before) + amount))
    try:
        STATE.save()
    except Exception as exc:
        account.duel_points = before
        raise ValueError(f"the change was not saved: {exc}")
    if amount > 0:
        # The balance is saved; the D-Mail that tells the players is a courtesy, so a failed save of it is only logged.
        for player in account.players:
            send_host_mail(
                player["player_id"],
                "BP gift",
                f"The host gave you {amount} BP: {account.duel_points} BP now.",
            )
        try:
            STATE.save()
        except Exception:
            log.exception("[Admin] Could not save the D-Mail about the BP gift")
    return f"gave {amount} BP to account {user_id}: {account.duel_points} BP now"


def _admin_mute(args):
    player = _target(args, "mute PLAYER [MINUTES] [REASON...]")
    rest = args[1:]
    minutes = None
    if rest and rest[0].isdigit():
        minutes = int(rest[0])
        rest = rest[1:]
    reason = " ".join(rest).strip()[:100]
    until = int(time.time()) + minutes * 60 if minutes else None
    player_id = player["player_id"]
    before = STATE.mutes.get(player_id)
    STATE.mutes[player_id] = {"until": until, "reason": reason}
    try:
        STATE.save()
    except Exception as exc:
        if before is None:
            STATE.mutes.pop(player_id, None)
        else:
            STATE.mutes[player_id] = before
        raise ValueError(f"the change was not saved: {exc}")
    STATE.online_push(
        player_id, 0x2455, items=[chat_note(mute_notice(STATE.mutes[player_id]))]
    )
    return f"muted {player['pname']} " + (
        f"for {minutes} minutes" if minutes else "until unmuted"
    )


def _admin_unmute(args):
    player = _target(args, "unmute PLAYER")
    player_id = player["player_id"]
    mute = STATE.mutes.pop(player_id, None)
    if mute is None:
        raise ValueError(f"{player['pname']} is not muted")
    try:
        STATE.save()
    except Exception as exc:
        STATE.mutes[player_id] = mute
        raise ValueError(f"the change was not saved: {exc}")
    STATE.online_push(player_id, 0x2455, items=[chat_note("You are no longer muted.")])
    return f"unmuted {player['pname']}"


def _admin_mutes(args):
    rows = []
    for player_id in list(STATE.mutes):
        mute = mute_of(player_id)
        player = STATE.player(player_id)
        if mute is not None:
            rows.append(
                f"{player_id}\t{player['pname'] if player else '?'}\t{mute_notice(mute)}"
            )
    return "\n".join(rows) if rows else "nobody is muted"


def _admin_kick(args):
    player = _target(args, "kick PLAYER")
    session = STATE.online.get(player["player_id"])
    if session is None:
        raise ValueError(f"{player['pname']} is not online")
    # The client shows its own disconnect dialog; the session cleans up as for any dropped connection.
    session.writer.close()
    return f"kicked {player['pname']}"


def _admin_say(args):
    if not args:
        raise ValueError("usage: say TEXT...")
    line = chat_note(" ".join(args), "Host")
    online = list(STATE.online)
    for player_id in online:
        STATE.online_push(player_id, 0x2455, items=[dict(line)])
    return f"said it to {len(online)} players"


def _admin_news(args):
    if len(args) < 2:
        raise ValueError(
            "usage: news TITLE BODY...  (quote the title if it has spaces)"
        )
    # Keep the built-in login message at index 0; GUI/admin news is always second.
    custom = [(args[0][:64], " ".join(args[1:])[:512])]
    previous = list(WELCOME_NEWS)
    previous_saved = STATE.news
    WELCOME_NEWS[:] = [("Announcement", LOGIN_SERVER_MESSAGE), *custom]
    STATE.news = custom
    try:
        STATE.save()
    except Exception as exc:
        WELCOME_NEWS[:] = previous
        STATE.news = previous_saved
        raise ValueError(f"the change was not saved: {exc}")
    push_information()
    return (
        f"the custom message is now shown after the fixed login message: {custom[0][0]}"
    )


def _admin_news_clear(args):
    previous = list(WELCOME_NEWS)
    previous_saved = STATE.news
    WELCOME_NEWS[:] = [("Announcement", LOGIN_SERVER_MESSAGE)]
    STATE.news = []
    try:
        STATE.save()
    except Exception as exc:
        WELCOME_NEWS[:] = previous
        STATE.news = previous_saved
        raise ValueError(f"the change was not saved: {exc}")
    push_information()
    return "the custom message is cleared; the fixed login message remains"


def _admin_maintenance(args):
    if not args:
        raise ValueError("usage: maintenance MINUTES [MESSAGE...]")
    minutes = _whole(args[0], "MINUTES")
    if minutes < 1:
        raise ValueError("MINUTES is at least 1")
    MAINTENANCE["at"] = time.time() + minutes * 60
    MAINTENANCE["message"] = " ".join(args[1:])[:200]
    push_information()
    return f"maintenance is announced in {minutes} minutes (the game counts down; the server stays up)"


def _admin_maintenance_off(args):
    if maintenance_in() is None:
        raise ValueError("no maintenance is planned")
    MAINTENANCE["at"] = None
    push_maintenance_cancel()
    for player_id in list(STATE.online):
        STATE.online_push(
            player_id, 0x2455, items=[chat_note(MAINTENANCE_CANCELLED, "Host")]
        )
    return "maintenance is called off"


def _admin_backup(args):
    if not BACKUPS_ENABLED:
        raise ValueError(
            "backups are turned off: set backups_enabled to true in the launcher configuration and restart the server"
        )
    target = make_backup("manual")
    if target is None:
        raise ValueError("nothing was backed up (see the server log)")
    return target.name


def _admin_backups(args):
    names = [path.name for path in list_backups()]
    return "\n".join(names) if names else "no backups"


def _admin_restore_backup(args):
    if not args:
        raise ValueError("usage: restore-backup NAME  (see: backups)")
    if data_lock_busy():
        raise ValueError(
            "stop the server first: it would overwrite the restored file at its next save"
        )
    source = BACKUP_DIR / Path(args[0]).name
    if not source.is_file():
        raise ValueError(f"no backup {Path(args[0]).name}")
    if not ServerStore.read_or_keep(source, "backup"):
        raise ValueError("that backup cannot be read")
    # Read it first: the safety copy below may prune the oldest backup, which could be this very file.
    data = source.read_bytes()
    if STATE_FILE.is_file() and make_backup("before-restore", force=True) is None:
        raise ValueError(
            "could not make a safety copy of the current state (see the server log): nothing was restored"
        )
    tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, STATE_FILE)
    return f"restored {source.name}; start the server again"


# ===========================================================================
# Audit log, live settings, titles, deck recipes and the leaderboard
#
# `audit`, `settings`/`set`/`reset`, `title` and `grant-title`,
# `recipes`, and the leaderboard page. What differs here: this server has one shared account, so recipes are paid
# from that account's BP and titles are owned per player through the player's pbin bits.
# ===========================================================================

import html as _html

# --- Admin audit log --------------------------------------------------------
# Every operation that changes state is appended to data/ygo3_audit.jsonl with its timestamp, arguments and reply.
# Once the file reaches AUDIT_MAX_BYTES, it is rotated to ygo3_audit.jsonl.1 to keep its size bounded.

AUDIT_FILE = DATA_DIR / "ygo3_audit.jsonl"
AUDIT_MAX_BYTES = 4 * 1024 * 1024
AUDIT_ARG_MAX = 200
AUDIT_SHOW_MAX = 200
AUDIT_READ_ONLY_OPS = {
    "ping", "players", "codes", "mutes", "backups", "banlists", "reports", "decks",
    "events", "championships", "audit", "settings", "titles", "replays", "duel-logs", "inspect-dlog", "records", "dlog-folder",
}  # fmt: skip


def audit_record(op, args, ok, message, source="control port"):
    """Appends one line to the audit log. A failure to write is logged and never stops the operation."""
    if op in AUDIT_READ_ONLY_OPS:
        return
    entry = {
        "time": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "op": op,
        "args": [str(arg)[:AUDIT_ARG_MAX] for arg in list(args)[:12]],
        "ok": bool(ok),
        "result": str(message)[:300],
        "source": source,
    }
    try:
        AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True)
        if AUDIT_FILE.exists() and AUDIT_FILE.stat().st_size > AUDIT_MAX_BYTES:
            AUDIT_FILE.replace(AUDIT_FILE.with_name(AUDIT_FILE.name + ".1"))
        with AUDIT_FILE.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        log.warning("[Audit] Could not write the audit log: %s", exc)


def audit_entries():
    """Every readable audit entry, oldest first (the turned-over file, then the current one)."""
    entries = []
    for path in (AUDIT_FILE.with_name(AUDIT_FILE.name + ".1"), AUDIT_FILE):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict):
                entries.append(entry)
    return entries


def _admin_audit(args):
    count, wanted = 20, None
    for arg in args:
        if arg.isdigit():
            count = max(1, min(AUDIT_SHOW_MAX, int(arg)))
        else:
            wanted = arg.lower()
    entries = audit_entries()
    if wanted:
        entries = [e for e in entries if str(e.get("op", "")).lower() == wanted]
    entries = entries[-count:]
    if not entries:
        return "the audit log has no matching entries"
    lines = []
    for e in entries:
        arguments = " ".join(map(str, e.get("args", [])))
        status = "ok" if e.get("ok") else "REFUSED"
        lines.append(
            f"{e.get('time', '?')} UTC  {e.get('op', '?')} {arguments}".rstrip()
            + f"  [{status}, {e.get('source', '?')}]  {str(e.get('result', ''))[:100]}"
        )
    return "\n".join(lines)


# --- Live settings ----------------------------------------------------------
# Prices and limits that the host can change while the server is running. Each value is read when used,
# so changes take effect on the next relevant game request. Only overrides are stored in data/ygo3_settings.json.

DUEL_LOGS = 1  # 1 keeps a log of every duel the game can replay (see the in-game duel logs below)
DUEL_LOG_INSTALL = 1  # 1 also copies each new duel log into the game's own folder on this computer (setting duel-log-install)
NPC_EXPERIENCE = 1  # 1 counts an NPC duel's experience, which unlocks its higher levels (setting npc-experience)
DLOG_KEEP = 300  # duel logs kept; the oldest go first
RECIPE_COST = 500  # BP for a deck recipe (a guess of the price of a structure deck)
RECIPE_NAME_MAX = 30
LIVE_SETTINGS_FILE = DATA_DIR / "ygo3_settings.json"
LIVE_SETTINGS = {
    # name: (module constant, lowest, highest, what it is)
    "pack-cost": ("PACK_COST", 1, 100000, "BP a booster pack costs"),
    "deck-cost": ("DECK_COST", 1, 1000000, "BP a structure deck costs"),
    "trade-cards": ("EXCHANGE_COST", 1, 100, "of the player's own cards a Trade Card swap takes"),
    "rental-cards": ("RENTAL_CARDS", 1, 10, "cards in the shop's rental"),
    "rental-bp": ("RENTAL_BP", 0, 1000000, "BP the shop's rental costs"),
    "rental-days": ("SHOP_RENTAL_DAYS", 1, 14, "days the shop's rental lasts"),
    "report-limit": ("REPORT_LIMIT", 0, 100, "player reports allowed per player and hour (0 turns them off)"),
    "recipe-cost": ("RECIPE_COST", 0, 1000000, "BP a deck recipe costs (the `recipes` chat command)"),
    "npc-experience": ("NPC_EXPERIENCE", 0, 1, "1 counts experience from NPC duels, which unlocks their higher levels (their wins and losses are always counted)"),
    "duel-log-install": ("DUEL_LOG_INSTALL", 0, 1, "1 copies each new duel log into the game folder on this computer, where Latest Duel Logs lists it"),
    "duel-logs": ("DUEL_LOGS", 0, 1, "1 keeps a log of every duel for the game's own replay, 0 stops keeping them"),
    "duel-log-keep": ("DLOG_KEEP", 10, 5000, "duel logs kept on disk (the oldest go first)"),
}  # fmt: skip
LIVE_DEFAULTS = {name: globals()[spec[0]] for name, spec in LIVE_SETTINGS.items()}


def live_value(name):
    return globals()[LIVE_SETTINGS[name][0]]


def live_apply(name, value):
    constant = LIVE_SETTINGS[name][0]
    globals()[constant] = value


def save_live_settings():
    changed = {
        name: live_value(name)
        for name in LIVE_SETTINGS
        if live_value(name) != LIVE_DEFAULTS[name]
    }
    LIVE_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = LIVE_SETTINGS_FILE.with_name(LIVE_SETTINGS_FILE.name + ".tmp")
    temporary.write_text(json.dumps(changed, indent=2), encoding="utf-8")
    temporary.replace(LIVE_SETTINGS_FILE)


def load_live_settings():
    """Applies the saved settings at start-up; a value that is no longer valid is skipped with a warning."""
    try:
        saved = json.loads(LIVE_SETTINGS_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        log.warning("[Settings] %s could not be read: %s", LIVE_SETTINGS_FILE.name, exc)
        return
    if not isinstance(saved, dict):
        return
    for name, value in saved.items():
        spec = LIVE_SETTINGS.get(name)
        if spec is None or isinstance(value, bool) or not isinstance(value, int):
            log.warning("[Settings] Ignored saved setting %r", name)
        elif not spec[1] <= value <= spec[2]:
            log.warning(
                "[Settings] Ignored %s=%s: outside %d-%d", name, value, spec[1], spec[2]
            )
        else:
            live_apply(name, value)
            log.info("[Settings] %s = %s", name, value)


def _setting_name(text):
    name = text.strip().lower().replace("_", "-")
    if name not in LIVE_SETTINGS:
        raise ValueError(f"no setting {text!r}; try: settings")
    return name


def _admin_settings(args):
    lines = []
    for name, (_, low, high, what) in LIVE_SETTINGS.items():
        value, default = live_value(name), LIVE_DEFAULTS[name]
        note = "" if value == default else f"  (default {default})"
        lines.append(f"{name} = {value}{note}   {what} [{low}-{high}]")
    return "\n".join(lines)


def _admin_set(args):
    if len(args) != 2:
        raise ValueError("usage: set NAME VALUE   (settings lists the names)")
    name = _setting_name(args[0])
    _, low, high, _what = LIVE_SETTINGS[name]
    if not args[1].lstrip("-").isdigit():
        raise ValueError(f"{name} takes a whole number from {low} to {high}")
    value = int(args[1])
    if not low <= value <= high:
        raise ValueError(f"{name} must be from {low} to {high}")
    before = live_value(name)
    live_apply(name, value)
    try:
        save_live_settings()
    except OSError as exc:
        live_apply(name, before)
        raise ValueError(f"the change was not saved: {exc}")
    return f"{name} = {value} (was {before})"


def _admin_reset(args):
    if len(args) != 1:
        raise ValueError("usage: reset NAME|all")
    names = (
        list(LIVE_SETTINGS) if args[0].lower() == "all" else [_setting_name(args[0])]
    )
    before = {name: live_value(name) for name in names}
    for name in names:
        live_apply(name, LIVE_DEFAULTS[name])
    try:
        save_live_settings()
    except OSError as exc:
        for name, value in before.items():
            live_apply(name, value)
        raise ValueError(f"the change was not saved: {exc}")
    return "reset " + ", ".join(f"{n} = {LIVE_DEFAULTS[n]}" for n in names)


# --- Titles -------------------------------------------------------------------
# Item catalogue kind 10 in data/extra/yo3pbininfo.bin contains the titles. Avatar Settings lists the titles
# a player owns, and the player's selected title is stored in the `title` field. Sub-values 1 and 2 are free;
# other titles are tracked in the player's pbin bits and can be granted with `grant-title`.

TITLE_KIND = 10


def game_titles():
    """{title id: (sub, name text id)} of this game; empty until the game data is loaded."""
    return getattr(GAME, "titles", None) or {}


def title_name(title_id):
    entry = game_titles().get(int(title_id or 0))
    if entry is None:
        return ""
    return GAME.texts.get(entry[1], "") or f"Title {title_id}"


def owned_title_ids(player):
    bits = player_pbin(player)
    owned = []
    for title_id, (sub, _name_id) in sorted(game_titles().items()):
        free = sub in (1, 2)
        has_bit = 0 <= title_id < 4096 and bits[title_id >> 3] & (1 << (title_id & 7))
        if free or has_bit:
            owned.append(title_id)
    return owned


def find_title(text, among=None):
    """The title id a text names (an id or part of a name; * stands for any text). ValueError when not exactly one."""
    text = text.strip()
    titles = game_titles()
    pool = list(titles) if among is None else list(among)
    if text.isdigit():
        if int(text) in pool:
            return int(text)
        raise ValueError(f"no title with id {text}")
    exact = [t for t in pool if title_name(t).casefold() == text.casefold()]
    if len(exact) == 1:
        return exact[0]
    found = [t for t in pool if title_name(t) and star_match(title_name(t), text)]
    if len(found) == 1:
        return found[0]
    if not found:
        raise ValueError(f'no title called "{text}"')
    raise ValueError(
        "several titles match: " + ", ".join(f"{t} {title_name(t)}" for t in found[:8])
    )


def chat_title(player, arg):
    if not game_titles():
        return ["This game's data has no titles."]
    arg = arg.strip()
    owned = owned_title_ids(player)
    wearing = int(player.get("title", 0) or 0)
    if not arg:
        head = f"Wearing: {title_name(wearing) or 'none'}. Your titles ({len(owned)}): "
        lines = wrap_lines(head, [f"{t} {title_name(t)}" for t in owned])
        lines.append("title ID or NAME wears one; title clear takes it off.")
        return lines
    if arg.lower() in ("clear", "none", "off", "0"):
        player["title"] = 0
        STATE.save()
        return ["You wear no title now. It shows from your next login."]
    try:
        chosen = find_title(arg, among=owned)
    except ValueError as exc:
        return [str(exc) + " (title lists the ones you own)"]
    player["title"] = chosen
    STATE.save()
    return [f"You wear {title_name(chosen)} now. It shows from your next login."]


def _admin_titles(args):
    ensure_game()
    if args:
        player = _target(args, "titles [PLAYER]")
        owned = owned_title_ids(player)
        wearing = int(player.get("title", 0) or 0)
        head = f"{player['pname']} wears {title_name(wearing) or 'no title'}; owns {len(owned)}:"
        return "\n".join([head] + [f"  {t}\t{title_name(t)}" for t in owned])
    rows = [
        f"{t}\t{title_name(t)}" + ("\t(free)" if sub in (1, 2) else "")
        for t, (sub, _n) in sorted(game_titles().items())
    ]
    return "\n".join(rows) if rows else "this game's data has no titles"


def _admin_grant_title(args):
    ensure_game()
    if len(args) < 2:
        raise ValueError("usage: grant-title PLAYER TITLE_ID|NAME...")
    player = _target(args, "grant-title PLAYER TITLE")
    title_id = find_title(" ".join(args[1:]))
    if title_id in owned_title_ids(player):
        return f"{player['pname']} already owns {title_name(title_id)}"
    owned_items = player.setdefault("pbin_items", [])
    owned_items.append(title_id)
    try:
        STATE.save()
    except Exception as exc:
        owned_items.remove(title_id)
        raise ValueError(f"the change was not saved: {exc}")
    STATE.online_push(
        player["player_id"],
        0x2455,
        items=[
            chat_note(
                f"The host gave you the title {title_name(title_id)}. Pick it in Avatar Settings or with: title {title_id}"
            )
        ],
    )
    return f"gave {title_name(title_id)} to {player['pname']}"


def _admin_revoke_title(args):
    ensure_game()
    if len(args) < 2:
        raise ValueError("usage: revoke-title PLAYER TITLE_ID|NAME...")
    player = _target(args, "revoke-title PLAYER TITLE")
    title_id = find_title(" ".join(args[1:]))
    owned_items = player.get("pbin_items", [])
    if title_id not in owned_items:
        raise ValueError(
            f"{player['pname']} does not own {title_name(title_id)} through a grant (free titles stay)"
        )
    owned_items.remove(title_id)
    if int(player.get("title", 0) or 0) == title_id:
        player["title"] = 0
    STATE.save()
    return f"took {title_name(title_id)} from {player['pname']}"


# --- Deck recipes (`recipes`) -------------------------------------------------
# The NPC decks that Select Deck cannot give a player (every NPC but the nine official decks) are sold for BP with
# the cards they need. A recipe is the deck in the player's list; only the cards the player lacks are added.


def recipe_catalog():
    """[(npc id, name, character, PresetDeck)] of the decks `recipes` sells."""

    def build():
        taken = {npc_id for npc_id, _ in OFFICIAL_DECKS}
        found = []
        for npc_id in range(120, 195):
            if npc_id in taken:
                continue
            deck = GAME.find_npc_deck(npc_id, exact=True)
            if deck is None or not deck.main:
                continue
            who = str(GAME.texts.get(0x5208 + 2 * ((npc_id - 120) // 3), "") or "")
            what = str(GAME.texts.get(NPC_DECK_TITLE + 2 * npc_id, "") or "")
            name = (
                f"{who} - {what}"
                if who and what
                else (who or what or f"NPC deck {npc_id}")
            )
            found.append((npc_id, name[:RECIPE_NAME_MAX], who or "Other", deck))
        return found

    return _cache("recipes", build)


def _recipe_matches(catalog, query):
    found = [c for c in catalog if star_match(c[1], query) or star_match(c[2], query)]
    exact = [c for c in catalog if c[1].casefold() == query.casefold()]
    return exact if len(exact) == 1 else found


def _recipe_missing(player, preset):
    """{row: copies} the deck needs beyond what the player can put in a deck now."""
    needs = Counter(row for row in preset.cards() if row in GAME.cards)
    held = held_counts(player)
    return {
        row: n - held.get(row, 0) for row, n in needs.items() if n > held.get(row, 0)
    }


def chat_recipes(player, arg):
    """`recipes` lists the characters, `recipes NAME` shows what a deck would cost you, `recipes buy NAME` buys it."""
    catalog = recipe_catalog()
    if not catalog:
        return ["This server has no deck recipes to sell."]
    arg = arg.strip()
    words = arg.split(None, 1)
    buying = bool(words) and words[0].lower() == "buy"
    query = words[1].strip() if buying and len(words) > 1 else ("" if buying else arg)
    if not query:
        if buying:
            return ["Say which one: recipes buy NAME."]
        by_who = {}
        for _id, _name, who, _deck in catalog:
            by_who[who] = by_who.get(who, 0) + 1
        return wrap_lines(
            f"Deck recipes, {RECIPE_COST} BP each (recipes NAME shows one, recipes buy NAME buys it): ",
            [f"{who} ({n})" for who, n in by_who.items()],
        )
    found = _recipe_matches(catalog, query)
    if not found:
        return [f'No recipe matches "{query}". recipes lists the characters.']
    if len(found) > 1:
        return wrap_lines(
            f"{len(found)} recipes match, name one: ", [c[1] for c in found[:12]]
        ) + ([f"...and {len(found) - 12} more."] if len(found) > 12 else [])
    npc_id, name, _who, preset = found[0]
    account = account_of(player)
    if account is None:
        return ["Your account was not found."]
    decks = player.setdefault("decks", [])
    bought = player.setdefault("recipes", [])
    have_deck = any(d.deck_name == name for d in decks)
    if npc_id in bought and have_deck:
        return [f'You already have "{name}" in your deck list.']
    free_again = (
        npc_id in bought
    )  # bought before and the deck was deleted since: no second charge
    cost = 0 if free_again else RECIPE_COST
    missing = _recipe_missing(player, preset)
    if not buying:
        return [
            f'"{name}": {len(preset.main)} main, {len(preset.extra)} extra, {len(preset.side)} side. '
            f"It would add {sum(missing.values())} cards you lack for {cost} BP (you have {account.duel_points}). "
            f"recipes buy {name} buys it."
        ]
    if len(decks) >= MAX_DECKS:
        return [
            f"Your deck list is full ({MAX_DECKS}). Delete a deck in Edit Deck first."
        ]
    if account.duel_points < cost:
        return [f'"{name}" costs {cost} BP and you have {account.duel_points}.']
    snapshot = (
        account.duel_points,
        dict(player.get("cards", {})),
        list(decks),
        list(bought),
    )
    account.duel_points -= cost
    player_cards = player.setdefault("cards", {})
    for row, count in missing.items():
        player_cards[row] = player_cards.get(row, 0) + count
    deck_id = max([1000, *(d.deck_id for d in decks)]) + 1
    decks.append(preset_as_deck(preset, deck_id, name))
    if npc_id not in bought:
        bought.append(npc_id)
    try:
        STATE.save()
    except Exception:
        log.exception("[Recipes] Could not save the purchase of %s", name)
        account.duel_points = snapshot[0]
        player["cards"] = snapshot[1]
        decks[:] = snapshot[2]
        bought[:] = snapshot[3]
        return ["The purchase could not be saved. Nothing was taken."]
    session = STATE.online.get(player["player_id"])
    if session is not None and not session.closed and missing:
        try:
            asyncio.get_running_loop().create_task(session.send_collection())
        except RuntimeError:
            pass
    paid = f"{cost} BP" if cost else "nothing"
    return [
        f'You got "{name}" for {paid}: {sum(missing.values())} cards added, the deck is in your deck list. '
        f"{account.duel_points} BP left."
    ]


# --- Leaderboard ----------------------------------------------------------------
# Results are ordered by wins, then win rate, then fewest losses; tied records share a rank. The JSON endpoint is
# /api/features/leaderboard, with a plain page at /web/leaderboard (?country=GB filters by country).


def leaderboard_rows(limit=100, country=None):
    rows = []
    for account in STATE.accounts.values():
        for player in account.players:
            wins = max(0, int(player.get("n_win", 0) or 0))
            losses = max(0, int(player.get("n_lose", 0) or 0))
            draws = max(0, int(player.get("n_draw", 0) or 0))
            played = wins + losses + draws
            flag = str(player.get("flag") or player.get("country") or "")
            if played == 0 or (country and flag.upper() != country.upper()):
                continue
            rows.append(
                {
                    "name": str(player.get("pname", "?")),
                    "title": title_name(player.get("title", 0)),
                    "country": flag,
                    "wins": wins,
                    "losses": losses,
                    "draws": draws,
                    "win_rate": round(wins / played, 4),
                }
            )
    rows.sort(
        key=lambda r: (-r["wins"], -r["win_rate"], r["losses"], r["name"].lower())
    )
    rank, previous = 0, None
    for position, row in enumerate(rows, 1):
        key = (row["wins"], row["win_rate"], row["losses"])
        if key != previous:
            rank, previous = position, key
        row["rank"] = rank
    return rows[: max(1, min(1000, int(limit)))]


def leaderboard_page(country=None):
    rows = leaderboard_rows(100, country)
    body = (
        "".join(
            f"<tr><td>{r['rank']}</td><td>{_html.escape(r['name'])}</td><td>{_html.escape(r['title'])}</td>"
            f"<td>{_html.escape(r['country'])}</td><td>{r['wins']}</td><td>{r['losses']}</td><td>{r['draws']}</td>"
            f"<td>{r['win_rate'] * 100:.1f}%</td></tr>"
            for r in rows
        )
        or '<tr><td colspan="8">No duels have been played yet.</td></tr>'
    )
    heading = "Leaderboard" + (f" ({_html.escape(country.upper())})" if country else "")
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8"><title>'
        + heading
        + "</title>"
        "<style>body{font-family:sans-serif;margin:2em;background:#10131a;color:#e6e9ef}"
        "table{border-collapse:collapse}th,td{padding:.35em .9em;border-bottom:1px solid #2a3040;text-align:left}"
        "th{color:#8ea0c0}</style></head><body><h1>"
        + heading
        + "</h1><table><tr><th>#</th><th>Player</th>"
        "<th>Title</th><th>Flag</th><th>Wins</th><th>Losses</th><th>Draws</th><th>Win rate</th></tr>"
        + body
        + "</table></body></html>"
    ).encode("utf-8")


# --- Duel replays ---------------------------------------------------------------
# The server records engine events for each duel in STATE.duel_records (up to 500 duels, with 3,000 events each).
# replay_steps() turns those events into a narrated sequence of draws, summons, chains, attacks and damage,
# including both players' Life Points after each step. /web/replay/ID provides play, pause, step and speed controls;
# the `replays` and `replay ID` chat commands find replays, while the `replays` and `export-replay` operations
# list and export them. Card names are looked up in cards.cdb by passcode.

REPLAY_START_LP = 8000
REPLAY_EVENT_CAP = (
    3000  # the recording stops here (see _pump), so a very long duel is cut short
)
REPLAY_PHASES = {
    0x01: "Draw Phase", 0x02: "Standby Phase", 0x04: "Main Phase 1", 0x08: "Battle Phase",
    0x10: "Battle Step", 0x20: "Damage Step", 0x40: "Damage Calculation", 0x80: "Battle Phase",
    0x100: "Main Phase 2", 0x200: "End Phase",
}  # fmt: skip
REPLAY_LOCATIONS = {
    LOC_DECK: "the Deck", LOC_HAND: "the hand", LOC_MZONE: "the Monster Zone", LOC_SZONE: "the Spell/Trap Zone",
    LOC_GRAVE: "the Graveyard", LOC_REMOVED: "the banished zone", LOC_EXTRA: "the Extra Deck",
}  # fmt: skip
REPLAY_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_REPLAY_NAMES = {}


def replay_card_name(code):
    """A card's name from its passcode (cards.cdb); 'a card' for the unknown 0 of a face-down card."""
    code = int(code or 0)
    if not code:
        return "a card"
    if code not in _REPLAY_NAMES:
        name = ""
        database = getattr(DUEL_ENGINE, "database", None)
        if database is not None:
            try:
                with database.lock:
                    row = database.connection.execute(
                        "SELECT name FROM texts WHERE id = ?", (code,)
                    ).fetchone()
                name = str(row[0] or "") if row else ""
            except Exception:
                name = ""
        _REPLAY_NAMES[code] = name or f"card #{code}"
    return _REPLAY_NAMES[code]


def _replay_msg(*names):
    return {MSG[name] for name in names if name in MSG}


def replay_steps(record):
    """Narrates a duel record: {players, start_lp, turns, truncated, steps: [{t, k, turn, lp0, lp1}]}.

    Which engine side is player 1 is not stored, so the WIN event (when the duel has one) settles it against
    the record's winner; without one the first side is player 1."""
    events = [e for e in (record.get("events") or []) if isinstance(e, dict)]
    names = [
        _resolve_replay_player_name(record, 1) or "Player 1",
        _resolve_replay_player_name(record, 2) or "Player 2",
    ]
    win = next((e for e in events if e.get("type") in _replay_msg("WIN")), None)
    winner = record.get("winner_id")
    if win is not None and win.get("player") in (0, 1) and winner is not None:
        wanted = (
            0
            if winner == record.get("player_1_id")
            else 1 if winner == record.get("player_2_id") else None
        )
        if wanted is not None and win["player"] != wanted:
            names.reverse()
    lp = [REPLAY_START_LP, REPLAY_START_LP]
    turn = 0
    board = {}
    steps = []

    def side(index):
        return names[index] if index in (0, 1) else "Someone"

    def at(place):
        if not isinstance(place, dict):
            return 0
        return board.get(
            (place.get("controller"), place.get("location"), place.get("sequence")), 0
        )

    def add(kind, text):
        steps.append({"t": text, "k": kind, "turn": turn, "lp0": lp[0], "lp1": lp[1]})

    def lose(index, amount):
        if index in (0, 1):
            lp[index] = max(0, lp[index] - int(amount))

    T = {name: MSG.get(name) for name in (
        "NEW_TURN", "NEW_PHASE", "DRAW", "MOVE", "SUMMONING", "SPSUMMONING", "FLIPSUMMONING", "SET", "CHAINING",
        "ATTACK", "BATTLE", "DAMAGE", "RECOVER", "PAY_LPCOST", "LPUPDATE", "WIN", "POS_CHANGE",
    )}  # fmt: skip
    for event in events:
        kind = event.get("type")
        if kind == T["NEW_TURN"]:
            turn += 1
            add("turn", f"Turn {turn}: {side(event.get('player'))}")
        elif kind == T["NEW_PHASE"]:
            phase = REPLAY_PHASES.get(event.get("phase"))
            if phase:
                add("phase", phase)
        elif kind == T["DRAW"]:
            cards = [
                replay_card_name(c.get("code"))
                for c in event.get("drawn") or []
                if isinstance(c, dict)
            ]
            if cards:
                add("draw", f"{side(event.get('player'))} draws {', '.join(cards)}")
        elif kind in (T["SUMMONING"], T["SPSUMMONING"], T["FLIPSUMMONING"], T["SET"]):
            code = int(event.get("code") or 0)
            board[
                (event.get("controller"), event.get("location"), event.get("sequence"))
            ] = code
            who = side(event.get("controller"))
            if kind == T["SET"]:
                add(
                    "summon",
                    f"{who} sets {replay_card_name(code) if code else 'a card'}",
                )
            elif kind == T["FLIPSUMMONING"]:
                add("summon", f"{who} Flip Summons {replay_card_name(code)}")
            elif kind == T["SPSUMMONING"]:
                add("summon", f"{who} Special Summons {replay_card_name(code)}")
            else:
                add("summon", f"{who} Summons {replay_card_name(code)}")
        elif kind == T["MOVE"]:
            code = int(event.get("card") or 0)
            origin, target = event.get("from") or {}, event.get("to") or {}
            if origin.get("location") in (LOC_MZONE, LOC_SZONE):
                board.pop(
                    (
                        origin.get("controller"),
                        origin.get("location"),
                        origin.get("sequence"),
                    ),
                    None,
                )
            if target.get("location") in (LOC_MZONE, LOC_SZONE):
                board[
                    (
                        target.get("controller"),
                        target.get("location"),
                        target.get("sequence"),
                    )
                ] = code
                continue  # a summon, set or activation says it already
            where, came = target.get("location"), origin.get("location")
            if not code or where == came or where not in REPLAY_LOCATIONS:
                continue
            if where == LOC_HAND and came == LOC_DECK:
                add(
                    "move",
                    f"{side(target.get('controller'))} adds {replay_card_name(code)} to the hand",
                )
            elif where in (LOC_GRAVE, LOC_REMOVED, LOC_DECK, LOC_EXTRA, LOC_HAND):
                add(
                    "move",
                    f"{replay_card_name(code)} goes to {REPLAY_LOCATIONS[where]}",
                )
        elif kind == T["CHAINING"]:
            add(
                "chain",
                f"Chain {event.get('chain_size', 1)}: {side(event.get('controller'))} activates "
                f"{replay_card_name(event.get('code'))}",
            )
        elif kind == T["ATTACK"]:
            attacker = (
                replay_card_name(at(event.get("card")))
                if at(event.get("card"))
                else "A monster"
            )
            target = event.get("target")
            aim = (
                "directly"
                if not target
                else f"{replay_card_name(at(target)) if at(target) else 'a monster'}"
            )
            add("attack", f"{attacker} attacks {aim}")
        elif kind == T["BATTLE"]:
            first, second = event.get("card") or {}, event.get("target") or {}
            text = (
                f"Battle: {replay_card_name(at(first)) if at(first) else 'attacker'} ({first.get('attack', '?')}) vs "
                f"{replay_card_name(at(second)) if at(second) else 'defender'} ({second.get('attack', '?')})"
            )
            gone = [
                n
                for n, d in (("attacker", first), ("defender", second))
                if d.get("destroyed")
            ]
            add("battle", text + (f" - {' and '.join(gone)} destroyed" if gone else ""))
        elif kind == T["DAMAGE"]:
            lose(event.get("player"), event.get("amount", 0))
            add(
                "lp",
                f"{side(event.get('player'))} takes {event.get('amount', 0)} damage",
            )
        elif kind == T["PAY_LPCOST"]:
            lose(event.get("player"), event.get("amount", 0))
            add("lp", f"{side(event.get('player'))} pays {event.get('amount', 0)} LP")
        elif kind == T["RECOVER"]:
            if event.get("player") in (0, 1):
                lp[event["player"]] += int(event.get("amount", 0))
            add("lp", f"{side(event.get('player'))} gains {event.get('amount', 0)} LP")
        elif kind == T["LPUPDATE"]:
            if event.get("player") in (0, 1):
                lp[event["player"]] = int(event.get("lp", 0))
        elif kind == T["WIN"]:
            add(
                "win",
                (
                    "The duel ends in a draw"
                    if event.get("player") not in (0, 1)
                    else f"{side(event['player'])} wins"
                ),
            )
    if not steps:
        add("phase", "This recording has no events")
    return {
        "players": names,
        "start_lp": REPLAY_START_LP,
        "turns": turn,
        "truncated": len(events) >= REPLAY_EVENT_CAP,
        "steps": steps,
    }


def find_replay(record_id):
    return next(
        (r for r in list(STATE.duel_records) if str(r.get("id")) == str(record_id)),
        None,
    )


def replay_outcome_for(record, player_id):
    """'Win', 'Loss' or 'Draw' as the player saw it, '' when the player was not in the duel."""
    if player_id not in (record.get("player_1_id"), record.get("player_2_id")):
        return ""
    winner = record.get("winner_id")
    return "Draw" if winner is None else ("Win" if winner == player_id else "Loss")


def replay_summary(record):
    return (
        f"{record.get('id')}  {str(record.get('date', ''))[:16]}  "
        f"{_resolve_replay_player_name(record, 1)} vs {_resolve_replay_player_name(record, 2)}  "
        f"{record.get('result', '')}"
    )


def chat_replays(player, arg):
    """`replays` lists your last duels, `replay ID` gives one's summary and where to watch it."""
    mine = [
        r for r in reversed(STATE.duel_records)
        if player["player_id"] in (r.get("player_1_id"), r.get("player_2_id"))
    ]  # fmt: skip
    arg = arg.strip()
    if arg:
        record = find_replay(arg)
        if record is None:
            return [f'No recording "{arg}". replays lists your duels.']
        steps = replay_steps(record)
        outcome = replay_outcome_for(record, player["player_id"])
        return [
            f"Duel {record.get('id')}: {record.get('player_1_name')} vs {record.get('player_2_name')}"
            f"{' (' + outcome + ')' if outcome else ''}, {steps['turns']} turns, {len(steps['steps'])} steps.",
            (
                "Watch it in the game: Duel Log > Server Duel Logs (or Latest Duel Logs after a duel between players) > Play."
                if any(
                    r["duel_id"] == _dlog_duel_number(record.get("id"))
                    for r in dlog_index()
                )
                else "The game has no log of it; a browser can play it at /web/replay/"
                + str(record.get("id"))
                + "."
            ),
        ]
    if not mine:
        return ["You have no recorded duels yet."]
    lines = []
    for record in mine[:6]:
        other = 2 if record.get("player_1_id") == player["player_id"] else 1
        lines.append(
            f"{record.get('id')}: {replay_outcome_for(record, player['player_id']) or '?'} vs "
            f"{_resolve_replay_player_name(record, other)} ({str(record.get('date', ''))[:10]})"
        )
    lines.append("replay ID gives the link to watch one.")
    return lines


def _admin_replays(args):
    count = int(args[0]) if args and args[0].isdigit() else 20
    records = list(STATE.duel_records)[-max(1, min(500, count)) :]
    if not records:
        return "no duels have been recorded"
    return "\n".join(replay_summary(r) for r in reversed(records))


def _admin_export_replay(args):
    if not args:
        raise ValueError(
            "usage: export-replay ID   (writes data/replays/replay-ID.json and .txt)"
        )
    record_id = args[0]
    if not REPLAY_ID_PATTERN.match(record_id):
        raise ValueError("a recording id is letters, digits, - and _")
    record = find_replay(record_id)
    if record is None:
        raise ValueError(f"no recording {record_id}; try: replays")
    ensure_game()
    steps = replay_steps(record)
    folder = DATA_DIR / "replays"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"replay-{record_id}.json").write_text(
        json.dumps({"record": record, "replay": steps}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    text = [replay_summary(record), ""]
    for step in steps["steps"]:
        text.append(f"[{step['lp0']:>5} | {step['lp1']:>5}]  {step['t']}")
    (folder / f"replay-{record_id}.txt").write_text(
        "\n".join(text) + "\n", encoding="utf-8"
    )
    return f"saved {folder / f'replay-{record_id}.json'} and .txt ({len(steps['steps'])} steps)"


REPLAY_PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title><style>
:root{--bg:#10131a;--fg:#e6e9ef;--mut:#8ea0c0;--line:#2a3040;--card:#171c27;--a:#5b9cff;--b:#ff7b72;--hi:#243049}
@media (prefers-color-scheme:light){:root{--bg:#f6f7fa;--fg:#1b2030;--mut:#5a6783;--line:#d5d9e3;--card:#fff;--a:#1f6feb;--b:#d1242f;--hi:#dce8ff}}
body{font-family:system-ui,sans-serif;margin:0;background:var(--bg);color:var(--fg)}main{max-width:880px;margin:0 auto;padding:1em}
h1{font-size:1.25em;margin:.2em 0}a{color:var(--a)}.sub{color:var(--mut);font-size:.9em}
.lp{display:grid;grid-template-columns:1fr 1fr;gap:1em;margin:1em 0}.side{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:.6em .8em}
.side b{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.bar{height:10px;background:var(--line);border-radius:5px;margin:.4em 0;overflow:hidden}
.bar i{display:block;height:100%;transition:width .3s}.n{font-size:1.5em;font-variant-numeric:tabular-nums}
.ctl{display:flex;flex-wrap:wrap;gap:.5em;align-items:center;margin:.6em 0}button,select{font:inherit;padding:.35em .8em;border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--fg);cursor:pointer}
input[type=range]{flex:1;min-width:140px}#log{list-style:none;margin:.6em 0;padding:0;max-height:55vh;overflow:auto;border:1px solid var(--line);border-radius:8px;background:var(--card)}
#log li{padding:.3em .8em;border-bottom:1px solid var(--line);cursor:pointer;opacity:.4}#log li.past{opacity:1}#log li.now{background:var(--hi);opacity:1;font-weight:600}
#log li.turn{color:var(--a);font-weight:600}#log li.win{color:var(--b);font-weight:700}#log li.phase{color:var(--mut);font-size:.9em}
</style></head><body><main><p class="sub"><a href="/web/replays">&larr; all duels</a></p><h1>__TITLE__</h1><div class="sub" id="meta"></div>
<div class="lp"><div class="side"><b id="n0"></b><div class="bar"><i id="b0" style="background:var(--a)"></i></div><span class="n" id="l0"></span></div>
<div class="side"><b id="n1"></b><div class="bar"><i id="b1" style="background:var(--b)"></i></div><span class="n" id="l1"></span></div></div>
<div class="ctl"><button id="first">|&lt;</button><button id="prev">&lt;</button><button id="play">Play</button><button id="next">&gt;</button><button id="last">&gt;|</button>
<select id="speed"><option value="1600">0.5x</option><option value="800" selected>1x</option><option value="400">2x</option><option value="150">5x</option></select>
<input id="pos" type="range" min="0" value="0"><span id="turn" class="sub"></span></div><ul id="log"></ul></main>
<script type="application/json" id="data">__DATA__</script><script>
const D=JSON.parse(document.getElementById('data').textContent),S=D.steps,$=id=>document.getElementById(id);let i=-1,timer=null;
$('n0').textContent=D.players[0];$('n1').textContent=D.players[1];
$('meta').textContent=D.turns+' turns, '+S.length+' steps'+(D.truncated?' (the recording was cut off at its size limit)':'');
$('pos').max=S.length;const log=$('log');
S.forEach((s,k)=>{const li=document.createElement('li');li.className=s.k;li.textContent=s.t;li.onclick=()=>show(k);log.appendChild(li)});
function show(n){i=Math.max(-1,Math.min(S.length-1,n));const s=i<0?{lp0:D.start_lp,lp1:D.start_lp,turn:0}:S[i];
[0,1].forEach(p=>{const v=s['lp'+p];$('l'+p).textContent=v;$('b'+p).style.width=Math.min(100,v/D.start_lp*100)+'%'});
$('turn').textContent=s.turn?'Turn '+s.turn:'Start';$('pos').value=i+1;
[...log.children].forEach((li,k)=>{li.classList.toggle('now',k===i);li.classList.toggle('past',k<=i)});
if(i>=0)log.children[i].scrollIntoView({block:'nearest'});if(i>=S.length-1)stop()}
function stop(){clearInterval(timer);timer=null;$('play').textContent='Play'}
function play(){if(timer){stop();return}if(i>=S.length-1)show(-1);$('play').textContent='Pause';timer=setInterval(()=>show(i+1),+$('speed').value)}
$('play').onclick=play;$('next').onclick=()=>{stop();show(i+1)};$('prev').onclick=()=>{stop();show(i-1)};
$('first').onclick=()=>{stop();show(-1)};$('last').onclick=()=>{stop();show(S.length-1)};$('pos').oninput=e=>{stop();show(+e.target.value-1)};
$('speed').onchange=()=>{if(timer){stop();play()}};
document.onkeydown=e=>{if(e.key==='ArrowRight')$('next').click();else if(e.key==='ArrowLeft')$('prev').click();else if(e.key===' '){e.preventDefault();play()}};
show(-1);
</script></body></html>"""


def replay_page(record):
    steps = replay_steps(record)
    title = f"{steps['players'][0]} vs {steps['players'][1]}"
    data = json.dumps(steps, ensure_ascii=False).replace("</", "<\\/")
    return (
        REPLAY_PAGE.replace("__TITLE__", _html.escape(title))
        .replace("__DATA__", data)
        .encode("utf-8")
    )


def replay_list_page():
    rows = (
        "".join(
            f"<tr><td><a href=\"/web/replay/{_html.escape(str(r.get('id')))}\">{_html.escape(str(r.get('id')))}</a></td>"
            f"<td>{_html.escape(str(r.get('date', '')))}</td>"
            f"<td>{_html.escape(_resolve_replay_player_name(r, 1))} vs {_html.escape(_resolve_replay_player_name(r, 2))}</td>"
            f"<td>{_html.escape(str(r.get('result', '')))}</td></tr>"
            for r in reversed(list(STATE.duel_records)[-100:])
        )
        or '<tr><td colspan="4">No duels have been recorded yet.</td></tr>'
    )
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8"><title>Duel replays</title>'
        "<style>body{font-family:sans-serif;margin:2em;background:#10131a;color:#e6e9ef}a{color:#5b9cff}"
        "table{border-collapse:collapse}th,td{padding:.35em .9em;border-bottom:1px solid #2a3040;text-align:left}"
        "th{color:#8ea0c0}</style></head><body><h1>Duel replays</h1><table><tr><th>Id</th><th>Date</th><th>Duel</th>"
        "<th>Result</th></tr>" + rows + "</table></body></html>"
    ).encode("utf-8")


# --- In-game duel logs (.dlog) ----------------------------------------------------
# The game can replay its own duels: the result packet (0x2009) contains a `dlogURL`, which the client downloads
# over HTTP into Duel Log > Latest Duel Logs. Selecting Play then runs the duel again on the original field.
# The Server Duel Logs tab lists retained files through 0x19C8 -> 0x19C9. This is also how players watch NPC duels,
# because the stock client does not automatically download a log after an NPC duel.
#
# The file format is little-endian:
#   0   u16 0x09E7, u16 1, u32 360 (header size), duel_id, player_1, player_2, match_type, dlv_1, dlv_2, end_time
#   36  pname_1 (32), pname_2 (32), dlog_comment (256), u32 body length; the body begins at offset 360 and is run-length
#       encoded as (value, count) byte pairs. It contains 20 u32 values (offsets 376, 440, 9096, 17752, duel_id, end_time,
#       match_type, 5 and padding zeros), two 8,656-byte player blocks, then a u32 command count and commands {id, 0, p1..p4}.
# Commands are the messages this server sent to the duel client (janken, card-table updates and engine events).
# They are recorded from the first player's perspective, with the actual row for every card, as in Konami's logs.
# Player prompts (actions, dialogs and card selections) are not recorded, so replay playback never waits for input.

DLOG_MAGIC = 0x09E7
DLOG_HEADER = 360
DLOG_BLOCK = 0x21D0
DLOG_COMMAND_CAP = 12000
DLOG_MIN_COMMANDS = 30  # a duel that never got going has nothing to replay
DLOG_PAGE = 20
DLOG_ALWAYS = frozenset(
    {1500, 1501, 1502, 1503}
)  # the janken and the choice of who goes first
DLOG_NEVER = frozenset({4})  # 4 waits for the player's input
DLOG_DIR = DATA_DIR / "duellogs"
DLOG_NAME = re.compile(r"^\d{10}-\d{1,10}-\d{1,10}\.dlog$")
DLOG_NPC_MARK = "\x01N"  # an NPC side's country
DLOG_MATCH_END = 1505
DLOG_DUEL_END = 2
DLOG_PILE_COUNT = 1023
_dlog_meta_cache = {}


def dlog_pack(body):
    """The client's run-length coding: (value, count) pairs, runs up to 255."""
    out = bytearray()
    at, size = 0, len(body)
    while at < size:
        value = body[at]
        run = 1
        while at + run < size and run < 255 and body[at + run] == value:
            run += 1
        out += bytes((value, run))
        at += run
    return bytes(out)


def dlog_unpack(coded):
    out = bytearray()
    for at in range(0, len(coded) - 1, 2):
        out += bytes((coded[at],)) * coded[at + 1]
    return bytes(out)


def _dlog_text(text, size):
    data = str(text or "").encode("utf-8", "replace")[
        : size - 1
    ]  # keep a NUL: the client reads a C string
    return data + b"\0" * (size - len(data))


def dlog_side_block(side):
    """One player's block: 11 u32s, name, avatar (128), country (4), 32 speech lines and the deck's name."""
    wins, losses, draws = (list(side.get("record", (0, 0, 0))) + [0, 0, 0])[:3]
    head = (
        int(side.get("player_id", 0)), int(side.get("level", 0)), int(side.get("main", 0)), int(side.get("extra", 0)),
        int(side.get("title", 0)), 0, int(side.get("player_type", 0)), int(side.get("protector", 0)),
        int(wins), int(losses), int(draws),
    )  # fmt: skip
    out = struct.pack("<11I", *head)
    out += _dlog_text(side.get("name", ""), 32)
    avatar = bytes(side.get("avatar") or b"")[:128]
    out += avatar + b"\0" * (128 - len(avatar))
    out += (
        str(side.get("country") or "").encode("latin-1", "replace")[:3].ljust(4, b"\0")
    )
    speeches = list(side.get("speeches") or [])
    for index in range(32):
        out += _dlog_text(speeches[index] if index < len(speeches) else "", 256)
    out += b"\0" * 256
    assert len(out) == DLOG_BLOCK, len(out)
    return out


def build_dlog(duel_id, end_time, match_type, sides, commands, comment=""):
    """The bytes of a .dlog: `sides` are the two players (the one who went first first), `commands` tuples of
    (id, p1, p2, p3, p4)."""
    ints = [
        DLOG_HEADER + 16, DLOG_HEADER + 80, DLOG_HEADER + 80 + DLOG_BLOCK, DLOG_HEADER + 80 + 2 * DLOG_BLOCK,
        duel_id, end_time, match_type, 5,
    ] + [0] * 12  # fmt: skip
    body = (
        struct.pack("<20I", *ints)
        + dlog_side_block(sides[0])
        + dlog_side_block(sides[1])
    )
    body += struct.pack("<I", len(commands))
    for command in commands:
        body += struct.pack(
            "<6I", int(command[0]), 0, *[int(p) & 0xFFFFFFFF for p in command[1:5]]
        )
    header = struct.pack(
        "<HHIIIIIIII", DLOG_MAGIC, 1, DLOG_HEADER, duel_id, int(sides[0]["player_id"]), int(sides[1]["player_id"]),
        match_type, int(sides[0].get("level", 0)), int(sides[1].get("level", 0)), end_time,
    )  # fmt: skip
    header += _dlog_text(sides[0].get("name", ""), 32) + _dlog_text(
        sides[1].get("name", ""), 32
    )
    header += _dlog_text(comment, 256) + struct.pack("<I", len(body))
    assert len(header) == DLOG_HEADER, len(header)
    return header + dlog_pack(body)


def _dlog_cstr(data):
    return data.split(b"\0", 1)[0].decode("utf-8", "replace")


def dlog_header(data):
    """The fields the client lists a log by (its header loader reads no more); ValueError for anything else."""
    if len(data) < DLOG_HEADER or struct.unpack_from("<HH", data, 0) != (DLOG_MAGIC, 1):
        raise ValueError("not a duel log")
    keys = (
        "size",
        "duel_id",
        "player_1",
        "player_2",
        "match_type",
        "dlv_1",
        "dlv_2",
        "end_time",
    )
    header = dict(zip(keys, struct.unpack_from("<8I", data, 4)))
    header.update(
        pname_1=_dlog_cstr(data[36:68]),
        pname_2=_dlog_cstr(data[68:100]),
        comment=_dlog_cstr(data[100:356]),
    )
    return header


def dlog_parse(data):
    """A whole log: the header, both sides and every command."""
    header = dlog_header(data)
    body = dlog_unpack(data[DLOG_HEADER:])
    if len(body) != struct.unpack_from("<I", data, 356)[0]:
        raise ValueError("the body's length does not match")
    header["ints"] = list(struct.unpack_from("<20I", body, 0))
    sides = []
    for start in (80, 80 + DLOG_BLOCK):
        block = body[start : start + DLOG_BLOCK]
        keys = (
            "player_id",
            "level",
            "main",
            "extra",
            "title",
            "unknown",
            "player_type",
            "protector",
            "wins",
            "losses",
            "draws",
        )
        side = dict(zip(keys, struct.unpack_from("<11I", block, 0)))
        side.update(name=_dlog_cstr(block[44:76]), country=_dlog_cstr(block[204:208]))
        sides.append(side)
    header["sides"] = sides
    at = 80 + 2 * DLOG_BLOCK
    count = struct.unpack_from("<I", body, at)[0]
    header["commands"] = [
        list(struct.unpack_from("<6I", body, at + 4 + 24 * i)) for i in range(count)
    ]
    return header


def dlog_valid_name(name):
    return bool(DLOG_NAME.match(str(name)))


def dlog_save(name, data):
    DLOG_DIR.mkdir(parents=True, exist_ok=True)
    path = DLOG_DIR / name
    temporary = path.with_name(name + ".tmp")
    temporary.write_bytes(data)
    temporary.replace(path)
    files = sorted(p for p in DLOG_DIR.glob("*.dlog") if dlog_valid_name(p.name))
    for old in files[: max(0, len(files) - max(1, int(DLOG_KEEP)))]:
        try:
            old.unlink()
            _dlog_meta_cache.pop(old.name, None)
        except OSError:
            pass


def dlog_read(name):
    if not dlog_valid_name(name):
        return None
    try:
        return (DLOG_DIR / name).read_bytes()
    except OSError:
        return None


def dlog_index():
    """The kept logs' headers, newest first, one per duel (two players of a duel each have a copy)."""
    rows, seen = [], set()
    for path in sorted(
        (p for p in DLOG_DIR.glob("*.dlog") if dlog_valid_name(p.name)), reverse=True
    ):
        meta = _dlog_meta_cache.get(path.name)
        if meta is None:
            try:
                meta = dlog_header(path.read_bytes()[:DLOG_HEADER])
            except (OSError, ValueError, struct.error):
                continue
            _dlog_meta_cache[path.name] = meta
        key = (meta["duel_id"], meta["end_time"], meta["player_1"], meta["player_2"])
        if key not in seen:
            seen.add(key)
            rows.append({**meta, "filename": path.name})
    return rows


def _connection_host(session):
    """The address the client reached this server on, None when it cannot be told."""
    try:
        host = session.writer.get_extra_info("sockname")[0]
    except Exception:
        return None
    if not host or host in ("0.0.0.0", "::"):
        return None
    return f"[{host}]" if ":" in host else host


def dlog_url(name, host=None):
    base = (
        str(config_value("duel_log_url_base", "") or "").rstrip("/")
        or f"http://{host or FRONT_ADDRESS}:{HTTP_PORT}"
    )
    return f"{base}/duellogs/{name}"


# --- Putting a log where the game lists it --------------------------------------------------
# Latest Duel Logs lists the *.dlog files of  <Documents>\Yu-Gi-Oh! ONLINE 3\players\<player's name>\duellogs\myduels\
# After a duel between players the client downloads the log itself from the dlogURL, but the
# stock client does not after an NPC duel, so the server also puts the file there when the game is on this computer.
# The folder is worked out, not typed: the Documents folder as Windows has it (it may be redirected, e.g. to OneDrive)
# and the player's name as the server has it.

GAME_FOLDER_NAME = "Yu-Gi-Oh! ONLINE 3"
DLOG_INSTALLED_MAX = 100  # the client keeps this many in myduels
_dlog_install_noted = set()


def game_documents_dir():
    """<Documents>\\Yu-Gi-Oh! ONLINE 3: game_documents_dir in the launcher config when given, else where Windows says."""
    configured = str(config_value("game_documents_dir", "") or "").strip()
    if configured:
        return Path(configured)
    if sys.platform == "win32":
        try:
            buffer = ctypes.create_unicode_buffer(260)
            if (
                ctypes.windll.shell32.SHGetFolderPathW(None, 0x8005, None, 0, buffer)
                == 0
            ):  # CSIDL_PERSONAL | CREATE
                return Path(buffer.value) / GAME_FOLDER_NAME
        except Exception:
            pass
    return Path.home() / "Documents" / GAME_FOLDER_NAME


def dlog_player_dir(pname):
    """The player's own folder of the game, or None for a name that cannot be a folder."""
    pname = str(pname or "")
    if (
        not pname
        or pname in (".", "..")
        or any(ch in pname for ch in '<>:"/\\|?*')
        or pname != pname.strip()
    ):
        return None
    return game_documents_dir() / "players" / pname


def dlog_install(name, data, owner_id):
    """Copies a log into the owner's myduels folder; returns its path, or None (and says why once)."""
    player = STATE.player(owner_id) or {}
    base = dlog_player_dir(player.get("pname"))
    where = (
        f"{base}"
        if base
        else f"(player {owner_id}: {player.get('pname')!r} is not usable as a folder name)"
    )
    if base is None or not base.is_dir():
        if where not in _dlog_install_noted:
            _dlog_install_noted.add(where)
            log.info(
                "[DuelLog] Not copied into the game: %s does not exist on this computer (the game is elsewhere, or "
                "its player folder has another name; the admin operation dlog-folder shows what is there)",
                where,
            )
        return None
    folder = base / "duellogs" / "myduels"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / name
    temporary = target.with_name(name + ".tmp")
    temporary.write_bytes(data)
    temporary.replace(target)
    files = list(folder.glob("*.dlog"))
    for old in sorted(p for p in files if dlog_valid_name(p.name))[
        : max(0, len(files) - DLOG_INSTALLED_MAX)
    ]:
        try:
            old.unlink()  # only the server's own files, oldest first, to stay at the client's limit
        except OSError:
            pass
    return target


def dlog_rows(fields, host=None):
    """The items of 0x19C9 for 0x19C8 {pname, offset}: the newest logs, those of a player when a name is asked."""
    wanted = str(fields.get("pname") or "").strip().lower()
    try:
        offset = max(0, int(fields.get("offset") or 0))
    except (TypeError, ValueError):
        offset = 0
    rows = [
        r for r in dlog_index()
        if not wanted or wanted in r["pname_1"].lower() or wanted in r["pname_2"].lower()
    ]  # fmt: skip
    return [
        {
            "end_time": r["end_time"], "match_type": r["match_type"], "dlv_1": r["dlv_1"], "dlv_2": r["dlv_2"],
            "pname_1": r["pname_1"], "pname_2": r["pname_2"], "dlog_comment": r["comment"], "duel_id": r["duel_id"],
            "filename": r["filename"], "dlogURL": dlog_url(r["filename"], host),
        }
        for r in rows[offset : offset + DLOG_PAGE]
    ]  # fmt: skip


def _dlog_duel_number(duel_id):
    try:
        return int(duel_id) & 0xFFFFFFFF
    except (TypeError, ValueError):
        return zlib.crc32(str(duel_id).encode()) & 0xFFFFFFFF


def _dlog_side(player_id, seat, counts, npc_id):
    """One player of the replay as the duel's record knows them."""
    main, extra = counts[0 + 2 * seat], counts[1 + 2 * seat]
    if player_id == npc_id:
        return {
            "player_id": player_id, "name": NPC_PLAYER_NAMES.get(int(player_id), f"NPC {player_id}"), "level": 0,
            "main": main, "extra": extra, "player_type": 1, "country": DLOG_NPC_MARK,
        }  # fmt: skip
    player = STATE.player(player_id) or {}
    return {
        "player_id": player_id, "name": player.get("pname", f"Player {player_id}"), "level": int(player.get("dlv", 1) or 1),
        "main": main, "extra": extra, "title": int(player.get("title", 0) or 0), "player_type": 0,
        "country": str(player.get("country") or ""), "avatar": player.get("avatar1") or b"",
        "record": (player.get("n_win", 0), player.get("n_lose", 0), player.get("n_draw", 0)),
        "speeches": [player.get(f"speech{i:02d}", "") for i in range(23)],
    }  # fmt: skip


def dlog_finish(session, duel_id, duel, result, reason, peer):
    """Keeps the log of the duel that has just ended for `session`'s player; returns the URL the client fetches it
    from, or None. The commands are those the first player's client was sent, so that is whose session is read.
    """
    if not DUEL_LOGS:
        return None
    candidates = [session] + ([peer] if peer is not None else [])
    leader = next(
        (s for s in candidates if getattr(s, "_dlog_first", None) == 0), session
    )
    meta = getattr(leader, "_dlog_meta", None)
    commands = list(getattr(leader, "_dlog", ()))
    if meta is None or len(commands) < DLOG_MIN_COMMANDS:
        return None
    lead_result = result if leader is session else {1: 2, 2: 1, 3: 3}.get(result, 3)
    commands.append((DLOG_DUEL_END, lead_result, int(reason), 0, 0))
    commands.append((DLOG_MATCH_END, lead_result, 0, 0, 0))
    players = list(duel.get("players", ()))
    other = next((p for p in players if p != leader.player_id), 0)
    npc_id = duel.get("npc_player_id")
    sides = [
        _dlog_side(leader.player_id, 0, meta["counts"], npc_id),
        _dlog_side(other, 1, meta["counts"], npc_id),
    ]
    end_time = int(time.time())
    number = _dlog_duel_number(duel_id)
    data = build_dlog(
        number,
        end_time,
        int((duel.get("rule") or {}).get("match_type", 4) or 4),
        sides,
        commands,
    )
    name = f"{end_time:010d}-{number}-{session.player_id}.dlog"
    dlog_save(name, data)
    log.info(
        "[DuelLog] Kept %s: %d commands, %d bytes, replay of player %s's side",
        name,
        len(commands),
        len(data),
        leader.player_id,
    )
    if DUEL_LOG_INSTALL:
        try:
            placed = dlog_install(name, data, session.player_id)
        except OSError as exc:
            placed = None
            log.warning(
                "[DuelLog] Could not copy %s into the game folder: %s", name, exc
            )
        if placed is not None:
            log.info("[DuelLog] In the game: %s (Duel Log > Latest Duel Logs)", placed)
    return dlog_url(name, _connection_host(session))


def dlog_items(limit=200):
    """The kept duel logs for the dashboard: what the game's Server Duel Logs tab lists, with the size and the URL."""
    items = []
    for row in dlog_index()[:limit]:
        try:
            size = (DLOG_DIR / row["filename"]).stat().st_size
        except OSError:
            size = 0
        items.append(
            {
                "filename": row["filename"],
                "date": datetime.fromtimestamp(row["end_time"], timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                "player_1_name": row["pname_1"], "player_2_name": row["pname_2"],
                "dlv_1": row["dlv_1"], "dlv_2": row["dlv_2"], "duel_id": row["duel_id"],
                "size": size, "url": dlog_url(row["filename"]),
            }
        )  # fmt: skip
    return items


def _admin_dlog_folder(args):
    """Where the game looks for a player's duel logs on this computer, and what it finds there."""
    documents = game_documents_dir()
    lines = [
        f"the game's Documents folder: {documents}  ({'found' if documents.is_dir() else 'NOT FOUND'})"
    ]
    players_dir = documents / "players"
    found = (
        sorted(p.name for p in players_dir.iterdir() if p.is_dir())
        if players_dir.is_dir()
        else []
    )
    lines.append(f"player folders there: {', '.join(found) if found else 'none'}")
    if args:
        wanted = [_target(args, "dlog-folder [PLAYER]")]
    else:
        wanted = [p for account in STATE.accounts.values() for p in account.players]
    for player in wanted:
        base = dlog_player_dir(player.get("pname"))
        if base is None:
            lines.append(
                f"{player.get('pname')!r} (id {player['player_id']}): not usable as a folder name"
            )
            continue
        mine = base / "duellogs" / "myduels"
        count = len(list(mine.glob("*.dlog"))) if mine.is_dir() else 0
        state = (
            "player folder found" if base.is_dir() else "NO player folder of that name"
        )
        lines.append(
            f"{player['pname']} (id {player['player_id']}): {mine}  [{state}; {count} logs in myduels]"
        )
    return "\n".join(lines)


def _admin_install_dlogs(args):
    """Copies the kept logs of a player (or of everyone) into the game's folders."""
    owners = {}
    for account in STATE.accounts.values():
        for player in account.players:
            owners[player["player_id"]] = player
    wanted = (
        {_target(args, "install-dlogs [PLAYER]")["player_id"]} if args else set(owners)
    )
    placed, skipped = 0, 0
    for path in sorted(DLOG_DIR.glob("*.dlog")):
        if not dlog_valid_name(path.name):
            continue
        owner = int(path.stem.rsplit("-", 1)[1])
        if owner not in wanted or owner not in owners:
            continue
        target = dlog_install(path.name, path.read_bytes(), owner)
        placed, skipped = (
            (placed + 1, skipped) if target is not None else (placed, skipped + 1)
        )
    if not placed and not skipped:
        return "no kept duel logs for that player"
    return f"copied {placed} duel logs into the game folder" + (
        f"; {skipped} could not be (see dlog-folder)" if skipped else ""
    )


def _admin_duel_logs(args):
    count = int(args[0]) if args and args[0].isdigit() else 20
    rows = dlog_index()[: max(1, min(500, count))]
    if not rows:
        return "no duel logs are kept"
    return "\n".join(
        f"{r['filename']}  {datetime.fromtimestamp(r['end_time'], timezone.utc):%Y-%m-%d %H:%M} UTC  "
        f"Lv{r['dlv_1']} {r['pname_1']} V.S. Lv{r['dlv_2']} {r['pname_2']}"
        for r in rows
    )


def dlog_problems(data):
    """What is wrong with a log against the layout the game's loaders read; [] when nothing is."""
    problems = []
    try:
        info = dlog_parse(data)
    except (ValueError, struct.error, IndexError) as exc:
        return [f"cannot be read as a duel log: {exc}"]
    if info["size"] != DLOG_HEADER:
        problems.append(
            f"the header says its size is {info['size']}, not {DLOG_HEADER}"
        )
    offsets = info["ints"][:4]
    wanted = [
        DLOG_HEADER + 16,
        DLOG_HEADER + 80,
        DLOG_HEADER + 80 + DLOG_BLOCK,
        DLOG_HEADER + 80 + 2 * DLOG_BLOCK,
    ]
    if offsets != wanted:
        problems.append(f"the body's offsets are {offsets}, not {wanted}")
    if (
        info["ints"][4] != info["duel_id"]
        or info["ints"][5] != info["end_time"]
        or info["ints"][6] != info["match_type"]
    ):
        problems.append(
            "the body's duel id, end time or match type differ from the header's"
        )
    if not 0 < info["end_time"] < 0x7FFFFFFF:
        problems.append(
            f"end_time {info['end_time']} is outside what the game's _localtime32 prints"
        )
    if not info["pname_1"] or not info["pname_2"]:
        problems.append("a player's name is empty")
    if len(info["commands"]) < DLOG_MIN_COMMANDS:
        problems.append(f"only {len(info['commands'])} commands: nothing to replay")
    ids = [c[0] for c in info["commands"]]
    if 1000 not in ids:
        problems.append("no card table (command 1000): the duel could not be set up")
    if DLOG_MATCH_END not in ids[-3:]:
        problems.append("does not end with the match end (command 1505)")
    return problems


def _admin_inspect_dlog(args):
    if len(args) != 1:
        raise ValueError(
            "usage: inspect-dlog NAME.dlog | PATH.dlog   (duel-logs lists the names)"
        )
    if dlog_valid_name(args[0]):
        data = dlog_read(args[0])
    elif args[0].lower().endswith(".dlog") and Path(args[0]).is_file():
        data = Path(
            args[0]
        ).read_bytes()  # a copy somewhere else, e.g. in the game's myduels
    else:
        data = None
    if data is None:
        raise ValueError(f"no log {args[0]}")
    problems = dlog_problems(data)
    verdict = (
        "no problems found against the layout the game reads"
        if not problems
        else "PROBLEMS:\n  " + "\n  ".join(problems)
    )
    try:
        info = dlog_parse(data)
    except (ValueError, struct.error, IndexError):
        return f"{args[0]}: {len(data)} bytes\n{verdict}"
    counts = {}
    for command in info["commands"]:
        counts[command[0]] = counts.get(command[0], 0) + 1
    first = ", ".join(str(c[0]) for c in info["commands"][:12])
    top = ", ".join(
        f"{c}x{n}" for c, n in sorted(counts.items(), key=lambda kv: -kv[1])[:12]
    )
    return (
        f"{args[0]}: {len(data)} bytes, duel {info['duel_id']}, {len(info['commands'])} commands\n{verdict}\n"
        f"side 1: {info['sides'][0]['name']} (id {info['sides'][0]['player_id']}, deck {info['sides'][0]['main']}+{info['sides'][0]['extra']})\n"
        f"side 2: {info['sides'][1]['name']} (id {info['sides'][1]['player_id']}, deck {info['sides'][1]['main']}+{info['sides'][1]['extra']})\n"
        f"opens with: {first}\nmost frequent: {top}\nends with: {', '.join(str(c[0]) for c in info['commands'][-3:])}"
    )


# --- Win/loss tally ------------------------------------------------------------------
# The client displays a player's wins and losses in three places:
#   * Result screen: the 0x2009 `resultData` fields {win, lose, draw, win_add, lose_add, draw_add} are that player's
#     record against this opponent (a player ID or an NPC virtual ID). The relevant *_add value is 1 for the duel just
#     played. The opponent's panel shows the same record with wins and losses swapped.
#   * NPC panel: the player's `npcbin` record (2,048 bytes, read up to NPC level ID 256) stores four little-endian
#     u16 values per level at 8 * (id - 1) + 2k: k=0 wins, 1 losses, 2 draws and 3 experience.
#     Experience is awarded as 100 for a win, 50 for a draw and 10 for a loss. Wins unlock higher NPC levels;
#     the roster checks thresholds of 100, 200 and 300 against the relevant level's own ID.
#   * Profile: lifetime totals (`n_win`, `n_lose`, `n_draw`).
# These values are sent in the 0x2009 result packet and in the player record that the client subsequently re-reads.

NPCBIN_SIZE = 2048
NPC_EXPERIENCE_FOR = {1: 100, 2: 10, 3: 50}  # by result: win, loss, draw
RESULT_COLUMN = {1: 0, 2: 1, 3: 2}  # win, loss, draw -> the column of a record


def duel_record_vs(player, opponent_id):
    """[wins, losses, draws] of the player against one opponent."""
    entry = (player.get("vs") or {}).get(int(opponent_id))
    return [int(n) for n in entry] if entry else [0, 0, 0]


def npc_level_id(opponent_id):
    """The level id (NPC deck id, 120 and up) a virtual NPC player id stands for, or None for anyone else."""
    level = int(opponent_id) - NPC_VIRTUAL_BASE
    return level if 1 <= level <= NPCBIN_SIZE // 8 else None


def npcbin_record(player, level_id):
    """(wins, losses, draws, experience) the player's npcbin holds for an NPC level id."""
    blob = player.get("npcbin")
    base = 8 * (int(level_id) - 1)
    if not isinstance(blob, (bytes, bytearray)) or level_id < 1 or base + 8 > len(blob):
        return (0, 0, 0, 0)
    return struct.unpack_from("<4H", bytes(blob), base)


def npcbin_count(player, level_id, result):
    """Counts a duel against an NPC level in the player's npcbin; False when the id is outside what it holds."""
    base = 8 * (int(level_id) - 1)
    if level_id < 1 or base + 8 > NPCBIN_SIZE:
        return False
    blob = bytearray(player.get("npcbin") or b"")
    blob.extend(b"\0" * (NPCBIN_SIZE - len(blob)))
    stats = list(struct.unpack_from("<4H", blob, base))
    stats[RESULT_COLUMN[result]] = min(0xFFFF, stats[RESULT_COLUMN[result]] + 1)
    if NPC_EXPERIENCE:
        stats[3] = min(0xFFFF, stats[3] + NPC_EXPERIENCE_FOR[result])
    struct.pack_into("<4H", blob, base, *stats)
    player["npcbin"] = bytes(blob)
    return True


def count_duel(player, opponent_id, result):
    """Counts a finished duel (result 1 won, 2 lost, 3 drawn) in the player's lifetime totals, in the record against
    this opponent and, for an NPC, in its npcbin; returns the record against the opponent.
    """
    if result not in RESULT_COLUMN:
        raise ValueError(f"unknown duel result {result!r}")
    player["n_duelall"] = int(player.get("n_duelall", 0) or 0) + 1
    total = {1: "n_win", 2: "n_lose", 3: "n_draw"}[result]
    player[total] = int(player.get(total, 0) or 0) + 1
    if result == 1:
        player["win_streak"] = int(player.get("win_streak", 0) or 0) + 1
    elif result == 2:
        player["win_streak"] = 0
    if not opponent_id:
        return [
            int(player.get("n_win", 0)),
            int(player.get("n_lose", 0)),
            int(player.get("n_draw", 0)),
        ]
    versus = player.setdefault("vs", {})
    record = duel_record_vs(player, opponent_id)
    record[RESULT_COLUMN[result]] += 1
    versus[int(opponent_id)] = record
    level = npc_level_id(opponent_id)
    if level is not None:
        npcbin_count(player, level, result)
    return record


def _opponent_name(opponent_id):
    level = npc_level_id(opponent_id)
    if level is not None:
        who = (
            str(GAME.texts.get(0x5208 + 2 * ((level - 120) // 3), "") or "")
            if level >= 120
            else ""
        )
        return f"{who} (level id {level})" if who else f"NPC level id {level}"
    return _public_player_name(opponent_id)


def _admin_records(args):
    if not args:
        raise ValueError("usage: records PLAYER   (the player's id or name)")
    player = _target(args, "records PLAYER")
    wins, losses, draws = (
        int(player.get(k, 0) or 0) for k in ("n_win", "n_lose", "n_draw")
    )
    lines = [
        f"{player['pname']} (id {player['player_id']}): {wins} won, {losses} lost, {draws} drawn "
        f"({int(player.get('n_duelall', 0) or 0)} duels), win streak {int(player.get('win_streak', 0) or 0)}"
    ]
    for opponent, record in sorted((player.get("vs") or {}).items()):
        if npc_level_id(opponent) is None:
            lines.append(
                f"  against {_opponent_name(opponent)}: {record[0]} won, {record[1]} lost, {record[2]} drawn"
            )
    npcs = []
    for level in range(1, NPCBIN_SIZE // 8 + 1):
        won, lost, drawn, experience = npcbin_record(player, level)
        if won or lost or drawn or experience:
            who = _opponent_name(NPC_VIRTUAL_BASE + level)
            npcs.append(
                f"  {who}: {won} won, {lost} lost, {drawn} drawn, experience {experience}"
            )
    return "\n".join(
        lines
        + (["NPC record (what the game's NPC panel shows):"] + npcs if npcs else [])
    )


NEW_ADMIN_OPS = {
    "dlog-folder": _admin_dlog_folder,
    "install-dlogs": _admin_install_dlogs,
    "records": _admin_records,
    "duel-logs": _admin_duel_logs,
    "inspect-dlog": _admin_inspect_dlog,
    "replays": _admin_replays,
    "export-replay": _admin_export_replay,
    "audit": _admin_audit,
    "settings": _admin_settings,
    "set": _admin_set,
    "reset": _admin_reset,
    "titles": _admin_titles,
    "grant-title": _admin_grant_title,
    "revoke-title": _admin_revoke_title,
}
NEW_OFFLINE_OPS = set(NEW_ADMIN_OPS)  # saved data or this file's own settings only
NEW_ADMIN_HELP = """  audit [COUNT] [OP]                what the host changed and when (data/ygo3_audit.jsonl)
  settings / set NAME VALUE / reset NAME|all   prices and limits that apply without a restart
  dlog-folder [PLAYER] / install-dlogs [PLAYER]   where the game looks for duel logs, and copy the kept ones there
  records PLAYER   a player's wins and losses: lifetime, against each opponent, and the NPC panel's
  duel-logs [COUNT] / inspect-dlog NAME   the logs the game replays in Duel Log, and what one holds
  replays [COUNT] / export-replay ID   list recorded duels, save one as .json and .txt
  titles [PLAYER] / grant-title PLAYER TITLE / revoke-title PLAYER TITLE   the titles, and who owns which"""


ADMIN_OPS = {
    "ping": _admin_ping,
    "players": _admin_players,
    "codes": _admin_codes,
    "new-code": _admin_new_code,
    "add-code": _admin_add_code,
    "remove-code": _admin_remove_code,
    "give-bp": _admin_give_bp,
    "mute": _admin_mute,
    "unmute": _admin_unmute,
    "mutes": _admin_mutes,
    "kick": _admin_kick,
    "say": _admin_say,
    "news": _admin_news,
    "news-clear": _admin_news_clear,
    "maintenance": _admin_maintenance,
    "maintenance-off": _admin_maintenance_off,
    "backup": _admin_backup,
    "backups": _admin_backups,
    "restore-backup": _admin_restore_backup,
}

# What only changes saved data can also be done on the state file while no server runs; the rest needs the live server
# (players online, the news and countdown they see) or, for restore-backup, no server at all.
ADMIN_OFFLINE_OPS = {
    "codes",
    "new-code",
    "add-code",
    "remove-code",
    "mute",
    "unmute",
    "mutes",
    "news",
    "news-clear",
    "backup",
    "backups",
}
ADMIN_STOPPED_ONLY_OPS = {"restore-backup"}
ADMIN_OPS.update(FEATURE_ADMIN_OPS)
ADMIN_OFFLINE_OPS.update(FEATURE_OFFLINE_OPS)
ADMIN_OPS.update(NEW_ADMIN_OPS)
ADMIN_OFFLINE_OPS.update(NEW_OFFLINE_OPS)

ADMIN_HELP = """Operations (python ygo3_server.py --admin OPERATION [ARGUMENTS]):
  players                        who is online
  codes                          the BOOSTERPASS codes and who used them
  new-code BP [PLAYERS]          makes a random code worth BP, for a number of players (any number if left out)
  add-code CODE BP [PLAYERS]     makes a code you choose (16 letters and digits)
  remove-code CODE
  give-bp AMOUNT [USER_ID]       gives BP (a D-Mail from Host tells the players)
  mute PLAYER [MINUTES] [REASON...]   silences a player's chat and D-Mail (until unmuted without MINUTES)
  unmute PLAYER
  mutes                          who is muted
  kick PLAYER                    drops a player's connection (needs the live server)
  say TEXT...                    a line from Host in everybody's chat (needs the live server)
  news TITLE BODY...             sets a custom message after the fixed login message
  news-clear                     removes only the custom message; fixed message remains
  maintenance MINUTES [MESSAGE...]   starts the game's maintenance countdown (needs the live server)
  maintenance-off                calls it off (needs the live server)
  backup                         copies the state file into data/backups now
  backups                        lists the backups
  restore-backup NAME            puts a backup back (the server must be stopped)
PLAYER is a player id or a name. Operations run on the live server through its control port when it is up."""
ADMIN_HELP = ADMIN_HELP.replace(
    "PLAYER is a player id",
    FEATURE_ADMIN_HELP + "\n" + NEW_ADMIN_HELP + "\nPLAYER is a player id",
    1,
)


def admin_execute(op, args, source="control port"):
    """Runs one operation on this process's state; returns its text. ValueError carries a refusal.

    Every operation that is not read-only is written to the audit log, refused ones too.
    """
    handler = ADMIN_OPS.get(op)
    if handler is None:
        raise ValueError(f"unknown operation {op!r}; try: help")
    arguments = [str(arg) for arg in args]
    try:
        message = handler(arguments)
    except Exception as exc:
        audit_record(op, arguments, False, exc, source)
        raise
    audit_record(op, arguments, True, message, source)
    return message


# --- The control port --------------------------------------------------------
# A line of JSON {"token", "op", "args"} in, a line {"ok", "message"} out.
# The host and port are required in ygo3_launcher_config.json.
# The token is stored in data/ygo3_admin_token.txt.
# Set admin_port to 0 to disable the control port.

ADMIN_HOST = str(config_required("admin_host")).strip()
ADMIN_PORT = config_required_int("admin_port")

if not ADMIN_HOST:
    raise ValueError("admin_host must not be empty.")

if not 0 <= ADMIN_PORT <= 65535:
    raise ValueError("admin_port must be between 0 and 65535.")

ADMIN_TOKEN_FILE = DATA_DIR / "ygo3_admin_token.txt"


def admin_token():
    """The control port's token, made on first use."""
    try:
        token = ADMIN_TOKEN_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        token = ""
    if not token:
        token = secrets.token_hex(24)
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        ADMIN_TOKEN_FILE.write_text(token, encoding="utf-8")
        try:
            os.chmod(ADMIN_TOKEN_FILE, 0o600)
        except OSError:
            pass
    return token


async def admin_client(reader, writer):
    result = {"ok": False, "message": "bad request"}
    try:
        peer = writer.get_extra_info("peername")
        if not peer or peer[0] not in ("127.0.0.1", "::1"):
            return
        line = await asyncio.wait_for(reader.readline(), timeout=5)
        request = json.loads(line.decode("utf-8"))
        if not isinstance(request, dict):
            raise ValueError("bad request")
        if not secrets.compare_digest(str(request.get("token", "")), admin_token()):
            result = {"ok": False, "message": "wrong token"}
        else:
            args = request.get("args") or []
            if not isinstance(args, list):
                raise ValueError("bad request")
            try:
                result = {
                    "ok": True,
                    "message": admin_execute(str(request.get("op", "")), args),
                }
            except ValueError as exc:
                result = {"ok": False, "message": str(exc)}
            except Exception:
                log.exception("[Admin] Operation failed")
                result = {
                    "ok": False,
                    "message": "the operation failed; see the server log",
                }
    except (asyncio.TimeoutError, ValueError, UnicodeDecodeError):
        pass
    except Exception:
        log.exception("[Admin] Error handling %s", writer.get_extra_info("peername"))
    finally:
        try:
            writer.write(json.dumps(result).encode("utf-8") + b"\n")
            await writer.drain()
        except Exception:
            pass
        writer.close()
        try:
            await writer.wait_closed()
        except (ConnectionError, OSError):
            pass


async def start_admin_server():
    """Opens the control port; the server, or None when it is off or its port is taken."""
    if ADMIN_PORT <= 0:
        log.info("Admin: control port off")
        return None
    admin_token()
    try:
        server = await asyncio.start_server(admin_client, ADMIN_HOST, ADMIN_PORT)
    except OSError as exc:
        log.warning(
            "Admin: the control port %s:%d could not open: %s",
            ADMIN_HOST,
            ADMIN_PORT,
            exc,
        )
        return None
    log.info("Admin: %s:%d (token in %s)", ADMIN_HOST, ADMIN_PORT, ADMIN_TOKEN_FILE)
    return server


def admin_request(op, args=None, timeout=5):
    """Sends one operation to the running server's control port. Its answer, or None when nothing answers there."""
    if ADMIN_PORT <= 0:
        return None
    try:
        with socket.create_connection(
            (ADMIN_HOST, ADMIN_PORT), timeout=timeout
        ) as connection:
            connection.sendall(
                json.dumps(
                    {"token": admin_token(), "op": op, "args": list(args or [])}
                ).encode("utf-8")
                + b"\n"
            )
            data = b""
            while not data.endswith(b"\n"):
                chunk = connection.recv(65536)
                if not chunk:
                    break
                data += chunk
        answer = json.loads(data.decode("utf-8"))
        return answer if isinstance(answer, dict) else None
    except (OSError, ValueError):
        return None


def admin_cli(op, args):
    """`--admin OPERATION [ARGUMENTS]`: the exit code. Uses the live server when there is one."""
    if op == "help":
        print(ADMIN_HELP)
        return 0
    if op not in ADMIN_OPS:
        print(f"Unknown operation {op!r}.\n\n{ADMIN_HELP}")
        return 1
    if op in ADMIN_STOPPED_ONLY_OPS:
        answer = None
    else:
        answer = admin_request(op, args)
    if answer is None:
        if op not in ADMIN_OFFLINE_OPS and op not in ADMIN_STOPPED_ONLY_OPS:
            print(
                "The server is not running (or its control port is off): this operation needs it live."
            )
            return 1
        if op not in ADMIN_STOPPED_ONLY_OPS and data_lock_busy():
            print(
                "A server is using the data folder but its control port did not answer "
                "(admin_port is 0, or another program has the port). Changing the files now would be overwritten."
            )
            return 1
        try:
            answer = {
                "ok": True,
                "message": admin_execute(op, args, "command line, server stopped"),
            }
        except ValueError as exc:
            answer = {"ok": False, "message": str(exc)}
    print(answer.get("message", ""))
    return 0 if answer.get("ok") else 1


async def send_http(
    writer, status, body, content_type="text/plain", content_length=None
):
    if content_length is None:
        content_length = len(body)
    header = (
        f"HTTP/1.1 {status}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {content_length}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    writer.write(header)
    if body:
        writer.write(body)
    await writer.drain()


# Serves GET/HEAD for files under /ygo3/, /ygoda/patch/ and /app/ from the www folder
# (path traversal is refused).
async def http_client(reader, writer):
    addr = writer.get_extra_info("peername")
    try:
        data = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10)
        request_line = data.decode("iso-8859-1").split("\r\n", 1)[0]
        parts = request_line.split()
        if len(parts) != 3:
            await send_http(writer, "400 Bad Request", b"Bad request")
            return

        method, target, _ = parts
        if method not in ("GET", "HEAD"):
            await send_http(writer, "405 Method Not Allowed", b"Method not allowed")
            return

        path = unquote(urlsplit(target).path)
        if path == "/health":
            page = b"ok\n"
            await send_http(
                writer,
                "200 OK",
                b"" if method == "HEAD" else page,
                "text/plain",
                content_length=len(page),
            )
            return
        if path.startswith("/duellogs/"):
            data = dlog_read(unquote(path[len("/duellogs/") :]))
            if data is None:
                body, status, kind = (
                    b"No such duel log",
                    "404 Not Found",
                    "text/plain; charset=utf-8",
                )
            else:
                body, status, kind = data, "200 OK", "application/octet-stream"
            await send_http(
                writer,
                status,
                b"" if method == "HEAD" else body,
                kind,
                content_length=len(body),
            )
            return
        if path.rstrip("/") == "/web/replays" or path.startswith("/web/replay/"):
            record_id = (
                path[len("/web/replay/") :].strip("/")
                if path.startswith("/web/replay/")
                else ""
            )
            record = (
                find_replay(record_id) if REPLAY_ID_PATTERN.match(record_id) else None
            )
            if path.startswith("/web/replay/") and record is None:
                page, status = b"No such recording", "404 Not Found"
                kind = "text/plain; charset=utf-8"
            else:
                page, status = (
                    replay_list_page() if record is None else replay_page(record)
                ), "200 OK"
                kind = "text/html; charset=utf-8"
            await send_http(
                writer,
                status,
                b"" if method == "HEAD" else page,
                kind,
                content_length=len(page),
            )
            return
        if path.rstrip("/") == "/web/leaderboard":
            country = (parse_qs(urlsplit(target).query).get("country") or [""])[0]
            page = leaderboard_page(country[:2] if country.isalpha() else None)
            await send_http(
                writer,
                "200 OK",
                b"" if method == "HEAD" else page,
                "text/html; charset=utf-8",
                content_length=len(page),
            )
            return
        if path.startswith("/api/features"):
            path = path.rstrip("/") or "/"
            if path == "/api/features":
                payload = {
                    "routes": [
                        "/api/features/packs",
                        "/api/features/banlists",
                        "/api/features/replays",
                        "/api/features/leaderboard",
                        "/api/features/duellogs",
                    ]
                }
            else:
                payload = feature_api_payload(path)
            if payload is None:
                log.warning("[HTTP] No feature data for %s (from %s)", path, addr)
                await send_http(writer, "404 Not Found", b"Not found")
                return
            page = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            await send_http(
                writer,
                "200 OK",
                b"" if method == "HEAD" else page,
                "application/json; charset=utf-8",
                content_length=len(page),
            )
            return
        if not path.startswith(("/ygo3/", "/ygoda/patch/", "/app/")):
            await send_http(writer, "404 Not Found", b"Not found")
            return

        file_path = (WEB_ROOT / path.lstrip("/")).resolve()
        try:
            file_path.relative_to(WEB_ROOT.resolve())
        except ValueError:
            await send_http(writer, "403 Forbidden", b"Forbidden")
            return

        if not file_path.is_file():
            await send_http(writer, "404 Not Found", b"File not found")
            return

        body = await asyncio.to_thread(file_path.read_bytes)
        content_type = (
            mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        )
        if method == "HEAD":
            await send_http(
                writer, "200 OK", b"", content_type, content_length=len(body)
            )
        else:
            await send_http(writer, "200 OK", body, content_type)
    except Exception:
        log.exception("[HTTP] Error handling %s", addr)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (ConnectionError, OSError):
            pass


# Starts the gate, front, duel and HTTP servers plus the rental ticker, and runs until stopped.
async def main():
    global DUEL_ENGINE, DUEL_MANAGER, FRONT_MATCHMAKER

    if not acquire_data_lock():
        log.error(
            "Another server is already using the data folder %s: stop it first.",
            DATA_DIR,
        )
        raise SystemExit(1)

    init_game_data()
    servers = []
    ticker = None
    maintenance_task = None
    events_task = None
    backup_task = None
    admin_server = None
    restore_hosting_settings()
    load_live_settings()
    if AUTO_BACKUPS:
        make_backup("start")

    try:
        if GAME.loaded:
            try:
                DUEL_ENGINE = DuelEngine()
                DUEL_MANAGER = DuelManager(DUEL_ENGINE, GAME.cards)

                FRONT_MATCHMAKER = FrontMatchmakingRouter(
                    DUEL_MANAGER,
                    default_duel_host=FRONT_ADDRESS,
                    default_duel_port=DUEL_PORT,
                )

            except Exception:
                log.exception("Duel engine initialisation failed")

                if DUEL_MANAGER:
                    try:
                        DUEL_MANAGER.close()
                    except Exception:
                        log.exception("Failed to close duel manager")

                if DUEL_ENGINE:
                    try:
                        DUEL_ENGINE.close()
                    except Exception:
                        log.exception("Failed to close duel engine")

                DUEL_ENGINE = None
                DUEL_MANAGER = None
                FRONT_MATCHMAKER = None

        if not STATE.chat_rooms:
            STATE.chat_rooms[1] = {
                "name": "Main Room",
                "members": set(),
            }

        for handler, port in (
            (gate_client, GATE_PORT),
            (front_client, FRONT_PORT),
            (duel_client, DUEL_PORT),
            (http_client, HTTP_PORT),
        ):
            server = await asyncio.start_server(
                handler,
                HOST,
                port,
            )
            servers.append(server)

        gate, front, duel, http = servers

        log.info("======================================")
        log.info("          YGO3 PRIVATE SERVER")
        log.info("   Build: chat commands, Auto Duel, hosted duels, events")
        log.info("======================================")
        log.info("Gate:  %s:%d", HOST, GATE_PORT)
        log.info("Front: %s:%d", HOST, FRONT_PORT)
        log.info("Duel:  %s:%d", HOST, DUEL_PORT)
        log.info("HTTP:  %s:%d", HOST, HTTP_PORT)
        log.info("Game data: %s", describe_game_data())
        log.info("======================================")

        ticker = asyncio.create_task(rental_ticker())  # ends rentals at their term
        maintenance_task = asyncio.create_task(maintenance_ticker())
        events_task = asyncio.create_task(
            official_ticker()
        )  # starts and ends official events and the Championship
        if AUTO_BACKUPS:
            backup_task = asyncio.create_task(
                backup_ticker()
            )  # backs the state file up while it changes
        admin_server = await start_admin_server()  # the local control port (--admin)
        async with gate, front, duel, http:
            await asyncio.gather(
                gate.serve_forever(),
                front.serve_forever(),
                duel.serve_forever(),
                http.serve_forever(),
            )

    finally:
        if ticker is not None:
            ticker.cancel()
        if maintenance_task is not None:
            maintenance_task.cancel()
        if events_task is not None:
            events_task.cancel()
        if backup_task is not None:
            backup_task.cancel()
        if admin_server is not None:
            admin_server.close()
        for server in servers:
            server.close()

        if servers:
            await asyncio.gather(
                *(server.wait_closed() for server in servers),
                return_exceptions=True,
            )

        if DUEL_MANAGER:
            try:
                DUEL_MANAGER.close()
            except Exception:
                log.exception("Failed to close duel manager")

        if DUEL_ENGINE:
            try:
                DUEL_ENGINE.close()
            except Exception:
                log.exception("Failed to close duel engine")

        DUEL_MANAGER = None
        DUEL_ENGINE = None
        FRONT_MATCHMAKER = None

        try:
            STATE.save()
        except Exception:
            log.exception("Failed to save server state")

        if AUTO_BACKUPS:
            make_backup("stop")


# Reads the values after a CLI flag, exiting with usage if too few.
def cli_values(flag, minimum, usage):
    try:
        index = sys.argv.index(flag)
    except ValueError:
        print(f"Usage: python game_server.py {usage}")
        raise SystemExit(1)

    values = sys.argv[index + 1 :]

    for position, value in enumerate(values):
        if value.startswith("--"):
            values = values[:position]
            break

    if len(values) < minimum:
        print(f"Usage: python game_server.py {usage}")
        raise SystemExit(1)

    return values


# Loads the game data or exits.
def require_game_data():
    init_game_data()

    if not GAME.loaded:
        print("Game data could not be loaded.")
        raise SystemExit(1)


if __name__ == "__main__":

    if "--check-game" in sys.argv:
        init_game_data()

        print(f"Game dir: {GAME_DIR}")
        print(f"Game data: {describe_game_data()}")

        raise SystemExit(0 if GAME.loaded else 1)

    elif "--card-search" in sys.argv:
        values = cli_values(
            "--card-search",
            1,
            '--card-search "Dark Magician"',
        )

        query = " ".join(values)

        require_game_data()

        for card in GAME.search(query):
            print(
                f"row {card.row}",
                f"cid {card.cid}",
                card.name,
                sep="\t",
            )

    elif "--grant-bp" in sys.argv:
        values = cli_values(
            "--grant-bp",
            1,
            "--grant-bp AMOUNT [USER_ID]",
        )
        try:
            amount = int(values[0])
            user_id = int(values[1]) if len(values) > 1 else USER_ID

            if admin_request("ping") is not None:
                # A server is running: it would overwrite this change at its next save, so it makes the grant.
                raise SystemExit(admin_cli("give-bp", [str(amount), str(user_id)]))

            account = STATE.get_account(user_id)
            account.duel_points = max(0, int(account.duel_points) + amount)
            STATE.save()

            print(
                f"Successfully added {amount} BP to User {user_id}. New balance: {account.duel_points} BP"
            )
        except ValueError as exc:
            print(f"Could not grant BP: {exc}")
            raise SystemExit(1)

    elif "--grant-card" in sys.argv:
        values = cli_values(
            "--grant-card",
            2,
            "--grant-card PLAYER_ID ROW [QUANTITY]",
        )

        if data_lock_busy():
            print(
                "A server is running on this data folder: it would overwrite this change. Stop it first."
            )
            raise SystemExit(1)

        require_game_data()

        try:
            player_id = int(values[0])
            row = int(values[1])
            quantity = int(values[2]) if len(values) > 2 else 1

            if quantity < 1:
                raise ValueError("Quantity must be at least 1")

            if row not in GAME.cards:
                raise ValueError(f"Unknown card row: {row}")

            grant_card(player_id, row, quantity)

        except (ValueError, KeyError) as exc:
            print(f"Could not grant the card: {exc}")
            raise SystemExit(1)

        print(
            f"Granted {quantity} copies of row {row} "
            f"({GAME.cards[row].name}) to player {player_id}"
        )

    elif "--resolve-check" in sys.argv:
        require_game_data()

        database = CardDatabase(DEFAULT_DATABASE)
        failures = []

        try:
            for card in GAME.cards.values():
                try:
                    database.resolve_ygo3_card(card)
                except DuelDeckError as exc:
                    failures.append((card, str(exc)))

        finally:
            database.close()

        resolved = len(GAME.cards) - len(failures)

        print(f"Resolved {resolved} of {len(GAME.cards)} cards")

        for card, error in failures:
            print(f"FAILED: row {card.row} " f"({card.name}): {error}")

        raise SystemExit(1 if failures else 0)

    elif "--engine-check" in sys.argv:
        require_game_data()

        engine = DuelEngine()
        manager = None

        try:
            manager = DuelManager(engine, GAME.cards)

            print(f"Loaded OCG core " f"{engine.major}.{engine.minor}")

            if GAME.starter_deck is None:
                raise SystemExit("No starter deck found to test with")

            deck = preset_payload(GAME.starter_deck)

            duel_id = manager.create_duel(
                1,
                2,
                deck,
                deck,
            )

            status, messages = manager.process_duel(duel_id)

            print(f"First prompt: status={status}, " f"{len(messages)} message bytes")

        finally:
            if manager:
                manager.close()

            engine.close()

    elif "--inventory" in sys.argv:
        values = cli_values(
            "--inventory",
            1,
            "--inventory PLAYER_ID",
        )

        require_game_data()

        try:
            player_id = int(values[0])
            inventory = get_inventory(player_id)

        except ValueError as exc:
            print(exc)
            raise SystemExit(1)

        for card, count in inventory:
            print(
                f"row {card.row}",
                card.name,
                f"x{count}",
                sep="\t",
            )

    elif "--admin" in sys.argv:
        values = cli_values(
            "--admin",
            1,
            "--admin OPERATION [ARGUMENTS]   (python game_server.py --admin help lists them)",
        )

        raise SystemExit(admin_cli(values[0], values[1:]))

    else:
        try:
            asyncio.run(main())

        except KeyboardInterrupt:
            log.info("Server stopped.")
