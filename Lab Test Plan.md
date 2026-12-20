# HTML Lab test plan (draft 1, 2026-12-19)

Goal: one document listing every problem in the Lab, found by redesigning 5 test designs using only the Lab's own functions through Claude in Chrome. No code edits while testing.

## 1. Feature inventory (what the 5 designs must cover)

Built from the template code and the live toolbar. It is incomplete on purpose: the first job of the run is to open every menu and add what is missing.

**Top bar:** page tabs, Add page, Undo, Redo, Add Box menu, Add Design menu, Library, Ask Claude, Claude functions, Scale, Smart guides, Interact, Reset to original, Dimensions (plain click and Cmd-click options), Auto-fit, Snap to grid, view menu, units menu, colour menu, page name, page colour, zoom out / in / field, default gap, Tidy, Hidden items, Locked items, Add, Preview, Export, Page code, Paste, More.

**Selected part:** X, Y, R, B fields; W and H; ratio lock; units (px, pt, %); fill, border and text colour; font, size, weight; text align; shadows; wash swatches; copy style and paste style; front, forward, backward, to back; lock; hide; fill row; align and distribute (8 buttons); duplicate; delete; copy design; add to library and favourites; code view, code edit, code theme and zoom.

**Mouse and keys:** click, double-click (edit text), multi-select, drag, drag into a row, drag out to canvas, Free move, resize handles, right-click menu (including Fit to page height), arrow-key nudge, Tab, Enter, Escape, Space (pan), Cmd+C, Cmd+V, Cmd+D, Delete, Backspace, pinch zoom, undo and redo chains.

**Cross-cutting:** paste into another design, paste across pages, components, nested levels, locked parts, hidden parts, overflow and clipping, transforms, absolute positioning, flex, grid, table, scroll boxes, right-to-left text, images, form fields.

## 2. The five designs

| # | Design | Size | Main stress |
|---|---|---|---|
| 1 | Settings card | 422 x 700 | Flex rows, pills, labels in flex boxes, equal widths and gaps |
| 2 | Pricing plans | 1100 x 900 | Repeated cards, a scaled middle card, fixed heights, ribbons |
| 3 | Analytics dashboard | 1440 x 900 | 8+ levels of wrappers, sidebar, scroll panes, table, stat grid |
| 4 | Mobile app | 390 x 844 | Absolute parts, rotation, clipped circles, overflow, z-index overlap |
| 5 | Long article and form | 1200 x 2400 | Rich text, inline styles, RTL, images, form fields, table |

## 3. A redesign job for each (done only through the Lab's functions)

1. **Settings card.** Add 2 pills to the bottom row that has 2, same size, gap and padding. Centre every label. Make all four pills equal. Then narrow the card and check the row follows.
2. **Pricing plans.** Put two cards side by side by cutting their widths. Add a fourth card by duplicating. Make all cards one height. Turn Scale on and resize the whole design. Paste one card into design 3.
3. **Dashboard.** Move a stat card into another row. Resize the sidebar and check the content reflows. Select a button through five wrappers. Fit to page height, then Show full height. Lock and hide parts, then move their neighbours.
4. **Mobile app.** Drag parts with Free move. Type X, Y, R and B values. Resize with the ratio locked. Drag a part out to the canvas and into a row. Turn on Dimensions at every level. Check smart guides against a second design.
5. **Article and form.** Edit text in every kind of block. Use the Style controls, copy style and paste style. Change units. Add a part to the library and extract a component. Edit in the code view. Preview and export. Run a long undo and redo chain.

Each job also gets undo and redo in the middle, a copy and paste into another design, and a page refresh at the end, to see whether everything comes back.

## 4. How each step is checked

- Before the action, write the expected result in measurable terms (for example: "B moves up 40px, A and C do not move").
- After it, take a small screenshot and read positions and sizes from the page (read-only).
- If they do not match, log it with the evidence. Do not explain it away.

## 5. Stopping rules

- 3 failed attempts at the same step: log it as "not possible", then move on.
- Retry only if the failure looks like my own misclick.
- About 60 actions per design. At the cap, stop that design and report what was done.
- Stop if the browser tool stops responding.

## 6. Log format (one entry per problem)

`ID | Design | Severity (blocker / major / minor / cosmetic) | Steps | Expected | Actual | Evidence | Repeatable? (yes / sometimes / once)`

Each entry should be re-runnable later as a regression test.

## 7. Where tests run

- A scratch copy of the test lab, served over local http (the Chrome extension refuses file:// addresses).
- Never on your real labs. Nothing here writes to them.
