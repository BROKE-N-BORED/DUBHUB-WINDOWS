# Enhancements, without overdoing it (v1.1.1)

Joshua's words: "Look for more ways to enhance it without over doing it."

## What was looked at

The v1.1.0 screenshots at 1366x768, the window code and the theme,
against the design rules. The glass, vision blur, 3D hive, layout and
identity were already right, so none of that was touched.

## Applied, and why

1. Chat you can actually read. It was one plain wall of text. Now who
   spoke is in colour (You amber, Main Base teal, Drone green), times
   are quiet, messages have air between them, and the chat opens at
   the newest message instead of the top.
2. One status light everywhere. Tree and tables now use the same dot
   and colours for online, idle, working, done, failed, waiting,
   tracked, listed and ready to sell. Before, half of them were plain.
3. Approvals shows its count. The tab reads "Approvals (1)" when
   something waits for your click, and plain "Approvals" when nothing
   does. No badge art, no noise.
4. Tables behave. A click picks the whole row, headers line up with
   their data, and one long column can no longer squeeze the files
   column out of sight. Full text stays on the tooltip.
5. Hive tree fits. The stray horizontal scrollbar under the tree is
   gone; the status column stays in view and long names trim cleanly.
6. Small honest feedback. Visible keyboard focus on buttons, tabs and
   lists; the activity light turns amber while the swarm runs; empty
   chat and empty search say what to do next in plain words; the quick
   buttons and Send the Swarm explain themselves on hover.

All of it is text, colour and sizing. No new animation, nothing
repaints at rest, nothing added to the blur, so it costs the 8 GB
computer nothing.

## Deliberately not done

- No chat bubbles, avatars or message cards. Colour and spacing did
  the job; bubbles would fight the glass.
- No more glow, particles, rings or hive detail. The 3D hive already
  carries the identity.
- No idle animation, breathing panels or moving background.
- No new tabs, panels, gauges, charts or settings.
- No icon set swap or custom fonts. The words are plain and readable.
- No layout change, no moved buttons, no renamed anything.
- No true backdrop blur. The baked blur looks right and runs cheap.
- No cover-art generator, price guesses or auto anything outward.
  Those stay yours, by design.

If any of the skipped list is wanted later, it can be its own pass,
one item at a time.
