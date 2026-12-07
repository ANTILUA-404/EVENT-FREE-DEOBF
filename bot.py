import asyncio
import io
import json
import os
import pathlib
import platform
import re
import shutil
import signal
import subprocess
import sys
import time
import traceback
import zipfile
from datetime import datetime, timezone

import aiohttp
import discord
from bot_features import SIXVMS_API_BASE, SIXVMS_DEOBFUSCATORS, SixVmsApiClient, strip_lua_comments
from flowauth_integration import fetch_flowauth_payload, is_flowauth_url
from local_features import detect_local, detect_moonveil, preserve_moonveil_comments, run_luast

SIXVMS_DEOBFUSCATORS = {
    **SIXVMS_DEOBFUSCATORS,
    "Boronide": "/boronide",
}

ROOT = pathlib.Path(__file__).resolve().parent
ENV = ROOT / ".env"
TMP = ROOT / "bot_tmp"
TMP.mkdir(exist_ok=True)
CONFIG_FILE = ROOT / "configs.json"
SERVERS_FILE = ROOT / "servers.json"
PREMIUM_WHITELIST_FILE = ROOT / "whitelist.json"
EMBEDDED_DEOBF = ROOT / "deobf" / "deob.py"
FULCRUM_DIR = ROOT / "fulcrum"
FULCRUM_CLI = FULCRUM_DIR / "fulcrum_cli.py"
RELUA_TOOLS = ROOT / "luwave_luaq"
RELUA_RUNNER = RELUA_TOOLS / "runner.py"
PREMIUM_MAX_UPLOAD = 25 * 1024 * 1024
MEMBER_COUNTS: dict[int, tuple[float, int]] = {}
BOT_COMMANDS = {
    ".set", ".stats", ".luraphdeobf", ".ib1deobf", ".luraphdumper", ".mvdeobf",
    ".fivem", ".deobf", ".detect", ".beautify", ".rename", ".help", ".get",
    ".cfg", ".goofy", ".dump",
}


def _is_luraph_v147(source: str) -> bool:
    """Detect whether the source can be handled by the v14.7 backend."""
    try:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from luauvmp import luraph_loader
        report = luraph_loader.diagnose(source)
        return bool(report.get("detected")) and report.get("layout") in {
            "single-stream-zstd",
            "two-stream-zstd",
            "two-stream-legacy",
        }
    except Exception:
        return False

# Cooldown tracking for free users: {user_id: unix_timestamp}
DEOBF_COOLDOWNS = {}
DEOBF_COOLDOWN_SECONDS = 60 * 60  # 1 hour for free deobfuscation

URL_RE = re.compile(r"https?://[^\s<>()]+", re.I)
OK_EXT = (".lua", ".luau", ".txt")
UA = "Mozilla/5.0 (compatible; Local V3 GAY-LOGGER 3000)"

EMBED_COLOR = discord.Colour.from_rgb(48, 48, 48)

# Branding prepended to deobfuscated outputs.
BRAND_HEADER = (
    "-- made by Claude & Kimi K-3\n"
    "-- deobfuscated @ dsc.gg/6vms\n"
    "\n"
)


def _brand(output: str) -> str:
    """Prepend the branding header once (the Fulcrum engine may already add it)."""
    if output.lstrip().startswith("-- made by Claude & Kimi K-3"):
        return output
    return BRAND_HEADER + output


def _env(key: str, default: str = "") -> str:
    if ENV.is_file():
        try:
            for line in ENV.read_text(encoding="utf-8").splitlines():
                line = line.strip()

                if line and not line.startswith("#") and "=" in line:
                    name, _, value = line.partition("=")

                    if name.strip() == key:
                        return value.strip().strip('"').strip("'")

        except OSError:
            pass

    return os.environ.get(key, default)


try:
    OWNER_ID = int(_env("OWNER_ID", "1544295909863591957") or "1544295909863591957")
except ValueError:
    OWNER_ID = 1544295909863591957

try:
    MIN_SERVER_MEMBERS = max(0, int(_env("MIN_SERVER_MEMBERS", "50") or "50"))
except ValueError:
    MIN_SERVER_MEMBERS = 50

SMALL_SERVER_MESSAGE = _env(
    "SMALL_SERVER_MESSAGE",
    f"get your server upto {MIN_SERVER_MEMBERS}+ members maboii",
)


def _load_configs() -> dict:
    try:
        return (
            json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if CONFIG_FILE.is_file()
            else {}
        )
    except (OSError, json.JSONDecodeError):
        return {}


def _load_configs_from(path: pathlib.Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_configs(configs: dict) -> None:
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(configs, indent=2),
        encoding="utf-8",
    )
    tmp.replace(CONFIG_FILE)


CONFIGS = _load_configs()
SERVER_CHANNELS = _load_configs_from(SERVERS_FILE) if SERVERS_FILE.is_file() else {}


def _server_channel_id(guild: discord.Guild | None) -> int:
    if guild is None:
        return 0
    try:
        return int(SERVER_CHANNELS.get(str(guild.id), 0) or 0)
    except (TypeError, ValueError):
        return 0


def _reload_server_data() -> None:
    """Re-read servers.json so changes made by other bot processes are kept."""
    data = _load_configs_from(SERVERS_FILE)
    if data:
        SERVER_CHANNELS.clear()
        SERVER_CHANNELS.update(data)


def _save_server_data() -> None:
    tmp = SERVERS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(SERVER_CHANNELS, indent=2), encoding="utf-8")
    tmp.replace(SERVERS_FILE)


def _whitelisted_servers() -> set[int]:
    values = SERVER_CHANNELS.get("whitelist", [])
    return {int(value) for value in values} if isinstance(values, list) else set()


def _shared_invites() -> dict[str, str]:
    value = SERVER_CHANNELS.get("invites", {})
    return dict(value) if isinstance(value, dict) else {}


def _set_server_channel_id(guild: discord.Guild, channel_id: int) -> None:
    _reload_server_data()
    if channel_id:
        SERVER_CHANNELS[str(guild.id)] = int(channel_id)
    else:
        SERVER_CHANNELS.pop(str(guild.id), None)
    _save_server_data()


def _load_premium_users() -> set[int]:
    try:
        data = json.loads(PREMIUM_WHITELIST_FILE.read_text(encoding="utf-8"))
        values = data.get("users", []) if isinstance(data, dict) else []
        return {int(value) for value in values} | {OWNER_ID}
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return {OWNER_ID}


def _save_premium_users(user_ids: set[int]) -> None:
    payload = {"users": sorted({OWNER_ID, *user_ids})}
    tmp = PREMIUM_WHITELIST_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(PREMIUM_WHITELIST_FILE)


PREMIUM_USERS = _load_premium_users()

TOKEN = _env("DISCORD_TOKEN")
PASTEFY_TOKEN = _env("PASTEFY_TOKEN")
SIXVMS_API_KEY = _env("SIXVMS_API_KEY")


def _configured_tokens() -> list[str]:
    """Read an arbitrary number of bot tokens from BOT_TOKENS or DISCORD_TOKEN."""
    if os.environ.get("BOT_MULTI_CHILD") == "1":
        raw = os.environ.get("DISCORD_TOKEN", "")
    else:
        raw = _env("BOT_TOKENS") or _env("DISCORD_TOKEN")
    # Commas, semicolons, spaces, and newlines are accepted as separators.
    return list(dict.fromkeys(token.strip().strip('"').strip("'")
                              for token in re.split(r"[,;\s]+", raw)
                              if token.strip().strip('"').strip("'")))

try:
    CHANNEL_ID = int(_env("CHANNEL_ID", "0"))
except ValueError:
    CHANNEL_ID = 0

PREFIX = _env("PREFIX", ".l")

try:
    TIMEOUT = int(_env("TIMEOUT", "800"))
except ValueError:
    TIMEOUT = 800

try:
    MAX_DL = int(_env("MAX_DL", str(8 * 1024 * 1024)))
except ValueError:
    MAX_DL = 8 * 1024 * 1024

# LuaQ 2.7 stream builds fetch their payload keys from a remote key server, so the
# LuaQ button runs the runner with --live. RELUA_TIMEOUT is the runner's own budget
# (it salvages the streamed trace when it runs out); the bot waits a bit longer.
try:
    RELUA_TIMEOUT = max(30, min(int(_env("RELUA_TIMEOUT", "240")), 780))
except ValueError:
    RELUA_TIMEOUT = 240
RELUA_LIVE = _env("RELUA_LIVE", "1").strip().lower() not in {"0", "false", "off", "no"}
RELUA_LOG_ZIP_LIMIT = 8 * 1024 * 1024

# Voltfuscator deobfuscator (voltdeob): the `voltdeob/` folder from voltdeob_v3.zip next to bot.py.
# It runs three engines in order: inner bytecode-VM decompiler (*.source.lua), layer-1 devirt
# (*.devirt.lua) and the sandbox run (*.recovered.lua). Big classic-VM scripts can take many
# minutes, so VOLT_TIMEOUT is capped below the panel's 850 s budget.
VOLTDEOB_DIR = pathlib.Path(_env("VOLTDEOB_DIR") or (ROOT / "voltdeob"))
VOLTDEOB_CLI = VOLTDEOB_DIR / "voltdeob.py"
try:
    VOLT_TIMEOUT = max(60, min(int(_env("VOLT_TIMEOUT", "780")), 800))
except ValueError:
    VOLT_TIMEOUT = 780


def _resolve_tool(
    env_name: str,
    names: tuple[str, ...],
) -> pathlib.Path:

    configured = _env(env_name, "").strip()

    candidates = []

    if configured:
        candidates.append(pathlib.Path(configured))

    for name in names:
        candidates.append(ROOT / name)

        found = shutil.which(name)

        if found:
            candidates.append(pathlib.Path(found))

    seen = set()

    for candidate in candidates:
        try:
            path = candidate.expanduser()

            if not path.is_absolute():
                path = (ROOT / path).resolve()
            else:
                path = path.resolve()

            key = str(path)

            if key in seen:
                continue

            seen.add(key)

            if path.is_file():

                if os.name != "nt" and not os.access(path, os.X_OK):
                    try:
                        path.chmod(
                            path.stat().st_mode | 0o111
                        )
                    except OSError:
                        pass

                if os.name == "nt" or os.access(path, os.X_OK):
                    return path

        except OSError:
            continue

    raise FileNotFoundError(
        f"{env_name} runtime not found. Expected one of: "
        + ", ".join(
            str(ROOT / n)
            for n in names
        )
    )


try:
    LUTE = _resolve_tool(
        "LUTE_BIN",
        ("lute.exe", "lute")
        if sys.platform == "win32"
        else ("lute", "lute.exe"),
    )
except FileNotFoundError:
    LUTE = pathlib.Path(
        _env("LUTE_BIN", "lute")
    )


try:
    LUNE = _resolve_tool(
        "LUNE_BIN",
        ("lune.exe", "lune")
        if sys.platform == "win32"
        else ("lune", "lune.exe"),
    )
except FileNotFoundError:
    LUNE = pathlib.Path(
        _env("LUNE_BIN", "lune")
    )


try:
    LUAJIT = _resolve_tool(
        "LUAJIT_BIN",
        ("luajit.exe", "luajit")
        if sys.platform == "win32"
        else ("luajit", "luajit.exe"),
    )
except FileNotFoundError:
    LUAJIT = pathlib.Path(_env("LUAJIT_BIN", "luajit"))


def _resolve_java() -> str | None:
    """Resolve Java binary from JAVA_BIN, bundled jre/, or system PATH."""
    try:
        return str(
            _resolve_tool(
                "JAVA_BIN",
                ("jre/bin/java.exe", "jre/bin/java", "java.exe", "java")
                if sys.platform == "win32"
                else ("jre/bin/java", "java"),
            )
        )
    except FileNotFoundError:
        return shutil.which("java")


def _ensure_posix_exec_bits() -> None:
    """Restore executable permissions on bundled Linux tools after upload/clone."""
    if os.name == "nt":
        return
    candidates = [
        ROOT / "lute",
        ROOT / "lune",
        ROOT / "luajit",
        ROOT / "luajit-legacy",
        ROOT / "lua5.4",
        ROOT / "luac5.4",
        ROOT / "luraph_dumper" / "lune",
        ROOT / "fivem_tools" / "luadec-5.2",
        ROOT / "fivem_tools" / "luadec-5.3",
        ROOT / "flowauth_runtime" / "bin" / "luau",
        ROOT / "deobf" / "bin" / "luau",
        ROOT / "deobf" / "bin" / "luau-ast",
        ROOT / "deobf" / "combined" / "legacy" / "bin" / "luau",
        ROOT / "deobf" / "combined" / "legacy" / "bin" / "luau-ast",
        ROOT / "deobf" / "compat" / "luraph_v15_1" / "bin" / "luau",
        ROOT / "deobf" / "compat" / "luraph_v15_1" / "bin" / "luau-ast",
    ]
    jre_bin = ROOT / "jre" / "bin"
    if jre_bin.is_dir():
        candidates.extend(p for p in jre_bin.iterdir() if p.is_file())
    for path in candidates:
        try:
            if path.is_file() and not os.access(path, os.X_OK):
                path.chmod(path.stat().st_mode | 0o111)
        except OSError:
            pass


MAIN_LUAU = ROOT / "main.luau"          # LOGGER V1 (6vms original engine)
MAIN_LUAU_V12 = ROOT / "main_v12.luau"  # LOGGER 1.2 (V1 env engine + post-processing)

LOGGER_ENGINES = {
    "v1": {"label": "LOGGER V1", "path": MAIN_LUAU},
    "v12": {"label": "LOGGER 1.2", "path": MAIN_LUAU_V12},
}


def _has_lua_body(text: str) -> bool:
    """Return whether text contains Lua code rather than comments/whitespace."""
    long_end = None
    for line in (text or "").splitlines():
        rest = line
        while rest:
            if long_end:
                end = rest.find(long_end)
                if end < 0:
                    rest = ""
                    continue
                rest = rest[end + len(long_end):]
                long_end = None
                continue
            start = re.search(r"--(\[=*)\[", rest)
            line_comment = rest.find("--")
            if line_comment >= 0 and (not start or line_comment < start.start()):
                rest = rest[:line_comment]
            if start and (line_comment < 0 or start.start() <= line_comment):
                rest = rest[start.end():]
                long_end = "]" + start.group(1)[1:] + "]"
                continue
            if rest.strip():
                return True
            break
    return False


def _preserve_partial_deobf(artifact_dir: pathlib.Path) -> pathlib.Path | None:
    """Copy the best non-empty generated Lua artifact to a stable path."""
    candidates = [
        artifact_dir / "deobfuscated.lua",
        artifact_dir / "program.decompiled.luau",
    ]
    candidates.extend(sorted(artifact_dir.rglob("*.deobf.luau")) if artifact_dir.exists() else [])
    for candidate in candidates:
        try:
            if not candidate.is_file():
                continue
            text = candidate.read_text(encoding="utf-8", errors="replace")
            if _has_lua_body(text):
                partial = artifact_dir / "partial_deobfuscated.lua"
                if candidate != partial:
                    partial.write_text(text, encoding="utf-8")
                return partial
        except OSError:
            continue
    return None


LOGGER_SETTINGS = {
    "hookOp": (
        "Capture operator activity and reconstructed expressions",
        True,
    ),
    "explore_funcs": (
        "Inspect code inside functions",
        True,
    ),
    "spy_exec_only": (
        "Only log executor-style calls and Roblox environment access",
        True,
    ),
    "minifier": (
        "Simplify reconstructed output",
        True,
    ),
    "inf_loops": (
        "Use the logger's bounded infinite-loop protection",
        True,
    ),
    "varRenamer": (
        "Enable recovered variable renaming (1.2: scope-aware renamer)",
        True,
    ),
    "raw": (
        "Use raw runtime output instead of logger transformations",
        False,
    ),
    "saveFails": (
        "Keep failed reconstruction artifacts",
        False,
    ),
    "env_index": (
        "Enable environment index tracking",
        False,
    ),
    "beautify": (
        "LOGGER 1.2: built-in beautifier (re-indent + spacing)",
        True,
    ),
    "syntax_fix": (
        "LOGGER 1.2: repair unclosed / broken lines so output compiles",
        True,
    ),
    "decoder": (
        "LOGGER 1.2: decode escaped strings, fold string.char / concat",
        True,
    ),
    "devirt": (
        "LOGGER 1.2: static env devirtualizer (getfenv()[x], constant pools)",
        True,
    ),
    "reconstruct": (
        "LOGGER 1.2: rebuild missing (nil) children, loops, defaults",
        True,
    ),
    "trace": (
        "LOGGER 1.2: behavior tracer timeline in the output header",
        True,
    ),
    "comments": (
        "LOGGER 1.2: explain each output line with a comment",
        True,
    ),
}


intents = discord.Intents.default()
intents.message_content = True

bot = discord.Client(intents=intents)
bot.started_at = datetime.now(timezone.utc)

queue: asyncio.Queue[dict] = asyncio.Queue()

http: aiohttp.ClientSession | None = None


def _user_config(user_id: int) -> dict:

    key = str(user_id)

    cfg = CONFIGS.setdefault(key, {})

    cfg.setdefault("prefix", PREFIX)
    cfg.setdefault("timeout", TIMEOUT)
    cfg.setdefault("max_dl", MAX_DL)
    cfg.setdefault("channel_id", CHANNEL_ID)

    logger = cfg.setdefault("logger", {})

    for setting, (_, default) in LOGGER_SETTINGS.items():
        logger.setdefault(setting, default)

    return cfg


def _cfg_embed(user_id: int) -> discord.Embed:

    cfg = _user_config(user_id)

    logger = cfg["logger"]

    lines = [
        "Configure your logger settings below.",
        "Changes are saved to your Discord user ID.",
        "",
    ]

    for setting, (
        description,
        _,
    ) in LOGGER_SETTINGS.items():

        lines.append(
            f"**{setting}**\n"
            f"{description}\n"
            f"`{setting}: "
            f"{'on' if logger[setting] else 'off'}`\n"
        )

    embed = discord.Embed(
        title="Local V3 — GAY-LOGGER 3000",
        description="\n".join(lines),
        colour=EMBED_COLOR,
    )

    embed.add_field(
        name="General",
        value=(
            f"`prefix: {cfg['prefix']}`  "
            f"`timeout: {cfg['timeout']}s`  "
            f"`max_dl: "
            f"{cfg['max_dl'] / 1024 / 1024:.1f} MB`  "
            f"`channel: "
            f"{cfg['channel_id'] or 'all'}`"
        ),
        inline=False,
    )

    embed.set_footer(
        text="Only the owner of this panel can change these settings."
    )

    return embed


async def _config_interaction_error(interaction: discord.Interaction, error: Exception):
    print(f"[config-error] {error}\n{traceback.format_exc()}")
    content = f"Configuration update failed: `{str(error)[:300]}`"
    if interaction.response.is_done():
        await interaction.followup.send(content, ephemeral=True)
    else:
        await interaction.response.send_message(content, ephemeral=True)


class ConfigModal(discord.ui.Modal, title="Logger runtime configuration"):
    prefix = discord.ui.TextInput(label="Command prefix", placeholder=".l", max_length=12, required=False)
    timeout = discord.ui.TextInput(label="Timeout seconds (5-800)", placeholder="800", max_length=3, required=False)
    max_dl = discord.ui.TextInput(label="Maximum input MB (1-64)", placeholder="8", max_length=2, required=False)
    channel_id = discord.ui.TextInput(label="Channel ID, or 'all'", placeholder="all", max_length=25, required=False)

    def __init__(self, owner_id: int):
        super().__init__()
        self.owner_id = owner_id

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("This configuration panel belongs to another user.", ephemeral=True)
            return
        try:
            cfg = _user_config(self.owner_id)
            prefix = str(self.prefix.value).strip()
            timeout = str(self.timeout.value).strip()
            max_dl = str(self.max_dl.value).strip()
            channel_id = str(self.channel_id.value).strip().lower()
            if prefix:
                if len(prefix) > 12 or any(char.isspace() for char in prefix):
                    raise ValueError("prefix must be short and contain no spaces")
                cfg["prefix"] = prefix
            if timeout:
                cfg["timeout"] = max(5, min(int(timeout), 800))
            if max_dl:
                cfg["max_dl"] = max(1, min(int(max_dl), 64)) * 1024 * 1024
            if channel_id:
                cfg["channel_id"] = 0 if channel_id == "all" else int(channel_id)
            _save_configs(CONFIGS)
            await interaction.response.send_message("Configuration saved and will apply to the next job.", ephemeral=True)
        except (OSError, TypeError, ValueError) as error:
            await _config_interaction_error(interaction, error)



def _logger_choice_embed(jobs: list[dict], picked: str | None = None) -> discord.Embed:
    names = ", ".join(f"`{job['name']}`" for job in jobs[:5])
    if len(jobs) > 5:
        names += f" (+{len(jobs) - 5} more)"
    embed = discord.Embed(
        title="Local V3 — Choose a Logger",
        description=(
            f"**File(s):** {names}\n"
            "Pick which environment logger should run your script."
        ),
        colour=EMBED_COLOR,
    )
    embed.add_field(
        name="LOGGER V1",
        value=(
            "The original 6vms logger (`main.luau`).\n"
            "• hookop expression capture (uses Lute)\n"
            "• raw env-log output, same as before\n"
            "• pick this if you want the classic output"
        ),
        inline=False,
    )
    embed.add_field(
        name="LOGGER 1.2 (new version)",
        value=(
            "V1 env engine + the 6vms Roblox API-dump core, plus:\n"
            "• behavior tracer (timeline + risk flags in the header)\n"
            "• nil reconstruction (missing children / remotes rebuilt)\n"
            "• built-in beautifier, variable renamer and syntax fixer\n"
            "• string decoder + static env devirtualizer\n"
            "• a comment explaining every output line"
        ),
        inline=False,
    )
    if picked:
        embed.set_footer(text=f"Queued with {LOGGER_ENGINES[picked]['label']}.")
    else:
        embed.set_footer(text="Only you can press these buttons. The panel expires in 60 seconds. Toggle options with .cfg")
    return embed


class LoggerChoiceView(discord.ui.View):

    def __init__(self, source_message: discord.Message, jobs: list[dict]):
        super().__init__(timeout=60)
        self.source_message = source_message
        self.jobs = jobs
        self.used = False
        self.panel_message: discord.Message | None = None
        for engine, style in (("v1", discord.ButtonStyle.secondary), ("v12", discord.ButtonStyle.success)):
            button = discord.ui.Button(
                label=LOGGER_ENGINES[engine]["label"] + (" (new version)" if engine == "v12" else ""),
                style=style,
                custom_id=f"logger_choice_{engine}_{source_message.id}",
            )

            async def callback(interaction: discord.Interaction, selected=engine):
                await self._choose(interaction, selected)

            button.callback = callback
            self.add_item(button)

    def _disable_all(self):
        for item in self.children:
            item.disabled = True

    async def on_timeout(self):
        if self.used:
            return
        self._disable_all()
        if self.panel_message is not None:
            try:
                expired = _logger_choice_embed(self.jobs)
                expired.set_footer(text="Panel expired — run the command again to pick a logger.")
                await self.panel_message.edit(embed=expired, view=self)
            except discord.HTTPException:
                pass

    async def _choose(self, interaction: discord.Interaction, engine: str):
        if interaction.user.id != self.source_message.author.id:
            await interaction.response.send_message("Only the original requester can use this panel.", ephemeral=True)
            return
        if self.used:
            await interaction.response.send_message("This panel has already been used.", ephemeral=True)
            return
        self.used = True
        self._disable_all()
        for job in self.jobs:
            job["engine"] = engine
            await queue.put(
                {
                    "message": self.source_message,
                    "job": job,
                }
            )
        await interaction.response.edit_message(embed=_logger_choice_embed(self.jobs, engine), view=self)
        await _react(
            self.source_message,
            "🕓",
        )
        self.stop()


class ConfigView(discord.ui.View):

    def __init__(self, owner_id: int):

        super().__init__(timeout=600)

        self.owner_id = owner_id

        self._make_buttons()


    def _make_buttons(self):

        logger = _user_config(
            self.owner_id
        )["logger"]

        for index, (
            setting,
            _,
        ) in enumerate(
            LOGGER_SETTINGS.items()
        ):

            state = logger[setting]

            button = discord.ui.Button(
                label=(
                    f"{setting}: "
                    f"{'on' if state else 'off'}"
                ),
                style=(
                    discord.ButtonStyle.success
                    if state
                    else discord.ButtonStyle.secondary
                ),
                row=index // 5,
            )

            async def callback(
                interaction: discord.Interaction,
                key=setting,
            ):
                await self._toggle(
                    interaction,
                    key,
                )

            button.callback = callback

            self.add_item(button)

        control_row = min(4, (len(LOGGER_SETTINGS) - 1) // 5 + 1)

        general = discord.ui.Button(
            label="General settings",
            style=discord.ButtonStyle.primary,
            row=control_row,
        )

        async def general_callback(interaction: discord.Interaction):
            await interaction.response.send_modal(ConfigModal(self.owner_id))

        general.callback = general_callback
        self.add_item(general)

        reset = discord.ui.Button(
            label="Reset",
            style=discord.ButtonStyle.danger,
            row=control_row,
        )

        async def reset_callback(
            interaction: discord.Interaction,
        ):

            if interaction.user.id != self.owner_id:

                await interaction.response.send_message(
                    "This config panel belongs to another user.",
                    ephemeral=True,
                )

                return

            CONFIGS.pop(
                str(interaction.user.id),
                None,
            )

            _user_config(
                interaction.user.id
            )

            try:
                _save_configs(CONFIGS)
                await interaction.response.edit_message(
                    embed=_cfg_embed(interaction.user.id),
                    view=ConfigView(interaction.user.id),
                )
            except (OSError, TypeError, ValueError) as error:
                await _config_interaction_error(interaction, error)

        reset.callback = reset_callback

        self.add_item(reset)


    async def interaction_check(
        self,
        interaction: discord.Interaction,
    ) -> bool:

        if interaction.user.id != self.owner_id:

            await interaction.response.send_message(
                "This config panel belongs to another user.",
                ephemeral=True,
            )

            return False

        return True


    async def _toggle(
        self,
        interaction: discord.Interaction,
        setting: str,
    ):

        cfg = _user_config(
            interaction.user.id
        )

        cfg["logger"][setting] = not cfg[
            "logger"
        ][setting]

        try:
            _save_configs(CONFIGS)
            await interaction.response.edit_message(
                embed=_cfg_embed(interaction.user.id),
                view=ConfigView(interaction.user.id),
            )
        except (OSError, TypeError, ValueError) as error:
            await _config_interaction_error(interaction, error)


async def _reply(
    message,
    *args,
    **kwargs,
):

    kwargs.setdefault(
        "mention_author",
        False,
    )

    try:
        return await message.reply(*args, **kwargs)
    except (discord.HTTPException, TypeError):
        pass

    fallback = dict(kwargs)
    fallback.pop("mention_author", None)
    for key in ("file", "files"):
        value = fallback.get(key)
        values = value if key == "files" and isinstance(value, (list, tuple)) else ([value] if value else [])
        for item in values:
            fp = getattr(item, "fp", None)
            if fp is not None and hasattr(fp, "seek"):
                try:
                    fp.seek(0)
                except (OSError, ValueError):
                    pass
    try:
        return await message.channel.send(*args, **fallback)
    except (discord.HTTPException, TypeError) as error:
        embed = fallback.get("embed")
        if embed is not None:
            text = "\n".join(
                part for part in (getattr(embed, "title", None), getattr(embed, "description", None)) if part
            )
            try:
                return await message.channel.send(content=text[:1900] or "The operation completed.")
            except (discord.HTTPException, TypeError) as second:
                error = second
        await _report_blocked_reply(message, error)
        return None


async def _report_blocked_reply(message, error: Exception) -> None:
    """The bot could not post in this channel (usually a 403 / Missing Permissions).
    Log it clearly and tell the requester by DM, instead of failing silently."""
    channel = message.channel
    name = getattr(channel, "name", "DM")
    print(f"[perms] cannot send in #{name} ({getattr(channel, 'id', '?')}): {error}")
    if getattr(message, "guild", None) is not None:
        me = message.guild.me
        if me is not None:
            perms = channel.permissions_for(me)
            missing = [label for label, ok in (
                ("Send Messages", perms.send_messages),
                ("Embed Links", perms.embed_links),
                ("Attach Files", perms.attach_files),
                ("Read Message History", perms.read_message_history),
            ) if not ok]
            if missing:
                print(f"[perms] missing in #{name}: {', '.join(missing)}")
    try:
        await message.author.send(
            f"I couldn't reply in <#{getattr(channel, 'id', 0)}>. "
            "Ask a server admin to give the bot Send Messages, Embed Links, Attach Files and "
            "Read Message History in that channel, then try again."
        )
    except (discord.HTTPException, AttributeError):
        pass

async def _react(
    message,
    emoji: str,
):

    try:
        await message.add_reaction(emoji)
    except discord.HTTPException:
        pass


async def _unreact(
    message,
    emoji: str,
):

    try:
        await message.remove_reaction(
            emoji,
            bot.user,
        )
    except discord.HTTPException:
        pass


DOWNLOAD_TIMEOUT = 180  # seconds, total time allowed for a link download


async def _read_limited(response, limit: int) -> bytes:
    """Read the whole body, up to `limit` bytes. StreamReader.read(n) returns
    only what is buffered so far (often a few KB), so it must be looped."""
    chunks = []
    total = 0
    async for chunk in response.content.iter_chunked(65536):
        chunks.append(chunk)
        total += len(chunk)
        if total > limit:
            break
    return b"".join(chunks)


def _raw_url(url: str) -> str:

    match = re.match(
        r"https?://github\.com/([^/]+/[^/]+)/blob/(.+)",
        url,
        re.I,
    )

    if match:
        return (
            f"https://raw.githubusercontent.com/"
            f"{match.group(1)}/{match.group(2)}"
        )

    match = re.match(
        r"https?://pastebin\.com/(?!raw/)"
        r"([A-Za-z0-9]+)$",
        url,
        re.I,
    )

    if match:
        return (
            f"https://pastebin.com/raw/"
            f"{match.group(1)}"
        )

    match = re.match(
        r"https?://gist\.github\.com/([^/]+/[0-9a-f]+)/?$",
        url,
        re.I,
    )

    if match:
        return f"https://gist.githubusercontent.com/{match.group(1)}/raw"

    match = re.match(
        r"https?://pastefy\.app/([A-Za-z0-9]+)/?$",
        url,
        re.I,
    )

    if match:
        return f"https://pastefy.app/{match.group(1)}/raw"

    return url


def _clean_diagnostic(value: str, limit: int = 12000) -> str:
    """Keep useful runtime output while removing terminal color escapes."""

    value = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", value or "")
    value = value.replace("\r\n", "\n").replace("\r", "\n").strip()

    if len(value) > limit:
        return value[:limit] + "\n… diagnostic truncated …"

    return value or "logger failed without a diagnostic"


def _code_preview(value: str, limit: int = 900) -> str:
    value = value.replace("```", "`​`​`")

    if len(value) > limit:
        value = value[:limit] + "\n… preview truncated …"

    return f"```lua\n{value}\n```"


async def _pastefy(content: str, title: str) -> str | None:
    """Upload content to Pastefy and return a usable raw URL."""

    if not PASTEFY_TOKEN or http is None:
        print("[Pastefy] Missing PASTEFY_TOKEN or HTTP session.")
        return None

    url = "https://pastefy.app/api/v2/paste"

    headers = {
        "Authorization": f"Bearer {PASTEFY_TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    payload = {
        "title": title[:120],
        "content": content,
        "type": "PASTE",
        "visibility": "UNLISTED",
        "encrypted": False,
    }

    try:
        async with http.post(
            url,
            headers=headers,
            json=payload,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as response:

            body = await response.text()

            try:
                data = json.loads(body)
            except json.JSONDecodeError:
                data = {}

            if response.status >= 400:
                print(
                    f"[Pastefy] HTTP {response.status}: "
                    f"{body[:1000]}"
                )
                return None

            paste = (
                data.get("paste", {})
                if isinstance(data, dict)
                else {}
            )

            if not isinstance(paste, dict):
                paste = {}

            raw_url = paste.get("raw_url")

            if isinstance(raw_url, str) and raw_url:
                if raw_url.startswith("/"):
                    return f"https://pastefy.app{raw_url}"

                return raw_url

            paste_id = paste.get("id")

            if paste_id:
                return (
                    "https://pastefy.app/api/v2/paste/"
                    f"{paste_id}/raw"
                )

            print(
                "[Pastefy] Upload succeeded but no raw URL "
                f"was returned: {body[:1000]}"
            )

    except (aiohttp.ClientError, asyncio.TimeoutError) as error:
        print(f"[Pastefy] Request failed: {error}")

    except (ValueError, TypeError) as error:
        print(f"[Pastefy] Response error: {error}")

    return None


def _result_embed(
    filename: str,
    output: str,
    raw_url: str | None,
) -> discord.Embed:
    embed = discord.Embed(
        title="Local V3 — Logger Complete",
        description=f"**File:** `{filename}`\n\n{_code_preview(output)}",
        colour=discord.Colour.green(),
    )

    if raw_url:
        embed.add_field(name="Raw preview", value=f"[Open raw Pastefy link]({raw_url})", inline=False)
    else:
        embed.add_field(
            name="Raw preview",
            value="Pastefy is not configured or the upload failed.",
            inline=False,
        )

    return embed


DUMP_HOOK = """local originalconcat = table.concat
local originalprint = print

table.concat = function(tablelist, separator, startpos, endpos)
    local combined = originalconcat(tablelist, separator, startpos, endpos)

    if type(tablelist) == "table" then
        local count = #tablelist
        if count > 1 then
            originalprint("Merged", count, "items into:", combined)
        else
            originalprint(combined)
        end
    else
        originalprint(combined)
    end

    return combined
end

"""


def _lua_quote(value: str) -> str:
    escapes = {
        "\\": "\\\\",
        '"': '\\"',
        "\a": "\\a",
        "\b": "\\b",
        "\f": "\\f",
        "\n": "\\n",
        "\r": "\\r",
        "\t": "\\t",
        "\v": "\\v",
    }
    pieces = ['"']
    for character in value:
        codepoint = ord(character)
        if character in escapes:
            pieces.append(escapes[character])
        elif codepoint < 32 or codepoint == 127:
            pieces.append(f"\\{codepoint:03d}")
        else:
            pieces.append(character)
    pieces.append('"')
    return "".join(pieces)


def _format_dump_output(output: str) -> str:
    """Render captured concat values in the project's constants.lua style."""
    values = output.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if values and values[-1] == "":
        values.pop()
    counts = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    values = list(dict.fromkeys(values))

    lines = [
        "-- This file was generated by Local V3 .dump (LuaJIT)",
        "",
        "return {",
        "    protos = {",
        "        [0] = {",
        "            strings = {",
    ]
    for index, value in enumerate(values):
        suffix = f", -- x{counts[value]}" if counts[value] > 1 else ","
        lines.append(f"                [{index}] = {_lua_quote(value)}{suffix}")
    lines.extend([
        "            },",
        "        },",
        "    },",
        "}",
        "",
    ])
    return "\n".join(lines)


def _run_local_dump(input_path: pathlib.Path, timeout: int, max_output: int) -> tuple[bool, str]:
    """Run the source locally under LuaJIT with CPU, file, and output limits."""
    runtime = LUAJIT.resolve() if LUAJIT.exists() else LUAJIT
    if not pathlib.Path(runtime).is_file():
        return False, f"LuaJIT not found: {runtime}. Set LUAJIT_BIN in .env."

    script_path = input_path.with_name(input_path.stem + "_dump_runner.lua")
    try:
        script_path.write_text(DUMP_HOOK + input_path.read_text(encoding="utf-8", errors="ignore"), encoding="utf-8")
        output_path = input_path.with_name(input_path.stem + "_dump_stdout.txt")

        def _limits():
            if os.name != "posix":
                return
            import resource
            cpu = max(1, int(timeout))
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
            resource.setrlimit(resource.RLIMIT_FSIZE, (max_output, max_output))
            resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))

        process = subprocess.Popen(
            [str(runtime), str(script_path)],
            cwd=str(ROOT),
            env=os.environ.copy(),
            stdout=output_path.open("wb"),
            stderr=subprocess.PIPE,
            preexec_fn=_limits if os.name == "posix" else None,
        )
        try:
            _, stderr = process.communicate(timeout=max(5, int(timeout)) + 5)
        except subprocess.TimeoutExpired:
            process.kill()
            _, stderr = process.communicate()
            return False, f"LuaJIT timed out after {timeout} seconds"

        raw_output = output_path.read_bytes()[:max_output + 1]
        if len(raw_output) > max_output:
            return False, f"LuaJIT output exceeded the {max_output // 1024} KiB limit"
        output = raw_output.decode("utf-8", "replace")
        diagnostic = (stderr or b"").decode("utf-8", "replace").strip()
        if process.returncode != 0:
            return False, _clean_diagnostic(diagnostic or output or f"LuaJIT exited with code {process.returncode}")
        return True, output
    except OSError as error:
        return False, f"failed to start LuaJIT: {error}"
    finally:
        script_path.unlink(missing_ok=True)
        try:
            output_path.unlink(missing_ok=True)
        except UnboundLocalError:
            pass


async def _handle_dump(message: discord.Message):
    jobs = await _jobs(message)
    if not jobs:
        await _reply(message, "Attach a `.lua`/`.txt` file or include a script URL with `.dump`.")
        return

    await _react(message, "⏳")
    try:
        for job in jobs:
            input_path = None
            try:
                source = await _source({**job, "max_dl": MAX_DL})
                stamp = f"{int(time.time() * 1000)}_{os.getpid()}_{id(job)}"
                input_path = TMP / f"{stamp}.lua"
                input_path.write_text(source, encoding="utf-8")
                ok, result = await asyncio.to_thread(
                    _run_local_dump,
                    input_path,
                    max(5, min(job.get("timeout", TIMEOUT), 800)),
                    min(job.get("max_dl", MAX_DL) * 2, 16 * 1024 * 1024),
                )
                if not ok:
                    raw_url = await _pastefy(result, f"{job['name']} dump error")
                    await _reply(message, embed=_error_embed("Local V3 — LuaJIT Dump Failed", job["name"], result, raw_url))
                    continue

                output = result or "(script completed without output)"
                formatted_output = _format_dump_output(output)
                output_name = re.sub(r"\.(lua|txt)$", "", job["name"], flags=re.I) + ".dump.lua"
                raw_url = await _pastefy(formatted_output, output_name)
                embed = discord.Embed(
                    title="Local V3 — LuaJIT Dump Complete",
                    description=f"**File:** `{job['name']}`\n\n{_code_preview(formatted_output, 3500)}",
                    colour=discord.Colour.green(),
                )
                embed.add_field(name="Runtime", value="LuaJIT (local)", inline=True)
                if raw_url:
                    embed.add_field(name="Full output", value=f"[Open raw Pastefy link]({raw_url})", inline=False)
                await _reply(
                    message,
                    embed=embed,
                    file=discord.File(io.BytesIO(formatted_output.encode("utf-8")), filename=output_name),
                )
            except (asyncio.TimeoutError, ValueError, OSError) as error:
                await _reply(message, f"`.dump` failed for `{job['name']}`: `{str(error)[:400]}`")
            except Exception as error:
                await _reply(message, f"`.dump` failed for `{job['name']}`: `{str(error)[:400]}`")
            finally:
                if input_path is not None:
                    input_path.unlink(missing_ok=True)
    finally:
        await _unreact(message, "⏳")


def _error_embed(
    title: str,
    filename: str,
    diagnostic: str,
    raw_url: str | None = None,
) -> discord.Embed:
    embed = discord.Embed(
        title=title,
        description=(
            f"**File:** `{filename}`\n\n"
            f"**Actual error:**\n{_code_preview(diagnostic, 3000)}"
        ),
        colour=discord.Colour.red(),
    )

    if raw_url:
        embed.add_field(name="Full raw diagnostic", value=f"[Open raw Pastefy link]({raw_url})", inline=False)

    return embed


async def _send_api_result(send, filename: str, title: str, output: str, payload: dict | None = None):
    output = output.strip() + "\n"
    raw_url = await _pastefy(output, filename)
    embed = discord.Embed(
        title=title,
        description=f"**File:** `{filename}`\n\n{_code_preview(output, 3500)}",
        colour=discord.Colour.green(),
    )
    if payload:
        info = payload.get("obfuscator") or payload.get("detector") or payload.get("detected")
        if isinstance(info, str) and info:
            embed.add_field(name="Detected", value=info[:1024], inline=True)
    if raw_url:
        embed.add_field(name="Full output", value=f"[Open raw Pastefy link]({raw_url})", inline=False)
    try:
        return await send(
            embed=embed,
            file=discord.File(io.BytesIO(output.encode("utf-8")), filename=re.sub(r"\.(lua|luau|txt)$", "", filename, flags=re.I) + ".lua"),
        )
    except (discord.HTTPException, TypeError):
        return await send(embed=embed)


async def _run_local_action(message, label: str, path: str, code: str | None = None, filename: str = "script.lua", send=None):
    sender = send or message.channel.send
    if code is None:
        jobs = await _jobs(message)
        if not jobs:
            await _reply(message, f"Attach a `.lua`, `.luau`, or `.txt` file with `.deobf {label}`.")
            return
        try:
            code = await _source({**jobs[0], "max_dl": MAX_DL})
            filename = jobs[0]["name"]
        except Exception as error:
            await _reply(message, f"Could not read input: `{str(error)[:400]}`")
            return
    if http is None:
        await _reply(message, "The 6Vms HTTP client is not ready yet.")
        return
    await _react(message, "⏳")
    try:
        client = SixVmsApiClient(http, SIXVMS_API_KEY)
        if path == "/detect":
            output, payload = await client.detect(code, filename, TIMEOUT)
        elif path == "/beautify":
            output, payload = await client.beautify(code, filename, TIMEOUT)
        elif path == "/rename":
            output, payload = await client.rename(code, filename, TIMEOUT)
        else:
            output, payload = await client.call(path, code, filename, TIMEOUT)
        await _send_api_result(sender, filename, f"6Vms — {label} Complete", output, payload)
    except Exception as error:
        await _reply(message, f"6Vms `{label}` failed: `{str(error)[:500]}`")
    finally:
        await _unreact(message, "⏳")


def _relua_side_logs(output_path: pathlib.Path) -> list[pathlib.Path]:
    """Streamed side channels the bridged runner writes next to its output."""
    base = output_path.with_suffix("")
    return [pathlib.Path(f"{base}.{chan}.log") for chan in ("trace", "net", "guard", "debug")]


def _run_relua_tool(
    mode: str,
    input_path: pathlib.Path,
    output_path: pathlib.Path,
    timeout: int,
    live: bool = False,
) -> tuple[bool, str]:
    if not RELUA_RUNNER.is_file():
        return False, f"LuaQ/Luwave runner not found: {RELUA_RUNNER}"
    command = [sys.executable, str(RELUA_RUNNER), mode, str(input_path), str(output_path),
               "--timeout", str(int(timeout))]
    if live and mode == "luaq":
        command.append("--live")
    try:
        result = subprocess.run(
            command,
            cwd=str(RELUA_TOOLS),
            env=os.environ.copy(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            # the runner stops itself at `timeout` and salvages the trace; this is a backstop
            timeout=int(timeout) + 30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "LuaQ/Luwave processing timed out."
    except OSError as error:
        return False, f"Could not start the Python LuaQ/Luwave processor: {error}"
    if result.returncode != 0:
        return False, _clean_diagnostic(result.stdout or "processor failed")[-1800:]
    if not output_path.is_file() or output_path.stat().st_size == 0:
        return False, _clean_diagnostic(result.stdout or "processor returned empty output")[-1800:]
    if output_path.stat().st_size > PREMIUM_MAX_UPLOAD:
        output_path.unlink(missing_ok=True)
        return False, "Processor output exceeded the 25 MB attachment limit."
    return True, "completed"


def _relua_logs_zip(output_path: pathlib.Path, base: str) -> tuple[bytes | None, list[str]]:
    """Zip the non-empty side logs. Returns (zip bytes or None, list of included names)."""
    logs = [path for path in _relua_side_logs(output_path) if path.is_file() and path.stat().st_size > 0]
    if not logs:
        return None, []
    buffer = io.BytesIO()
    names = []
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in logs:
            name = f"{base}.{path.name.rsplit('.', 2)[-2]}.log"
            archive.write(path, name)
            names.append(name)
    data = buffer.getvalue()
    return (data if len(data) <= RELUA_LOG_ZIP_LIMIT else None), names


async def _run_relua_action(message, label: str, mode: str, send=None) -> None:
    sender = send or message.channel.send
    jobs = await _jobs(message)
    if not jobs:
        await sender(content="Attach or reply to a `.lua`, `.luau`, or `.txt` source before selecting this tool.")
        return

    job = jobs[0]
    max_dl = min(_user_config(message.author.id).get("max_dl", MAX_DL), PREMIUM_MAX_UPLOAD)
    if job.get("attachment") is not None and job["attachment"].size > max_dl:
        await sender(content=f"That upload is too large; your current input limit is {max_dl // (1024 * 1024)} MB.")
        return

    stamp = f"{int(time.time() * 1000)}_{os.getpid()}_{id(job)}_{mode}"
    input_path = TMP / f"{stamp}.lua"
    output_path = TMP / f"{stamp}.out.lua"
    live = RELUA_LIVE and mode == "luaq"
    await _react(message, "⏳")
    try:
        source = await _source({**job, "max_dl": max_dl})
        input_path.write_text(source, encoding="utf-8")
        ok, detail = await asyncio.to_thread(
            _run_relua_tool,
            mode,
            input_path,
            output_path,
            RELUA_TIMEOUT,
            live,
        )
        if not ok:
            await sender(content=f"{label} failed: `{detail[:1500]}`")
            return
        output = output_path.read_text(encoding="utf-8", errors="replace")
        base = re.sub(r"\.(lua|luau|txt)$", "", job["name"], flags=re.I)
        output = output.strip() + "\n"
        embed = discord.Embed(
            title=f"{label} Complete",
            description=f"**File:** `{job['name']}`\n\n{_code_preview(output)}",
            colour=discord.Colour.green(),
        )
        if mode == "luaq":
            embed.add_field(name="Key server", value="live fetch on" if live else "offline (RELUA_LIVE=0)", inline=True)
        files = [discord.File(io.BytesIO(output.encode("utf-8")), filename=f"{base}.{mode}.deobf.lua")]
        logs_zip, log_names = _relua_logs_zip(output_path, base)
        if logs_zip is not None:
            files.append(discord.File(io.BytesIO(logs_zip), filename=f"{base}.{mode}.logs.zip"))
            embed.add_field(name="Logs", value=", ".join(f"`{n.rsplit('.', 2)[-2]}`" for n in log_names)[:1024], inline=True)
        elif log_names:
            embed.add_field(name="Logs", value="too large to attach", inline=True)
        try:
            await sender(embed=embed, files=files)
        except (discord.HTTPException, TypeError):
            await sender(embed=embed, file=files[0])
    except Exception as error:
        await sender(content=f"{label} failed: `{str(error)[:1000]}`")
    finally:
        input_path.unlink(missing_ok=True)
        output_path.unlink(missing_ok=True)
        for path in _relua_side_logs(output_path):
            path.unlink(missing_ok=True)
        await _unreact(message, "⏳")


def _run_local_luraph_dumper(
    input_path: pathlib.Path,
    output_path: pathlib.Path,
    timeout: int = 300,
) -> tuple[bool, str]:
    wrapper = ROOT / "luraph_dumper.py"
    if not wrapper.is_file():
        return False, f"local Luraph dumper wrapper not found: {wrapper}"
    try:
        result = subprocess.run(
            [
                sys.executable,
                str(wrapper),
                str(input_path),
                "--output",
                str(output_path),
            ],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=max(30, min(int(timeout), 800)),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "local Luraph dumper timed out"
    except OSError as error:
        return False, f"failed to start local Luraph dumper: {error}"
    if result.returncode != 0 or not output_path.is_file() or output_path.stat().st_size == 0:
        return False, _clean_diagnostic(result.stdout or "local Luraph dumper failed")[-1800:]
    return True, result.stdout[-1800:] if result.stdout else "completed"


async def _handle_luraph_dumper(message: discord.Message) -> None:
    """Run the user-supplied local Luraph Dumper source. This command has no cooldown and does not call Local."""
    jobs = await _jobs(message)
    if not jobs:
        await _reply(
            message,
            "Attach or reply to a `.lua`, `.luau`, or `.txt` source before using `.luraphdumper`.",
        )
        return

    job = jobs[0]
    if job.get("attachment") is not None and job["attachment"].size > PREMIUM_MAX_UPLOAD:
        await _reply(message, "That upload is too large; the command limit is 25 MB.")
        return

    input_path = TMP / f"{int(time.time() * 1000)}_{os.getpid()}_{id(job)}_luraphdumper.lua"
    output_path = TMP / f"{input_path.stem}_out.lua"
    await _react(message, "⏳")
    try:
        input_path.write_text(
            await _source({**job, "max_dl": PREMIUM_MAX_UPLOAD}),
            encoding="utf-8",
        )
        ok, detail = await asyncio.to_thread(
            _run_local_luraph_dumper,
            input_path,
            output_path,
            min(TIMEOUT, 800),
        )
        if not ok:
            await _reply(message, f"Luraph Dumper failed: `{detail[:1500]}`")
            return

        data = output_path.read_bytes()
        filename = re.sub(
            r"\.(lua|luau|txt)$", "", job["name"], flags=re.I
        ) + ".luraphdumper.lua"
        embed = discord.Embed(
            title="Luraph Dumper Complete",
            description=f"**File:** `{job['name']}`\n\n{_code_preview(data.decode('utf-8', 'ignore'))}",
            colour=discord.Colour.green(),
        )
        await message.channel.send(
            embed=embed,
            file=discord.File(io.BytesIO(data), filename=filename),
        )
    except Exception as error:
        await _reply(message, f"Luraph Dumper failed: `{str(error)[:1000]}`")
    finally:
        input_path.unlink(missing_ok=True)
        output_path.unlink(missing_ok=True)
        await _unreact(message, "⏳")


async def _handle_moonveil_deobf(message: discord.Message) -> None:
    jobs = await _jobs(message)
    if not jobs:
        await _reply(message, "Attach or reply to a `.lua`, `.luau`, or `.txt` source before using `.mvdeobf`.")
        return
    try:
        source = await _source({**jobs[0], "max_dl": PREMIUM_MAX_UPLOAD})
    except Exception as error:
        await _reply(message, f"`.mvdeobf` failed: `{str(error)[:1000]}`")
        return
    detection = detect_moonveil(source)
    if not detection.detected:
        await _reply(message, "MoonVeil was not detected by the local regex detector.")
        return
    await _handle_premium_deobf(message, "luraph_v15", "MoonVeil", sanitize_moonveil=True)


def _get_cooldown_remaining(user_id: int) -> int:
    """Get remaining cooldown seconds, or 0 if off cooldown."""
    last_use = DEOBF_COOLDOWNS.get(user_id, 0)
    now = time.time()
    remaining = int(last_use + DEOBF_COOLDOWN_SECONDS - now)
    return max(0, remaining)


async def _handle_premium_deobf(message: discord.Message, plugin: str, label: str, sanitize_moonveil: bool = False) -> None:
    user_id = message.author.id
    
    # Check if user is premium
    is_premium = user_id in PREMIUM_USERS
    
    # Check cooldown for non-premium users
    if not is_premium:
        remaining = _get_cooldown_remaining(user_id)
        if remaining > 0:
            hours = remaining // 3600
            minutes = (remaining % 3600) // 60
            embed = discord.Embed(
                title="Command on Cooldown",
                description=(
                    f"You can use this command again in **{hours}h {minutes}m**.\n\n"
                    "To have **no cooldown**, consider premium access:\n\n"
                    "Premium access is **$15**. Join [the Local server](https://dsc.gg/local) "
                    "and contact **6vf0** to purchase access."
                ),
                colour=discord.Colour.gold(),
            )
            embed.set_footer(text="Premium users enjoy unlimited access with no cooldown.")
            await _reply(message, embed=embed)
            return

    jobs = await _jobs(message)
    if not jobs:
        await _reply(message, f"Attach or reply to a `.lua`, `.luau`, or `.txt` source before using `.{plugin}deobf`.")
        return
    job = jobs[0]
    if job.get("attachment") is not None and job["attachment"].size > PREMIUM_MAX_UPLOAD:
        await _reply(message, "That upload is too large; the command limit is 25 MB.")
        return

    input_path = TMP / f"{int(time.time() * 1000)}_{os.getpid()}_{id(job)}_{plugin}.lua"
    output_path = TMP / f"{input_path.stem}_out.luau"
    artifact_dir = None
    selected_label = label
    flowauth_payload = None
    await _react(message, "⏳")
    try:
        flowauth_url = job.get("url") if is_flowauth_url(job.get("url")) else None
        if flowauth_url:
            flowauth_payload, fetch_detail = await asyncio.to_thread(
                fetch_flowauth_payload,
                flowauth_url,
                min(job.get("timeout", TIMEOUT), 900),
            )
            if not flowauth_payload:
                raise RuntimeError(fetch_detail[-1500:] or "FlowAuth did not return a payload")
            source = flowauth_payload
            selected_label = "FlowAuth → Luraph v15"
        else:
            source = await _source({**job, "max_dl": PREMIUM_MAX_UPLOAD})
        input_path.write_text(source, encoding="utf-8")
        started = time.perf_counter()
        timeout_s = min(job.get("timeout", TIMEOUT), 800)
        ok, detail = False, ""
        # Luraph v15: API first, then embedded deob.py, then v14.7 (luau-vmp).
        # .mvdeobf uses the API's MoonVeil endpoint instead of /luraph.
        # Other plugins keep their single embedded route.
        if plugin == "luraph_v15":
            api_path = "/moonveil" if sanitize_moonveil else "/luraph"
            if http is not None:
                try:
                    api_output, _ = await SixVmsApiClient(http, SIXVMS_API_KEY).call(
                        api_path, source, job["name"], timeout_s
                    )
                    if not api_output or not api_output.strip():
                        raise ValueError("API returned empty output")
                    output_path.write_text(api_output, encoding="utf-8")
                    ok, detail = True, "completed"
                except Exception as api_error:
                    detail = f"api: {str(api_error)[:300]}"
            else:
                detail = "api: HTTP client not ready"
        if not ok:
            prior_detail = detail
            ok, detail = await asyncio.to_thread(
                _run_embedded_premium_deobfuscator, input_path, output_path, plugin, timeout_s
            )
            if not ok and prior_detail:
                detail = f"{prior_detail}; v15: {detail}"
        if not ok and plugin == "luraph_v15" and _is_luraph_v147(source):
            prior_detail = detail
            selected_label = "Luraph v14.7"
            artifact_dir = TMP / f"{input_path.stem}_v147"
            ok, detail, recovered, _ = await asyncio.to_thread(
                _run_deobfuscator, input_path, artifact_dir, timeout_s
            )
            if ok and recovered is not None:
                shutil.copyfile(recovered, output_path)
            elif not ok:
                detail = f"{prior_detail}; v14.7: {detail}"
        if not ok:
            if flowauth_payload:
                payload_name = re.sub(r"\.(lua|luau|txt)$", "", job["name"], flags=re.I) + ".flowauth-payload.lua"
                payload_data = flowauth_payload.encode("latin-1", "replace")
                embed = discord.Embed(
                    title="FlowAuth fetched payload (deobfuscation failed)",
                    description=(
                        f"**File:** `{job['name']}`\n\n"
                        "The FlowAuth chain completed, but the local Luraph v15 stage failed. "
                        "The fetched obfuscator payload is attached below.\n\n"
                        f"**Error:** {_code_preview(detail, 1800)}"
                    ),
                    colour=discord.Colour.orange(),
                )
                await _reply(
                    message,
                    embed=embed,
                    file=discord.File(io.BytesIO(payload_data), filename=payload_name),
                )
                return
            hint = plugin if plugin in ("ironbrew1", "luraph_v15") else None
            what = await asyncio.to_thread(_best_effort_output, input_path, output_path, hint, detail, timeout_s)
            data = output_path.read_bytes()
            filename = re.sub(r"\.(lua|luau|txt)$", "", job["name"], flags=re.I) + f".{plugin}.partial.luau"
            embed = discord.Embed(
                title=f"{selected_label}: Partial Output",
                description=(
                    f"**File:** `{job['name']}`\n**Result:** {what}\n\n"
                    f"{_code_preview(data.decode('utf-8', 'ignore'))}"
                ),
                colour=discord.Colour.orange(),
            )
            embed.add_field(name="Why it is partial", value=_code_preview(_clean_diagnostic(detail)[-700:], 900)[:1024],
                            inline=False)
            await _reply(message, embed=embed, file=discord.File(io.BytesIO(data), filename=filename))
            if not is_premium:
                DEOBF_COOLDOWNS[user_id] = time.time()
            return
        data = output_path.read_bytes()
        if plugin == "luraph_v15" and not sanitize_moonveil:
            header = (
                "--[[\n"
                "    DEOBFUSCATED @ 6VMS\n"
                f"    TIME TAKEN: {time.perf_counter() - started:.2f}s\n"
                "    MODIFIED BY: 6vf0\n"
                "]]\n"
            )
            data = header.encode("utf-8") + data
        if sanitize_moonveil:
            output = re.sub(r"luraph", "protector", data.decode("utf-8", "replace"), flags=re.I)
            output = preserve_moonveil_comments(source) + output
            data = output.encode("utf-8")
        suffix = ".mvdeobf.luau" if sanitize_moonveil else f".{plugin}.deobf.luau"
        filename = re.sub(r"\.(lua|luau|txt)$", "", job["name"], flags=re.I) + suffix
        embed = discord.Embed(
            title=(
                "15.1/15.0 LPH Deobfuscator"
                if plugin == "luraph_v15" and not sanitize_moonveil and selected_label != "Luraph v14.7"
                else f"Local V3 — {selected_label} Deobfuscation Complete"
            ),
            description=f"**File:** `{job['name']}`\n\n{_code_preview(data.decode('utf-8', 'ignore'))}",
            colour=discord.Colour.green(),
        )
        await _reply(message, embed=embed, file=discord.File(io.BytesIO(data), filename=filename))
        
        # Set cooldown for non-premium users
        if not is_premium:
            DEOBF_COOLDOWNS[user_id] = time.time()
    except Exception as error:
        await _reply(message, f"{label} deobfuscation failed: `{str(error)[:1000]}`")
    finally:
        input_path.unlink(missing_ok=True)
        output_path.unlink(missing_ok=True)
        if artifact_dir is not None:
            shutil.rmtree(artifact_dir, ignore_errors=True)
        await _unreact(message, "⏳")


# Luraph version panel: each button runs exactly one engine, no fallback chain.
# v15.1 -> compat/luraph_v15_1 (updated engine); the rest -> combined legacy engine.
LURAPH_ENGINES = {
    # v15.2 (BETA) runs the same updated engine as v15.1 (it routes the v15.2
    # header itself); it mostly returns the devirtualized output, see LURAPH_V152_NOTE
    "v15.2": (ROOT / "deobf" / "compat" / "luraph_v15_1" / "deob.py", None),
    "v15.1": (ROOT / "deobf" / "compat" / "luraph_v15_1" / "deob.py", None),
    "v15.0": (ROOT / "deobf" / "combined" / "legacy" / "deob.py", "luraph_v15"),
    "v14.9": (ROOT / "deobf" / "combined" / "legacy" / "deob.py", "luraph_v14_9"),
    "v14.8": (ROOT / "deobf" / "combined" / "legacy" / "deob.py", "luraph_v14_8"),
    "v14.7": (ROOT / "deobf" / "combined" / "legacy" / "deob.py", "luraph_v14_7"),
    # v14.3: dynamic engine -> static decoder -> diagnostic, always writes a file
    "v14.4.2 to v14.3": (ROOT / "deobf" / "v143.py", None),
}
LEGACY_DEOB = ROOT / "deobf" / "combined" / "legacy" / "deob.py"


# Panel buttons in order. "api" is the hosted 15.1-15.0 route that used to be the
# first fallback; the other keys are local engines.
LURAPH_LABELS = {"v15.2": "v15.2 (BETA)"}
LURAPH_BUTTONS = [("api", "15.1-15.0 API")] + [(v, LURAPH_LABELS.get(v, v)) for v in LURAPH_ENGINES]
# "Devirtualizer (15.2)": same engine as v15.2, but replies with the
# devirtualized output only (one file, no trace / rubric / zip)
LURAPH_DEVIRT_ONLY = "devirt152"
LURAPH_BUTTONS.insert(LURAPH_BUTTONS.index(("v15.2", "v15.2 (BETA)")) + 1, (LURAPH_DEVIRT_ONLY, "Devirtualizer (15.2)"))
LURAPH_BUTTONS.append(("lphx", "Luraph-Logger V2"))

# Engines that write the full artifact set beside their result (final, behaviour
# trace, devirtualized output, rubric). Those buttons send the final file plus a
# .zip with everything.
LURAPH_FULL_ZIP = {"v15.1", "v15.2"}

LURAPH_V152_NOTE = (
    "Luraph 15.2 support is still in **beta**. Most 15.2 scripts come back as "
    "**devirtualized / pseudo-decompiled output** rather than the full original source. "
    "The output is real recovered code, so you can usually clean it up, make it readable "
    "and reconstruct most of the logic by hand. Every run also includes a `.zip` with the "
    "devirtualized output, the behaviour trace and the rubric that picked the main file."
)


def _engine_has_code(path: pathlib.Path) -> bool:
    """True if the output has at least one Lua statement outside comments."""
    combined_dir = str(ROOT / "deobf" / "combined")
    try:
        if combined_dir not in sys.path:
            sys.path.insert(0, combined_dir)
        from combined import has_recovered_code
        return has_recovered_code(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return path.is_file() and path.stat().st_size > 0


def _run_lphx_engine(input_path: pathlib.Path, output_path: pathlib.Path, timeout: int) -> tuple[bool, str]:
    engine = ROOT / "lphx.py"
    if not engine.is_file():
        return False, f"Luraph-Logger V2 engine not found: {engine}"
    command = [
        sys.executable,
        str(engine),
        str(input_path),
        str(output_path),
        "--timeout",
        str(max(30, min(int(timeout), 800))),
    ]
    try:
        result = subprocess.run(
            command,
            cwd=str(ROOT),
            env=os.environ.copy(),
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=max(60, min(int(timeout) + 90, 900)),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Luraph-Logger V2 timed out"
    except OSError as error:
        return False, f"failed to start Luraph-Logger V2: {error}"
    if not output_path.is_file() or not _engine_has_code(output_path):
        detail = _clean_diagnostic(result.stdout or "")
        return False, detail[-1800:] if detail else "Luraph-Logger V2 produced no recovered code"
    return True, "completed"


def _output_has_text(path: pathlib.Path) -> bool:
    try:
        return path.is_file() and bool(path.read_text(encoding="utf-8", errors="replace").strip())
    except OSError:
        return False


def _best_effort_output(
    input_path: pathlib.Path,
    output_path: pathlib.Path,
    plugin: str | None,
    detail: str,
    timeout: int,
) -> str:
    """After a failed engine run, make sure output_path holds *something*.

    1. whatever the failed engine left behind (partial output)
    2. a behaviour trace from the legacy engine (--no-devirt)
    3. a diagnostic file with the failure
    Returns a short label of what was produced.
    """
    if _output_has_text(output_path):
        return "partial output from the engine"
    if LEGACY_DEOB.is_file():
        trace_out = output_path.with_name(output_path.stem + "_trace.lua")
        command = [sys.executable, str(LEGACY_DEOB), str(input_path), "--output", str(trace_out),
                   "--no-devirt", "--no-pypy"]
        if plugin:
            command += ["--obfuscator", plugin]
        try:
            subprocess.run(
                command, cwd=str(ROOT), env=os.environ.copy(), stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=max(60, min(int(timeout), 600)), check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            pass
        if _output_has_text(trace_out):
            body = trace_out.read_text(encoding="utf-8", errors="replace")
            trace_out.unlink(missing_ok=True)
            output_path.write_text(
                "-- Devirtualization failed; this is the behaviour trace (what the script did at runtime).\n"
                "-- Failure: " + " ".join(detail.split())[:400] + "\n\n" + body,
                encoding="utf-8",
            )
            return "behaviour trace (devirtualization failed)"
        trace_out.unlink(missing_ok=True)
    output_path.write_text(
        "-- Deobfuscation failed and no trace could be recorded.\n"
        + "".join("-- " + line + "\n" for line in (detail or "no diagnostic").splitlines()[-40:]),
        encoding="utf-8",
    )
    return "diagnostic only"


def _luraph_artifacts(output_path: pathlib.Path) -> dict[str, pathlib.Path]:
    """The files the v15.x engine writes beside <output>: .trace / .devirt
    (same extension as the result) and .rubric.txt."""
    stem = output_path.with_suffix("")
    found = {}
    for tag in ("trace", "devirt", "rubric"):
        path = pathlib.Path(f"{stem}.{tag}" + (".txt" if tag == "rubric" else output_path.suffix))
        if path.is_file():
            found[tag] = path
    return found


def _luraph_rubric_choice(rubric: pathlib.Path | None) -> str | None:
    """'devirtualized output' / 'behaviour trace' from the rubric report."""
    if rubric is None:
        return None
    try:
        match = re.search(r"^main result:\s*(.+)$", rubric.read_text(encoding="utf-8", errors="replace"), re.M)
    except OSError:
        return None
    return match.group(1).strip() if match else None


def _luraph_lift_stats(rubric: pathlib.Path | None) -> str | None:
    """'75 functions, 15 stubs, ...' from the rubric's devirtualized coverage line."""
    if rubric is None:
        return None
    try:
        text = rubric.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r"^devirtualized:.*?\n\s*- coverage [^(]*\(([^)]*)\)", text, re.M | re.S)
    return match.group(1).strip() if match else None


def _luraph_full_zip(base: str, final_data: bytes, artifacts: dict[str, pathlib.Path]) -> bytes:
    """Everything one v15.x run produced, in one archive."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{base}.lua", final_data)
        names = {"devirt": f"{base}.devirt.lua", "trace": f"{base}.trace.lua", "rubric": f"{base}.rubric.txt"}
        for tag in ("devirt", "trace", "rubric"):
            path = artifacts.get(tag)
            if path is not None:
                archive.write(path, names[tag])
    return buffer.getvalue()


def _run_luraph_engine(input_path: pathlib.Path, output_path: pathlib.Path, version: str, timeout: int) -> tuple[bool, str]:
    """Run one Luraph engine. A failure still leaves a best-effort file in output_path
    (see _best_effort_output); the detail then starts with "partial:"."""
    ok, detail = _run_luraph_engine_strict(input_path, output_path, version, timeout)
    if ok:
        return ok, detail
    if version in LURAPH_FULL_ZIP:
        # the v15.x engine writes its devirtualized output beside the result:
        # better than any fallback when the main result failed or is empty
        devirt = _luraph_artifacts(output_path).get("devirt")
        if devirt is not None and _engine_has_code(devirt):
            shutil.copyfile(devirt, output_path)
            return False, f"partial: devirtualized output (the main result failed)\n{detail}"
        # it also writes the behaviour trace there before lifting, so a run the
        # host killed during the lift still leaves the trace
        if output_path.is_file() and _engine_has_code(output_path):
            return False, f"partial: behaviour trace (the engine stopped during devirtualization)\n{detail}"
    _, plugin = LURAPH_ENGINES.get(version, (None, None))
    if version == "v14.3":
        plugin = "luraph_v14_3"
    label = _best_effort_output(input_path, output_path, plugin, detail, timeout)
    return False, f"partial: {label}\n{detail}"


def _exit_reason(returncode: int) -> str:
    """'exit 1', or the signal that killed the process with what it usually means."""
    if returncode >= 0:
        return f"exit {returncode}"
    import signal
    try:
        name = signal.Signals(-returncode).name
    except ValueError:
        name = f"signal {-returncode}"
    meaning = {
        "SIGKILL": "killed by the host, usually the container's memory limit",
        "SIGSEGV": "crashed (segmentation fault), usually a stack limit on the host",
        "SIGABRT": "aborted",
    }.get(name, "killed by a signal")
    return f"{name}: {meaning}"


def _run_luraph_engine_strict(input_path: pathlib.Path, output_path: pathlib.Path, version: str, timeout: int) -> tuple[bool, str]:
    """Run one Luraph engine: success or a clear failure. The v15.x engine is
    retried once with a smaller lift stack when the host kills it."""
    started = time.monotonic()
    ok, detail, returncode = _run_luraph_engine_once(input_path, output_path, version, timeout)
    remaining = int(timeout - (time.monotonic() - started))
    if not ok and returncode is not None and returncode < 0 and version in LURAPH_FULL_ZIP and remaining >= 120:
        print(f"[luraph] {version} engine {_exit_reason(returncode)}; retrying with a 64 MB lift stack")
        retry_ok, retry_detail, retry_code = _run_luraph_engine_once(
            input_path, output_path, version, remaining, {"DEOBF_STACK_MB": "64"})
        if retry_ok:
            return True, "completed (retried with a smaller lift stack)"
        detail = f"{detail}\n-- retry with a 64 MB lift stack: --\n{retry_detail}"
    return ok, detail


def _run_luraph_engine_once(input_path: pathlib.Path, output_path: pathlib.Path, version: str, timeout: int,
                            extra_env: dict | None = None) -> tuple[bool, str, int | None]:
    script, plugin = LURAPH_ENGINES[version]
    if not script.is_file():
        return False, f"{version} engine not found: {script}", None
    command = [sys.executable, str(script), str(input_path), "--output", str(output_path)]
    if plugin:
        command += ["--obfuscator", plugin, "--no-pypy"]
    elif version == "v14.3":
        command += ["--timeout", str(max(60, min(int(timeout), 800)))]
    elif version in LURAPH_FULL_ZIP:
        # leave room for the trace runs inside the bot's subprocess timeout:
        # the lift keeps its best result when it reaches this limit
        command += ["--devirt-time", str(max(120, min(int(timeout), 800) - 240))]
    try:
        result = subprocess.run(
            command,
            cwd=str(ROOT),
            env={**os.environ, **(extra_env or {})},
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=max(30, min(int(timeout), 800)),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"{version} timed out", None
    except OSError as error:
        return False, f"failed to start {version} engine: {error}", None
    if result.returncode != 0 or not output_path.is_file() or not _engine_has_code(output_path):
        tail = _clean_diagnostic(result.stdout or "").strip()
        reason = f"[{version} engine: {_exit_reason(result.returncode)}]"
        return False, (f"{tail[-1700:]}\n{reason}" if tail else f"{version} produced no code {reason}"), result.returncode
    return True, "completed", result.returncode


async def _handle_luraph_panel(message: discord.Message) -> None:
    """`.luraphdeobf`: show the version panel for the attached/replied file."""
    user_id = message.author.id
    if user_id not in PREMIUM_USERS:
        remaining = _get_cooldown_remaining(user_id)
        if remaining > 0:
            hours = remaining // 3600
            minutes = (remaining % 3600) // 60
            await _reply(message, f"You can use this command again in **{hours}h {minutes}m**.")
            return
    jobs = await _jobs(message)
    if not jobs:
        await _reply(message, "Attach or reply to a `.lua`, `.luau`, or `.txt` source before using `.luraphdeobf`.")
        return
    job = jobs[0]
    if job.get("attachment") is not None and job["attachment"].size > PREMIUM_MAX_UPLOAD:
        await _reply(message, "That upload is too large; the command limit is 25 MB.")
        return
    embed = discord.Embed(
        title="Luraph Deobfuscator",
        description=(
            f"**File:** `{job['name']}`\n\n"
            "Pick the Luraph version of this script. Only that engine runs; "
            "nothing falls back to another one."
        ),
        colour=discord.Colour.from_rgb(48, 48, 48),
    )
    embed.add_field(name="Luraph 15.2 [Update] — BETA", value=LURAPH_V152_NOTE, inline=False)
    embed.add_field(
        name="v15.1 / v15.2 output",
        value="You get the final `.luau` plus a `.zip` with the full output "
              "(final, devirtualized, behaviour trace and rubric).",
        inline=False,
    )
    embed.add_field(
        name="Devirtualizer (15.2)",
        value="Just want the code? This button sends **only the devirtualized output** "
              "as one file: no trace, no rubric, no zip.",
        inline=False,
    )
    await _reply(message, embed=embed, view=LuraphVersionView(message, job))


async def _run_luraph_devirt_only(source_message: discord.Message, job: dict, send) -> None:
    """Devirtualizer (15.2): run the v15.x engine and send only its
    devirtualized output, whatever the rubric picked as the main result."""
    user_id = source_message.author.id
    is_premium = user_id in PREMIUM_USERS
    stamp = f"{int(time.time() * 1000)}_{os.getpid()}_{id(job)}_devirt"
    input_path = TMP / f"{stamp}.lua"
    output_path = TMP / f"{stamp}_out.luau"
    title = "Devirtualizer (15.2)"
    await _react(source_message, "⏳")
    try:
        source = await _source({**job, "max_dl": PREMIUM_MAX_UPLOAD})
        input_path.write_text(source, encoding="utf-8")
        timeout_s = min(job.get("timeout", TIMEOUT), 800)
        started = time.perf_counter()
        ok, detail = await asyncio.to_thread(_run_luraph_engine_strict, input_path, output_path, "v15.2", timeout_s)
        artifacts = _luraph_artifacts(output_path)
        devirt = artifacts.get("devirt")
        if devirt is None or not _engine_has_code(devirt):
            embed = discord.Embed(
                title=f"{title}: No Devirtualized Output",
                description=(
                    f"**File:** `{job['name']}`\n\n"
                    "The devirtualizer could not lift this script, so there is nothing to send. "
                    "Try the **v15.2 (BETA)** button: it also returns the behaviour trace."
                ),
                colour=discord.Colour.red(),
            )
            why = _clean_diagnostic(detail if not ok else "the engine finished without a devirtualized output")
            reasons = re.findall(r"\[v15\.\d engine: [^\]]+\]|\[!\] devirtualization failed: .*", why)
            shown = "\n".join(dict.fromkeys(reasons)) if reasons else why[-700:]
            embed.add_field(name="Why", value=_code_preview(shown[-700:], 900)[:1024], inline=False)
            await send(embed=embed)
            return
        header = (
            "--[[\n"
            "    DEVIRTUALIZED @ 6VMS (Luraph 15.2 BETA)\n"
            f"    TIME TAKEN: {time.perf_counter() - started:.2f}s\n"
            "    MODIFIED BY: 6vf0\n"
            "]]\n"
        )
        data = header.encode("utf-8") + devirt.read_bytes()
        base = re.sub(r"\.(lua|luau|txt)$", "", job["name"], flags=re.I)
        embed = discord.Embed(
            title=f"{title} Complete",
            description=f"**File:** `{job['name']}`\n\n{_code_preview(data.decode('utf-8', 'ignore'))}",
            colour=discord.Colour.green(),
        )
        stats = _luraph_lift_stats(artifacts.get("rubric"))
        if stats:
            embed.add_field(name="Lift", value=stats, inline=False)
        embed.add_field(
            name="BETA",
            value="Devirtualized / pseudo-decompiled output, not the original source. "
                  "Functions marked as not devirtualized were never decrypted at runtime.",
            inline=False,
        )
        await send(embed=embed, file=discord.File(io.BytesIO(data), filename=f"{base}.devirtualized.luau"))
        if not is_premium:
            DEOBF_COOLDOWNS[user_id] = time.time()
    except Exception as error:
        await send(content=f"{title} failed: `{str(error)[:1000]}`")
    finally:
        input_path.unlink(missing_ok=True)
        for path in _luraph_artifacts(output_path).values():
            path.unlink(missing_ok=True)
        output_path.unlink(missing_ok=True)
        await _unreact(source_message, "⏳")


async def _run_luraph_single(source_message: discord.Message, job: dict, version: str, send) -> None:
    if version == LURAPH_DEVIRT_ONLY:
        await _run_luraph_devirt_only(source_message, job, send)
        return
    user_id = source_message.author.id
    is_premium = user_id in PREMIUM_USERS
    stamp = f"{int(time.time() * 1000)}_{os.getpid()}_{id(job)}_{version.replace('.', '_')}"
    input_path = TMP / f"{stamp}.lua"
    output_path = TMP / f"{stamp}_out.luau"
    await _react(source_message, "⏳")
    try:
        source = await _source({**job, "max_dl": PREMIUM_MAX_UPLOAD})
        input_path.write_text(source, encoding="utf-8")
        timeout_s = min(job.get("timeout", TIMEOUT), 800)
        started = time.perf_counter()
        partial = None      # failure detail when only a best-effort file was produced
        if version == "api":
            api_error = None
            if http is None:
                api_error = "HTTP client not ready"
            else:
                try:
                    api_output, _ = await SixVmsApiClient(http, SIXVMS_API_KEY).call(
                        "/luraph", source, job["name"], timeout_s
                    )
                    if not api_output or not api_output.strip():
                        api_error = "API returned empty output"
                    else:
                        output_path.write_text(api_output, encoding="utf-8")
                except Exception as error:
                    api_error = str(error)[:1500]
            if api_error is not None:
                # local v15.1 engine, then the best-effort chain
                ok, detail = await asyncio.to_thread(_run_luraph_engine, input_path, output_path, "v15.1", timeout_s)
                if not ok:
                    partial = f"API: {api_error}\n{detail}"
        elif version == "lphx":
            ok, detail = await asyncio.to_thread(_run_lphx_engine, input_path, output_path, timeout_s)
            if not ok:
                label = await asyncio.to_thread(_best_effort_output, input_path, output_path, None, detail, timeout_s)
                partial = f"partial: {label}\n{detail}"
        else:
            ok, detail = await asyncio.to_thread(_run_luraph_engine, input_path, output_path, version, timeout_s)
            if not ok:
                partial = detail
        data = output_path.read_bytes()
        if partial is None and (version == "api" or version.startswith("v15")):
            header = (
                "--[[\n"
                "    DEOBFUSCATED @ 6VMS\n"
                f"    TIME TAKEN: {time.perf_counter() - started:.2f}s\n"
                "    MODIFIED BY: 6vf0\n"
                "]]\n"
            )
            data = header.encode("utf-8") + data
        label = ("15.1-15.0 API" if version == "api" else "Luraph-Logger V2" if version == "lphx"
                 else LURAPH_LABELS.get(version, version))
        suffix = "v15-api" if version == "api" else "luraph-logger-v2" if version == "lphx" else version
        if partial is not None:
            suffix += ".partial"
        base = re.sub(r"\.(lua|luau|txt)$", "", job["name"], flags=re.I)
        filename = base + f".{suffix}.deobf.luau"
        artifacts = _luraph_artifacts(output_path) if version in LURAPH_FULL_ZIP else {}
        choice = _luraph_rubric_choice(artifacts.get("rubric"))
        if partial is not None:
            what = partial.split("\n", 1)[0].removeprefix("partial: ")
            embed = discord.Embed(
                title=f"Luraph {label}: Partial Output",
                description=(
                    f"**File:** `{job['name']}`\n**Result:** {what}\n\n"
                    f"{_code_preview(data.decode('utf-8', 'ignore'))}"
                ),
                colour=discord.Colour.orange(),
            )
            tail = _clean_diagnostic(partial)[-700:]
            embed.add_field(name="Why it is partial", value=_code_preview(tail, 900)[:1024], inline=False)
        else:
            embed = discord.Embed(
                title="Luraph-Logger V2 Complete" if version == "lphx" else f"Luraph {label} Deobfuscation Complete",
                description=f"**File:** `{job['name']}`\n\n{_code_preview(data.decode('utf-8', 'ignore'))}",
                colour=discord.Colour.green(),
            )
        if choice:
            embed.add_field(
                name="Main file",
                value=("Devirtualized / pseudo-decompiled output" if choice.startswith("devirt")
                       else "Behaviour trace (what the script did at runtime)"),
                inline=True,
            )
        if version == "v15.2":
            embed.add_field(
                name="BETA",
                value="15.2 mostly returns devirtualized output, not the full source. "
                      "Clean it up from the `.zip` (devirtualized + trace) to rebuild the logic.",
                inline=False,
            )
        files = [discord.File(io.BytesIO(data), filename=filename)]
        if version in LURAPH_FULL_ZIP:
            zip_data = _luraph_full_zip(base, data, artifacts)
            if len(zip_data) <= PREMIUM_MAX_UPLOAD:
                files.append(discord.File(io.BytesIO(zip_data), filename=f"{base}.{suffix}.full.zip"))
                embed.add_field(
                    name="Full output (.zip)",
                    value=", ".join(f"`{tag}`" for tag in
                                    ["final"] + [t for t in ("devirt", "trace", "rubric") if t in artifacts]),
                    inline=True,
                )
            else:
                embed.add_field(name="Full output (.zip)", value="too large to attach", inline=True)
        try:
            await send(embed=embed, files=files)
        except (discord.HTTPException, TypeError):
            # e.g. the zip went over this server's upload limit: still send the main file
            for item in files:
                item.fp.seek(0)
            await send(embed=embed, file=files[0])
        if not is_premium:
            DEOBF_COOLDOWNS[user_id] = time.time()
    except Exception as error:
        label = ("15.1-15.0 API" if version == "api" else "Luraph-Logger V2" if version == "lphx"
                 else f"Luraph {LURAPH_LABELS.get(version, version)}")
        await send(content=f"{label} deobfuscation failed: `{str(error)[:1000]}`")
    finally:
        input_path.unlink(missing_ok=True)
        for path in _luraph_artifacts(output_path).values():
            path.unlink(missing_ok=True)
        output_path.unlink(missing_ok=True)
        await _unreact(source_message, "⏳")


class LuraphVersionView(discord.ui.View):
    """One button per Luraph version. The first click runs that engine only."""

    def __init__(self, source_message: discord.Message, job: dict):
        super().__init__(timeout=120)
        self.source_message = source_message
        self.job = job
        self.used = False
        for key, label in LURAPH_BUTTONS:
            style = (discord.ButtonStyle.primary if key == "v15.2"
                     else discord.ButtonStyle.success if key == LURAPH_DEVIRT_ONLY
                     else discord.ButtonStyle.secondary)
            button = discord.ui.Button(label=label, style=style)
            button.callback = self._make_callback(key, label)
            self.add_item(button)

    def _make_callback(self, version: str, label: str):
        async def callback(interaction: discord.Interaction):
            if interaction.user.id != self.source_message.author.id:
                await interaction.response.send_message("Only the original requester can use this panel.", ephemeral=True)
                return
            if self.used:
                await interaction.response.send_message("This panel has already been used.", ephemeral=True)
                return
            self.used = True
            for item in self.children:
                item.disabled = True
            await interaction.response.edit_message(view=self)
            await interaction.followup.send(embed=discord.Embed(
                title="Processing...",
                description=f"Running {label} only",
                colour=discord.Colour.gold(),
            ))
            await _run_luraph_single(self.source_message, self.job, version, interaction.followup.send)
        return callback

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True


async def _handle_whitelist(message: discord.Message, argument: str) -> None:
    if message.author.id != OWNER_ID:
        await _reply(message, "Only the bot owner can use `.whitelist`.")
        return
    parts = argument.split()
    action = parts[0].lower() if parts else ""
    if action == "list":
        value = "\n".join(f"• `{user_id}`" for user_id in sorted(PREMIUM_USERS)) or "• *(empty)*"
        await _reply(message, embed=discord.Embed(title="Premium whitelist", description=value, colour=EMBED_COLOR))
        return
    if action not in {"add", "remove"} or len(parts) != 2:
        await _reply(message, "Usage: `.whitelist add <discord_id>`, `.whitelist remove <discord_id>`, or `.whitelist list`.")
        return
    raw_id = parts[1].strip().strip("<@!>")
    try:
        user_id = int(raw_id)
    except ValueError:
        await _reply(message, "That is not a valid Discord user ID.")
        return
    if action == "remove" and user_id == OWNER_ID:
        await _reply(message, "The owner ID cannot be removed.")
        return
    if action == "add":
        PREMIUM_USERS.add(user_id)
    else:
        PREMIUM_USERS.discard(user_id)
    _save_premium_users(PREMIUM_USERS)
    await _reply(message, f"{'Added' if action == 'add' else 'Removed'} `{user_id}` {'to' if action == 'add' else 'from'} the premium whitelist.")


async def _handle_servers(message: discord.Message) -> None:
    """Secret owner-only command: DM the list of servers the bot is in."""
    if message.author.id != OWNER_ID:
        return  # stay silent so the command remains hidden

    guilds = sorted(bot.guilds, key=lambda g: g.member_count or 0, reverse=True)

    _reload_server_data()
    shared = _shared_invites()

    entries = []
    for index, guild in enumerate(guilds, start=1):
        name = discord.utils.escape_markdown(guild.name)
        if guild.vanity_url_code:
            link = f"[Public invite](https://discord.gg/{guild.vanity_url_code})"
        elif str(guild.id) in shared:
            link = f"Invite: {shared[str(guild.id)]}"
        else:
            link = "No invite shared"
        entries.append(
            f"**{index}. {name}**\n"
            f"ID: `{guild.id}` • Members: {guild.member_count or 0:,} • Owner: `{guild.owner_id}`\n"
            f"{link}\n"
        )

    # split into pages that fit Discord's 4096-character embed description limit
    pages, current = [], ""
    for entry in entries:
        if current and len(current) + len(entry) + 1 > 4000:
            pages.append(current)
            current = ""
        current += entry + "\n"
    pages.append(current or "The bot is not in any servers.")

    try:
        for number, page in enumerate(pages, start=1):
            embed = discord.Embed(
                title=f"Servers ({len(guilds)})",
                description=page,
                colour=EMBED_COLOR,
            )
            embed.set_footer(text=f"Page {number}/{len(pages)}")
            await message.author.send(embed=embed)
    except discord.HTTPException:
        await _reply(message, "I couldn't DM you. Check that your DMs are open.")
        return

    await _react(message, "✅")


async def _handle_server_whitelist(message: discord.Message, argument: str) -> None:
    """Secret owner-only command: let small servers use the bot."""
    if message.author.id != OWNER_ID:
        return  # stay silent so the command remains hidden

    usage = (
        "Usage: `.serverwhitelist` (this server), `.serverwhitelist add <server_id>`, "
        "`.serverwhitelist remove <server_id>`, or `.serverwhitelist list`."
    )
    parts = argument.split()
    action = parts[0].lower() if parts else "add"
    _reload_server_data()
    servers = _whitelisted_servers()

    if action == "list":
        lines = []
        for server_id in sorted(servers):
            guild = bot.get_guild(server_id)
            name = discord.utils.escape_markdown(guild.name) if guild else "unknown"
            lines.append(f"\u2022 `{server_id}` {name}")
        value = "\n".join(lines) or "\u2022 *(empty)*"
        embed = discord.Embed(title="Server whitelist", description=value[:4000], colour=EMBED_COLOR)
        await _reply(message, embed=embed)
        return

    if action not in {"add", "remove"} or len(parts) > 2:
        await _reply(message, usage)
        return

    if len(parts) == 2:
        if not parts[1].isdecimal():
            await _reply(message, "That is not a valid server ID.")
            return
        server_id = int(parts[1])
    elif message.guild is not None:
        server_id = message.guild.id
    else:
        await _reply(message, usage)
        return

    if action == "add":
        servers.add(server_id)
    else:
        servers.discard(server_id)
    SERVER_CHANNELS["whitelist"] = sorted(servers)
    try:
        _save_server_data()
    except OSError as error:
        await _reply(message, f"Could not save servers.json: {error}")
        return
    verb = "Added" if action == "add" else "Removed"
    word = "to" if action == "add" else "from"
    await _reply(message, f"{verb} `{server_id}` {word} the server whitelist.")


async def _server_member_count(guild: discord.Guild) -> int:
    """Current member count, cached for 60 seconds."""
    cached = MEMBER_COUNTS.get(guild.id)
    if cached and time.monotonic() - cached[0] < 60:
        return cached[1]
    count = guild.member_count or 0
    try:
        fresh = await bot.fetch_guild(guild.id, with_counts=True)
        count = fresh.approximate_member_count or count
    except discord.HTTPException:
        pass
    MEMBER_COUNTS[guild.id] = (time.monotonic(), count)
    return count


async def _server_allowed(guild: discord.Guild | None) -> bool:
    if guild is None:  # DMs are not affected
        return True
    _reload_server_data()
    if guild.id in _whitelisted_servers():
        return True
    return await _server_member_count(guild) >= MIN_SERVER_MEMBERS


async def _send_admin_help(message: discord.Message) -> None:
    """Secret owner-only help menu."""
    if message.author.id != OWNER_ID:
        return  # stay silent so the command remains hidden

    embed = discord.Embed(
        title="Local V3 \u2014 Owner Commands",
        description=(
            "`.admin` \u2014 show this owner help\n\n"
            "`.servers` \u2014 DM you every server the bot is in, with invites\n\n"
            "`.leave` \u2014 preview servers under the member minimum; "
            "`.leave confirm` leaves them\n\n"
            "`.serverwhitelist` \u2014 let this server use the bot even below "
            f"{MIN_SERVER_MEMBERS} members\n\n"
            "`.serverwhitelist add <server_id>` \u2014 whitelist a server by ID\n\n"
            "`.serverwhitelist remove <server_id>` \u2014 remove a server from the whitelist\n\n"
            "`.serverwhitelist list` \u2014 show whitelisted servers\n\n"
            "`.whitelist add <discord_id>` \u2014 give a user premium\n\n"
            "`.whitelist remove <discord_id>` \u2014 remove a user's premium\n\n"
            "`.whitelist list` \u2014 show premium users"
        ),
        colour=EMBED_COLOR,
    )
    await _reply(message, embed=embed)


async def _handle_share_invite(message: discord.Message, argument: str) -> None:
    """Server admins choose whether the bot owner gets an invite to their server."""
    guild = message.guild
    if guild is None:
        await _reply(message, "Use `.shareinvite` inside a server.")
        return
    permissions = getattr(message.author, "guild_permissions", None)
    if permissions is None or not permissions.manage_guild:
        await _reply(message, "You need the Manage Server permission to use `.shareinvite`.")
        return

    action = argument.strip().lower()
    if action not in {"", "off"}:
        await _reply(message, "Usage: `.shareinvite` or `.shareinvite off`.")
        return

    _reload_server_data()
    invites = _shared_invites()
    if action == "off":
        url = invites.pop(str(guild.id), None)
        if url:
            try:
                await bot.delete_invite(url)
            except discord.HTTPException:
                pass
        reply = "Invite sharing is off for this server."
    elif str(guild.id) in invites:
        reply = "An invite is already shared. Use `.shareinvite off` first to replace it."
    else:
        try:
            invite = await message.channel.create_invite(
                max_age=0,
                max_uses=0,
                reason=f"Shared with the bot owner by {message.author}",
            )
        except (discord.HTTPException, AttributeError):
            await _reply(message, "I couldn't create an invite. Give me the Create Invite permission in this channel.")
            return
        invites[str(guild.id)] = invite.url
        reply = "Shared a permanent invite to this server with the bot owner. Undo with `.shareinvite off`."

    SERVER_CHANNELS["invites"] = invites
    try:
        _save_server_data()
    except OSError as error:
        reply = f"Could not save servers.json: {error}"
    await _reply(message, reply)


async def _handle_leave(message: discord.Message, argument: str) -> None:
    """Secret owner-only command: leave servers under the member minimum."""
    if message.author.id != OWNER_ID:
        return  # stay silent so the command remains hidden

    action = argument.strip().lower()
    if action not in {"", "confirm"}:
        await _reply(message, "Usage: `.leave` (preview) or `.leave confirm`.")
        return

    _reload_server_data()
    whitelist = _whitelisted_servers()
    small = []
    for guild in list(bot.guilds):
        if guild.id in whitelist:
            continue
        count = await _server_member_count(guild)
        if 0 < count < MIN_SERVER_MEMBERS:
            small.append((guild, count))

    if not small:
        await _reply(message, f"No servers under {MIN_SERVER_MEMBERS} members to leave.")
        return

    lines, left = [], 0
    for guild, count in small:
        line = f"\u2022 {discord.utils.escape_markdown(guild.name)} (`{guild.id}`, {count} members)"
        if action == "confirm":
            try:
                await guild.leave()
                left += 1
            except discord.HTTPException:
                line += " \u2014 failed"
        lines.append(line)

    if action == "confirm":
        title = f"Left {left} of {len(small)} servers"
        footer = ""
    else:
        title = f"{len(small)} servers would be left"
        footer = "\n\nSend `.leave confirm` to leave them."

    value = "\n".join(lines)
    if len(value) > 3800:
        value = value[:3800].rsplit("\n", 1)[0] + "\n\u2026and more"
    embed = discord.Embed(title=title, description=value + footer, colour=EMBED_COLOR)
    try:
        # DM the result: the current server may be one the bot just left
        await message.author.send(embed=embed)
    except discord.HTTPException:
        await _reply(message, embed=embed)


async def _run_luraph_action(message, send):
    jobs = await _jobs(message)
    if not jobs:
        await send(content="Attach or reply to a Lua source before selecting Luraph.")
        return
    input_path = None
    artifact_dir = None
    zip_path = None
    await _react(message, "⏳")
    try:
        job = jobs[0]
        stamp = f"{int(time.time() * 1000)}_{os.getpid()}_{id(job)}_luraph"
        input_path = TMP / f"{stamp}.lua"
        artifact_dir = TMP / f"{stamp}_deobfuscated"
        input_path.write_text(await _source({**job, "max_dl": MAX_DL}), encoding="utf-8")
        ok, detail, final_path, produced_zip = await asyncio.to_thread(
            _run_deobfuscator, input_path, artifact_dir, TIMEOUT
        )
        zip_path = produced_zip
        if not ok or final_path is None or produced_zip is None:
            await send(content=f"Luraph failed: `{detail[:1000]}`")
            return
        final_data = final_path.read_bytes()
        zip_data = produced_zip.read_bytes()
        raw_url = await _pastefy(final_data.decode("utf-8", "ignore"), "luraph-deobfuscated.lua")
        embed = discord.Embed(
            title="Luraph Deobfuscation Complete",
            description=f"**File:** `{job['name']}`\n\n{_code_preview(final_data.decode('utf-8', 'ignore'))}",
            colour=discord.Colour.green(),
        )
        if raw_url:
            embed.add_field(name="Full output", value=f"[Open raw Pastefy link]({raw_url})", inline=False)
        try:
            await send(
                embed=embed,
                files=[
                    discord.File(io.BytesIO(final_data), filename="luraph-deobfuscated.lua"),
                    discord.File(io.BytesIO(zip_data), filename="luraph-deobfuscated.zip"),
                ],
            )
        except (discord.HTTPException, TypeError):
            await send(embed=embed)
    except Exception as error:
        await send(content=f"Luraph failed: `{str(error)[:1000]}`")
    finally:
        if input_path is not None:
            input_path.unlink(missing_ok=True)
        if artifact_dir is not None:
            shutil.rmtree(artifact_dir, ignore_errors=True)
        if zip_path is not None:
            zip_path.unlink(missing_ok=True)
        await _unreact(message, "⏳")


def _run_fulcrum_engine(input_path: pathlib.Path, output_path: pathlib.Path, timeout: int) -> tuple[bool, str]:
    """Run the self-contained offline Fulcrum static string decoder.

    It detects the Fulcrum/PolSec header, statically recovers the O/Q/U/V cipher
    call sites and splices the decoded string literals back in. It is a best-effort
    static decode, not a VM devirtualizer, so partial output is normal."""
    if not FULCRUM_CLI.is_file():
        return False, f"Fulcrum engine not found: {FULCRUM_CLI}"
    command = [
        sys.executable,
        str(FULCRUM_CLI),
        str(input_path),
        "--output",
        str(output_path),
        "--timeout",
        str(max(30, min(int(timeout), 800))),
    ]
    try:
        result = subprocess.run(
            command,
            cwd=str(ROOT),
            env=os.environ.copy(),
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=max(60, min(int(timeout) + 90, 900)),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Fulcrum engine timed out"
    except OSError as error:
        return False, f"failed to start Fulcrum engine: {error}"
    if result.returncode != 0 or not output_path.is_file() or output_path.stat().st_size == 0:
        detail = _clean_diagnostic(result.stdout or "")
        return False, detail[-1800:] if detail else "Fulcrum engine produced no output"
    summary = next((line for line in (result.stdout or "").splitlines() if line.strip()), "completed")
    return True, summary.strip()


async def _run_fulcrum_action(message, send=None) -> None:
    sender = send or message.channel.send
    jobs = await _jobs(message)
    if not jobs:
        await sender(content="Attach or reply to a `.lua`, `.luau`, or `.txt` Fulcrum source before selecting this tool.")
        return
    job = jobs[0]
    max_dl = min(_user_config(message.author.id).get("max_dl", MAX_DL), PREMIUM_MAX_UPLOAD)
    if job.get("attachment") is not None and job["attachment"].size > max_dl:
        await sender(content=f"That upload is too large; your current input limit is {max_dl // (1024 * 1024)} MB.")
        return
    stamp = f"{int(time.time() * 1000)}_{os.getpid()}_{id(job)}_fulcrum"
    input_path = TMP / f"{stamp}.lua"
    output_path = TMP / f"{stamp}.out.lua"
    await _react(message, "⏳")
    try:
        source = await _source({**job, "max_dl": max_dl})
        input_path.write_text(source, encoding="utf-8")
        timeout_s = min(_user_config(message.author.id).get("timeout", TIMEOUT), 800)
        ok, detail = await asyncio.to_thread(_run_fulcrum_engine, input_path, output_path, timeout_s)
        if not ok:
            await sender(content=f"Fulcrum failed: `{detail[:1500]}`")
            return
        output = _brand(output_path.read_text(encoding="utf-8", errors="replace").strip() + "\n")
        base = re.sub(r"\.(lua|luau|txt)$", "", job["name"], flags=re.I)
        embed = discord.Embed(
            title="Fulcrum Deobfuscation Complete",
            description=f"**File:** `{job['name']}`\n\n{_code_preview(output)}",
            colour=discord.Colour.green(),
        )
        if detail and detail != "completed":
            embed.add_field(name="Result", value=f"`{detail[:256]}`", inline=False)
        await sender(
            embed=embed,
            file=discord.File(io.BytesIO(output.encode("utf-8")), filename=f"{base}.fulcrum.deobf.lua"),
        )
    except Exception as error:
        await sender(content=f"Fulcrum failed: `{str(error)[:1000]}`")
    finally:
        input_path.unlink(missing_ok=True)
        output_path.unlink(missing_ok=True)
        await _unreact(message, "⏳")


def _volt_pick_result(out_dir: pathlib.Path, rec: dict) -> tuple[pathlib.Path | None, str, bool]:
    """Best voltdeob output for one input: (file, what it is, partial?)."""
    def path_of(name):
        if not name:
            return None
        path = out_dir / str(name).split(" (")[0]
        return path if path.is_file() and _has_lua_body(path.read_text(encoding="utf-8", errors="replace")) else None

    nested = rec.get("nested") if isinstance(rec.get("nested"), dict) else None
    inner = rec.get("inner") if isinstance(rec.get("inner"), dict) else None
    source = path_of(rec.get("source_file")) if inner is not None else None
    recovered = path_of(rec.get("recovered"))
    devirt = path_of(rec.get("devirt_file"))

    if source is not None and not inner.get("errors"):
        return source, "Decompiled source (inner bytecode VM)", False
    if nested is not None:
        found, label, partial = _volt_pick_result(out_dir, nested)
        if found is not None and not partial:
            return found, f"Stage-2: {label}", False
    if recovered is not None:
        what = str(rec.get("recovered", "")).partition("(")[2].rstrip(")") or "recovered user code"
        return recovered, what[:1].upper() + what[1:], False
    if source is not None:
        return source, "Decompiled source (inner bytecode VM, some functions failed)", True
    if devirt is not None:
        return devirt, "Layer-1 devirtualized Lua (inner bytecode not decompiled)", True
    return None, "", True


def _run_voltfuscator_engine(input_path: pathlib.Path, out_dir: pathlib.Path, timeout: int) -> tuple[bool, str, dict]:
    """Run voltdeob on one file. Returns (ok, detail, info) where info has
    path / kind / partial / version / network / trace."""
    if not VOLTDEOB_CLI.is_file():
        return False, f"Voltfuscator deobfuscator not found: {VOLTDEOB_CLI} (put the voltdeob folder next to bot.py)", {}
    out_dir.mkdir(parents=True, exist_ok=True)
    for tool in ("luau", "luau-ast"):
        binary = VOLTDEOB_DIR / "bin" / tool
        if binary.is_file() and os.name != "nt" and not os.access(binary, os.X_OK):
            try:
                binary.chmod(binary.stat().st_mode | 0o111)
            except OSError:
                pass
    command = [sys.executable, str(VOLTDEOB_CLI), str(input_path), "-o", str(out_dir), "--jobs", "1"]
    timed_out = False
    try:
        # own process group: the decoder starts Luau oracle processes that must die with it
        # the inner decoder stops at this deadline and still writes what it decoded,
        # leaving time for rendering and the other two engines
        env = os.environ.copy()
        env["VOLTDEOB_DEADLINE"] = str(time.time() + max(30, int(timeout) - 180))
        process = subprocess.Popen(
            command,
            cwd=str(VOLTDEOB_DIR),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=(os.name == "posix"),
        )
    except OSError as error:
        return False, f"failed to start the Voltfuscator deobfuscator: {error}", {}
    try:
        stdout, _ = process.communicate(timeout=max(60, int(timeout)))
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except (OSError, ProcessLookupError):
            pass
        stdout, _ = process.communicate()
    log = _clean_diagnostic((stdout or b"").decode("utf-8", "replace"))

    rec = {}
    summary = out_dir / "summary.json"
    if summary.is_file():
        try:
            data = json.loads(summary.read_text(encoding="utf-8"))
            rec = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else {}
        except (OSError, ValueError):
            rec = {}
    if not rec:
        # killed before summary.json: take whatever the engines already wrote
        stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", input_path.name)
        for key, suffix in (("source_file", ".source.lua"), ("devirt_file", ".devirt.lua"), ("recovered", ".recovered.lua")):
            if (out_dir / (stem + suffix)).is_file():
                rec[key] = stem + suffix
        if "source_file" in rec:
            rec["inner"] = {"errors": ["incomplete run"]}

    path, kind, partial = _volt_pick_result(out_dir, rec)
    info = {
        "path": path,
        "kind": kind,
        "partial": partial or timed_out,
        "version": rec.get("version") or "unknown",
        "network": [line for line in (rec.get("network") or []) if line.startswith("HttpGet") or "http" in line][:5],
        "inner_errors": (rec.get("inner") or {}).get("errors") or [],
    }
    if path is None:
        reasons = [str(rec[k]) for k in ("inner_error", "devirt_error", "run_error", "error") if rec.get(k)]
        if timed_out:
            reasons.insert(0, f"timed out after {timeout} seconds")
        return False, ("\n".join(reasons) or log[-1500:] or "no output was recovered")[-1800:], info
    detail = "timed out; sending what was recovered so far" if timed_out else "completed"
    return True, detail, info


async def _run_voltfuscator_action(message, send=None) -> None:
    sender = send or message.channel.send
    jobs = await _jobs(message)
    if not jobs:
        await sender(content="Attach or reply to a `.lua`, `.luau`, or `.txt` Voltfuscator source before selecting this tool.")
        return
    job = jobs[0]
    max_dl = min(_user_config(message.author.id).get("max_dl", MAX_DL), PREMIUM_MAX_UPLOAD)
    if job.get("attachment") is not None and job["attachment"].size > max_dl:
        await sender(content=f"That upload is too large; your current input limit is {max_dl // (1024 * 1024)} MB.")
        return
    stamp = f"{int(time.time() * 1000)}_{os.getpid()}_{id(job)}_volt"
    input_path = TMP / f"{stamp}.lua"
    out_dir = TMP / f"{stamp}_voltdeob"
    await _react(message, "⏳")
    try:
        # raw bytes: the protected file must reach the decoder unchanged
        input_path.write_bytes(await _fivem_bytes(job, max_dl))
        started = time.perf_counter()
        ok, detail, info = await asyncio.to_thread(_run_voltfuscator_engine, input_path, out_dir, VOLT_TIMEOUT)
        if not ok:
            embed = _error_embed("Voltfuscator Deobfuscation Failed", job["name"], detail)
            if info.get("version"):
                embed.add_field(name="Detected", value=str(info["version"])[:1024], inline=True)
            if info.get("network"):
                embed.add_field(name="Seen in sandbox", value="\n".join(f"`{n[:180]}`" for n in info["network"])[:1024], inline=False)
            await sender(embed=embed)
            return
        output = info["path"].read_text(encoding="utf-8", errors="replace").strip() + "\n"
        header = (
            "--[[\n"
            "    DEOBFUSCATED @ 6VMS (Voltfuscator)\n"
            f"    RESULT: {info['kind']}\n"
            f"    TIME TAKEN: {time.perf_counter() - started:.2f}s\n"
            "]]\n"
        )
        data = (header + output).encode("utf-8")
        base = re.sub(r"\.(lua|luau|txt)$", "", job["name"], flags=re.I)
        partial = info["partial"]
        embed = discord.Embed(
            title="Voltfuscator: Partial Output" if partial else "Voltfuscator Deobfuscation Complete",
            description=f"**File:** `{job['name']}`\n\n{_code_preview(output)}",
            colour=discord.Colour.orange() if partial else discord.Colour.green(),
        )
        embed.add_field(name="Detected", value=str(info["version"])[:1024], inline=True)
        embed.add_field(name="Result", value=info["kind"][:1024], inline=True)
        if detail != "completed":
            embed.add_field(name="Note", value=detail[:1024], inline=False)
        if info["inner_errors"]:
            errors = "\n".join(str(e) for e in info["inner_errors"][:3])
            embed.add_field(name="Functions not decompiled", value=_code_preview(errors[-600:], 700)[:1024], inline=False)
        filename = f"{base}.voltfuscator{'.partial' if partial else ''}.lua"
        await sender(embed=embed, file=discord.File(io.BytesIO(data), filename=filename))
    except Exception as error:
        await sender(content=f"Voltfuscator failed: `{str(error)[:1000]}`")
    finally:
        input_path.unlink(missing_ok=True)
        shutil.rmtree(out_dir, ignore_errors=True)
        await _unreact(message, "⏳")


class DeobfuscatorView(discord.ui.View):
    def __init__(self, source_message: discord.Message):
        super().__init__(timeout=60)
        self.source_message = source_message
        self.used = False
        self._make_buttons()

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True

    def _disable_all(self):
        for item in self.children:
            item.disabled = True

    def _make_buttons(self):
        # NOTE: the many bot_features API deobfuscators used to be one button each,
        # which (with the fixed buttons below) could exceed Discord's hard limit of
        # 25 components / 5 rows and make the whole panel fail to render. They are
        # now a single dropdown added at the end of this method instead.

        button = discord.ui.Button(label="Luraph", style=discord.ButtonStyle.success, row=len(self.children) // 5)

        async def luraph_callback(interaction: discord.Interaction):
            if interaction.user.id != self.source_message.author.id:
                await interaction.response.send_message("Only the original requester can use this panel.", ephemeral=True)
                return
            if self.used:
                await interaction.response.send_message("This panel has already been used.", ephemeral=True)
                return
            self.used = True
            processing_embed = discord.Embed(
                title="Processing...",
                description="Running Luraph deobfuscation",
                colour=discord.Colour.gold(),
            )
            await interaction.response.send_message(embed=processing_embed)
            try:
                await asyncio.wait_for(
                    _run_luraph_action(self.source_message, interaction.followup.send),
                    timeout=850,
                )
            except asyncio.TimeoutError:
                await interaction.followup.send("Processing timed out after 150 seconds. User skipped.")
            finally:
                self._disable_all()
                try:
                    await interaction.edit_original_response(view=self)
                except:
                    pass

        button.callback = luraph_callback
        self.add_item(button)

        button = discord.ui.Button(label="Fulcrum", style=discord.ButtonStyle.success, row=len(self.children) // 5)

        async def fulcrum_callback(interaction: discord.Interaction):
            if interaction.user.id != self.source_message.author.id:
                await interaction.response.send_message("Only the original requester can use this panel.", ephemeral=True)
                return
            if self.used:
                await interaction.response.send_message("This panel has already been used.", ephemeral=True)
                return
            self.used = True
            processing_embed = discord.Embed(
                title="Processing...",
                description="Running Fulcrum deobfuscation",
                colour=discord.Colour.gold(),
            )
            await interaction.response.send_message(embed=processing_embed)
            try:
                await asyncio.wait_for(
                    _run_fulcrum_action(self.source_message, interaction.followup.send),
                    timeout=850,
                )
            except asyncio.TimeoutError:
                await interaction.followup.send("Processing timed out.")
            finally:
                self._disable_all()
                try:
                    await interaction.edit_original_response(view=self)
                except:
                    pass

        button.callback = fulcrum_callback
        self.add_item(button)

        button = discord.ui.Button(label="Voltfuscator", style=discord.ButtonStyle.success, row=len(self.children) // 5)

        async def voltfuscator_callback(interaction: discord.Interaction):
            if interaction.user.id != self.source_message.author.id:
                await interaction.response.send_message("Only the original requester can use this panel.", ephemeral=True)
                return
            if self.used:
                await interaction.response.send_message("This panel has already been used.", ephemeral=True)
                return
            self.used = True
            processing_embed = discord.Embed(
                title="Processing...",
                description="Running Voltfuscator deobfuscation (large scripts can take several minutes)",
                colour=discord.Colour.gold(),
            )
            await interaction.response.send_message(embed=processing_embed)
            try:
                await asyncio.wait_for(
                    _run_voltfuscator_action(self.source_message, interaction.followup.send),
                    timeout=VOLT_TIMEOUT + 60,
                )
            except asyncio.TimeoutError:
                await interaction.followup.send("Voltfuscator processing timed out.")
            finally:
                self._disable_all()
                try:
                    await interaction.edit_original_response(view=self)
                except:
                    pass

        button.callback = voltfuscator_callback
        self.add_item(button)

        for label, mode in (("LuaQ Logger", "luaq"), ("Luwave", "luwave")):
            button = discord.ui.Button(label=label, style=discord.ButtonStyle.success, row=len(self.children) // 5)

            async def trace_callback(interaction: discord.Interaction, selected_label=label, selected_mode=mode):
                if interaction.user.id != self.source_message.author.id:
                    await interaction.response.send_message("Only the original requester can use this panel.", ephemeral=True)
                    return
                if self.used:
                    await interaction.response.send_message("This panel has already been used.", ephemeral=True)
                    return
                self.used = True
                processing_embed = discord.Embed(
                    title="Processing...",
                    description=f"Running {selected_label}",
                    colour=discord.Colour.gold(),
                )
                await interaction.response.send_message(embed=processing_embed)
                try:
                    await asyncio.wait_for(
                        _run_relua_action(
                            self.source_message,
                            selected_label,
                            selected_mode,
                            interaction.followup.send,
                        ),
                        timeout=RELUA_TIMEOUT + 45,
                    )
                except asyncio.TimeoutError:
                    await interaction.followup.send(f"{selected_label} processing timed out.")
                finally:
                    self._disable_all()
                    try:
                        await interaction.edit_original_response(view=self)
                    except:
                        pass

            button.callback = trace_callback
            self.add_item(button)

        for label, style in (("Detect", discord.ButtonStyle.primary), ("Beautify", discord.ButtonStyle.primary), ("Luast", discord.ButtonStyle.success)):
            button = discord.ui.Button(label=label, style=style, row=len(self.children) // 5)

            async def callback(interaction: discord.Interaction, selected_label=label):
                if interaction.user.id != self.source_message.author.id:
                    await interaction.response.send_message("Only the original requester can use this panel.", ephemeral=True)
                    return
                if self.used:
                    await interaction.response.send_message("This panel has already been used.", ephemeral=True)
                    return
                self.used = True
                processing_embed = discord.Embed(
                    title="Processing...",
                    description=f"Running {selected_label}",
                    colour=discord.Colour.gold(),
                )
                await interaction.response.send_message(embed=processing_embed)
                try:
                    jobs = await _jobs(self.source_message)
                    if not jobs:
                        await interaction.followup.send("Attach or reply to a Lua source before opening `.deobf`.")
                        return
                    code = await _source({**jobs[0], "max_dl": MAX_DL})
                    filename = jobs[0]["name"]
                    path = "/detect" if selected_label == "Detect" else "/beautify" if selected_label == "Beautify" else None
                    if path:
                        await asyncio.wait_for(
                            _run_local_action(self.source_message, selected_label, path, code, filename, interaction.followup.send),
                            timeout=850,
                        )
                    else:
                        output, stats = await asyncio.wait_for(
                            asyncio.to_thread(run_luast, code, LUAJIT, TIMEOUT),
                            timeout=850,
                        )
                        await _send_api_result(interaction.followup.send, filename, "LuaST Complete", output, stats)
                except asyncio.TimeoutError:
                    await interaction.followup.send("Processing timed out after 150 seconds. User skipped.")
                finally:
                    self._disable_all()
                    try:
                        await interaction.edit_original_response(view=self)
                    except:
                        pass

            button.callback = callback
            self.add_item(button)

        # API deobfuscators (bot_features) collapsed into a single dropdown so the
        # panel stays well under Discord's 25-component / 5-row cap no matter how
        # many exist. One Select = one component (holds up to 25 options).
        sixvms = list(SIXVMS_DEOBFUSCATORS.items())[:25]
        if sixvms:
            paths = {label[:100]: path for label, path in sixvms}
            select = discord.ui.Select(
                placeholder="More deobfuscators…",
                options=[discord.SelectOption(label=label[:100], value=label[:100]) for label, _ in sixvms],
                row=min(4, (len(self.children) + 4) // 5),
            )

            async def select_callback(interaction: discord.Interaction):
                if interaction.user.id != self.source_message.author.id:
                    await interaction.response.send_message("Only the original requester can use this panel.", ephemeral=True)
                    return
                if self.used:
                    await interaction.response.send_message("This panel has already been used.", ephemeral=True)
                    return
                chosen = select.values[0]
                chosen_path = paths.get(chosen)
                if chosen_path is None:
                    await interaction.response.send_message("Unknown deobfuscator.", ephemeral=True)
                    return
                self.used = True
                processing_embed = discord.Embed(
                    title="Processing...",
                    description=f"Running {chosen}",
                    colour=discord.Colour.gold(),
                )
                await interaction.response.send_message(embed=processing_embed)
                try:
                    await asyncio.wait_for(
                        _run_local_action(self.source_message, chosen, chosen_path, send=interaction.followup.send),
                        timeout=850,
                    )
                except asyncio.TimeoutError:
                    await interaction.followup.send("Processing timed out.")
                finally:
                    self._disable_all()
                    try:
                        await interaction.edit_original_response(view=self)
                    except:
                        pass

            select.callback = select_callback
            self.add_item(select)


# ---------------------------------------------------------------------------
# .fivem — Luac / FiveM encrypted Lua 5.2 files
#   Decompile -> luadec (viruscamp/luadec, Lua 5.2/5.3; unluac fallback)
#   Decrypt   -> unluac (unluac.jar, run with Java)
# ---------------------------------------------------------------------------
UNLUAC_JAR = pathlib.Path(_env("UNLUAC_JAR") or (ROOT / "unluac.jar"))
FIVEM_TOOLS_DIR = ROOT / "fivem_tools"  # luadec-5.2 / luadec-5.3 binaries live here
FIVEM_COOLDOWN_SECONDS = 5 * 60  # Decompile / Decrypt: 5 minutes per user
FIVEM_COOLDOWNS: dict[int, float] = {}


def _luac_version(data: bytes) -> str | None:
    """Lua bytecode header: ESC 'Lua' <version byte>."""
    if len(data) > 4 and data[:4] == b"\x1bLua":
        return {0x51: "5.1", 0x52: "5.2", 0x53: "5.3", 0x54: "5.4"}.get(data[4])
    return None


def _luadec_binary(version: str | None) -> pathlib.Path | None:
    if version not in {"5.2", "5.3"}:
        return None
    for name in (f"luadec-{version}", f"luadec-{version}.exe"):
        path = FIVEM_TOOLS_DIR / name
        if path.is_file():
            if os.name != "nt" and not os.access(path, os.X_OK):
                try:
                    path.chmod(path.stat().st_mode | 0o111)
                except OSError:
                    pass
            return path
    return None


def _run_fivem_unluac(data: bytes, timeout: int) -> tuple[bool, bytes | str]:
    """Decrypt/decompile Lua 5.x bytecode with unluac. unluac writes source to stdout."""
    java = _resolve_java()
    if not java:
        return False, "Java was not found. Install a JRE or set JAVA_BIN in .env."
    if not UNLUAC_JAR.is_file():
        return False, f"unluac.jar not found at {UNLUAC_JAR}. Put unluac.jar next to bot.py."
    work = TMP / f"fivem_{int(time.time() * 1000)}_{os.getpid()}_{id(data)}"
    work.mkdir(parents=True, exist_ok=True)
    try:
        src = work / "input.luac"
        src.write_bytes(data)
        try:
            result = subprocess.run(
                [java, "-jar", str(UNLUAC_JAR), str(src)],
                cwd=str(work),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=max(5, min(int(timeout), 800)),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return False, "unluac timed out"
        except OSError as error:
            return False, f"failed to start unluac: {error}"
        out = result.stdout or b""
        if result.returncode != 0 or not out.strip():
            diag = (result.stderr or b"").decode("utf-8", "replace") or out.decode("utf-8", "replace")
            return False, _clean_diagnostic(diag or f"unluac exited with code {result.returncode}")[-1800:]
        return True, out
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _run_fivem_decompiler(data: bytes, name: str, timeout: int) -> tuple[bool, bytes | str, str]:
    """Decompile with luadec (Lua 5.2 / 5.3 bytecode); fall back to unluac for
    anything luadec cannot handle (for example Lua 5.4 or a luadec failure)."""
    version = _luac_version(data)
    binary = _luadec_binary(version)
    note = ""
    if binary is not None:
        work = TMP / f"fivem_{int(time.time() * 1000)}_{os.getpid()}_{id(data)}"
        work.mkdir(parents=True, exist_ok=True)
        try:
            src = work / "input.luac"
            src.write_bytes(data)
            try:
                result = subprocess.run(
                    [str(binary), str(src)],
                    cwd=str(work),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=max(5, min(int(timeout), 800)),
                    check=False,
                )
                out = result.stdout or b""
                if result.returncode == 0 and _has_lua_body(out.decode("utf-8", "replace")):
                    return True, out, f"luadec (Lua {version})"
                note = (result.stderr or b"").decode("utf-8", "replace").strip()[-300:] or f"exit {result.returncode}"
            except subprocess.TimeoutExpired:
                note = "luadec timed out"
            except OSError as error:
                note = f"luadec could not start: {error}"
        finally:
            shutil.rmtree(work, ignore_errors=True)
    ok, result = _run_fivem_unluac(data, timeout)
    if ok:
        why = f"luadec unavailable for Lua {version or 'unknown'}" if binary is None else f"luadec failed: {note}"
        return True, result, f"unluac ({why})"
    return False, (f"{note}\n{result}" if note else result), "unluac"


async def _fivem_jobs(message: discord.Message) -> list[dict]:
    """Like _jobs, but accepts any attachment extension (.luac / .lua / .bin)."""
    jobs, seen = [], set()
    sources = [message]
    if message.reference and message.reference.resolved:
        sources.append(message.reference.resolved)
    for source in sources:
        for attachment in getattr(source, "attachments", []):
            if attachment.id not in seen:
                seen.add(attachment.id)
                jobs.append({"name": attachment.filename, "attachment": attachment, "url": None})
        for url in URL_RE.findall(getattr(source, "content", "") or ""):
            url = url.rstrip(".,)`'\"")
            if url in seen:
                continue
            seen.add(url)
            name = url.split("?")[0].rstrip("/").split("/")[-1] or "script.luac"
            jobs.append({"name": name, "attachment": None, "url": url})
    return jobs


async def _fivem_bytes(job: dict, limit: int) -> bytes:
    """Fetch the raw bytes (bytecode must not be decoded as text)."""
    if job["attachment"] is not None:
        if job["attachment"].size and job["attachment"].size > limit:
            raise ValueError("file is too large")
        data = await job["attachment"].read()
    else:
        if http is None:
            raise RuntimeError("HTTP client is not ready")
        async with http.get(
            _raw_url(job["url"]),
            headers={"User-Agent": UA},
            timeout=aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT),
        ) as response:
            response.raise_for_status()
            data = await _read_limited(response, limit)
    if len(data) > limit:
        raise ValueError("file is too large")
    return data


async def _run_fivem_action(source_message: discord.Message, job: dict, mode: str, send) -> None:
    label = {"decompile": "Decompile", "decrypt": "Decrypt", "advanced": "Advanced Reverse"}.get(mode, "Decrypt")
    cfg = _user_config(source_message.author.id)
    timeout_s = min(cfg["timeout"], 800)
    await _react(source_message, "⏳")
    try:
        data = await _fivem_bytes(job, PREMIUM_MAX_UPLOAD)
        if mode == "decompile":
            ok, result, _ = await asyncio.to_thread(_run_fivem_decompiler, data, job["name"], timeout_s)
        else:
            ok, result = await asyncio.to_thread(_run_fivem_unluac, data, timeout_s)
        if not ok:
            await send(embed=_error_embed(f"FiveM {label} Failed", job["name"], _scrub_engine_names(str(result))))
            return
        output = result
        text = output.decode("utf-8", "replace")
        base = re.sub(r"\.(luac|lua|luau|txt|bin|fxap)$", "", job["name"], flags=re.I)
        suffix = {"decompile": ".decompiled.lua", "advanced": ".advanced.lua", "decrypt": ".decrypted.lua"}[mode]
        filename = base + suffix
        raw_url = await _pastefy(text, filename)
        embed = discord.Embed(
            title=f"FiveM {label} Complete",
            description=(
                f"**File:** `{job['name']}`\n"
                f"**Engine:** HQ Enhance Tool\n\n"
                f"{_code_preview(text)}"
            ),
            colour=discord.Colour.green(),
        )
        if raw_url:
            embed.add_field(name="Full output", value=f"[Open raw Pastefy link]({raw_url})", inline=False)
        await send(embed=embed, file=discord.File(io.BytesIO(output), filename=filename))
    except Exception as error:
        await send(content=f"FiveM {label} failed: `{_scrub_engine_names(str(error)[:1000])}`")
    finally:
        await _unreact(source_message, "⏳")


class FivemView(discord.ui.View):
    """`.fivem` panel: Decompile, Decrypt, and Advanced Reverse (premium only)."""

    def __init__(self, source_message: discord.Message, job: dict):
        super().__init__(timeout=120)
        self.source_message = source_message
        self.job = job
        self.used = False
        modes = [
            ("decompile", "Decompile", discord.ButtonStyle.primary),
            ("decrypt", "Decrypt", discord.ButtonStyle.success),
        ]
        if source_message.author.id in PREMIUM_USERS:
            modes.append(("advanced", "Advanced Reverse", discord.ButtonStyle.secondary))
        for mode, label, style in modes:
            button = discord.ui.Button(label=label, style=style)
            button.callback = self._make_callback(mode, label)
            self.add_item(button)

    def _make_callback(self, mode: str, label: str):
        async def callback(interaction: discord.Interaction):
            if interaction.user.id != self.source_message.author.id:
                await interaction.response.send_message("Only the original requester can use this panel.", ephemeral=True)
                return
            if mode == "advanced" and interaction.user.id not in PREMIUM_USERS:
                await interaction.response.send_message("Advanced Reverse is for premium users only.", ephemeral=True)
                return
            if mode in ("decompile", "decrypt"):
                remaining = int(FIVEM_COOLDOWNS.get(interaction.user.id, 0) + FIVEM_COOLDOWN_SECONDS - time.time())
                if remaining > 0:
                    await interaction.response.send_message(
                        f"Decompile and Decrypt are on cooldown. Try again in {remaining // 60}m {remaining % 60}s.",
                        ephemeral=True,
                    )
                    return
                FIVEM_COOLDOWNS[interaction.user.id] = time.time()
            if self.used:
                await interaction.response.send_message("This panel has already been used.", ephemeral=True)
                return
            self.used = True
            for item in self.children:
                item.disabled = True
            await interaction.response.edit_message(view=self)
            await interaction.followup.send(embed=discord.Embed(
                title="Processing...",
                description=f"Running {label}",
                colour=discord.Colour.gold(),
            ))
            await _run_fivem_action(self.source_message, self.job, mode, interaction.followup.send)
        return callback

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True


async def _handle_fivem(message: discord.Message) -> None:
    jobs = await _fivem_jobs(message)
    if not jobs:
        await _reply(message, "Attach or reply to a `.luac` / FiveM encrypted Lua file (or link) before using `.fivem`.")
        return
    job = jobs[0]
    if job.get("attachment") is not None and job["attachment"].size > PREMIUM_MAX_UPLOAD:
        await _reply(message, "That upload is too large; the command limit is 25 MB.")
        return
    lines = [
        f"**File:** `{job['name']}`\n",
        "Dedicated for **Luac encrypted files / FiveM encrypted files / Lua 5.2 encrypted files / .fxap files**.\n",
        "**Decompile** — HQ Enhance Tool",
        "**Decrypt** — HQ Enhance Tool",
    ]
    if message.author.id in PREMIUM_USERS:
        lines.append(
            "**Advanced Reverse** (Premium) — Custom Enhanced Decompiler/Decrypter Tool With Great Performance "
            "of able to Reverse Guns, Maps, Cars, Object, Any Fxap (fivem) Scripts."
        )
    embed = discord.Embed(
        title="FiveM Tools",
        description="\n".join(lines),
        colour=EMBED_COLOR,
    )
    await _reply(message, embed=embed, view=FivemView(message, job))
    await message.channel.send("Powered By Fivescan: https://discord.gg/nXnmNrPKp")


async def _show_deob_panel(message):
    await _reply(message, "Choose a deobfuscator or tool:", view=DeobfuscatorView(message))


async def _handle_luast(message):
    jobs = await _jobs(message)
    if not jobs:
        await _reply(message, "Attach or reply to a `.lua`, `.luau`, or `.txt` source before selecting Luast.")
        return
    await _react(message, "⏳")
    try:
        job = jobs[0]
        source = await _source({**job, "max_dl": MAX_DL})
        output, stats = await asyncio.to_thread(run_luast, source, LUAJIT, TIMEOUT)
        await _send_api_result(message.channel.send, job["name"], "LuaST Complete", output, stats)
    except Exception as error:
        await _reply(message, f"Luast deobfuscation failed: `{str(error)[:500]}`")
    finally:
        await _unreact(message, "⏳")


async def _source(job: dict) -> str:

    if job["attachment"] is not None:

        if (
            job["attachment"].size
            and job["attachment"].size
            > job["max_dl"]
        ):
            raise ValueError(
                "file is too large"
            )

        data = await job[
            "attachment"
        ].read()

        if len(data) > job["max_dl"]:
            raise ValueError(
                "file is too large"
            )

        return data.decode(
            "utf-8",
            "ignore",
        )


    if http is None:
        raise RuntimeError(
            "HTTP client is not ready"
        )

    url = _raw_url(
        job["url"]
    )

    async with http.get(
        url,
        headers={"User-Agent": UA},
        timeout=aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT),
    ) as response:

        response.raise_for_status()

        data = await _read_limited(
            response,
            job["max_dl"],
        )

    if len(data) > job["max_dl"]:
        raise ValueError(
            "file is too large"
        )

    if "<html" in data[
        :512
    ].lower().decode(
        "utf-8",
        "ignore",
    ):

        raise ValueError(
            "URL returned an HTML page instead of a raw script"
        )

    return data.decode(
        "utf-8",
        "ignore",
    )


def _run_embedded_premium_deobfuscator(
    input_path: pathlib.Path,
    output_path: pathlib.Path,
    plugin: str,
    timeout: int,
) -> tuple[bool, str]:
    if not EMBEDDED_DEOBF.is_file():
        return False, f"embedded deobfuscator not found: {EMBEDDED_DEOBF}"
    command = [
        sys.executable,
        str(EMBEDDED_DEOBF),
        str(input_path),
        "--output",
        str(output_path),
        "--obfuscator",
        plugin,
        "--no-pypy",
    ]
    try:
        result = subprocess.run(
            command,
            cwd=str(ROOT),
            env=os.environ.copy(),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=max(30, min(int(timeout), 800)),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"{plugin} deobfuscation timed out"
    except OSError as error:
        return False, f"failed to start {plugin} deobfuscator: {error}"
    if result.returncode != 0 or not output_path.is_file():
        return False, _clean_diagnostic(result.stdout or "deobfuscator failed without a diagnostic")[-2000:]
    return True, "completed"


def _run_deobfuscator(
    input_path: pathlib.Path,
    artifact_dir: pathlib.Path,
    timeout: int,
) -> tuple[bool, str, pathlib.Path | None, pathlib.Path | None]:
    """Run the embedded static deobfuscator and package every output artifact."""
    artifact_dir = artifact_dir.resolve()
    artifact_dir.mkdir(parents=True, exist_ok=True)
    input_path = input_path.resolve()
    original_path = artifact_dir / "original_input.lua"
    shutil.copyfile(input_path, original_path)

    command = [
        sys.executable,
        "-m",
        "luauvmp",
        "luraph-full",
        str(input_path),
        "-o",
        str(artifact_dir),
        "--runtime",
        str(LUNE.resolve() if LUNE.exists() else LUNE),
        "--timeout",
        str(timeout),
        "--no-lua-expert",
        "--force",
    ]

    try:
        result = subprocess.run(
            command,
            cwd=str(ROOT),
            env=os.environ.copy(),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout + 15,
        )
    except subprocess.TimeoutExpired:
        partial = _preserve_partial_deobf(artifact_dir)
        return False, f"deobfuscator timed out after {timeout} seconds", partial, None
    except OSError as error:
        partial = _preserve_partial_deobf(artifact_dir)
        return False, f"failed to start deobfuscator: {error}", partial, None

    diagnostic = _clean_diagnostic(result.stdout or "")
    decompiled = artifact_dir / "program.decompiled.luau"
    if result.returncode != 0 or not decompiled.is_file():
        partial = _preserve_partial_deobf(artifact_dir)
        return False, diagnostic or "deobfuscator failed without a diagnostic", partial, None

    # The pipeline may recreate its output directory, so copy the original
    # input again immediately before assembling the user-facing archive.
    shutil.copyfile(input_path, original_path)
    final_path = artifact_dir / "deobfuscated.lua"
    try:
        from luauvmp.luraph_analysis import analyze_stage

        analysis_paths = analyze_stage(artifact_dir)
        constants_report = json.loads(
            (artifact_dir / analysis_paths["constants_json"]).read_text(
                encoding="utf-8"
            )
        )
        bytecode_report = json.loads(
            (artifact_dir / analysis_paths["bytecode_json"]).read_text(
                encoding="utf-8"
            )
        )
    except (OSError, ValueError, ImportError) as error:
        partial = _preserve_partial_deobf(artifact_dir)
        return False, f"automatic bytecode analysis failed: {error}", partial, None

    source_text = decompiled.read_text(encoding="utf-8", errors="replace")
    # A completed pipeline can leave a metadata/header file behind when the
    # lift produced no program. Never package that as a successful result;
    # callers need useful source, not just the credit banner.
    if not _has_lua_body(source_text):
        return False, "deobfuscator produced no Lua source (only metadata/header output)", None, None
    analysis_header = (
        "-- Automatic bytecode analysis\n"
        f"-- Recovered unique constants: {constants_report['unique_constant_count']}\n"
        f"-- Constant occurrences: {constants_report['total_constant_occurrences']}\n"
        f"-- Captured bytecode: {bytecode_report['size_bytes']} bytes\n"
        f"-- Bytecode SHA-256: {bytecode_report['sha256']}\n"
        "-- Detailed reports: recovered_constants.json, recovered_constants.lua, bytecode_analysis.json\n\n"
    )
    final_path.write_text(analysis_header + source_text, encoding="utf-8")
    zip_path = artifact_dir.parent / f"{artifact_dir.name}.zip"
    try:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(artifact_dir.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(artifact_dir).as_posix())
    except OSError as error:
        return False, f"could not create deobfuscated.zip: {error}", final_path, None

    return True, diagnostic.splitlines()[-1] if diagnostic else "completed", final_path, zip_path


def _run_logger(
    input_path: pathlib.Path,
    output_path: pathlib.Path,
    timeout: int,
    logger_cfg: dict,
    engine: str = "v1",
) -> tuple[bool, str]:

    input_path = input_path.resolve()
    output_path = output_path.resolve()
    engine_info = LOGGER_ENGINES.get(engine, LOGGER_ENGINES["v1"])
    main_path = engine_info["path"].resolve()

    lune_path = (
        LUNE.resolve()
        if LUNE.exists()
        else LUNE
    )

    lute_path = (
        LUTE.resolve()
        if LUTE.exists()
        else LUTE
    )

    if not main_path.is_file():
        return False, (
            f"{main_path.name} not found ({engine_info['label']}): "
            f"{main_path}"
        )

    if not pathlib.Path(
        lune_path
    ).is_file():

        return False, (
            f"Lune not found: "
            f"{lune_path}"
        )

    if engine == "v1" and not pathlib.Path(
        lute_path
    ).is_file():

        return False, (
            f"Lute not found: "
            f"{lute_path}"
        )


    command = [
        str(lune_path),
        "run",
        str(main_path),
        str(input_path),
        str(output_path),
        "--raw",
    ]


    env = os.environ.copy()

    env["HOOKOP_BIN"] = str(
        lute_path
    )


    # These are the actual Settings keys parsed by main.luau.  Passing them
    # as CLI values makes the .cfg panel affect logger execution, not just UI.
    for setting, (_, default) in LOGGER_SETTINGS.items():
        enabled = bool(logger_cfg.get(setting, default))
        env[f"LOGGER_{setting.upper()}"] = "1" if enabled else "0"
        command.append(f"--{setting}={'true' if enabled else 'false'}")


    try:

        result = subprocess.run(
            command,
            cwd=str(ROOT),
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
        )

    except subprocess.TimeoutExpired:

        return False, (
            f"timed out after "
            f"{timeout} seconds"
        )

    except OSError as error:

        return False, (
            f"failed to start Lune: "
            f"{error}"
        )


    if result.returncode != 0 or not output_path.is_file():
        exit_note = f"exit code {result.returncode}"
        if result.returncode < 0:
            try:
                signal_name = signal.Signals(-result.returncode).name
            except ValueError:
                signal_name = f"signal {-result.returncode}"
            exit_note = f"killed by {signal_name}"
            if signal_name == "SIGKILL":
                exit_note += " (usually the host ran out of memory, or the panel killed the process)"
        elif result.returncode == 137:
            exit_note += " (killed: usually the host ran out of memory)"

        if not (result.stdout or "").strip():
            other = LOGGER_ENGINES["v12" if engine == "v1" else "v1"]["label"]
            return False, (
                f"{engine_info['label']} stopped without printing anything or writing an output file "
                f"({exit_note}).\n"
                f"If it was not killed, the script most likely failed to compile "
                f"(syntax error, or the file is not Lua/Luau). Try {other}."
            )

        diagnostic = _clean_diagnostic(result.stdout or "")

        if not output_path.is_file():
            diagnostic += f"\noutput file was not created ({exit_note})"

        return False, diagnostic


    try:

        output_text = output_path.read_text(
            encoding="utf-8",
            errors="ignore",
        )

    except OSError as error:

        return False, (
            f"could not read output: "
            f"{error}"
        )


    if output_text.startswith("--err"):
        return False, _clean_diagnostic(output_text[5:])

    if "--internal error" in output_text:
        return False, _clean_diagnostic(output_text)


    return True, (
        result.stdout.strip()
        .splitlines()[-1]
        if result.stdout.strip()
        else "completed"
    )


async def _jobs(
    message: discord.Message,
) -> list[dict]:

    jobs = []
    seen = set()

    sources = [message]

    if (
        message.reference
        and message.reference.resolved
    ):
        sources.append(
            message.reference.resolved
        )


    for source in sources:

        for attachment in getattr(
            source,
            "attachments",
            [],
        ):

            if (
                attachment.filename
                .lower()
                .endswith(OK_EXT)
                and attachment.id not in seen
            ):

                seen.add(
                    attachment.id
                )

                jobs.append({
                    "name": attachment.filename,
                    "attachment": attachment,
                    "url": None,
                })


        for url in URL_RE.findall(
            getattr(
                source,
                "content",
                "",
            ) or ""
        ):

            url = url.rstrip(
                ".,)`'\""
            )

            if url in seen:
                continue

            seen.add(url)

            name = (
                url.split("?")[0]
                .rstrip("/")
                .split("/")[-1]
                or "script.lua"
            )

            if not name.lower().endswith(
                OK_EXT
            ):
                name += ".lua"

            jobs.append({
                "name": name,
                "attachment": None,
                "url": url,
            })

    return jobs


JOB_DEADLINE = 1200  # seconds one queued job may run before the watchdog stops it
_CURRENT_JOB = {"item": None, "started": None}
_WORKER_TASK = [None]
_WATCHDOG_KILLED = [False]


async def _job_watchdog():
    """Stop a queued job that runs past JOB_DEADLINE so the queue never stalls."""
    while True:
        await asyncio.sleep(10)
        started = _CURRENT_JOB["started"]
        task = _WORKER_TASK[0]
        if started is None or task is None or task.done():
            continue
        if time.time() - started > JOB_DEADLINE:
            item = _CURRENT_JOB["item"]
            print(f"[watchdog] job exceeded {JOB_DEADLINE}s; stopping it and continuing the queue")
            _WATCHDOG_KILLED[0] = True
            _CURRENT_JOB["item"] = None
            _CURRENT_JOB["started"] = None
            task.cancel()
            if item is not None:
                try:
                    await _reply(
                        item["message"],
                        content=f"`{item['job'].get('name', 'file')}` took too long and was stopped. Try again or use trace mode.",
                    )
                except Exception:
                    traceback.print_exc()


async def _worker_supervisor():
    """Keep the job worker alive. Each job's finally block still runs task_done()
    and sets its ✅/❌ reaction, so a crash or a watchdog stop only costs that job."""
    while True:
        task = asyncio.create_task(_worker())
        _WORKER_TASK[0] = task
        try:
            await task
        except asyncio.CancelledError:
            if _WATCHDOG_KILLED[0]:
                _WATCHDOG_KILLED[0] = False
                continue
            raise
        except Exception:
            print("[worker] restarting after unexpected error:")
            traceback.print_exc()
            await asyncio.sleep(1)
        finally:
            _WORKER_TASK[0] = None


async def _worker():

    await bot.wait_until_ready()

    while True:

        item = await queue.get()
        _CURRENT_JOB["item"] = item
        _CURRENT_JOB["started"] = time.time()

        message = item["message"]
        job = item["job"]

        stamp = (
            f"{int(time.time() * 1000)}_"
            f"{os.getpid()}_"
            f"{id(job)}"
        )

        input_path = (
            TMP / f"{stamp}.lua"
        )

        output_path = (
            TMP / f"{stamp}_out.lua"
        )
        artifact_dir = TMP / f"{stamp}_deobfuscated"
        zip_path = TMP / f"{stamp}_deobfuscated.zip"


        await _unreact(
            message,
            "🕓",
        )

        await _react(
            message,
            "⏳",
        )

        ok = False

        try:

            input_path.write_text(
                await _source(job),
                encoding="utf-8",
            )

            if job.get("mode") == "deobf":
                ok, detail, final_path, produced_zip = await asyncio.to_thread(
                    _run_deobfuscator,
                    input_path,
                    artifact_dir,
                    job.get("timeout", TIMEOUT),
                )
                if ok and final_path is not None and produced_zip is not None:
                    final_data = final_path.read_bytes()
                    zip_data = produced_zip.read_bytes()
                    if len(final_data) > job.get("max_dl", MAX_DL) * 4:
                        raise ValueError("deobfuscated.lua is too large to send")
                    raw_url = await _pastefy(
                        final_data.decode("utf-8", "ignore"),
                        "deobfuscated.lua",
                    )
                    embed = discord.Embed(
                        title="Local V3 — Deobfuscation Complete",
                        description=(
                            f"**File:** `{job['name']}`\n\n"
                            f"{_code_preview(final_data.decode('utf-8', 'ignore'))}"
                        ),
                        colour=discord.Colour.green(),
                    )
                    if raw_url:
                        embed.add_field(
                            name="Raw preview",
                            value=f"[Open raw Pastefy link]({raw_url})",
                            inline=False,
                        )
                    await _reply(
                        message,
                        embed=embed,
                        files=[
                            discord.File(io.BytesIO(final_data), filename="deobfuscated.lua"),
                            discord.File(io.BytesIO(zip_data), filename="deobfuscated.zip"),
                        ],
                    )
                elif not ok and final_path is not None and final_path.is_file():
                    partial_data = final_path.read_bytes()
                    if len(partial_data) > job.get("max_dl", MAX_DL) * 4:
                        partial_data = partial_data[: job.get("max_dl", MAX_DL) * 4]
                    partial_text = partial_data.decode("utf-8", "replace")
                    raw_url = await _pastefy(partial_text, "partial-deobfuscated.lua")
                    embed = discord.Embed(
                        title="Local V3 — Deobfuscation Failed (Partial Output)",
                        description=(
                            f"**File:** `{job['name']}`\n\n"
                            f"{_code_preview(partial_text)}\n\n"
                            f"**Failure:** `{detail[:1200]}`"
                        ),
                        colour=discord.Colour.orange(),
                    )
                    if raw_url:
                        embed.add_field(
                            name="Partial raw output",
                            value=f"[Open partial output in Pastefy]({raw_url})",
                            inline=False,
                        )
                    await _reply(
                        message,
                        embed=embed,
                        file=discord.File(
                            io.BytesIO(partial_data),
                            filename="partial-deobfuscated.lua",
                        ),
                    )
            else:
                ok, detail = await asyncio.to_thread(
                    _run_logger,
                    input_path,
                    output_path,
                    job.get(
                        "timeout",
                        TIMEOUT,
                    ),
                    job.get(
                        "logger",
                        {},
                    ),
                    job.get("engine", "v1"),
                )


            if job.get("mode") != "deobf" and ok:

                data = (
                    output_path.read_bytes()
                )

                filename = re.sub(
                    r"\.(lua|txt)$",
                    "",
                    job["name"],
                    flags=re.I,
                ) + ".dump.lua"


                output_text = data.decode("utf-8", "ignore")
                raw_url = await _pastefy(output_text, filename)

                result_embed = _result_embed(job["name"], output_text, raw_url)
                engine_label = LOGGER_ENGINES.get(job.get("engine", "v1"), LOGGER_ENGINES["v1"])["label"]
                result_embed.title = f"Local V3 — {engine_label} Complete"
                await _reply(
                    message,
                    embed=result_embed,
                    file=discord.File(io.BytesIO(data), filename=filename),
                )

            elif job.get("mode") != "deobf":

                raw_url = await _pastefy(detail, f"{job['name']} error")
                engine_label = LOGGER_ENGINES.get(job.get("engine", "v1"), LOGGER_ENGINES["v1"])["label"]
                embed = _error_embed(
                    f"Local V3 — {engine_label} Failed",
                    job["name"],
                    detail,
                    raw_url,
                )

                await _reply(
                    message,
                    embed=embed,
                )


        except Exception as error:

            detail = _clean_diagnostic(str(error))
            raw_url = await _pastefy(detail, f"{job['name']} error")
            embed = _error_embed("Local V3 — Error", job["name"], detail, raw_url)

            await _reply(
                message,
                embed=embed,
            )


        finally:

            try:
                input_path.unlink(
                    missing_ok=True
                )
            except OSError:
                pass

            try:
                output_path.unlink(
                    missing_ok=True
                )
            except OSError:
                pass

            shutil.rmtree(artifact_dir, ignore_errors=True)
            zip_path.unlink(missing_ok=True)

            await _unreact(
                message,
                "⏳",
            )

            await _react(
                message,
                "✅" if ok else "❌",
            )

            _CURRENT_JOB["item"] = None
            _CURRENT_JOB["started"] = None
            queue.task_done()


async def _handle_stats(message: discord.Message) -> None:
    """Show runtime and host statistics for this discord.Client bot."""
    os_str = platform.platform() or "N/A"
    started_at = getattr(bot, "started_at", None)
    if started_at:
        uptime = datetime.now(timezone.utc) - started_at
        seconds_total = max(0, int(uptime.total_seconds()))
        days, remainder = divmod(seconds_total, 86400)
        hours, remainder = divmod(remainder, 3600)
        minutes, seconds = divmod(remainder, 60)
        if days:
            uptime_str = f"{days}d{hours}h{minutes}m{seconds}s"
        elif hours:
            uptime_str = f"{hours}h{minutes}m{seconds}s"
        else:
            uptime_str = f"{minutes}m{seconds}s"
    else:
        uptime_str = "N/A"

    cpu_str = memory_str = system_ram_str = "N/A"
    threads = "N/A"
    try:
        import psutil
        process = psutil.Process(os.getpid())
        cpu_percent = await asyncio.to_thread(psutil.cpu_percent, interval=0.1)
        cpu_str = f"{cpu_percent:.1f}%"
        memory_str = f"{process.memory_info().rss / 1024 / 1024:.1f} MB"
        system_ram = psutil.virtual_memory()
        system_ram_str = (
            f"{system_ram.percent:.1f}% "
            f"({system_ram.used / 1024**3:.2f}/{system_ram.total / 1024**3:.2f} GB)"
        )
        threads = str(process.num_threads())
    except Exception:
        pass

    guild_count = len(bot.guilds)
    # Sum each server’s reported member count; members present in multiple servers
    # are counted once per server, as requested.
    user_count = sum(guild.member_count or len(guild.members) for guild in bot.guilds)
    latency_ms = int(bot.latency * 1000) if bot.latency is not None else 0

    version = _env("VERSION", "1.0")
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            cwd=ROOT,
            timeout=2,
        ).decode().strip()
        version_str = f"v{version} • {commit}" if commit else f"v{version}"
    except (OSError, subprocess.SubprocessError):
        version_str = f"v{version}"

    # Count Python source files within this bot's directory (excluding generated/vendor trees).
    lines_of_code = 0
    file_count = 0
    for root, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in {"__pycache__", ".git", "node_modules", "venv", ".venv", "bot_tmp"}]
        for filename in files:
            if not filename.endswith(".py"):
                continue
            file_count += 1
            try:
                with open(os.path.join(root, filename), encoding="utf-8", errors="ignore") as source_file:
                    lines_of_code += sum(1 for _ in source_file)
            except OSError:
                pass

    support = _env("SUPPORT_SERVER", "https://dsc.gg/6vms")
    commands_url = _env("COMMANDS_URL", "https://guns.lol/6vf0")
    bot_name = bot.user.name if bot.user else "Bot"
    bot_id = bot.user.id if bot.user else 1544295909863591957
    avatar = bot.user.display_avatar.url if bot.user else None
    invite = f"https://discord.com/oauth2/authorize?client_id={bot_id}&permissions=8&scope=bot"

    embed = discord.Embed(
        title=bot_name,
        description=(
            f"**Total servers:** {guild_count:,} • **Combined members:** {user_count:,}\n"
            f"**Uptime:** {uptime_str} • **Latency:** {latency_ms}ms\n"
            f"**CPU:** {cpu_str} • **System RAM:** {system_ram_str}\n"
            f"**Bot memory:** {memory_str} • **Threads:** {threads}\n"
            f"**OS:** {os_str}\n"
            f"**Version:** {version_str}"
        ),
        colour=discord.Colour.from_rgb(253, 187, 245),
    )
    if avatar:
        embed.set_thumbnail(url=avatar)
    embed.set_footer(text=f"{file_count:,} Python files • {lines_of_code:,} lines")

    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="Support", url=support, style=discord.ButtonStyle.link))
    view.add_item(discord.ui.Button(label="Invite", url=invite, style=discord.ButtonStyle.link))
    view.add_item(discord.ui.Button(label="View Commands", url=commands_url, style=discord.ButtonStyle.link))
    await _reply(message, embed=embed, view=view)


async def _send_help(message):

    prefix = _user_config(
        message.author.id
    )["prefix"]

    embed = discord.Embed(
        title="Local V3 — GAY-LOGGER 3000",
        description=(
            f"`{prefix} <file/url>` — "
            f"process a Lua/TXT source\n\n"
            "`.deobf <file>` — "
            "open the Deobfuscator panel (Luraph, Fulcrum, Voltfuscator, LuaQ, Luwave, ...)\n\n"
            "`.luraphdeobf <file>` / `.ib1deobf <file>` — "
            "Luraph panel (v15.2 BETA, v15.1, v15.0, v14.9, v14.8, v14.7, v14.3) or IronBrew1; always returns a file (partial output when recovery fails). "
            "v15.1 / v15.2 also send a `.zip` with the full output; **Devirtualizer (15.2)** sends only the devirtualized output\n\n"
            "`.luraphdumper <file>` — "
            "free local Luraph Dumper (no cooldown)\n\n"
            "`.mvdeobf <file>` — "
            "local MoonVeil detection and deobfuscation; no remote API\n\n"
            "`.fivem <file>` — "
            "FiveM / Luac / Lua 5.2 / .fxap encrypted files: Decompile, Decrypt or Advanced Reverse (premium)\n\n"
            "`.detect` — "
            "detect the obfuscator through Local\n\n"
            "`.beautify` — "
            "beautify Lua through Local\n\n"
            "`.rename` — "
            "rename variables through Local\n\n"
            f"`{prefix}help` — "
            f"show this help\n\n"
            "`.cfg` — "
            "open your logger configuration panel\n\n"
            "`.get` — "
            "show your saved configuration; `.get <link>` fetches a raw or normal link as a file\n\n"
            "`.set [channel ID|off]` — "
            "restrict this server to one channel; no ID uses the current channel\n\n"
            "`.goofy <file>` — "
            "send a Lua/TXT file to Goofyscator API\n\n"
            "`.dump <file>` — "
            "run locally with LuaJIT and capture table.concat output\n\n"
            "`.shareinvite [off]` — "
            "server admins: share a server invite with the bot owner\n\n"
            "`.stats` — show bot uptime, latency, host resources and build information"
        ),
        colour=EMBED_COLOR,
    )

    await _reply(
        message,
        embed=embed,
    )


async def _handle_set_channel(message, argument: str = ""):
    if message.guild is None:
        await _reply(message, "`.set` can only be used inside a server.")
        return

    permissions = getattr(message.author, "guild_permissions", None)
    if not permissions or not permissions.manage_guild:
        await _reply(message, "You need **Manage Server** permission to use `.set`.")
        return

    value = argument.strip().lower()
    if value in {"off", "all", "none", "0"}:
        _set_server_channel_id(message.guild, 0)
        await _reply(message, "Channel filter disabled; I will respond in all channels.")
        return

    if value.startswith("<#") and value.endswith(">"):
        value = value[2:-1]
    if value:
        try:
            channel_id = int(value)
        except ValueError:
            await _reply(message, "Usage: `.set [channel ID|off]`.")
            return
        channel = message.guild.get_channel(channel_id)
        if channel is None:
            await _reply(message, "That channel is not in this server.")
            return
    else:
        channel = message.channel
        channel_id = channel.id

    _set_server_channel_id(message.guild, channel_id)
    await _reply(message, f"Channel filter set to {channel.mention}. I will only respond there.")


async def _handle_get_link(message, arg: str) -> bool:
    """`.get <link>` or reply to a link: fetch it (raw or normal) and send it back as a file."""
    urls = URL_RE.findall(arg or "")
    if not urls:
        ref = message.reference.resolved if message.reference else None
        if ref is not None:
            urls = URL_RE.findall(getattr(ref, "content", "") or "")
            if not urls:
                urls = [a.url for a in getattr(ref, "attachments", [])]
    if not urls:
        return False
    if http is None:
        await _reply(message, "`get` failed: HTTP client is not ready")
        return True
    url = urls[0].rstrip(".,)`'\"")
    fetch_url = _raw_url(url)
    max_dl = _user_config(message.author.id)["max_dl"]
    await _react(message, "⏳")
    try:
        async with http.get(
            fetch_url,
            headers={"User-Agent": UA},
            timeout=aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT),
        ) as response:
            response.raise_for_status()
            data = await _read_limited(response, max_dl)
        if len(data) > max_dl:
            raise ValueError("file is too large")
        if b"<html" in data[:512].lower():
            raise ValueError("link returned an HTML page instead of a raw file")
        name = fetch_url.split("?")[0].rstrip("/").split("/")[-1] or "script.lua"
        if name.lower() == "raw" or "." not in name:
            name = "script.lua"
        await _reply(message, file=discord.File(io.BytesIO(data), filename=name))
    except Exception as error:
        await _reply(message, f"`get` failed: `{str(error)[:400]}`")
    finally:
        await _unreact(message, "⏳")
    return True


async def _handle_goofy(message):

    if http is None:

        await _reply(
            message,
            "`goofy` failed: HTTP client is not ready",
        )

        return


    attachment = next(
        (
            a
            for a in message.attachments
            if a.filename
            .lower()
            .endswith(OK_EXT)
        ),
        None,
    )


    if attachment is None:

        await _reply(
            message,
            "Attach a `.lua` or `.txt` file with `.goofy`.",
        )

        return


    if (
        attachment.size
        and attachment.size > MAX_DL
    ):

        await _reply(
            message,
            "`goofy` failed: file is too large",
        )

        return


    data = await attachment.read()


    if len(data) > MAX_DL:

        await _reply(
            message,
            "`goofy` failed: file is too large",
        )

        return


    form = aiohttp.FormData()

    form.add_field(
        "file",
        data,
        filename=attachment.filename,
        content_type="text/plain",
    )


    await _react(
        message,
        "⏳",
    )


    try:

        async with http.post(
            SIXVMS_API_BASE.rstrip("/") + "/goofyscator",
            headers={"Accept": "application/json", **({"X-Api-Key": SIXVMS_API_KEY} if SIXVMS_API_KEY else {})},
            data=form,
            timeout=120,
        ) as response:

            body = await response.read()


            if response.status >= 400:

                detail = (
                    body.decode(
                        "utf-8",
                        "ignore",
                    )
                    .strip()
                )

                embed = discord.Embed(
                    title="Goofyscator Failed",
                    description=(
                        f"**File:** `{attachment.filename}`\n"
                        f"**HTTP:** `{response.status}`\n"
                        f"**Error:** `{detail[:400]}`"
                    ),
                    colour=EMBED_COLOR,
                )

                await _reply(
                    message,
                    embed=embed,
                )

                return


            content_type = (
                response.headers
                .get(
                    "Content-Type",
                    "",
                )
                .lower()
            )

            output = None


            if "application/json" in content_type:

                try:

                    payload = json.loads(
                        body.decode(
                            "utf-8",
                            "ignore",
                        )
                    )

                    if isinstance(
                        payload,
                        dict,
                    ):

                        for key in (
                            "output",
                            "decompiled",
                            "result",
                            "code",
                            "script",
                            "content",
                        ):

                            value = payload.get(
                                key
                            )

                            if (
                                isinstance(
                                    value,
                                    str,
                                )
                                and value
                            ):

                                output = value
                                break

                except json.JSONDecodeError:
                    pass


            if output is None:

                output = body.decode(
                    "utf-8",
                    "ignore",
                )

            output = strip_lua_comments(output).strip() + "\n"


            if not output.strip():

                embed = discord.Embed(
                    title="Goofyscator Failed",
                    description=(
                        f"**File:** `{attachment.filename}`\n"
                        "**Error:** API returned empty output"
                    ),
                    colour=EMBED_COLOR,
                )

                await _reply(
                    message,
                    embed=embed,
                )

                return


            filename = re.sub(
                r"\.(lua|txt)$",
                "",
                attachment.filename,
                flags=re.I,
            ) + ".goofy.lua"


            await _reply(
                message,
                file=discord.File(
                    io.BytesIO(
                        output.encode(
                            "utf-8"
                        )
                    ),
                    filename=filename,
                ),
            )


    except asyncio.TimeoutError:

        embed = discord.Embed(
            title="Goofyscator Failed",
            description=(
                f"**File:** `{attachment.filename}`\n"
                "**Error:** API timed out"
            ),
            colour=EMBED_COLOR,
        )

        await _reply(
            message,
            embed=embed,
        )


    except aiohttp.ClientError as error:

        embed = discord.Embed(
            title="Goofyscator Failed",
            description=(
                f"**File:** `{attachment.filename}`\n"
                f"**Error:** `{str(error)[:400]}`"
            ),
            colour=EMBED_COLOR,
        )

        await _reply(
            message,
            embed=embed,
        )


    finally:

        await _unreact(
            message,
            "⏳",
        )


@bot.event
async def on_error(event: str, *args, **kwargs):
    """Last-resort Discord event error handler; keep the bot alive and log detail."""
    detail = traceback.format_exc()
    print(f"[discord-error] event={event}\n{detail}")


@bot.event
async def on_ready():

    global http

    if http is None or http.closed:

        http = aiohttp.ClientSession()


    if not any(
        task.get_name()
        == "local-v3-worker"
        for task in asyncio.all_tasks()
    ):

        asyncio.create_task(
            _worker_supervisor(),
            name="local-v3-worker",
        )
        asyncio.create_task(
            _job_watchdog(),
            name="local-v3-watchdog",
        )


    print(
        f"logged in as {bot.user}"
    )

    print(
        f"[runtime] Lune: {LUNE}"
    )

    print(
        f"[runtime] Lute: {LUTE}"
    )

    print(
        f"[runtime] main.luau: {MAIN_LUAU}"
    )


@bot.event
async def on_message(
    message: discord.Message,
):

    if message.author == bot.user:
        return


    cfg = _user_config(
        message.author.id
    )

    content = message.content or ""
    stripped = content.strip()
    lower = stripped.lower()

    prefix = cfg["prefix"]
    if lower == ".whitelist" or lower.startswith(".whitelist "):
        await _handle_whitelist(message, stripped[len(".whitelist"):].strip())
        return
    if lower == ".admin":
        await _send_admin_help(message)
        return
    if lower == ".leave" or lower.startswith(".leave "):
        await _handle_leave(message, stripped[len(".leave"):])
        return
    if lower == ".shareinvite" or lower.startswith(".shareinvite "):
        await _handle_share_invite(message, stripped[len(".shareinvite"):])
        return
    if lower == ".servers":
        await _handle_servers(message)
        return
    if lower == ".serverwhitelist" or lower.startswith(".serverwhitelist "):
        await _handle_server_whitelist(message, stripped[len(".serverwhitelist"):].strip())
        return

    # servers under the member minimum only get the notice, and only for bot commands
    words = lower.split(maxsplit=1)
    is_command = (
        (bool(words) and words[0] in BOT_COMMANDS)
        or lower.startswith(".goofy")
        or content.startswith(prefix)
    )
    if is_command and not await _server_allowed(message.guild):
        if not message.author.bot:
            await _reply(message, SMALL_SERVER_MESSAGE)
        return

    premium_luraph_command = lower == ".luraphdeobf" or lower.startswith(".luraphdeobf ")
    premium_ib1_command = lower == ".ib1deobf" or lower.startswith(".ib1deobf ")
    luraph_dumper_command = lower == ".luraphdumper" or lower.startswith(".luraphdumper ")
    moonveil_command = lower == ".mvdeobf" or lower.startswith(".mvdeobf ")
    deobf_command = lower == ".deobf" or lower.startswith(".deobf ")
    detect_command = lower == ".detect"
    beautify_command = lower == ".beautify"
    rename_command = lower == ".rename"

    if lower == ".set" or lower.startswith(".set "):
        await _handle_set_channel(message, stripped[4:])
        return

    server_channel_id = _server_channel_id(message.guild)
    if server_channel_id and message.channel.id != server_channel_id:
        return

    if lower == ".stats":
        await _handle_stats(message)
        return

    if premium_luraph_command:
        await _handle_luraph_panel(message)
        return

    if moonveil_command:
        await _handle_moonveil_deobf(message)
        return

    if lower == ".fivem" or lower.startswith(".fivem "):
        await _handle_fivem(message)
        return

    if premium_ib1_command:
        await _handle_premium_deobf(message, "ironbrew1", "IronBrew1")
        return

    if luraph_dumper_command:
        await _handle_luraph_dumper(message)
        return


    if deobf_command:
        await _show_deob_panel(message)
        return

    if detect_command:
        await _run_local_action(message, "Detect", "/detect")
        return

    if beautify_command:
        await _run_local_action(message, "Beautify", "/beautify")
        return

    if rename_command:
        await _run_local_action(message, "Rename", "/rename")
        return


    if lower == ".help":

        await _send_help(
            message
        )

        return


    if lower == ".get" or lower.startswith(".get "):

        if await _handle_get_link(message, stripped[4:]):
            return

        await _reply(
            message,
            embed=_cfg_embed(
                message.author.id
            ),
        )

        return


    if lower == ".cfg":

        _save_configs(CONFIGS)

        await _reply(
            message,
            embed=_cfg_embed(
                message.author.id
            ),
            view=ConfigView(
                message.author.id
            ),
        )

        return


    if lower.startswith(".goofy"):

        await _handle_goofy(
            message
        )

        return


    if lower == ".dump" or lower.startswith(".dump "):

        await _handle_dump(message)

        return


    if not content.startswith(prefix):

        return


    jobs = await _jobs(
        message
    )


    if not jobs:

        embed = discord.Embed(
            title="Local V3 — No Input",
            description=(
                f"Attach a `.lua`/`.txt` file "
                f"or include a raw script URL "
                f"with `{prefix}`."
            ),
            colour=EMBED_COLOR,
        )

        await _reply(
            message,
            embed=embed,
        )

        return


    for job in jobs:

        job["timeout"] = cfg["timeout"]
        job["max_dl"] = cfg["max_dl"]
        job["logger"] = dict(
            cfg["logger"]
        )
        job["mode"] = "logger"


    choice_view = LoggerChoiceView(message, jobs)
    choice_view.panel_message = await _reply(
        message,
        embed=_logger_choice_embed(jobs),
        view=choice_view,
    )


async def main():
    _ensure_posix_exec_bits()

    tokens = _configured_tokens()
    if not tokens:
        raise SystemExit("Set DISCORD_TOKEN or BOT_TOKENS in .env")

    # Each token gets its own process, Discord client, queue, HTTP session, and
    # event loop. This avoids sharing module-level client state across bots.
    if len(tokens) > 1 and os.environ.get("BOT_MULTI_CHILD") != "1":
        children = []
        try:
            for index, token in enumerate(tokens, start=1):
                child_env = os.environ.copy()
                child_env["DISCORD_TOKEN"] = token
                child_env.pop("BOT_TOKENS", None)
                child_env["BOT_MULTI_CHILD"] = "1"
                print(f"[multibot] starting bot {index}/{len(tokens)}", flush=True)
                children.append(await asyncio.create_subprocess_exec(
                    sys.executable, str(pathlib.Path(__file__).resolve()),
                    env=child_env,
                ))

            # Keep supervising until any bot exits. An unexpected exit shuts
            # down the group rather than silently leaving a partial deployment.
            await asyncio.wait(
                [asyncio.create_task(child.wait()) for child in children],
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for child in children:
                if child.returncode is None:
                    child.terminate()
            await asyncio.gather(*(child.wait() for child in children), return_exceptions=True)
        return

    try:
        await bot.start(tokens[0])
    finally:
        if http is not None and not http.closed:
            await http.close()


if __name__ == "__main__":
    asyncio.run(main())