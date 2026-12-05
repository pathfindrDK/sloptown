# Design: no theme

The teacher chose **no theme** when starting this Vibe: they will describe the look
themselves in the chat (or attach a sketch, a screenshot or a design manual). There is
no design system and no Miira look to follow.

- Build the look the teacher asks for, in plain CSS (`web/src/styles.css` and other
  `.css` files you create). Your own colours, fonts, spacing and shapes are allowed.
  Put colours and fonts in CSS variables at the top of `styles.css`
  (`:root { --farve-baggrund: ...; }`), so a later change is one line.
- Until the teacher has said how it should look, keep it plain and neutral: the
  browser's system font, black text on white, simple borders. Don't invent a brand
  look, and don't switch to Miira's look or a framework on your own: ask what they
  want ("Hvilke farver og hvilken skrift skal appen have?").
- No CSS framework or component library (Bootstrap, Tailwind, Bulma and Materialize
  are installed for the other design systems, not for this one). Icons: `lucide-react`.
- Fonts live in the app (AGENTS.md rule 3): never Google Fonts or another server.
- Keep text readable (at least 4.5:1 contrast) and the app usable on a phone and a
  projector. Support `data-theme="dark"` only if the teacher asks for a dark mode.
- If the teacher later wants a ready-made look, they choose a design system and
  colours under **Indstillinger → Design**.

## Files

`web/src/palette.css` and `web/src/design.css` are the platform's (never edit them).
With no theme, `design.css` is empty and nothing uses `palette.css`; they stay imported
in `web/src/main.tsx` so a design system can be switched on later without code changes.
Keep the imports at the top of `main.tsx` in this order: `./palette.css`,
`./design.css`, `./styles.css`. Don't import `@miira/vibe/theme.css`.
