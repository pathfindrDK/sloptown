// A name the AI gave a new Vibe (Project.titleState "ai", see control-plane naming.py)
// must become Miira's file name too. Only the studio can tell Miira (drive:title), so
// the first editor open in Miira does it, then PATCHes the same title, which marks it
// the teacher's ("set") so it is sent once. Standalone there is no Miira to tell: the
// title stays "ai" until the Vibe is next opened inside Miira.
import { useEffect } from "react";
import { api } from "../api/client";
import type { Project } from "../api/types";
import type { Shell } from "./shell";

export function useMirrorAiTitle(project: Project, canEdit: boolean, shell: Shell, onSaved: (p: Project) => void) {
  const mirror = shell.embedded && canEdit && project.titleState === "ai";
  useEffect(() => {
    if (!mirror) return;
    // Miira first: if the tab closes before the PATCH, the next open sends it again.
    shell.titleChanged(project.id, project.title);
    api.renameProject(project.id, project.title).then(onSaved, () => {});
  }, [mirror, shell, project.id, project.title, onSaved]);
}
