"""Tests for the bot's security boundary: what the agent may read, write and run."""

import asyncio
import json

import pytest
from claude_agent_sdk.types import PermissionResultAllow, PermissionResultDeny

import bot

PROJECT = bot.PROJECT_DIR


class FakeChat:
    id = 42

    def __init__(self):
        self.sent: list[str] = []

    async def send_message(self, text, **_):
        self.sent.append(text)

    async def send_document(self, caption="", **_):
        self.sent.append(caption)


def decide(tool, tool_input, job=None):
    chat = FakeChat()
    handler = bot.make_permission_handler(chat, job or bot.Job(kind="agent", title="t"))
    return asyncio.run(handler(tool, tool_input, None)), chat


# ------------------------------------------------------------------ reading
@pytest.mark.parametrize("tool,tool_input", [
    ("Read", {"file_path": "bot/bot.py"}),
    ("Read", {"file_path": str(PROJECT / "scripts" / "pdf2txt.sh")}),
    ("Glob", {"pattern": "**/*.md"}),
    ("Glob", {"pattern": "*.py", "path": "bot"}),
    ("Glob", {"pattern": str(PROJECT / "bot" / "*.py")}),
    ("Grep", {"pattern": "TODO"}),
    ("Grep", {"pattern": "TODO", "glob": "*.py"}),
    ("LS", {"path": "output"}),
])
def test_reads_inside_project_are_allowed(tool, tool_input):
    result, _ = decide(tool, tool_input)
    assert isinstance(result, PermissionResultAllow)


@pytest.mark.parametrize("tool,tool_input", [
    ("Read", {"file_path": "/etc/passwd"}),
    ("Read", {"file_path": "/proc/self/environ"}),
    ("Read", {"file_path": "~/.claude/settings.json"}),
    ("Read", {"file_path": "../../.ssh/id_rsa"}),
    ("Glob", {"pattern": "/etc/*"}),
    ("Glob", {"pattern": "/**/*.pem"}),
    ("Glob", {"pattern": "~/*"}),
    ("Glob", {"pattern": "../**/*"}),
    ("Glob", {"pattern": "**/../../*"}),
    ("Glob", {"pattern": "{/etc/*,x}"}),
    ("Glob", {"pattern": "*.py", "path": "/etc"}),
    ("Grep", {"pattern": "key", "path": "/var"}),
    ("Grep", {"pattern": "key", "glob": "/etc/*"}),
    ("Grep", {"pattern": "key", "glob": "../*"}),
    ("LS", {"path": "/"}),
])
def test_reads_outside_project_are_refused(tool, tool_input):
    result, _ = decide(tool, tool_input)
    assert isinstance(result, PermissionResultDeny)


def test_symlink_out_of_project_is_refused(tmp_path, monkeypatch):
    project = tmp_path / "project"
    (project / "input").mkdir(parents=True)
    (project / "escape").symlink_to("/etc")
    monkeypatch.setattr(bot, "PROJECT_DIR", project)
    assert not bot.inside_project("escape/passwd")
    assert bot.inside_project("input/x.pdf")


# ------------------------------------------------------------------ writing
@pytest.mark.parametrize("path", ["output/a/notes.txt", "input/new.pdf"])
def test_writes_in_data_dirs_go_to_approval(path, monkeypatch):
    # Allowed past the folder check, so the user is asked; simulate a Deny.
    async def no(*_a, **_k):
        return False
    monkeypatch.setattr(bot, "wait_for_user", no)
    result, chat = decide("Write", {"file_path": path, "content": "x"})
    assert isinstance(result, PermissionResultDeny)
    assert "denied" in result.message
    assert not any("Blocked" in m for m in chat.sent)


@pytest.mark.parametrize("tool,tool_input", [
    ("Write", {"file_path": "bot/bot.py", "content": "x"}),
    ("Edit", {"file_path": "CLAUDE.md", "old_string": "a", "new_string": "b"}),
    ("Write", {"file_path": "output/../bot/bot.py", "content": "x"}),
    ("Write", {"file_path": "~/.bashrc", "content": "x"}),
    ("NotebookEdit", {"notebook_path": "/tmp/x.ipynb"}),
    ("Write", {"content": "no path"}),
])
def test_writes_outside_data_dirs_are_blocked_without_asking(tool, tool_input, monkeypatch):
    async def must_not_ask(*_a, **_k):
        raise AssertionError("the user must not be asked")
    monkeypatch.setattr(bot, "wait_for_user", must_not_ask)
    result, chat = decide(tool, tool_input)
    assert isinstance(result, PermissionResultDeny)
    assert any("Blocked" in m for m in chat.sent)


# ------------------------------------------------------------------ approvals
def test_bash_waits_for_the_user_and_shows_the_full_command():
    async def scenario():
        chat = FakeChat()
        job = bot.Job(kind="agent", title="t")
        handler = bot.make_permission_handler(chat, job)
        command = "echo " + "x" * 100
        task = asyncio.create_task(handler("Bash", {"command": command}, None))
        for _ in range(100):
            if bot.chat_waiters(chat.id, "approval"):
                break
            await asyncio.sleep(0.01)
        [(_, waiter)] = bot.chat_waiters(chat.id, "approval")
        assert command in chat.sent[-1]
        waiter.future.set_result(True)
        return await task

    assert isinstance(asyncio.run(scenario()), PermissionResultAllow)


def test_stopped_job_denies_everything():
    job = bot.Job(kind="agent", title="t", stopping=True)
    result, _ = decide("Read", {"file_path": "bot/bot.py"}, job)
    assert isinstance(result, PermissionResultDeny) and result.interrupt


# ------------------------------------------------------------------ configuration
def test_bot_loads_only_its_own_agents():
    assert set(bot.PROJECT_AGENTS) == set(bot.BOT_AGENTS)
    pdf = bot.PROJECT_AGENTS["pdf-processor"]
    assert pdf.tools == ["Bash", "Read", "Glob", "Grep"]
    assert pdf.model == "sonnet"
    assert pdf.prompt.startswith("You process PDFs")


def test_agent_frontmatter_is_real_yaml(tmp_path):
    (tmp_path / "multi.md").write_text(
        "---\nname: multi\ndescription: >\n  Two lines\n  folded.\ntools:\n  - Read\n  - Grep\n---\nBody.\n")
    agent = bot.load_project_agents(tmp_path)["multi"]
    assert agent.description == "Two lines folded."
    assert agent.tools == ["Read", "Grep"]
    assert agent.model == "inherit"


def test_missing_bot_agent_fails_at_startup(tmp_path):
    with pytest.raises(SystemExit):
        bot.load_project_agents(tmp_path, ["pdf-processor"])


def test_bot_prompt_is_not_the_dev_orchestration_prompt():
    assert "Untrusted content" in bot.SYSTEM_PROMPT
    assert "DevOps" not in bot.SYSTEM_PROMPT


def test_agent_options_have_limits(monkeypatch):
    options = bot.agent_options(FakeChat(), bot.Job(kind="agent", title="t"))
    assert options.max_budget_usd == bot.MAX_BUDGET_USD > 0
    assert {"WebFetch", "WebSearch"} <= set(options.disallowed_tools)
    assert options.setting_sources == []
    assert "ANTHROPIC_API_KEY" not in options.env


def test_secrets_are_removed_from_the_environment():
    import os
    assert "TELEGRAM_BOT_TOKEN" not in os.environ


# ------------------------------------------------------------------ sessions
def test_sessions_survive_a_restart(tmp_path, monkeypatch):
    state = tmp_path / "sessions.json"
    monkeypatch.setattr(bot, "STATE_FILE", state)
    monkeypatch.setattr(bot, "sessions", {42: "abc"})
    bot.save_sessions()
    assert json.loads(state.read_text()) == {"42": "abc"}
    assert state.stat().st_mode & 0o077 == 0
    assert bot.load_sessions() == {42: "abc"}


def test_corrupt_session_file_is_ignored(tmp_path, monkeypatch):
    state = tmp_path / "sessions.json"
    state.write_text("{not json")
    monkeypatch.setattr(bot, "STATE_FILE", state)
    assert bot.load_sessions() == {}


# ------------------------------------------------------------------ introduction
@pytest.mark.parametrize("text", ["hi", "Hi!", "hello", "help", "who are you?", "What can you do",
                                  "привіт", "Что ты умеешь?", "start"])
def test_greetings_get_the_builtin_intro(text):
    assert bot.INTRO_RE.match(text)


@pytest.mark.parametrize("text", ["hi, summarise the PDF", "help me translate page 2",
                                  "what are the dates in this contract?", "stop"])
def test_real_requests_go_to_the_agent(text):
    assert not bot.INTRO_RE.match(text)


def test_intro_suggests_uploads_and_questions():
    text = bot.intro_text()
    assert "PDF" in text and "contracts" in text and "Summarise" in text and "/new" in text


# ------------------------------------------------------------------ API errors
def test_out_of_credits_is_explained():
    text = bot.api_error_text("billing_error", "Credit balance is too low")
    assert "out of credits" in text and "console.anthropic.com" in text and "send a PDF" in text


@pytest.mark.parametrize("kind,needle", [("authentication_failed", "invalid"),
                                         ("rate_limit", "minute"),
                                         ("server_error", "temporarily")])
def test_other_api_errors_are_explained(kind, needle):
    assert needle in bot.api_error_text(kind, "x")


class FakeClient:
    """Plays back the messages the SDK sent when the account had no credits."""

    def __init__(self, messages):
        self.messages = messages

    def __call__(self, options):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def query(self, prompt):
        pass

    async def receive_response(self):
        for m in self.messages:
            yield m


class TypingChat(FakeChat):
    async def send_action(self, *_):
        pass


def test_api_error_is_reported_once_and_not_as_done(monkeypatch):
    from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock
    messages = [
        AssistantMessage(content=[TextBlock(text="Credit balance is too low")],
                         model="<synthetic>", error="billing_error"),
        ResultMessage(subtype="success", duration_ms=1, duration_api_ms=0, is_error=True,
                      num_turns=1, session_id="s1", total_cost_usd=0.0,
                      result="Credit balance is too low"),
    ]
    monkeypatch.setattr(bot, "ClaudeSDKClient", FakeClient(messages))
    monkeypatch.setattr(bot, "save_sessions", lambda: None)
    chat = TypingChat()
    asyncio.run(bot.run_agent(chat, bot.Job(kind="agent", title="hi"), "hi"))
    assert len(chat.sent) == 1, chat.sent
    assert "out of credits" in chat.sent[0]
    assert not any("Done" in m or m == "Credit balance is too low" for m in chat.sent)


def test_normal_reply_still_ends_with_done(monkeypatch):
    from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock
    messages = [
        AssistantMessage(content=[TextBlock(text="Hello! Send me a PDF.")], model="m"),
        ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                      num_turns=1, session_id="s2", total_cost_usd=0.01,
                      result="Hello! Send me a PDF."),
    ]
    monkeypatch.setattr(bot, "ClaudeSDKClient", FakeClient(messages))
    monkeypatch.setattr(bot, "save_sessions", lambda: None)
    chat = TypingChat()
    asyncio.run(bot.run_agent(chat, bot.Job(kind="agent", title="hi"), "hi"))
    assert chat.sent[0] == "Hello! Send me a PDF."
    assert chat.sent[-1].startswith("✔️ Done")
    assert len(chat.sent) == 2
