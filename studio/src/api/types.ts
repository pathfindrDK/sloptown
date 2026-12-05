// Types mirror docs/internal-api.md. Change that file first.

export type AppAccess = "members" | "miira" | "public";

export type Role = "owner" | "editor" | "viewer";

export type TitleState = "default" | "ai" | "set";

/** `project.updated`: fields of the Project that changed outside this tab (the AI named
 *  it, the owner gave it a new address). */
export type ProjectUpdate = Partial<Pick<Project, "title" | "titleState" | "slug" | "slugMatchesTitle" | "previewUrl" | "appUrl" | "appStopped">>;

export type Me = {
  user: { sub: string; name: string; email: string; role: string; orgId: string; isSystemAdmin: boolean };
  termsAcceptedAt: string | null;
};

export type Terms = { version: string; html: string };

/** "webapp": the template app with preview and publish. "scratch" ("fra bunden"):
 *  an empty project for code that is never served on the web, e.g. Arduino. */
export type ProjectKind = "webapp" | "scratch";

export type Project = {
  id: string;
  title: string;
  kind: ProjectKind;
  slug: string;
  /** Who gave the title: nobody yet ("default": the AI names the Vibe after its first
   *  turn), the AI ("ai": the studio mirrors it to Miira's file name, then PATCHes it
   *  to "set"), or a person ("set"). */
  titleState: TitleState;
  /** The host name (slug) was made from the current title. It never follows a new
   *  title by itself; the owner updates it (`api.updateSlug`). */
  slugMatchesTitle: boolean;
  ownerSub: string;
  myRole: Role;
  status: "starting" | "ready" | "stopped" | "error";
  previewUrl: string | null;
  appUrl: string | null;
  publishedSha: string | null;
  /** An administrator (Miira's Vibe overview) stopped the published app: it is offline
   *  and publishing is refused (409 app_stopped) until an administrator starts it. */
  appStopped?: boolean;
  /** The published app opens without a Miira login (= `access === "public"`). */
  public: boolean;
  /** Who opens the published app: the people it is shared with in Miira, anyone signed
   *  in with Miira (any school), or anyone with the link. */
  access: AppAccess;
  description: string;
  /** Design system and colour palette ids (GET /api/design). null: a "fra bunden"
   *  project, or a webapp from before design systems (Miira look, no palette yet). */
  style: string | null;
  palette: string | null;
  createdAt: string;
  updatedAt: string;
  /** GET /api/projects/{pid} only: the pre-publish check's AI fix is under way. */
  publishPending?: boolean;
};

export type Localized = { da: string; en: string };
export type PaletteColours = {
  primary: string;
  onPrimary: string;
  bg: string;
  surface: string;
  text: string;
  muted: string;
  border: string;
};
/** `palette: false` ("none", Intet tema): no design system; the teacher describes the look, so no palette is offered. */
export type DesignStyle = { id: string; name: Localized; description: Localized; package?: string; palette?: boolean };
/** True for a style the teacher picks colours for (every one but "none"). */
export const usesPalette = (style: DesignStyle | undefined | null) => style?.palette !== false;
export type DesignPalette = { id: string; name: Localized; light: PaletteColours; dark: PaletteColours };
/** GET /api/design: template-design/catalog.json. */
export type DesignCatalog = { styles: DesignStyle[]; palettes: DesignPalette[] };

export type BudgetState = "ok" | "warning" | "nerfed" | "blocked";
export type BucketStatus = {
  usedTokens: number;
  nerfLimitTokens: number | null;
  hardLimitTokens: number | null;
  state: BudgetState;
  resetsAt: string;
};
export type BudgetStatus = { enabled: boolean; build: BucketStatus; app: BucketStatus };

export type Thread = {
  id: string;
  projectId: string;
  title: string;
  ownerSub: string;
  createdAt: string;
  archived: boolean;
  status: "idle" | "running" | "queued";
};

export type Part =
  | { type: "text"; text: string }
  | { type: "tool"; tool: string; title: string; status: "running" | "done" | "error"; input?: unknown; output?: string }
  | { type: "image"; mime: string; url: string }
  /** The model's visible thinking (summaries), when the provider sends any; grows while it streams. */
  | { type: "reasoning"; text: string; status: "running" | "done" }
  /** A file the teacher attached (a .zip is unpacked for the AI); `public`: its path in the app's public library. */
  | { type: "upload"; name: string; fileCount: number; public?: string; pdfPages?: number };

export type Message = {
  id: string;
  threadId: string;
  role: "user" | "assistant";
  authorName?: string;
  parts: Part[];
  createdAt: string;
};

export type FileEntry = { path: string; size: number; locked: boolean; changed: boolean };
export type FileContent = { path: string; content: string; locked: boolean; language: string };

export type Commit = {
  sha: string;
  message: string;
  authorName: string;
  threadId: string | null;
  threadTitle: string | null;
  createdAt: string;
  files: string[];
};
export type History = { commits: Commit[]; publishedSha: string | null };
export type Diff = { sha: string; files: { path: string; status: string; patch: string }[] };

export type LaunchResult = { token: string; user: Me["user"]; fileId: string; fileRole: Role };

export type ImageAttachment = { mime: string; dataUrl: string };
/**
 * A file stored in the project's hidden `.uploads/` (POST /api/projects/{pid}/uploads); sent by id.
 * `public`: where sending the message put it in the app's public library (images, sound, video, PDF).
 */
export type Upload = {
  id: string;
  name: string;
  kind: "zip" | "file";
  dir: string;
  bytes: number;
  fileCount: number;
  files: string[];
  public?: string | null;
  /** A PDF: its page count; the AI gets its text and the first `imagePages` pages as images. */
  pdf?: { pages: number; imagePages: number; text: string; textChars: number; images: string[]; scanned: boolean };
};

/** A message waiting for the project's AI (the control plane keeps the queue). */
export type QueueItem = {
  id: string;
  threadId: string;
  text: string;
  imageCount: number;
  /** Names of attached files (absent from older control planes). */
  uploadNames?: string[];
  authorSub: string;
  queuedAt: string | null;
};

/** `paused`: Stop was pressed while messages waited; the next send resumes. */
export type QueueState = { items: QueueItem[]; paused: boolean };

/** Something the pre-publish check found (title: Danish, for the teacher). */
export type PublishFinding = { rule: string; title: string; path: string; line: number };
/** The check found something and the AI is fixing it; publishing carries on by itself. */
export type PublishFixing = { status: "fixing"; turnId: string; threadId: string; attempt: number; findings: PublishFinding[] };
/** `project.published`; both null after unpublish. */
export type Published = { publishedSha: string | null; url: string | null };
/** `publish.failed`: an ApiError body (build_failed: log, check_failed: findings, ...). */
export type PublishFailure = { error: string; message: string } & Record<string, unknown>;

/** What the running turn is doing, sent whenever that changes (`turn.activity`). */
export type TurnActivity = {
  threadId: string;
  turnId: string;
  /** thinking: waiting on the model; writing: its reply streams; tool: a tool runs;
   *  retrying: the model call failed and OpenCode tries again at `retryAt`. */
  state: "thinking" | "writing" | "tool" | "retrying";
  attempt?: number;
  message?: string;
  retryAt?: string | null;
};

export type ProjectEvent =
  | { event: "turn.started"; data: { threadId: string; turnId: string } }
  | { event: "turn.activity"; data: TurnActivity }
  | { event: "message.part"; data: { threadId: string; messageId: string; index: number; part: Part } }
  | { event: "message.created"; data: Message }
  | {
      event: "turn.finished";
      data: {
        threadId: string;
        turnId: string;
        commitSha: string | null;
        changedFiles: string[];
        status: "done" | "stopped" | "error";
      };
    }
  | { event: "turn.queued"; data: { threadId: string; turnId: string } }
  | { event: "queue.changed"; data: QueueState }
  | { event: "files.changed"; data: { paths: string[] } }
  | { event: "budget"; data: BudgetStatus }
  | { event: "thread.updated"; data: Thread }
  | { event: "publish.checking"; data: PublishFixing }
  | { event: "project.published"; data: Published }
  | { event: "project.updated"; data: ProjectUpdate }
  | { event: "publish.failed"; data: PublishFailure }
  | { event: "ping"; data: Record<string, never> };

export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
    public body: Record<string, unknown> = {},
  ) {
    super(message);
  }
}
