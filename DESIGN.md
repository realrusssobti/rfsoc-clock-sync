# Emitter-bearing console

A local operational screen for the RFSoC bench. The user requested a radar-like mini-map, so that explicit spatial metaphor governs the design.

## Direction
A survey plotting sheet translated into a working instrument: open plotting area, graduated angular marks, ruled settings and a compact observation log. The map is the main work surface. No decorative sweeps, fabricated detections or measured-looking range rings. The UI identifies every phase branch and keeps simulation visibly separate.

## Tokens
- Main surface: #f4f6f3; plot: #101d25; plot grid: #34434c.
- Text: #182b35; secondary: #52616a; rule: #d1d9d7.
- Active bearing: #64dbc0 on the plot; primary action: #086b61 on light surfaces.
- Ambiguity: #ffc66d on the plot / #85500a on light surfaces; fault: #a82c39.
- Typography: locally installed sans-serif for controls and reading; tabular numerals for measurements. Labels 12–14 px, body 14–16 px, page heading 28 px.
- Flat sections separated by hairlines, 8 px control radii, 24 px main gaps, 16 px control groups.

## Behavior
Desktop: map and observation panel beside a narrow settings column; spectrum spans below the map. Mobile: setup controls, map, spectrum and observations stack. All controls have visible labels, keyboard focus and disabled/working/error states. Map has an accessible textual candidate list. Reduced-motion users get no motion effects. No continuously animated radar sweep: only incoming measurements update the plot.

## Likelihood and source identity
Pilot lock is a separate green status. Unresolved direction evidence stays amber. Rays and ranked candidate labels use actual relative likelihood; equal evidence stays equal. Radial extent explicitly means likelihood, never range. Pilot loss clears the rays. Loop controls show the selected carrier and provide a direct Stop pilot action; the entered calibration distance is visually distinct from the unavailable measured range.
