"""Database schema. Mirrors the table list in docs/internal-api.md."""

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


def _now() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now())


class User(Base):
    __tablename__ = "users"
    sub: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String, default="")
    email: Mapped[str] = mapped_column(String, default="")
    role: Mapped[str] = mapped_column(String, default="elev")  # laerer|elev|admin|system-admin
    org_id: Mapped[str] = mapped_column(String, default="")
    terms_version: Mapped[str | None] = mapped_column(String, nullable=True)
    terms_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_seen_at: Mapped[datetime] = _now()


class Session(Base):
    __tablename__ = "sessions"
    id: Mapped[str] = mapped_column(String, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String, unique=True)
    sub: Mapped[str] = mapped_column(ForeignKey("users.sub"))
    partitioned: Mapped[bool] = mapped_column(Boolean, default=False)
    # Launch-token sessions are scoped to one file with the role Miira asserted.
    file_id: Mapped[str | None] = mapped_column(String, nullable=True)
    file_role: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = _now()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class LaunchJti(Base):
    __tablename__ = "launch_jti"
    jti: Mapped[str] = mapped_column(String, primary_key=True)
    exp: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Project(Base):
    __tablename__ = "projects"
    id: Mapped[str] = mapped_column(String, primary_key=True)  # Miira file id
    title: Mapped[str] = mapped_column(String, default="Ny Vibe")
    # Who gave the title (naming.py): "default" (nobody yet: the AI names the Vibe after
    # its first turn), "ai" (the AI did; the studio still has to mirror it to Miira's file
    # name and then marks it "set"), "set" (a person, or mirrored). Never overwritten
    # once "set". Rows from before the column are "set", so old Vibes keep their names.
    title_state: Mapped[str] = mapped_column(String, default="set", server_default="set")
    # "webapp": the template app with preview and publish. "scratch" ("fra bunden"):
    # an empty workspace (Arduino, scripts, plain-HTML apps) whose page, index.html, is
    # published as its files, with an optional server (api/main.py) like a webapp's.
    kind: Mapped[str] = mapped_column(String, default="webapp", server_default="webapp")
    slug: Mapped[str] = mapped_column(String, unique=True)
    owner_sub: Mapped[str] = mapped_column(ForeignKey("users.sub"))
    container_name: Mapped[str | None] = mapped_column(String, nullable=True)
    volume_name: Mapped[str | None] = mapped_column(String, nullable=True)
    network_name: Mapped[str | None] = mapped_column(String, nullable=True)
    image_tag: Mapped[str | None] = mapped_column(String, nullable=True)
    # starting|ready|stopped|error, or "cloning" while a copy is being made (clones.py):
    # such a project is invisible (require_project, list) until the copy is complete.
    status: Mapped[str] = mapped_column(String, default="starting")
    token_seed: Mapped[str | None] = mapped_column(String, nullable=True)  # carried over from the pool slot
    dev_token_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    runtime_token_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    published_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Public: the published app opens without a Miira login (edge.py answers anonymous
    # visitors with no identity). Owner only; the teacher answers for what the app shows.
    public: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Who opens the published app (owner only), from narrow to wide: "members" (the people
    # Miira lists), "miira" (anyone signed in with Miira, any school; non-members get
    # `viewer`), "public" (anyone, no login). `public` above mirrors `app_access == "public"`
    # so an older control plane reads the same answer.
    app_access: Mapped[str] = mapped_column(String, default="members", server_default="members")
    description: Mapped[str] = mapped_column(String, default="", server_default="")
    # Design system and colour palette (sloptown.design), mirrored from the Vibe's
    # agentd marker. None: a "fra bunden" project, or a webapp from before design
    # systems existed (Miira look, no palette until someone picks one).
    style: Mapped[str | None] = mapped_column(String, nullable=True)
    palette: Mapped[str | None] = mapped_column(String, nullable=True)
    # Operations (ops.py, contract §8a). Set while an administrator (Miira, §8a.5) has
    # stopped the published app: the edge refuses its host, the runtime is stopped, the
    # egress refuses its token and publishing waits. Code, data and members stay.
    app_stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The runtime image the published app runs on: its id, the image pipeline's tag
    # ("20261128-0312", None for a local build) and when the app moved onto it.
    runtime_image: Mapped[str | None] = mapped_column(String, nullable=True)
    runtime_patch_level: Mapped[str | None] = mapped_column(String, nullable=True)
    runtime_patched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # What the automatic risk check (risk.py) read from the published code, and when it
    # was last assessed (publish, or a change of who can open the app).
    risk_facts: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    risk_assessed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    active_turn_sub: Mapped[str | None] = mapped_column(String, nullable=True)
    # Set by Stop while messages wait, so stopping never starts the next turn by itself.
    queue_paused: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    last_active_at: Mapped[datetime] = _now()
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class CloneJob(Base):
    """A copy Miira asked for ("Lav en kopi", docs/miira-integration.md §9). The target id is
    the idempotency key. The row stays while the copy exists: it is what marks a project as
    made by the clone API (DELETE and the orphan clean-up only touch those)."""

    __tablename__ = "clone_jobs"
    target_id: Mapped[str] = mapped_column(String, primary_key=True)
    source_id: Mapped[str] = mapped_column(String, index=True)
    org_id: Mapped[str] = mapped_column(String, default="")
    sub: Mapped[str] = mapped_column(String)  # who copies: the copy's owner
    name: Mapped[str] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, default="pending")  # pending|ready|failed
    error: Mapped[str | None] = mapped_column(String, nullable=True)  # source_not_found|too_large|storage_failed|internal
    source_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = _now()
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When Miira's members API first knew the file: from then on it is an ordinary Vibe.
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PoolSlot(Base):
    __tablename__ = "pool_slots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    container_name: Mapped[str] = mapped_column(String, unique=True)
    volume_name: Mapped[str] = mapped_column(String)
    network_name: Mapped[str] = mapped_column(String)
    image_tag: Mapped[str] = mapped_column(String)
    # Per-slot secret seed; the dev token is derived from it (see tokens.py), never stored.
    token_seed: Mapped[str] = mapped_column(String)
    state: Mapped[str] = mapped_column(String, default="creating")  # creating|ready|claimed|discarding
    created_at: Mapped[datetime] = _now()


class Thread(Base):
    __tablename__ = "threads"
    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    opencode_session_id: Mapped[str] = mapped_column(String)
    title: Mapped[str] = mapped_column(String, default="Ny tråd")
    owner_sub: Mapped[str] = mapped_column(String)
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = _now()


class Turn(Base):
    __tablename__ = "turns"
    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    thread_id: Mapped[str] = mapped_column(ForeignKey("threads.id", ondelete="CASCADE"))
    author_sub: Mapped[str] = mapped_column(String)
    text: Mapped[str] = mapped_column(Text, default="")
    images: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    # Files attached in the chat, as agentd upload manifests (files.upload_summary); stored in .uploads/.
    uploads: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    status: Mapped[str] = mapped_column(String, default="queued")  # queued|running|done|stopped|error
    # Queue order; "Send nu" moves a turn ahead of the others by giving it an earlier time.
    queued_at: Mapped[datetime] = _now()
    commit_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set on the pre-publish check's fix turns (1, 2, ...): when the turn is done, publish carries on.
    publish_attempt: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = _now()


class MembersCache(Base):
    __tablename__ = "members_cache"
    project_id: Mapped[str] = mapped_column(String, primary_key=True)
    version: Mapped[str] = mapped_column(String, default="")
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    fetched_at: Mapped[datetime] = _now()


class UsageEvent(Base):
    __tablename__ = "usage_events"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = _now()
    project_id: Mapped[str] = mapped_column(String)
    user_sub: Mapped[str | None] = mapped_column(String, nullable=True)  # build bucket
    member_id: Mapped[str | None] = mapped_column(String, nullable=True)  # app bucket
    bucket: Mapped[str] = mapped_column(String)  # build|app
    model: Mapped[str] = mapped_column(String)
    requested_model: Mapped[str] = mapped_column(String)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    nerfed: Mapped[bool] = mapped_column(Boolean, default=False)
    # Hidden reasoning share of output_tokens, when the provider reports it.
    reasoning_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Upstream wall time from sending the request to the last byte of the answer.
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        Index("ix_usage_bucket_user_ts", "bucket", "user_sub", "ts"),
        Index("ix_usage_bucket_project_ts", "bucket", "project_id", "ts"),
    )


class BudgetSettingsRow(Base):
    __tablename__ = "budget_settings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = _now()
    updated_by: Mapped[str | None] = mapped_column(String, nullable=True)


class BudgetOverride(Base):
    __tablename__ = "budget_overrides"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    subject: Mapped[str] = mapped_column(String)  # user|project
    subject_id: Mapped[str] = mapped_column(String)
    bucket: Mapped[str] = mapped_column(String)  # build|app
    week_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    extra_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    created_by: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = _now()

    __table_args__ = (Index("ix_override_lookup", "subject", "subject_id", "bucket", "week_start"),)


class BudgetNotification(Base):
    """One row per (subject, bucket, budget window, level) that has been announced to watchers."""

    __tablename__ = "budget_notifications"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    subject: Mapped[str] = mapped_column(String)  # user|project
    subject_id: Mapped[str] = mapped_column(String)
    bucket: Mapped[str] = mapped_column(String)
    window_floor: Mapped[datetime] = mapped_column(DateTime(timezone=True))  # week start, or the last reset
    level: Mapped[str] = mapped_column(String)  # warning:0.8 | nerfed | blocked
    used_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = _now()

    __table_args__ = (
        Index("ux_budget_notification", "subject", "subject_id", "bucket", "window_floor", "level", unique=True),
    )


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = _now()
    actor_sub: Mapped[str | None] = mapped_column(String, nullable=True)
    actor_kind: Mapped[str] = mapped_column(String)  # user|admin|system
    action: Mapped[str] = mapped_column(String)
    project_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    ip: Mapped[str | None] = mapped_column(String, nullable=True)


class EdgeCode(Base):
    """One-time code that turns a studio session into a cookie on an app or preview host."""

    __tablename__ = "edge_codes"
    code_hash: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(String)
    sub: Mapped[str] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String)  # app|preview
    view_as: Mapped[str | None] = mapped_column(String, nullable=True)  # preview only: owner|editor|viewer
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class HostSession(Base):
    """Session cookie on an app or preview host (vibe_app / vibe_preview)."""

    __tablename__ = "host_sessions"
    token_hash: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(String, index=True)
    sub: Mapped[str] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String)  # app|preview
    created_at: Mapped[datetime] = _now()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AppPeer(Base):
    """Network peers of a published app, one row per project, direction, UTC day, address
    and host name (peerlog.py). `count` is requests (inbound, through the edge) or calls
    and tunnels (outbound, through the egress). Personal data: pruned after 30 days."""

    __tablename__ = "app_peers"
    project_id: Mapped[str] = mapped_column(String, primary_key=True)
    direction: Mapped[str] = mapped_column(String, primary_key=True)  # inbound|outbound
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    ip: Mapped[str] = mapped_column(String, primary_key=True)
    host: Mapped[str] = mapped_column(String, primary_key=True, default="")  # "" = none
    count: Mapped[int] = mapped_column(BigInteger, default=0)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("ix_app_peers_day", "day"),)
