"""Wire vocabulary and response records for Mac Panel."""
from dataclasses import dataclass
from enum import Enum
from typing import Any, TypedDict


class Section(str, Enum):
    METERED = 'metered'
    AMPHETAMINE = 'amphetamine'
    SETTINGS = 'settings'
    AUTOMATIONS = 'automations'
    DEFERRED = 'deferred'
    SERVICES = 'services'
    CRONTAB = 'crontab'
    RESTORE = 'llm-restore'
    GUARD = 'guard'
    NTFY = 'ntfy'
    USAGE = 'usage'
    LOGS = 'logs'
    RESOURCES = 'resources'


class TaskState(str, Enum):
    RUNNING = 'running'
    DONE = 'done'
    FAILED = 'failed'


class JobState(str, Enum):
    PENDING = 'pending'
    FAILED = 'failed'


class AgentHost(str, Enum):
    """Where a deferred agent job runs its prompt (`deferred.zsh add-agent --host`)."""
    MAC = 'mac'
    VANPI = 'vanpi'


class RemoteState(str, Enum):
    """A vanpi agent job's launch/collect state, as deferred_pi_run.py's RemoteState reports it."""
    UNLAUNCHED = 'unlaunched'
    LAUNCHING = 'launching'
    LAUNCH_UNKNOWN = 'launch-unknown'
    RUNNING = 'running'
    FINISHED = 'finished'
    FAILED = 'failed'


class ServiceKind(str, Enum):
    AGENT = 'agent'
    DAEMON = 'daemon'


class LogStream(str, Enum):
    STDOUT = 'stdout'
    STDERR = 'stderr'


class ApiError(Exception):
    def __init__(self, status: int, message: str, code: str | None = None):
        super().__init__(message)
        self.status = status
        # A machine-readable reason the page may act on (a busy rotator, say); None for plain errors.
        self.code = code


@dataclass(frozen=True)
class Reply:
    body: Any
    status: int = 200


class TaskRecord(TypedDict):
    id: str
    job: str
    state: str
    exit_status: int | None
    message: str
    started_at: float
    finished_at: float | None


class SettingsToolRecord(TypedDict):
    tool: str
    # tool_settings' Declaration and SettingsState dicts; both None when the
    # declaration can't be loaded, and error then says why.
    declaration: dict | None
    state: dict | None
    error: str | None


class SettingsPayload(TypedDict):
    tools: list[SettingsToolRecord]


AutomationActionRecord = TypedDict('AutomationActionRecord', {
    'name': str, 'label': str, 'description': str, 'confirm': bool, 'async': bool,
})


class AutomationStatusField(TypedDict):
    label: str
    value: str | None
    time: float | None
    level: str | None


class AutomationStatusRecord(TypedDict):
    level: str
    summary: str
    fields: list[AutomationStatusField]


class AutomationRecord(TypedDict):
    tool: str
    title: str
    description: str
    service: str | None
    settings: str | None
    actions: list[AutomationActionRecord]
    status: AutomationStatusRecord | None
    error: str | None


class AutomationsPayload(TypedDict):
    tasks: list[TaskRecord]
    automations: list[AutomationRecord]


class AgentChoices(TypedDict):
    """What `deferred.zsh add-agent` accepts; both maps are keyed by AgentHost."""
    models: dict[str, list[str]]  # Mac aliases, Pi tiers
    default_model: dict[str, str]
    efforts: list[str]
    default_effort: str


class DeferredPayload(TypedDict):
    checker: dict
    jobs_dir: str
    agent_choices: AgentChoices | None  # None when the CLI listed none
    jobs: list[dict]
    tasks: list[TaskRecord]


class ServiceLogMeta(TypedDict):
    """A declared log without its text; the inventory ships this every poll."""
    path: str
    stream: str
    modified: float | None
    error: str | None


class LogRecord(ServiceLogMeta):
    """A bounded, redacted tail, fetched only for a service the page has open."""
    text: str


class ServiceRecord(TypedDict):
    label: str
    kind: str
    loaded: bool | None
    # True only for an unloaded job that launchd lists as disabled (stopped on purpose).
    disabled: bool
    state: str
    pid: int | None
    last_exit: int | None
    plist: str | None
    logs: list[ServiceLogMeta]
    actions: list[str]
    sudo_rule: str
    error: str | None


class ServicesPayload(TypedDict):
    services: list[ServiceRecord]
    sudo_install_command: str


class ServiceLogsPayload(TypedDict):
    label: str
    logs: list[LogRecord]


class CronJob(TypedDict):
    next_runs: list[float]
    id: str
    expression: str
    schedule: str
    command: str
    program: str
    description: str
    log_path: str | None
    log_modified: float | None
    paused: bool
    managed_block: str | None
    managed_switch: str | None


class CrontabPayload(TypedDict):
    tasks: list[TaskRecord]
    revision: str
    uncommitted: bool
    jobs: list[CronJob]
    in_sync: bool
    live_only: list[str]
    repo_only: list[str]
    installable: bool


class RestoreStatus(TypedDict):
    enabled: bool
    installed: bool
    up_to_date: bool
    last_snapshot: float | None
    sessions_open: int | None


class SavedSet(TypedDict):
    name: str
    path: str
    saved_at: float
    sessions: int


class RestorePayload(RestoreStatus):
    # `llm_restore.py --saved --json`, newest first.
    saved: list[SavedSet]


class GuardPayload(TypedDict):
    checkpoints: list[dict]
    audit: dict
    service: dict
    # `guard acceptance`: the scheduled monitor's pending and last automatic acceptances.
    acceptance: dict


class AlertRecord(TypedDict):
    source: str
    event: str
    matcher: str
    script: str
    destination: str
    configuration: str


class NtfyPayload(TypedDict):
    alerts: list[AlertRecord]
    errors: list[str]


class Ownership(TypedDict):
    pid: int
    instance: str
    token: str
    port: int
    started_at: float


class Health(TypedDict):
    ok: bool
    pid: int
    instance: str
    started_at: float
    source_changed: bool


class HistoryPoint(TypedDict):
    ts: float
    level: str
    value: float | None
    text: str | None


class HistorySample(HistoryPoint):
    section: str
    key: str


class HistoryPayload(TypedDict):
    series: dict[str, list[HistoryPoint]]
    spacing: dict[str, float]


class UsageWindow(TypedDict):
    used: float | None  # None with `left`: used up or nearly so, exact figure unknown
    left: float | None
    resets_at: str | None


class UsageCredits(TypedDict, total=False):
    left: float
    allowance_per_day: float
    burn_per_day: float
    expires: str
    days_left: float


class ClaudePosition(TypedDict, total=False):
    left: float
    elapsed_pct: float
    line_left: float
    ahead: float
    resets_in_h: float


class GptPosition(ClaudePosition, total=False):
    on_credits: bool


class UsageAvailability(TypedDict):
    claude: str
    gpt: str


class UsageModels(TypedDict):
    line: str
    candidates: list[str]  # newer models than the agents use
    mismatched: list[str]  # tiers whose agent file disagrees with the recorded model


class _UsageRequired(TypedDict):
    fetched_at: str
    age_minutes: float
    claude_weekly: UsageWindow | None
    claude_session: UsageWindow | None
    fable_weekly: UsageWindow | None
    codex_weekly: UsageWindow | None
    codex_session: UsageWindow | None
    credits: UsageCredits | None
    availability: UsageAvailability
    reasons: list[str]
    route: dict[str, str]


class UsagePayload(_UsageRequired, total=False):
    claude_position: ClaudePosition | None
    gpt_position: GptPosition
    lean: str
    lines: list[str]
    models: UsageModels
    mode_source: str
    expires_at: str
    availability_detail: dict[str, dict[str, Any]]
    message: str  # only on the reply to a mode change: the tool's own report line


class LogPolicy(TypedDict):
    max_mb: float
    keep: int
    compress: bool
    enabled: bool
    override: bool


class LogEntry(TypedDict):
    path: str
    source: str
    bytes: int
    archived_bytes: int
    archives: int
    mtime: float | None
    growth_mb_per_day: float | None
    policy: LogPolicy
    last_rotated: float | None
    state: str
    note: str | None
    reason: str | None


class LogsPayload(TypedDict):
    generated_at: float | None
    revision: str
    defaults: dict
    totals: dict
    logs: list[LogEntry]
    ignored: list[str]
    # What needs attention, each {level, text, path?}: the rotator's list plus the agent's launchd state.
    problems: list[dict]
    # The log-rotate LaunchAgent: installed, loaded (None = launchd unreadable), pid, last exit.
    service: dict


class ResourcesHealth(TypedDict):
    level: str  # a Level value: ok, warn, error or unknown
    reasons: list[str]
    unavailable: list[str]  # system_metrics.Probe names


class MemoryRecord(TypedDict):
    """Bytes, estimated from vm_stat; None when a probe is unavailable."""
    total: int | None
    used: int | None
    app: int | None
    wired: int | None
    compressed: int | None
    cached: int | None
    free: int | None
    other: int | None
    swap_used: int | None
    swap_total: int | None
    pressure: str | None


class PowerRecord(TypedDict):
    source: str | None
    percent: int | None
    charging: bool | None


class DiskRecord(TypedDict):
    total: int | None
    free: int | None


class SystemRecord(TypedDict):
    cpu_percent: float | None
    ncpu: int | None
    load: list[float] | None
    process_count: int
    uptime_seconds: int | None
    memory: MemoryRecord
    thermal: str | None
    power: PowerRecord
    disk: DiskRecord


class KindTotals(TypedDict):
    cpu: float  # percent of one core
    rss: int
    count: int


class GroupProcessRecord(TypedDict):
    pid: int
    ppid: int
    depth: int
    name: str  # process_table.display_name: never arguments
    cpu: float
    rss: int
    nice: int
    stopped: bool
    started: str
    blocked: str | None


class ResourceGroupRecord(TypedDict):
    id: str
    kind: str
    name: str
    # Session groups only: how `name` was established (llm_sessions.NameSource; only
    # `registry` proves it); null otherwise.
    name_source: str | None
    detail: str | None
    status: str | None
    cwd: str | None
    parent: str | None
    root_pid: int
    started: str
    cpu: float
    rss: int
    count: int
    tree_blocked: str | None
    processes: list[GroupProcessRecord]


class AppRecord(TypedDict):
    name: str
    root_pid: int
    started: str
    cpu: float
    rss: int
    count: int


class ProcessRecord(TypedDict):
    pid: int
    ppid: int
    user: str
    name: str
    cpu: float
    rss: int
    nice: int
    stopped: bool
    started: str
    group: str | None
    blocked: str | None


class ResourcesPayload(TypedDict):
    sampled_at: float
    health: ResourcesHealth
    system: SystemRecord
    totals: dict[str, KindTotals]
    groups: list[ResourceGroupRecord]
    apps: list[AppRecord]
    processes: list[ProcessRecord]


class StopRecord(TypedDict):
    """Why a mutation ended before every target was handled."""
    # One of signal_recheck.StopCode.
    code: str
    text: str


class SignalResult(TypedDict):
    """Counts from one POST /api/resources; the authoritative outcome of a mutation."""
    applied: int
    gone: int
    changed: int
    # Members the policy blocked when the action was planned.
    skipped: int
    refused: int
    unchanged: int
    # Targets left alone because the action stopped first (`stopped` says why).
    not_reached: int
    # None when the action ran to the end.
    stopped: StopRecord | None


class Level(str, Enum):
    OK = 'ok'
    IDLE = 'idle'
    UNKNOWN = 'unknown'
    WARN = 'warn'
    ERROR = 'error'


class ServiceAction(str, Enum):
    RESTART = 'restart'
    START = 'start'
    STOP = 'stop'


class SudoRule(str, Enum):
    PRESENT = 'present'
    MISSING = 'missing'
    NOT_APPLICABLE = 'n/a'
