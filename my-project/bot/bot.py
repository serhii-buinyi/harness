"""Telegram bot that drives a Claude agent (Claude Agent SDK) in this project.

- Send a PDF          -> converted to text by scripts/pdf2txt.sh (text layer when
                         the PDF has one, OCR for scanned pages) and the .txt is
                         sent back. Caption: OCR language (e.g. ukr+eng), add
                         "ocr" to force OCR on every page.
- Send a text message -> it goes to the Claude agent (system prompt from
                         bot/system_prompt.md, plus the BOT_AGENTS subagents from
                         .claude/agents). The conversation continues until /new,
                         also across bot restarts. Messages sent while the agent works are
                         passed to it as soon as it finishes its current step.
- /stop (or "stop")   -> cancels the running PDF conversion or agent task.
- /status ("status")  -> what is running, for how long, and its progress.
- The agent can ask you questions (buttons, or type your own answer).
- Anything beyond reading project files needs your OK: the bot shows the full
  command or edit with Approve / Deny buttons. File edits outside input/ and
  output/ are refused without asking.

Only private chats with allowlisted users are served.

Config (env vars; on AWS systemd loads them from SSM Parameter Store):
  TELEGRAM_BOT_TOKEN   bot token from @BotFather
  ANTHROPIC_API_KEY    Anthropic API key
  ALLOWED_USER_IDS     comma-separated numeric Telegram user IDs
  PROJECT_DIR          project root (default: parent of this file's folder)
  CLAUDE_MODEL         default claude-opus-5-5
  MAX_BUDGET_USD       spend cap per agent task (default 5)
  BOT_STATE_FILE       where chat sessions are saved (default ~/.pdf-agent-sessions.json)
The secrets are removed from this process's environment at start-up, so the
PDF tools and the agent's shell commands never inherit them.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from claude_agent_sdk import (
    AgentDefinition,
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
)
from claude_agent_sdk.types import (
    PermissionResultAllow,
    PermissionResultDeny,
    ToolPermissionContext,
)
import yaml
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ChatType
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs URLs containing the bot token
log = logging.getLogger("pdf-agent")

PROJECT_DIR = Path(os.environ.get("PROJECT_DIR", Path(__file__).resolve().parent.parent)).resolve()
INPUT_DIR = PROJECT_DIR / "input"
OUTPUT_DIR = PROJECT_DIR / "output"
# On the server input/ and output/ are symlinks to /var/lib/pdf-agent/*, so
# compare against the resolved paths.
WRITABLE_DIRS = (INPUT_DIR.resolve(), OUTPUT_DIR.resolve())
PDF_SCRIPT = PROJECT_DIR / "scripts" / "pdf2txt.sh"
MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
MAX_BUDGET_USD = float(os.environ.get("MAX_BUDGET_USD", "5"))
STATE_FILE = Path(os.environ.get("BOT_STATE_FILE", Path.home() / ".pdf-agent-sessions.json"))
SYSTEM_PROMPT_FILE = Path(__file__).resolve().parent / "system_prompt.md"
# Only these subagents are loaded in the bot. The others in .claude/agents
# (architect, devops, security, reviewer) work on terraform/ and src/, which are
# not deployed to the server; they are for local development with Claude Code.
BOT_AGENTS = ("pdf-processor",)
# No web access in the bot: PDF text is untrusted, and a prompt injected into it
# must not get a way to send data out. (Bash still needs the user's approval.)
BOT_DISALLOWED_TOOLS = ["WebFetch", "WebSearch"]

APPROVAL_TIMEOUT_S = 600
QUESTION_TIMEOUT_S = 1800
PDF_TIMEOUT_S = 3 * 3600
PROGRESS_EDIT_EVERY_S = 15
TG_MAX_CHARS = 3500         # under Telegram's 4096 limit, with room for UTF-16 surrogates
APPROVAL_INLINE_MAX = 2500  # longer tool inputs are sent as a file next to the buttons
LANG_RE = re.compile(r"^[a-z_]{3,}(\+[a-z_]{3,})*$")
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
READ_TOOLS = {"Read", "Glob", "Grep", "LS"}  # free inside the project, refused outside
GLOB_CHARS = set("*?[{")
STOP_WORDS = {"stop", "cancel", "стоп"}
STATUS_WORDS = {"status", "status?", "статус"}
# Greetings and "what are you" get the built-in introduction: instant, free,
# and it works even when the Anthropic API is unavailable (e.g. no credits).
INTRO_RE = re.compile(
    r"^\s*(hi|hii+|hello|hey|yo|start|help|menu|info|about|"
    r"who are you|what are you|what can you do|what do you do|"
    r"привіт|привет|вітаю|добрий день|добрый день|здравствуйте|допомога|помощь|"
    r"хто ти|що ти|що ти вмієш|кто ты|что ты|что ты умеешь)[\s!?.,)]*$",
    re.IGNORECASE)

# ---------------------------------------------------------------- config
def load_config() -> tuple[str, str, set[int]]:
    """Read secrets and remove them from the environment so children can't inherit them."""
    token = os.environ.pop("TELEGRAM_BOT_TOKEN", "")
    api_key = os.environ.pop("ANTHROPIC_API_KEY", "")
    allowed_raw = os.environ.pop("ALLOWED_USER_IDS", "")
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set")
    if not api_key:
        log.warning("ANTHROPIC_API_KEY not set; the agent will try other Claude credentials")
    parts = [x for x in allowed_raw.replace(" ", "").split(",") if x]
    bad = [x for x in parts if not x.isdigit()]
    if bad:
        raise SystemExit(f"ALLOWED_USER_IDS must be numeric Telegram user IDs (got {bad}). "
                         "Ask @userinfobot in Telegram for your ID.")
    allowed = {int(x) for x in parts}
    if not allowed:
        log.warning("ALLOWED_USER_IDS is empty: nobody can use the bot. Send /id to get your ID.")
    return token, api_key, allowed


def installed_ocr_langs() -> set[str]:
    try:
        out = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return set()
    return {line.strip() for line in out.splitlines()[1:] if line.strip()}


def load_project_agents(agents_dir: Path, names: Iterable[str] | None = None) -> dict[str, AgentDefinition]:
    """Load .claude/agents/*.md (YAML frontmatter: name, description, tools, model).

    names: load only these agents (None = all). A named agent that is missing or
    malformed is an error, so a broken deploy fails at start-up, not mid-task.
    """
    wanted = set(names) if names is not None else None
    agents: dict[str, AgentDefinition] = {}
    for path in sorted(agents_dir.glob("*.md")):
        m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n?(.*)$", path.read_text(), re.S)
        if not m:
            log.warning("Skipping %s: no YAML frontmatter", path)
            continue
        meta = yaml.safe_load(m.group(1)) or {}
        if not isinstance(meta, dict):
            raise SystemExit(f"{path}: frontmatter must be a YAML mapping")
        name = str(meta.get("name") or path.stem).strip()
        if wanted is not None and name not in wanted:
            continue
        tools = meta.get("tools")
        if isinstance(tools, str):
            tools = [t.strip() for t in tools.split(",") if t.strip()]
        agents[name] = AgentDefinition(
            description=str(meta.get("description") or name).strip(),
            prompt=m.group(2).strip(),
            tools=tools or None,
            model=str(meta.get("model") or "inherit").strip(),
        )
    missing = (wanted or set()) - agents.keys()
    if missing:
        raise SystemExit(f"Agent definition(s) not found in {agents_dir}: {sorted(missing)}")
    return agents


def load_sessions() -> dict[int, str]:
    try:
        return {int(k): str(v) for k, v in json.loads(STATE_FILE.read_text()).items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError):
        log.warning("Can't read %s; starting without saved conversations", STATE_FILE, exc_info=True)
        return {}


def save_sessions() -> None:
    """Write atomically (temp file + rename), readable only by the bot user."""
    try:
        tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump({str(k): v for k, v in sessions.items()}, fh)
        os.replace(tmp, STATE_FILE)
    except OSError:
        log.warning("Can't save conversations to %s", STATE_FILE, exc_info=True)


TOKEN, API_KEY, ALLOWED_USERS = load_config()
OCR_LANGS = installed_ocr_langs()
PROJECT_AGENTS = load_project_agents(PROJECT_DIR / ".claude" / "agents", BOT_AGENTS)
SYSTEM_PROMPT = SYSTEM_PROMPT_FILE.read_text()


# ---------------------------------------------------------------- state
@dataclass
class Job:
    """The one task a chat may have running: a PDF conversion or an agent task."""
    kind: str                       # "pdf" or "agent"
    title: str
    started: float = field(default_factory=time.monotonic)
    progress: str = "starting"
    proc: asyncio.subprocess.Process | None = None
    client: ClaudeSDKClient | None = None
    task: asyncio.Task | None = None
    followups: list[str] = field(default_factory=list)  # user messages sent while it works
    stopping: bool = False


@dataclass
class Waiter:
    """Something waiting for the user: a tool approval or a question."""
    chat_id: int
    future: asyncio.Future
    kind: str                       # "approval" or "question"
    options: list[str] = field(default_factory=list)
    multi: bool = False
    selected: set[int] = field(default_factory=set)


sessions: dict[int, str] = load_sessions()  # chat_id -> Claude session id (kept until /new)
jobs: dict[int, Job] = {}           # chat_id -> running job
waiters: dict[str, Waiter] = {}     # id in button data -> what is waiting for the user


def is_allowed(update: Update) -> bool:
    user, chat = update.effective_user, update.effective_chat
    return (user is not None and user.id in ALLOWED_USERS
            and chat is not None and chat.type == ChatType.PRIVATE)


def elapsed(job: Job) -> str:
    s = int(time.monotonic() - job.started)
    return f"{s // 60}m {s % 60:02d}s"


async def send_long(chat, text: str) -> None:
    text = text.strip() or "(empty reply)"
    for i in range(0, len(text), TG_MAX_CHARS):
        chunk = text[i:i + TG_MAX_CHARS]
        if chunk.strip():
            await chat.send_message(chunk)


def _inside(file_path: str, dirs) -> bool:
    # expanduser: the tools expand "~", so "~/.claude" must count as outside.
    p = Path(file_path).expanduser()
    resolved = (p if p.is_absolute() else PROJECT_DIR / p).resolve()
    return any(resolved == d or d in resolved.parents for d in dirs)


def inside_writable_dirs(file_path: str) -> bool:
    return _inside(file_path, WRITABLE_DIRS)


def inside_project(file_path: str) -> bool:
    return _inside(file_path, (PROJECT_DIR, *WRITABLE_DIRS))


def glob_inside_project(pattern: str) -> bool:
    """Whether a glob pattern can only match inside the project.

    Refuses "..", "~", and absolute or brace alternatives ("{/etc/*,x}") unless
    the fixed part before the first wildcard is inside the project.
    """
    if not pattern:
        return True
    if re.search(r"[{,]\s*[/~]", pattern) or pattern.startswith("~"):
        return False
    p = Path(pattern)
    if ".." in p.parts:
        return False
    if not p.is_absolute():
        return True
    fixed: list[str] = []
    for part in p.parts:
        if GLOB_CHARS & set(part):
            break
        fixed.append(part)
    return inside_project(str(Path(*fixed)))


def read_allowed(tool_name: str, tool_input: dict) -> bool:
    """Read-only tools may look anywhere inside the project, nowhere else."""
    target = str(tool_input.get("file_path") or tool_input.get("path") or ".")
    if not inside_project(target):
        return False
    if tool_name == "Glob":
        return glob_inside_project(str(tool_input.get("pattern") or ""))
    if tool_name == "Grep":
        return glob_inside_project(str(tool_input.get("glob") or ""))
    return True


def chat_waiters(chat_id: int, kind: str | None = None) -> list[tuple[str, Waiter]]:
    return [(k, w) for k, w in waiters.items()
            if w.chat_id == chat_id and (kind is None or w.kind == kind) and not w.future.done()]


async def wait_for_user(chat, kind: str, send, timeout: float, **extra):
    """Register a waiter, send the prompt (send(wid) -> coroutine), wait for the answer."""
    wid = uuid.uuid4().hex[:12]
    waiter = Waiter(chat_id=chat.id, kind=kind,
                    future=asyncio.get_running_loop().create_future(), **extra)
    waiters[wid] = waiter
    try:
        await send(wid)
        return await asyncio.wait_for(waiter.future, timeout=timeout)
    except asyncio.TimeoutError:
        return None
    finally:
        waiters.pop(wid, None)


# ---------------------------------------------------------------- commands
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        await update.effective_chat.send_message(
            f"Not allowed. Your Telegram user ID is {update.effective_user.id}; "
            "ask the owner to add it. (Only private chats are supported.)")
        return
    await update.effective_chat.send_message(intro_text())


def intro_text() -> str:
    langs = ", ".join(sorted(OCR_LANGS - {"osd"})) or "eng"
    return (
        "👋 I'm a PDF assistant: a Claude AI agent running on a private server.\n\n"
        "📄 Send me a PDF (up to 20 MB) and I'll return its text. Scanned pages are "
        "recognised with OCR. Put the language in the caption, e.g. ukr+eng "
        f"(installed: {langs}); add \"ocr\" to force OCR on every page.\n\n"
        "Good things to upload:\n"
        "• scanned documents, letters, certificates\n"
        "• contracts and agreements\n"
        "• invoices, receipts, bank statements\n"
        "• forms, reports, articles, book chapters\n\n"
        "💬 Then ask me about it, for example:\n"
        "• \"Summarise it in 5 points\"\n"
        "• \"Find all dates, amounts and names\"\n"
        "• \"Translate page 2 into English\"\n"
        "• \"What are my obligations under this contract?\"\n"
        "• \"Compare it with the previous PDF\"\n\n"
        "Every command I want to run needs your OK (Approve / Deny buttons), and you "
        "can keep writing while I work.\n\n"
        "/stop - cancel what is running\n/status - show progress\n"
        "/new - start a new conversation\n/id - your Telegram user ID")


def api_error_text(kind: str | None, detail: str | None) -> str:
    """A clear message for a failed Claude API call (the user can't act on raw API text)."""
    detail = (detail or "").strip()
    low = f"{kind or ''} {detail}".lower()
    if "billing" in low or "credit balance" in low:
        return ("⚠️ The bot's Anthropic API account is out of credits, so I can't answer "
                "right now. The owner needs to add credits at console.anthropic.com → "
                "Settings → Billing.\n\nPDF to text still works: just send a PDF.")
    if "authentication" in low or "401" in low or "invalid x-api-key" in low:
        return ("⚠️ The bot's Anthropic API key is invalid or revoked. The owner needs to "
                "update it.\n\nPDF to text still works: just send a PDF.")
    if "rate_limit" in low or "429" in low:
        return "⚠️ Too many requests to the Claude API right now. Try again in a minute."
    if "overloaded" in low or "529" in low or "server_error" in low or "5xx" in low:
        return "⚠️ The Claude API is temporarily unavailable. Try again in a few minutes."
    return f"⚠️ Claude API error{f' ({kind})' if kind else ''}: {detail[:500] or 'no details'}"


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_chat.send_message(f"Your Telegram user ID: {update.effective_user.id}")


async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    if update.effective_chat.id in jobs:
        await update.effective_chat.send_message("Something is still running. /stop it first.")
        return
    sessions.pop(update.effective_chat.id, None)
    save_sessions()
    await update.effective_chat.send_message("New conversation started.")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    chat = update.effective_chat
    job = jobs.get(chat.id)
    if not job:
        await chat.send_message("Nothing is running.")
        return
    waiting = chat_waiters(chat.id)
    extra = ""
    if waiting:
        extra = "\nWaiting for your " + ("approval" if waiting[0][1].kind == "approval" else "answer") + " above."
    if job.followups:
        extra += f"\n{len(job.followups)} message(s) from you queued for the agent."
    what = "PDF conversion" if job.kind == "pdf" else "Agent task"
    await chat.send_message(f"{what}: {job.title}\nRunning for {elapsed(job)}\nNow: {job.progress}{extra}\n\n/stop to cancel")


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    chat = update.effective_chat
    job = jobs.get(chat.id)
    if not job:
        await chat.send_message("Nothing is running.")
        return
    if job.stopping:
        await chat.send_message("Already stopping…")
        return
    job.stopping = True
    job.followups.clear()
    for _, w in chat_waiters(chat.id):   # unblock pending approvals/questions
        w.future.set_result(None)
    await chat.send_message("Stopping…")

    if job.kind == "pdf" and job.proc and job.proc.returncode is None:
        try:
            os.killpg(job.proc.pid, signal.SIGTERM)  # kills tesseract/pdftoppm too
        except ProcessLookupError:
            pass
    elif job.kind == "agent":
        try:
            if job.client:
                await asyncio.wait_for(job.client.interrupt(), timeout=10)
        except Exception:  # noqa: BLE001 - fall through to a hard cancel
            log.warning("interrupt failed; cancelling the task", exc_info=True)
        # If the agent doesn't wind down by itself, cancel it (closes the CLI process).
        await asyncio.sleep(20)
        if jobs.get(chat.id) is job and job.task and not job.task.done():
            job.task.cancel()


# ---------------------------------------------------------------- PDF pipeline
async def on_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    chat, msg = update.effective_chat, update.message
    if chat.id in jobs:
        await msg.reply_text("Busy with another task. /status to see it, /stop to cancel it.")
        return

    words = (msg.caption or "").lower().split()
    mode = "ocr" if "ocr" in words else "auto"
    lang = next((w for w in words if w != "ocr"), "eng")
    unknown = [part for part in lang.split("+") if OCR_LANGS and part not in OCR_LANGS]
    if not LANG_RE.match(lang) or unknown:
        langs = ", ".join(sorted(OCR_LANGS - {"osd"})) or "eng"
        await msg.reply_text(f"Caption must be an installed OCR language ({langs}), e.g. ukr+eng, optionally plus \"ocr\".")
        return

    original = Path(msg.document.file_name or "document.pdf").stem[:80] or "document"
    job_id = uuid.uuid4().hex[:12]  # unique name: no collisions, no path tricks
    INPUT_DIR.mkdir(exist_ok=True)
    pdf_path = INPUT_DIR / f"{job_id}.pdf"
    job = Job(kind="pdf", title=f"{original}.pdf", task=asyncio.current_task())
    jobs[chat.id] = job
    try:
        try:
            tg_file = await msg.document.get_file()
        except TelegramError as exc:
            await msg.reply_text(f"Can't download this file ({exc}). Telegram bots can only download files up to 20 MB.")
            return
        await tg_file.download_to_drive(pdf_path)
        status_msg = await msg.reply_text(f"Converting {original}.pdf (OCR language: {lang}, mode: {mode})…\n"
                                          "/status for progress, /stop to cancel.")

        job.proc = await asyncio.create_subprocess_exec(
            str(PDF_SCRIPT), str(pdf_path), lang, "300", mode,
            cwd=PROJECT_DIR, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True)  # own process group, so /stop and timeouts kill tesseract too
        log_lines: list[str] = []
        last_edit = time.monotonic()

        async def read_output():
            nonlocal last_edit
            async for raw in job.proc.stdout:
                line = raw.decode(errors="replace").rstrip()
                log_lines.append(line)
                if line.startswith("PROGRESS "):
                    done, total = line.split()[1].split("/")
                    job.progress = f"page {done} of {total}"
                    if time.monotonic() - last_edit > PROGRESS_EDIT_EVERY_S:
                        last_edit = time.monotonic()
                        try:
                            await status_msg.edit_text(f"Converting {original}.pdf: page {done} of {total} "
                                                       f"({elapsed(job)})\n/stop to cancel.")
                        except TelegramError:
                            pass
            await job.proc.wait()

        try:
            await asyncio.wait_for(read_output(), timeout=PDF_TIMEOUT_S)
        except asyncio.TimeoutError:
            os.killpg(job.proc.pid, signal.SIGKILL)
            await job.proc.wait()
            await msg.reply_text("Conversion took longer than 3 hours and was stopped.")
            return

        if job.stopping:
            await chat.send_message(f"Stopped. Conversion of {original}.pdf was cancelled ({job.progress}).")
            return
        out_dir = OUTPUT_DIR / job_id
        result = out_dir / f"{job_id}.txt"
        if job.proc.returncode != 0 or not result.exists() or result.stat().st_size == 0:
            await send_long(chat, f"Conversion failed (exit {job.proc.returncode}):\n" + "\n".join(
                l for l in log_lines if not l.startswith("PROGRESS"))[-3000:])
            return

        shutil.rmtree(out_dir / "png", ignore_errors=True)  # page images are large; text is kept
        summary = next((l for l in reversed(log_lines) if l.startswith("Done:")), "Done")
        with result.open("rb") as fh:
            await msg.reply_document(document=fh, filename=f"{original}.txt",
                                     caption=f"{original}.txt — {summary[6:]}"[:1000])
        await chat.send_message(f"Saved on the server as input/{job_id}.pdf and output/{job_id}/ "
                                "— you can ask the agent about it.")
    finally:
        if jobs.get(chat.id) is job:
            jobs.pop(chat.id)


# ---------------------------------------------------------------- agent: approvals and questions
def question_keyboard(wid: str, options: list[str], selected: set[int], multi: bool) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(("☑️ " if i in selected else "") + label[:60], callback_data=f"q:{wid}:{i}")]
            for i, label in enumerate(options)]
    if multi:
        rows.append([InlineKeyboardButton("Done ✅", callback_data=f"q:{wid}:done")])
    return InlineKeyboardMarkup(rows)


async def ask_questions(chat, job: Job, tool_input: dict):
    """AskUserQuestion: show each question with buttons; typed text is a free answer."""
    questions = tool_input.get("questions", [])
    answers: dict[str, str] = {}
    for q in questions:
        options = [o.get("label", "") for o in q.get("options", [])]
        multi = bool(q.get("multiSelect"))
        text = q.get("question", "")
        descriptions = "\n".join(f"• {o.get('label')}: {o.get('description', '')}" for o in q.get("options", []))
        hint = "Pick one or more, then Done" if multi else "Pick one"

        async def send(wid, text=text, options=options, multi=multi, descriptions=descriptions, hint=hint):
            await chat.send_message(f"❓ {text}\n\n{descriptions}\n\n{hint}, or type your own answer.",
                                    reply_markup=question_keyboard(wid, options, set(), multi))

        job.progress = "waiting for your answer"
        answer = await wait_for_user(chat, "question", send, QUESTION_TIMEOUT_S, options=options, multi=multi)
        if answer is None:
            return PermissionResultDeny(message="The user did not answer (timed out or stopped).", interrupt=job.stopping)
        answers[text] = answer
    job.progress = "working"
    return PermissionResultAllow(updated_input={"questions": questions, "answers": answers})


def make_permission_handler(chat, job: Job):
    async def can_use_tool(tool_name: str, tool_input: dict, ctx: ToolPermissionContext):
        if job.stopping:
            return PermissionResultDeny(message="The user stopped the task.", interrupt=True)

        if tool_name == "AskUserQuestion":
            return await ask_questions(chat, job, tool_input)

        # Reading inside the project needs no prompt (Claude Code default); reading
        # outside it (e.g. /proc/self/environ, ~/.claude) is refused outright.
        if tool_name in READ_TOOLS:
            if read_allowed(tool_name, tool_input):
                return PermissionResultAllow(updated_input=tool_input)
            return PermissionResultDeny(message="Reading outside the project folder is not allowed.")

        if tool_name in WRITE_TOOLS:
            target = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
            if not target or not inside_writable_dirs(target):
                await chat.send_message(f"Blocked: the agent tried to change {target or 'a file'} "
                                        "(only input/ and output/ may be changed).")
                return PermissionResultDeny(message="Only files inside input/ and output/ may be changed.")

        # Show the complete input: never ask the user to approve something they can't see.
        details = tool_input.get("command", "") if tool_name == "Bash" else json.dumps(tool_input, ensure_ascii=False, indent=2)

        async def send(wid):
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Approve", callback_data=f"perm:{wid}:y"),
                InlineKeyboardButton("❌ Deny", callback_data=f"perm:{wid}:n"),
            ]])
            if len(details) <= APPROVAL_INLINE_MAX:
                await chat.send_message(f"🔐 The agent wants to use {tool_name}:\n\n{details}", reply_markup=keyboard)
            else:
                await chat.send_document(
                    document=io.BytesIO(details.encode()), filename=f"{tool_name}-{wid}.txt",
                    caption=f"🔐 The agent wants to use {tool_name}. It is long, so the full "
                            "content is in this file. Read it before approving.",
                    reply_markup=keyboard)

        job.progress = f"waiting for your approval ({tool_name})"
        approved = await wait_for_user(chat, "approval", send, APPROVAL_TIMEOUT_S)
        if approved is None and not job.stopping:
            await chat.send_message("No answer in 10 minutes: denied.")
        if approved:
            job.progress = f"running {tool_name}"
            return PermissionResultAllow(updated_input=tool_input)
        job.progress = "working"
        return PermissionResultDeny(message="The user denied this action in Telegram.", interrupt=job.stopping)

    return can_use_tool


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_allowed(update):
        await query.answer("Not allowed.")
        return
    kind, wid, value = query.data.split(":")
    waiter = waiters.get(wid)
    if waiter is None or waiter.future.done():
        await query.answer("This request has expired.")
        await query.edit_message_reply_markup(reply_markup=None)
        return

    if kind == "perm":
        approved = value == "y"
        waiter.future.set_result(approved)
        await query.answer("Approved" if approved else "Denied")
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text("✅ Approved" if approved else "❌ Denied")
        return

    # question
    if waiter.multi and value != "done":
        waiter.selected ^= {int(value)}
        await query.answer()
        await query.edit_message_reply_markup(
            reply_markup=question_keyboard(wid, waiter.options, waiter.selected, True))
        return
    if waiter.multi:
        if not waiter.selected:
            await query.answer("Pick at least one option, or type an answer.")
            return
        answer = ", ".join(waiter.options[i] for i in sorted(waiter.selected))
    else:
        answer = waiter.options[int(value)]
    waiter.future.set_result(answer)
    await query.answer()
    await query.edit_message_reply_markup(reply_markup=None)
    await query.message.reply_text(f"➡️ {answer}")


# ---------------------------------------------------------------- agent chat
async def keep_stream_open(input_data, tool_use_id, context):
    # Documented workaround: a PreToolUse hook keeps the stream open for can_use_tool.
    return {"continue_": True}


def agent_options(chat, job: Job) -> ClaudeAgentOptions:
    env = {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1", "DISABLE_AUTOUPDATER": "1"}
    if API_KEY:
        env["ANTHROPIC_API_KEY"] = API_KEY  # only to the Claude CLI; scrubbed from its shell commands
    return ClaudeAgentOptions(
        cwd=str(PROJECT_DIR),
        model=MODEL,
        # Don't load the developer's .claude/settings.json allow rules: the bot
        # decides permissions itself (reading the project is free, the rest asks).
        setting_sources=[],
        agents=PROJECT_AGENTS,
        system_prompt={"type": "preset", "preset": "claude_code", "append": SYSTEM_PROMPT},
        disallowed_tools=BOT_DISALLOWED_TOOLS,
        permission_mode="default",
        can_use_tool=make_permission_handler(chat, job),
        hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[keep_stream_open])]},
        resume=sessions.get(chat.id),
        max_turns=60,
        max_budget_usd=MAX_BUDGET_USD,
        env=env,
    )


def describe_tool_use(block: ToolUseBlock) -> str:
    inp = block.input or {}
    detail = inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("description") or ""
    return f"{block.name} {str(detail)[:80]}".strip()


async def run_agent(chat, job: Job, first_message: str) -> None:
    prompt = first_message
    last_sent = ""
    cost = None
    api_error: tuple[str | None, str | None] | None = None  # (kind, detail)
    try:
        async with ClaudeSDKClient(options=agent_options(chat, job)) as client:
            job.client = client
            while prompt is not None:
                await chat.send_action(ChatAction.TYPING)
                await client.query(prompt)
                final_text = None
                async for message in client.receive_response():
                    if isinstance(message, AssistantMessage) and message.error:
                        # The API call failed; its text is the raw error, not a reply.
                        text = " ".join(b.text for b in message.content if isinstance(b, TextBlock))
                        api_error = (str(message.error), text)
                    elif isinstance(message, AssistantMessage):
                        for block in message.content:
                            if isinstance(block, TextBlock) and block.text.strip() and not job.stopping:
                                await send_long(chat, block.text)   # progress the agent reports
                                last_sent = block.text.strip()
                            elif isinstance(block, ToolUseBlock):
                                job.progress = describe_tool_use(block)
                        await chat.send_action(ChatAction.TYPING)
                    elif isinstance(message, ResultMessage):
                        if sessions.get(chat.id) != message.session_id:
                            sessions[chat.id] = message.session_id
                            save_sessions()
                        cost = message.total_cost_usd
                        if message.is_error and (api_error or message.api_error_status):
                            api_error = api_error or (str(message.api_error_status), message.result)
                        elif message.subtype == "success" and not message.is_error:
                            final_text = message.result
                        elif not job.stopping:
                            final_text = f"The agent stopped: {message.subtype}. {' '.join(message.errors or [])}"
                if job.stopping:
                    await chat.send_message("Stopped. The conversation is kept: write to continue, or /new.")
                    return
                if api_error:
                    log.warning("Claude API error: %s %s", *api_error)
                    await chat.send_message(api_error_text(*api_error))
                    return
                if final_text and final_text.strip() != last_sent:
                    await send_long(chat, final_text)
                # Messages the user sent while the agent was working go in as the next turn.
                if job.followups:
                    prompt = "\n\n".join(job.followups)
                    job.followups.clear()
                    job.progress = "reading your new message(s)"
                else:
                    prompt = None
    except asyncio.CancelledError:
        await chat.send_message("Stopped.")
    except Exception as exc:  # report, don't crash the bot
        log.exception("agent run failed")
        await send_long(chat, f"Agent error: {str(exc)[:1500]}")
        return
    if cost is not None and not job.stopping:
        await chat.send_message(f"✔️ Done in {elapsed(job)} (cost ≈ ${cost:.3f})")


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if not is_allowed(update):
        await chat.send_message("Not allowed. Send /id and give your ID to the owner.")
        return
    text = update.message.text.strip()
    job = jobs.get(chat.id)

    if text.lower() in STOP_WORDS and job:
        await cmd_stop(update, context)
        return
    if text.lower() in STATUS_WORDS:
        await cmd_status(update, context)
        return

    # A typed reply while a question is open answers that question.
    open_questions = chat_waiters(chat.id, "question")
    if open_questions:
        _, waiter = open_questions[0]
        waiter.future.set_result(text)
        await chat.send_message(f"➡️ {text}")
        return

    if not job and INTRO_RE.match(text):
        await chat.send_message(intro_text())
        return

    if job:
        if chat_waiters(chat.id, "approval"):
            await chat.send_message("Please press Approve or Deny above first (or /stop).")
        elif job.kind == "agent":
            job.followups.append(text)
            await chat.send_message("Got it, I'll pass this to the agent after its current step. /stop to cancel the task.")
        else:
            await chat.send_message(f"Busy converting {job.title} ({job.progress}). /status or /stop.")
        return

    job = Job(kind="agent", title=text[:60] + ("…" if len(text) > 60 else ""), task=asyncio.current_task())
    jobs[chat.id] = job
    try:
        await run_agent(chat, job, text)
    finally:
        if jobs.get(chat.id) is job:
            jobs.pop(chat.id)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Unhandled error", exc_info=context.error)
    if isinstance(update, Update) and update.effective_chat and is_allowed(update):
        try:
            await update.effective_chat.send_message(f"Something went wrong: {str(context.error)[:500]}")
        except TelegramError:
            pass


# ---------------------------------------------------------------- main
async def post_init(app: Application) -> None:
    await app.bot.set_my_commands([
        ("status", "Show what is running"),
        ("stop", "Cancel what is running"),
        ("new", "Start a new conversation"),
        ("id", "Show your Telegram user ID"),
        ("start", "Help"),
    ])


def main() -> None:
    app = (
        Application.builder()
        .token(TOKEN)
        # Needed: /stop, /status, buttons and extra messages must be handled while
        # a long agent task or PDF conversion is still running.
        .concurrent_updates(True)
        .post_init(post_init)
        .build()
    )
    new_messages = filters.UpdateType.MESSAGE  # ignore edited messages and channel posts
    app.add_handler(CommandHandler(["start", "help"], cmd_start, filters=new_messages))
    app.add_handler(CommandHandler("id", cmd_id, filters=new_messages))
    app.add_handler(CommandHandler("new", cmd_new, filters=new_messages))
    app.add_handler(CommandHandler("stop", cmd_stop, filters=new_messages))
    app.add_handler(CommandHandler("status", cmd_status, filters=new_messages))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^(perm|q):"))
    app.add_handler(MessageHandler(new_messages & filters.Document.PDF, on_pdf))
    app.add_handler(MessageHandler(new_messages & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    log.info("Bot started. Project: %s, model: %s, budget/task: $%.2f, agents: %s, OCR langs: %s, "
             "allowed users: %s, saved conversations: %d", PROJECT_DIR, MODEL, MAX_BUDGET_USD,
             sorted(PROJECT_AGENTS), sorted(OCR_LANGS), sorted(ALLOWED_USERS), len(sessions))
    app.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY])


if __name__ == "__main__":
    main()
