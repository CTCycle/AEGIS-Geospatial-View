# Design Tokens

Last updated: 2026-12-15

## Typography

- Primary font: `var(--font-family-sans)` -> `'Segoe UI', Tahoma, Geneva, Verdana, sans-serif`

Type scale defined in `app/client/src/styles.css`:

- `--font-size-caption`
- `--font-size-label`
- `--font-size-body`
- `--font-size-title-md`

Weight tokens:

- `--font-weight-semibold`
- `--font-weight-bold`

Line-height tokens:

- `--line-height-tight`
- `--line-height-base`

## Spacing

Global spacing tokens run from `--space-1` to `--space-6`. New work should prefer tokens instead of literal spacing values.

The shared shape token is `--radius-md`. The geospatial workspace also
uses a deliberately dark map/chat palette in its page stylesheet while the
global shell and form controls use the light surface tokens.

## Color System

Core token groups:

- text: `--color-text-primary`, `--color-text-secondary`, `--color-text-muted`
- accent: `--color-brand`
- surfaces: `--color-surface-panel`
- borders: `--color-border-subtle`, `--color-border-strong`
- semantics: `--color-focus-ring`

Text and background combinations should remain WCAG AA readable for normal UI text.
