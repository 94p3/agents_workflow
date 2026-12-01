"""Shared constants, compiled patterns, exceptions, and tiny pure helpers for quality-harness."""

import hashlib
import re

MANIFEST = '.quality-harness.json'
MAX_SCAN_BYTES = 256 * 1024 * 1024
MAX_GIT_OUTPUT = 4 * 1024 * 1024
MAX_CONTROL_BYTES = 64 * 1024
MAX_DIRTY_SNAP_BYTES = 4 * 1024 * 1024
MAX_TRANSCRIPT_TAIL_BYTES = 256 * 1024
MAX_SUBMODULE_DEPTH = 4
MAX_STOP_BLOCKS = 4
MAX_WATCHED_ROOTS = 4
LOCK_TIMEOUT_SEC = 5.0
HOOK_BASELINE_BUDGET_SEC = 3.0
REVIEWER_ENV_FLAG = 'QUALITY_HARNESS_REVIEWER'
CHECK_ID = re.compile('[A-Za-z0-9_.-]{1,80}')
OBSERVATION_FIELDS = {'criterion', 'version', 'action', 'observation', 'outcome'}
VALID_TIERS = ('t0', 't1', 't2')
TIER_RANK = {'t0': 0, 't1': 1, 't2': 2}
VALID_WRAPPERS = frozenset({'codex-review', 'gemini-review', 'kimi-review'})
VALID_STAGES = frozenset({'plan', 'code', 'results'})
REQUIRED_RECEIPT_FIELDS = frozenset({
    'repo_root', 'worktree', 'wrapper', 'mode', 'stage', 'verdict',
    'model', 'base_model', 'provider_family', 'tier', 'timestamp', 'started_at',
})

ANTIGRAVITY_MUTATING_FILE_TOOLS = frozenset({
    'write_file', 'edit_file', 'write_to_file', 'replace_file_content',
    'multi_replace_file_content', 'sed_file', 'notebook_edit',
})
ANTIGRAVITY_COMMAND_TOOLS = frozenset({'run_command'})
CODEX_MUTATING_FILE_TOOLS = frozenset({'apply_patch', 'Edit', 'Write'})
CODEX_COMMAND_TOOLS = frozenset({'shell_command', 'exec_command', 'Bash'})

# Strict plain-doc filename allowlist for T0 (never blanket *.txt so CMakeLists.txt / requirements.txt are blocked).
T0_SAFE_FILENAMES = frozenset({'README.md', 'CHANGELOG.md', 'NOTES.md', 'README.txt', 'NOTES.txt'})
T0_FORBIDDEN_DIRS = frozenset({'.agents', '.claude', '.codex', '.gemini', '.github'})
HEAD_UNBORN = '<unborn>'
HEAD_ERROR = '<head-error>'

TIER_TOKEN_RE = re.compile(r'(?<![A-Za-zА-Яа-яЁё0-9_])([tт][012])(?![A-Za-zА-Яа-яЁё0-9_])', re.IGNORECASE)
NEGATION_RE = re.compile(
    r'(?<![A-Za-zА-Яа-яЁё0-9_])(?:не|нет|no|not|отмена|cancel|пока|без)(?![A-Za-zА-Яа-яЁё0-9_])',
    re.IGNORECASE,
)
POST_TIER_NEGATION_RE = re.compile(
    r'^\s*\]?\s*[:\-–—.,;()!]*\s*'
    r'(?:(?:я|мы|мне|нам|это|его|её|ее|их|ему|им|тир|tier|такой|тут|здесь|пока|ещё|еще|сейчас|точно|лучше|вроде|всё-таки|все-таки|всё|все|уже|же)\s+)*'
    r'(?:не\s+(?:подтверждаю|подтверждено|подтверждаем|надо|нужно|хочу|выбираю|выбираем|делаем|подходит|согласен|берём|берем|стави[мт]|уверен[ао]?|знаю|факт|точно|будем|стоит)'
    r'|(?:нет|no|not|отмена|cancel|unsure|maybe|подожди|погоди|стоп)(?![A-Za-zА-Яа-яЁё0-9_]))',
    re.IGNORECASE,
)
TECHNICAL_NOUN_TIER_RE = re.compile(
    r'(?:(?:таймер|timer|pin|пин|выход|порт|режим|температур|канал|регистр|датчик)\s+[tт][012]'
    r'|[tт][012]\s+(?:timer|таймер|pin|пин|port|порт|channel|канал|register|регистр))',
    re.IGNORECASE,
)
EXPLICIT_START_TIER_RE = re.compile(
    r'^\s*(?:(?:\d+[.)]\s*)|(?:(?:да|ок|ok|хорошо|делаем|фиксируем|это|выбираю|пусть|будет)\b[\s,.:;–—-]*))?'
    r'(?:\[\s*([tт][012])\s*\](?!\s*\?)(?:\s*[:\-–—.,;()!\n]|$|\s+\S)'
    r'|([tт][012])(?!\s*\?)(?:\s*[:\-–—.,;()!\n]|$|\s+(?:[А-Яа-яЁёA-Za-z0-9]))'
    r'|(?:тир|tier)\s*[:=—–-]?\s*([tт][012])(?!\s*\?)(?:\s*[:\-–—.,;()!\n]|$|\s+\S))',
    re.IGNORECASE,
)
EXPLICIT_INLINE_TIER_RE = re.compile(
    r'(?:(?<![A-Za-zА-Яа-яЁё0-9_])(?:тир|tier)\s*[:=—–-]?\s*([tт][012])(?!\s*\?)'
    r'|(?:^|\n)\s*\d+[.)]\s*([tт][012])(?!\s*\?)(?=\s*[:\-–—.,;()!\n]|$|\s+\S))',
    re.IGNORECASE,
)
SHORT_REPLY_TIER_RE = re.compile(
    r'^\s*(?:(?:да|ок|ok|хорошо|делаем|фиксируем|это|пусть|будет|выбираю|тир|tier)\b[\s,.:;–—-]*)*'
    r'([tт][012])[\s.!)]*$',
    re.IGNORECASE,
)
RECOMMENDED_PREFIX_RE = re.compile(r'^\s*\(Recommended\)\s*', re.IGNORECASE)
# Strict word boundaries requiring explicit 'тир'/'tier' so technical questions ('таймер T0 или T1?') never match!
TIER_QUESTION_HINT_RE = re.compile(
    r'(?<![A-Za-zА-Яа-яЁё0-9_])(?:тир(?:а|у|ом|е)?|tier)(?![A-Za-zА-Яа-яЁё0-9_])',
    re.IGNORECASE,
)
VERDICT_LINE_RE = re.compile(
    r'^(?:(?:verdict|вердикт)\s*[:–—-]\s*)?(BLOCK|CONCERNS|CLEAN|UNKNOWN)[.!:\s]*$',
    re.IGNORECASE,
)
EXPLICIT_VERDICT_LINE_RE = re.compile(
    r'^(?:verdict|вердикт)\s*[:–—-]\s*(BLOCK|CONCERNS|CLEAN|UNKNOWN)[.!:\s]*$',
    re.IGNORECASE,
)


def parse_verdict(report_text):
    """Extract verdict (BLOCK, CONCERNS, CLEAN, or UNKNOWN) from standalone opening or closing verdict lines.

    Collects ALL matches across both the opening 4-line window and closing 3-line window (explicit `VERDICT:`
    or bare final line), skipping CommonMark fenced/indented code blocks and `>` blockquotes. Fails closed on
    contradictions (`BLOCK` wins if present, otherwise `UNKNOWN`).
    """
    content_lines = []
    fence_char = None
    fence_len = 0
    for raw_line in (report_text or '').splitlines():
        line_no_cr = raw_line.rstrip('\r')
        if not line_no_cr.strip():
            continue
        indent = 0
        pos = 0
        while pos < len(line_no_cr) and line_no_cr[pos] in (' ', '\t'):
            if line_no_cr[pos] == ' ':
                indent += 1
            else:
                indent += 4 - (indent % 4)
            pos += 1
        unindented = line_no_cr[pos:]
        stripped = unindented.strip()
        if fence_char is not None:
            if indent <= 3 and re.fullmatch(re.escape(fence_char) + r'{' + str(fence_len) + r',}[ \t]*', unindented):
                fence_char = None
                fence_len = 0
            continue
        if indent >= 4:
            continue
        fence_open = re.match(r'^(`{3,}|~{3,})', unindented)
        if fence_open:
            f_tok = fence_open.group(1)
            info = unindented[len(f_tok):]
            if f_tok[0] == '~' or '`' not in info:
                fence_char = f_tok[0]
                fence_len = len(f_tok)
                continue
        if stripped.startswith('>'):
            continue
        cleaned = re.sub(r'^[#*•\-–—\s`"\'_]+', '', stripped)
        cleaned = re.sub(r'[*_`"\']+', '', cleaned).strip()
        if cleaned:
            content_lines.append(cleaned)

    if not content_lines:
        return 'UNKNOWN'
    matched_by_idx = {}
    for idx, line in enumerate(content_lines[:4]):
        match = VERDICT_LINE_RE.match(line)
        if match:
            matched_by_idx[idx] = match.group(1).upper()
    last_idx = len(content_lines) - 1
    for idx in range(max(0, len(content_lines) - 3), len(content_lines)):
        pattern = VERDICT_LINE_RE if idx == last_idx else EXPLICIT_VERDICT_LINE_RE
        match = pattern.match(content_lines[idx])
        if match:
            matched_by_idx[idx] = match.group(1).upper()
    verdicts = set(matched_by_idx.values())
    if not verdicts:
        return 'UNKNOWN'
    if len(verdicts) == 1:
        return next(iter(verdicts))
    return 'BLOCK' if 'BLOCK' in verdicts else 'UNKNOWN'
PATCH_PATH_RE = re.compile(r'^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$', re.MULTILINE)
SNAPSHOT_FAILED_SENTINEL = '<snapshot-failed>'
MANIFEST_UNVERIFIED_SENTINEL = '<manifest-unverified>'
MAX_CMD_PATH_PROBES = 32
TRUSTED_BIN_PREFIXES = ('/usr/bin/', '/bin/', '/usr/local/bin/')
SAFE_ENV_PREFIX_RE = re.compile(r'^(?:LC_[A-Za-z0-9_]+|LANG)=[A-Za-z0-9_.@-]*$')
SAFE_HOME_PATH_RE = re.compile(r'^(?:\$HOME|\$\{HOME\})(?:/[^$`\s]*)?$')
EMBEDDED_PATH_RE = re.compile(r'(?:~|\$HOME|\$\{HOME\})/[A-Za-z0-9_./@-]+|(?<![A-Za-z0-9_.:/])/[A-Za-z0-9_./@-]+')
GIT_ONELINE_SUBCOMMANDS = frozenset({'log', 'shortlog', 'show', 'rev-list'})
REVIEW_WRAPPER_RELPATHS = frozenset({
    'skills/codex-review/scripts/review.py',
    'skills/gemini-review/scripts/review.py',
    'skills/kimi-review/scripts/review.py',
})
READONLY_COMMANDS = frozenset({
    'ls', 'll', 'la', 'cat', 'head', 'tail', 'wc', 'stat', 'readlink', 'realpath',
    'pwd', 'dirname', 'basename', 'echo', 'printf', 'true', 'false', 'test', '[',
    'du', 'df', 'which', 'type', 'id', 'whoami', 'uname', 'date', 'printenv', 'nl',
    'cut', 'tr', 'diff', 'cmp', 'comm', 'sha256sum', 'md5sum', 'jq', 'cd',
    'ps', 'pgrep', 'lscpu', 'free', 'uptime',
})
AGENTS_RUNNER_RELPATHS = frozenset({
    'harness/harness.py',
    'harness/init_repo.py',
    'harness/required_unittest.py',
    'scripts/static_check.py',
    'scripts/mutation_check.py',
    'skills/kimi-review/scripts/kimi_usage.py',
    'skills/codex-review/scripts/review.py',
    'skills/gemini-review/scripts/review.py',
    'skills/kimi-review/scripts/review.py',
})
AGENTS_READONLY_RELPATHS = frozenset({
    'scripts/static_check.py',
    'skills/kimi-review/scripts/kimi_usage.py',
})
PYTHON_BINS = frozenset({'python', 'python3'})
PYTHON_FLAGS_NO_ARG = frozenset({'-B', '-s', '-S', '-E', '-I', '-u', '-O', '-OO', '-P', '-q', '-v', '-b', '-d', '-x'})
PYTHON_SHORT_NO_ARG_CHARS = frozenset('BsSEIuOPqvbdx')
PYTHON_FLAGS_WITH_ARG = frozenset({'-W', '-X', '--check-hash-based-pycs'})
SHELL_EXEC_BINS = frozenset({'sh', 'bash', 'zsh', 'dash'})
SCRIPT_EVAL_BINS = frozenset({'perl', 'node', 'ruby'})
READONLY_GIT_SUBCOMMANDS = frozenset({
    'status', 'diff', 'log', 'show', 'rev-parse', 'ls-files', 'grep', 'describe',
    'blame', 'cat-file', 'merge-base', 'rev-list', 'check-ignore', 'ls-tree',
    'shortlog', 'show-ref', 'for-each-ref',
})
GIT_ALLOWED_GLOBAL_FLAGS_WITH_ARG = frozenset({'-C'})
GIT_ALLOWED_GLOBAL_FLAGS_NO_ARG = frozenset({'--no-pager', '--no-optional-locks'})
GIT_DISALLOWED_FLAGS = frozenset({
    '-c', '--config-env', '--exec-path', '--upload-pack', '--output', '-o', '-O',
    '--open-files-in-pager', '--ext-diff', '--textconv',
})
READONLY_SYSTEMCTL_SUBCOMMANDS = frozenset({
    'is-active', 'is-enabled', 'status', 'show', 'list-units', 'list-unit-files',
})
SYSTEMCTL_ALLOWED_PRE_FLAGS = frozenset({'--user', '--no-pager'})
FIND_MUTATING_FLAGS = frozenset({
    '-delete', '-exec', '-execdir', '-ok', '-okdir', '-fprint', '-fprint0', '-fprintf', '-fls',
})
CONTROL_KEYWORDS = frozenset({
    'for', 'while', 'until', 'do', 'done', 'if', 'then', 'elif', 'else', 'fi',
    'case', 'esac', 'select', 'function', 'eval', 'exec', 'source', '.', '!',
})


class NotVerified(RuntimeError):
    """Raised when a harness invariant or verification requirement is not met."""


def sha(data):
    return hashlib.sha256(data).hexdigest()


def normalize_tier_token(token):
    if not token:
        return None
    cleaned = token.strip().lower().replace('т', 't')
    return cleaned if cleaned in VALID_TIERS else None


def model_family(model_name):
    """Map model/provider slug to canonical family: google | anthropic | openai | moonshot | None."""
    if not model_name or not isinstance(model_name, str):
        return None
    slug = model_name.strip().lower()
    base = slug.rsplit('/', 1)[-1]
    # Check specific model names before vendor prefixes (e.g. 'vertex/google/claude-opus-5-5' -> 'anthropic').
    if any(tok in base for tok in ('claude', 'opus', 'sonnet', 'haiku')):
        return 'anthropic'
    if 'gemini' in base:
        return 'google'
    if 'gpt' in base or 'codex' in base or re.match(r'^o[1-9](?:\b|-)', base):
        return 'openai'
    if 'kimi' in base or base.startswith('k3'):
        return 'moonshot'
    if 'anthropic' in slug:
        return 'anthropic'
    if 'google' in slug:
        return 'google'
    if 'openai' in slug:
        return 'openai'
    if 'moonshot' in slug or 'kimi' in slug:
        return 'moonshot'
    return None
