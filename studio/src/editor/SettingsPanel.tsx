// "Indstillinger" in the side pane: the Vibe's icon (kept by Miira), its design
// system and colours, who can open the published app, and its description.
import { useEffect, useState } from "react";
import type { IconState } from "../lib/embedBridge";
import { CircleStop, ExternalLink, Globe, ImagePlus, Link2, Lock, LogIn } from "lucide-react";
import { api } from "../api/client";
import { ApiError, usesPalette, type AppAccess, type Project } from "../api/types";
import { DesignPreview } from "../components/DesignPreview";
import { ConfirmModal } from "../components/Modal";
import { Select } from "../components/Select";
import { Swatch } from "../components/Swatch";
import { useDesign } from "../lib/design";
import { useLocale, useT } from "../lib/i18n";
import { useShell } from "../lib/shell";

type Props = {
  project: Project;
  onChange: (project: Project) => void;
  /** Put a prompt in the chat composer for the teacher to send (Editor.askAiToFix). */
  onAskAi: (prompt: string) => void;
  /** "Stop udgivelse" (Editor confirms, then calls the control plane). */
  onUnpublish: () => void;
};

type Patch = { description?: string; access?: AppAccess; style?: string; palette?: string };

// Narrow to wide: shared in Miira, anyone signed in with Miira (any school), anyone.
const ACCESS_CHOICES = [
  { id: "members", Icon: Lock, title: "settings.private", body: "settings.privateBody" },
  { id: "miira", Icon: LogIn, title: "settings.miira", body: "settings.miiraBody" },
  { id: "public", Icon: Globe, title: "settings.public", body: "settings.publicBody" },
] as const;

export function SettingsPanel({ project, onChange, onAskAi, onUnpublish }: Props) {
  const t = useT();
  const locale = useLocale();
  const shell = useShell();
  const catalog = useDesign();
  const owner = project.myRole === "owner";
  // A control plane from before `access` only sends `public`.
  const access: AppAccess = project.access ?? (project.public ? "public" : "members");
  const [description, setDescription] = useState(project.description);
  const [saving, setSaving] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);
  const [pendingStyle, setPendingStyle] = useState<string | null>(null);
  const [askSlug, setAskSlug] = useState(false);
  useEffect(() => setDescription(project.description), [project.description]);
  const [icon, setIcon] = useState<IconState | null>(null);
  useEffect(() => shell.onIcon((fileId, next) => fileId === project.id && setIcon(next)), [shell, project.id]);

  const save = async (patch: Patch): Promise<boolean> => {
    setSaving(true);
    setFailed(null);
    try {
      onChange(await api.updateProject(project.id, patch));
      return true;
    } catch (e) {
      setFailed(e instanceof ApiError && e.code === "turn_running" ? t("settings.turnRunning") : t("common.error"));
      return false;
    } finally {
      setSaving(false);
    }
  };

  // The address never follows a new title by itself (links people were given would
  // break); the owner moves it here, after a confirmation.
  const slugOutdated = owner && project.slugMatchesTitle === false;
  const published = !!(project.publishedSha && project.appUrl);
  const updateSlug = async () => {
    setSaving(true);
    setFailed(null);
    try {
      onChange(await api.updateSlug(project.id));
      setAskSlug(false);
    } catch {
      setFailed(t("common.error"));
      setAskSlug(false);
    } finally {
      setSaving(false);
    }
  };
  const slugButton = slugOutdated && (
    <>
      <p className="muted">{t("settings.addressOutdated")}</p>
      <button className="btn btn--3d btn--small" disabled={saving} onClick={() => setAskSlug(true)}>
        <Link2 size={14} /> {t("settings.addressUpdate")}
      </button>
    </>
  );

  // Vibes from before palettes existed have none: their app looks like Miira's.
  const currentPalette = catalog?.palettes.find((p) => p.id === (project.palette ?? "miira")) ?? null;
  const styleName = (id: string) => catalog?.styles.find((s) => s.id === id)?.name[locale] ?? id;

  // A new design system needs the AI to rebuild the UI: confirm, switch, then
  // hand the teacher a prompt to send (a normal turn on their budget).
  const changeStyle = async (style: string) => {
    setPendingStyle(null);
    const none = !usesPalette(catalog?.styles.find((s) => s.id === style));
    if (await save({ style })) onAskAi(t(none ? "settings.stylePromptNone" : "settings.stylePrompt").replace("{style}", styleName(style)));
  };

  return (
    <div className="settings">
      {shell.embedded && (
        <section className="settings__section">
          <h3>{t("settings.icon")}</h3>
          <div className="settings__icon">
            <div className="settings__icon-frame">
              {icon ? <img src={icon.src} width={64} height={64} alt={t("settings.iconAlt")} /> : <span className="muted">…</span>}
            </div>
            <div className="settings__icon-copy">
              <p className="muted">{t(icon?.custom ? "settings.iconCustom" : "settings.iconBody")}</p>
              <button className="btn btn--3d" onClick={() => shell.requestIcon(project.id)}>
                <ImagePlus size={16} /> {t("settings.iconButton")}
              </button>
            </div>
          </div>
        </section>
      )}

      {project.kind !== "scratch" && catalog && (
        <section className="settings__section">
          <h3>{t("settings.design")}</h3>
          <p className="muted">{t("settings.designBody")}</p>
          <div className="settings__design">
            <div className="settings__field">
              <span className="settings__label">{t("settings.style")}</span>
              <Select
                label={t("settings.style")}
                value={project.style ?? "miira"}
                options={catalog.styles.map((s) => ({ value: s.id, label: s.name[locale] }))}
                onChange={(style) => style !== (project.style ?? "miira") && setPendingStyle(style)}
              />
            </div>
            {usesPalette(catalog.styles.find((s) => s.id === (project.style ?? "miira"))) && (
            <div className="settings__field">
              <span className="settings__label">{t("settings.palette")}</span>
              <Select
                label={t("settings.palette")}
                value={project.palette ?? ""}
                options={[
                  ...(project.palette ? [] : [{ value: "", label: t("settings.paletteNone") }]),
                  ...catalog.palettes.map((p) => ({ value: p.id, label: p.name[locale], icon: <Swatch colours={p.light} /> })),
                ]}
                onChange={(palette) => palette && palette !== project.palette && save({ palette })}
              />
            </div>
            )}
          </div>
        </section>
      )}

      {pendingStyle && (
        <ConfirmModal
          title={t("settings.styleConfirmTitle")}
          body={t(
            usesPalette(catalog?.styles.find((s) => s.id === pendingStyle)) ? "settings.styleConfirmBody" : "settings.styleConfirmBodyNone",
          ).replace("{style}", styleName(pendingStyle))}
          confirmLabel={t("settings.styleConfirm")}
          busy={saving}
          onConfirm={() => changeStyle(pendingStyle)}
          onCancel={() => setPendingStyle(null)}
        >
          {catalog && (
            <DesignPreview
              style={pendingStyle}
              styleName={styleName(pendingStyle)}
              palette={currentPalette}
              paletteName={currentPalette?.name[locale] ?? t("settings.paletteNone")}
              title={project.title}
            />
          )}
        </ConfirmModal>
      )}

      <section className="settings__section">
        <h3>{t("settings.publication")}</h3>
        {published && project.appUrl ? (
          <>
            <p>
              {t("settings.publishedAt")}{" "}
              <a href={project.appUrl} target="_blank" rel="noopener" className="settings__app-link">
                {project.appUrl.replace(/^https?:\/\//, "").replace(/\/$/, "")} <ExternalLink size={12} aria-hidden />
              </a>
            </p>
            {slugButton}
            <button className="btn btn--3d btn--small" onClick={onUnpublish}>
              <CircleStop size={14} /> {t("unpublish.action")}
            </button>
          </>
        ) : (
          <>
            <p className="muted">{t("settings.notPublished")}</p>
            {slugButton}
          </>
        )}
      </section>

      {askSlug && (
        <ConfirmModal
          title={t("settings.addressConfirmTitle")}
          body={t(published ? "settings.addressConfirmBody" : "settings.addressConfirmBodyUnpublished").replace("{title}", project.title)}
          confirmLabel={t("settings.addressConfirm")}
          busy={saving}
          onConfirm={updateSlug}
          onCancel={() => setAskSlug(false)}
        />
      )}

      <section className="settings__section">
        <h3 id="settings-access">{t("settings.access")}</h3>
        <div className="choice-cards" role="radiogroup" aria-labelledby="settings-access">
          {ACCESS_CHOICES.map(({ id, Icon, title, body }) => (
            <button
              key={id}
              role="radio"
              aria-checked={access === id}
              disabled={!owner || saving}
              className={`choice-card${access === id ? " is-active" : ""}`}
              onClick={() => access !== id && save({ access: id })}
            >
              <Icon size={18} aria-hidden />
              <span>
                <strong>{t(title)}</strong>
                <span className="muted">{t(body)}</span>
              </span>
            </button>
          ))}
        </div>
        {!owner && <p className="muted">{t("settings.ownerOnly")}</p>}
      </section>

      <section className="settings__section">
        <h3>
          <label htmlFor="settings-description">{t("settings.description")}</label>
        </h3>
        <textarea
          id="settings-description"
          className="field"
          rows={4}
          maxLength={500}
          value={description}
          placeholder={t("settings.descriptionPlaceholder")}
          onChange={(e) => setDescription(e.target.value)}
          onBlur={() => description.trim() !== project.description && save({ description })}
        />
      </section>

      {failed && <p className="settings__error">{failed}</p>}
    </div>
  );
}
