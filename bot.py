import asyncio
import io
import json
import os
import time
import zipfile
import discord
from discord.ext import commands
from dotenv import load_dotenv
from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    TextBlock,
    tool,
    create_sdk_mcp_server,
)

load_dotenv()

intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)

DISCORD_MAX_LEN = 1990  # leave room for code block markers


async def stream_output(ctx, stream, label: str):
    """Read lines from an asyncio stream and flush to Discord in chunks."""
    buffer = ""
    async for raw in stream:
        line = raw.decode(errors="replace")
        if len(buffer) + len(line) > DISCORD_MAX_LEN:
            await ctx.send(f"```\n{buffer}\n```")
            buffer = ""
        buffer += line
    if buffer.strip():
        await ctx.send(f"```\n{buffer}\n```")


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")


@bot.event
async def on_message(message):
    if message.author.bot:
        return

    # Respond when the bot is mentioned
    if bot.user in message.mentions:
        content = message.content
        for mention in (f"<@{bot.user.id}>", f"<@!{bot.user.id}>"):
            content = content.replace(mention, "").strip()

        ctx = await bot.get_context(message)
        if content:
            await ask_claude(ctx, prompt=content)
        else:
            await ctx.send("What would you like to ask?")
        return

    await bot.process_commands(message)

@bot.command(name="mkdir")
async def mkdir_command(ctx, *, path: str):
    """Create a directory (and any missing parents).
    Usage: !mkdir <path>"""
    target = os.path.join(bot_cwd, path) if not os.path.isabs(path) else path
    target = os.path.normpath(target)
    try:
        os.makedirs(target, exist_ok=False)
        await ctx.send(f"📂 Created: `{target}`")
    except FileExistsError:
        await ctx.send(f"❌ Already exists: `{target}`")
    except PermissionError:
        await ctx.send(f"❌ Permission denied: `{target}`")


@bot.command(name="ls")
async def ls_command(ctx, *, path: str = None):
    """List files in the current (or given) directory.
    Usage: !ls [path]"""
    if path:
        target = os.path.join(bot_cwd, path) if not os.path.isabs(path) else path
        target = os.path.normpath(target)
    else:
        target = bot_cwd
    try:
        entries = sorted(os.scandir(target), key=lambda e: (not e.is_dir(), e.name.lower()))
    except FileNotFoundError:
        await ctx.send(f"❌ Not found: `{target}`")
        return
    except PermissionError:
        await ctx.send(f"❌ Permission denied: `{target}`")
        return

    lines = [f"📁 `{target}`"]
    for e in entries:
        icon = "📂" if e.is_dir() else "📄"
        lines.append(f"{icon} {e.name}")

    text = "\n".join(lines)
    if len(text) > 1990:
        text = text[:1990] + "\n…"
    await ctx.send(text)


@bot.command(name="help")
async def help_command(ctx):
    """Show this help message.
    Usage: !help"""
    lines = ["**Commands**"]
    for cmd in sorted(bot.commands, key=lambda c: c.name):
        doc = (cmd.help or "").strip()
        # first line is the description, second line (if present) is Usage:
        parts = [p.strip() for p in doc.splitlines() if p.strip()]
        description = parts[0] if parts else "No description."
        usage = next((p for p in parts if p.startswith("Usage:")), None)
        lines.append(f"`!{cmd.name}` — {description}")
        if usage:
            lines.append(f"  {usage}")
    await ctx.send("\n".join(lines))


@bot.command(name="cd")
async def cd_command(ctx, *, path: str = None):
    """Change the browse directory (does not affect Claude's session).
    Usage: !cd [path]"""
    global bot_cwd
    if path is None:
        await ctx.send(f"📁 Browse directory: `{bot_cwd}`\n📌 Session directory: `{session_cwd}`")
        return
    candidate = os.path.join(bot_cwd, path) if not os.path.isabs(path) else path
    candidate = os.path.normpath(candidate)
    if not os.path.isdir(candidate):
        await ctx.send(f"❌ Not a directory: `{candidate}`")
        return
    bot_cwd = candidate
    await ctx.send(f"📁 Browse directory → `{bot_cwd}`")


@bot.command(name="cat")
async def cat_command(ctx, *, path: str):
    """Print the contents of a file.
    Usage: !cat <path>"""
    target = os.path.join(bot_cwd, path) if not os.path.isabs(path) else path
    target = os.path.normpath(target)
    if not os.path.isfile(target):
        await ctx.send(f"❌ Not a file: `{target}`")
        return
    try:
        with open(target, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
    except PermissionError:
        await ctx.send(f"❌ Permission denied: `{target}`")
        return
    if not content:
        await ctx.send(f"`{target}` is empty.")
        return
    # Split into Discord-sized chunks inside a code block
    for i in range(0, len(content), DISCORD_MAX_LEN):
        chunk = content[i:i + DISCORD_MAX_LEN]
        await ctx.send(f"```\n{chunk}\n```")


@bot.command(name="upload")
async def upload_command(ctx):
    """Upload attached files into the current browse directory.
    Usage: !upload (with file attachments)"""
    if not ctx.message.attachments:
        await ctx.send("❌ Please attach at least one file.")
        return
    saved = []
    for attachment in ctx.message.attachments:
        dest = os.path.join(bot_cwd, attachment.filename)
        await attachment.save(dest)
        saved.append(attachment.filename)
    names = ", ".join(f"`{f}`" for f in saved)
    await ctx.send(f"✅ Saved {len(saved)} file(s) to `{bot_cwd}`: {names}")


@bot.command(name="download")
async def download_command(ctx, *, path: str = None):
    """Download a file, or zip a directory (defaults to browse directory).
    Usage: !download [path]"""
    if path is None:
        target = bot_cwd
    else:
        target = os.path.join(bot_cwd, path) if not os.path.isabs(path) else path
        target = os.path.normpath(target)

    if not os.path.exists(target):
        await ctx.send(f"❌ Not found: `{target}`")
        return

    if os.path.isfile(target):
        await ctx.send(file=discord.File(target))
        return

    # Directory — zip it in memory
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, _, files in os.walk(target):
            for fname in files:
                full = os.path.join(root, fname)
                zf.write(full, os.path.relpath(full, target))
    buf.seek(0)
    zip_name = os.path.basename(target.rstrip("/\\")) + ".zip"
    await ctx.send(file=discord.File(buf, filename=zip_name))


EDIT_INTERVAL = 1.5   # minimum seconds between Discord message edits
MAX_MSG_LEN  = 1900  # leave room for markdown

current_session_id: str | None = None
bot_cwd     = os.getcwd()   # used by !cd / !ls / !mkdir — browse freely
session_cwd = os.getcwd()   # used by Claude as its working directory


@bot.command(name="new")
async def new_command(ctx):
    """Start a new Claude session rooted at the current browse directory.
    Usage: !new"""
    global current_session_id, session_cwd
    current_session_id = None
    session_cwd = bot_cwd
    await ctx.send(f"✅ New session started in `{session_cwd}`.")


def _format_tool_response(response) -> str:
    """Extract a readable string from a tool_response dict."""
    if isinstance(response, dict):
        parts = []
        if response.get("stdout", "").strip():
            parts.append(response["stdout"].strip())
        if response.get("stderr", "").strip():
            parts.append(f"stderr: {response['stderr'].strip()}")
        return "\n".join(parts) if parts else json.dumps(response, ensure_ascii=False)
    return str(response)


@bot.command(name="ask")
async def ask_claude(ctx, *, prompt: str):
    """Ask Claude something, with live tool call output.
    Usage: !ask <prompt>"""
    global current_session_id

    # Each piece of output gets its own Discord message.
    # text_msg: the message currently accumulating streamed text (None = not yet created)
    # tool_msg: the message for the in-progress tool call (pre creates, post edits)
    text_buffer = ""
    text_msg    = None
    tool_msg    = None
    last_edit   = 0.0

    async def flush_text():
        """Send (or finalize) the current text message and reset state."""
        nonlocal text_buffer, text_msg, last_edit
        if not text_buffer.strip():
            text_buffer = ""
            text_msg    = None
            return
        chunks = [text_buffer[i:i + MAX_MSG_LEN] for i in range(0, len(text_buffer), MAX_MSG_LEN)]
        if text_msg is None:
            text_msg = await ctx.send(chunks[0])
        else:
            await text_msg.edit(content=chunks[0])
        for chunk in chunks[1:]:
            await ctx.send(chunk)
        text_buffer = ""
        text_msg    = None
        last_edit   = time.monotonic()

    async def on_pre_tool(input_data, tool_use_id, context):
        nonlocal tool_msg
        await flush_text()
        tool_name  = input_data.get("tool_name", "?")
        tool_input = input_data.get("tool_input", {})
        args = json.dumps(tool_input, ensure_ascii=False)
        if len(args) > 200:
            args = args[:200] + "…"
        tool_msg = await ctx.send(f"▶ **{tool_name}** `{args}`")
        return {}

    async def on_post_tool(input_data, tool_use_id, context):
        nonlocal tool_msg
        tool_name  = input_data.get("tool_name", "?")
        tool_input = input_data.get("tool_input", {})
        args = json.dumps(tool_input, ensure_ascii=False)
        if len(args) > 200:
            args = args[:200] + "…"
        result = _format_tool_response(input_data.get("tool_response", {}))
        if len(result) > 500:
            result = result[:500] + "…"
        content = f"▶ **{tool_name}** `{args}`\n✓ {result}"
        if len(content) > MAX_MSG_LEN:
            content = content[:MAX_MSG_LEN] + "…"
        if tool_msg:
            await tool_msg.edit(content=content)
        else:
            await ctx.send(content)
        tool_msg = None
        return {}

    @tool(
        "send_file",
        "Send a file as a Discord attachment to the user. Use this when the user asks for a file, or when a result is best delivered as a downloadable file.",
        {"file_path": str, "message": str},
    )
    async def send_file(args):
        path = os.path.abspath(args["file_path"])
        message = args.get("message", "")
        if not os.path.isfile(path):
            return {"content": [{"type": "text", "text": f"Error: file not found: {path}"}]}
        await ctx.send(message or "", file=discord.File(path))
        return {"content": [{"type": "text", "text": f"Sent {path}"}]}

    server = create_sdk_mcp_server("discord", tools=[send_file])

    options = ClaudeAgentOptions(
        cwd=session_cwd,
        allowed_tools=["Read", "Edit", "Write", "Bash", "Glob", "Grep", "WebSearch", "WebFetch"],
        permission_mode="bypassPermissions",
        mcp_servers={"discord": server},
        system_prompt=(
            "You are running inside a Discord bot. Your text responses are sent as Discord messages.\n"
            "Format your output accordingly:\n"
            "- Use Discord markdown: **bold**, *italic*, `inline code`, ```code blocks```, > quotes\n"
            "- Keep each response focused and reasonably concise — Discord messages are read in a chat context, not as a document\n"
            "- Avoid very long unbroken walls of text; use bullet points or short paragraphs instead\n"
            "- Do not add meta-commentary like 'Here is my response:' or closing remarks like 'Let me know if you need anything else'\n"
            "- Tool calls are displayed separately by the bot, so you do not need to narrate or repeat what tools you ran\n"
            "- You have access to a `send_file` tool to send files directly to the user as Discord attachments"
        ),
        hooks={
            "PreToolUse":  [HookMatcher(matcher=".*", hooks=[on_pre_tool])],
            "PostToolUse": [HookMatcher(matcher=".*", hooks=[on_post_tool])],
        },
    )
    if current_session_id:
        options.resume = current_session_id

    try:
        async with ClaudeSDKClient(options=options) as client:
            await client.query(prompt)
            async for message in client.receive_response():
                if isinstance(message, SystemMessage) and message.subtype == "init":
                    current_session_id = message.data.get("session_id", current_session_id)

                elif isinstance(message, AssistantMessage):
                    for block in message.content:
                        if isinstance(block, TextBlock):
                            text_buffer += block.text
                            now = time.monotonic()
                            if now - last_edit >= EDIT_INTERVAL:
                                excerpt = text_buffer[-MAX_MSG_LEN:]
                                if text_msg is None:
                                    text_msg = await ctx.send(excerpt)
                                else:
                                    await text_msg.edit(content=excerpt)
                                last_edit = now

                elif isinstance(message, ResultMessage):
                    break

    except Exception as exc:
        await ctx.send(f"Error: `{exc}`")
        return

    await flush_text()


bot.run(os.getenv("DISCORD_CLAW_TOKEN"))
