# Mirqab brand

## Name

**Mirqab** (مرقاب) is the Arabic word for a lookout post: the high place where someone keeps watch and reports what they see.
The tool does the same for a database. It watches quietly and reports every two weeks.

- Written `Mirqab` in sentences and `mirqab` for the command, the package and the wordmark.
- Pronounced *MEER-qab*.
- One-line description: **A lookout for your database.**
- Longer description: Mirqab keeps watch on your PostgreSQL database and reports where the time goes and what to try, every two weeks, in Slack.

## What the brand promises

1. **It only looks.** Mirqab reads statistics. It never changes the database.
2. **It speaks plainly.** Every finding says which query, how often it runs, why it is slow, what to try, and what else the change would touch.
3. **It does not cry wolf.** It ignores one-off queries, reports a handful of findings, and marks every suggestion as a candidate to test.

## Voice

- Short sentences. Numbers before adjectives.
- Say "reads 507 blocks to return 1 row", not "suboptimal access path".
- Say "candidate, test before applying", never "fix".
- No exclamation marks. No emoji in reports.

## README and trailer

The [database mark](assets/mirqab-database.svg) highlights the middle tier in red.
The [trailer](media/README.md#trailer) pairs the names Mirqab and مرقاب with a watchtower above the database.
The highlighted tier represents the `orders` table in the sample review.

## Logo

The product mark is the letter M with a beacon above it: two watchtowers and the light between them.
The amber dot is the one recurring element. It is the beacon in the mark and the only accent colour in reports.

| File | Use |
|---|---|
| `assets/mirqab-logo-light.svg` | Logo with wordmark, on light backgrounds |
| `assets/mirqab-logo-dark.svg` | Logo with wordmark, on dark backgrounds |
| `assets/mirqab-mark.svg` | Square mark, night background: app icon, avatar, Slack bot picture |
| `assets/mirqab-mark-light.svg` | Square mark, sand background: use on dark surfaces |

Rules:
- Keep clear space around the mark equal to the width of the beacon dot.
- Do not recolour the dot, stretch the mark, or place the night mark on a night background.
- Minimum size for the mark: 16 px.

## Colour

| Name | Hex | Use |
|---|---|---|
| Night | `#0F1B2D` | Primary background, text on light |
| Deep | `#16263D` | Panels on night |
| Beacon | `#F5A623` | The dot, the single accent (`#E08A00` on light backgrounds) |
| Sand | `#F4F1EA` | Text on night, light background |
| Clear | `#2FBF71` | "Nothing to report", healthy |
| Alert | `#E5484D` | Invalid index, failures |

## Typography

- Wordmark and headings: Inter Bold, tight tracking. Fallback: Helvetica Neue, Arial.
- Body: Inter Regular.
- Commands, SQL and numbers in tables: a monospace face (JetBrains Mono, or the system monospace).

## In the product

- Slack report title: `Mirqab review: <database>, <period>`.
- Command line: the name in bold followed by an amber dot, for example `mirqab ●  14-day review of shop`.
- Slack bot name `Mirqab`, picture `assets/mirqab-mark.svg`.
