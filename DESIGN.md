# Sidekick design system

The phone app (`app/`). Read this before changing how any screen looks, and keep it true to what is built.

```yaml
colors:            # dark first; light values in brackets
  bg: "#141312"            # [#f7f6f3] warm graphite page
  surface: "#1d1b19"       # [#ffffff] drafts, cards
  surface-2: "#272421"     # [#f0eee9]
  line: "rgba(255,248,235,.07)"   # [#e8e5df] hairlines
  text: "#f2efe9"          # [#1a1917] warm off-white, never pure white
  muted: "#9a948b"         # [#6b665e] counts, labels, secondary text
  pick: "#e8e1ff"          # [#1b1938] THE chosen reply and its one button
  on-pick: "#1b1938"       # [#ffffff]
  accent: "#5b5bf0"        # other tabs' primary buttons (LinkedIn, Scout)
  ok-fill: "#178a4c"       # Posted / Sent confirmations only
typography:
  family: system stack (SF on iPhone, Roboto on Android), no web fonts
  post: 19px / 1.38, weight 450, tracking -0.01em    # the post he reads
  draft: 17px / 1.38                                 # a reply he might send
  body: 15px; meta: 12.5-13px muted; numbers: tabular-nums
spacing: 4px base; page gutter 16px; drafts 14px x 16px padding, 8px apart
radius: drafts and big buttons 14px; small buttons 9px; no pills on Replies
```

## The idea

Inbox zero, one post at a time (system borrowed from Superhuman's single-action bands, not its look). The post is the page, not a card in a card. The writer's best draft is already chosen and filled with `pick`, so one press of **Copy and open X** copies it and opens the post; back in the app the bar becomes **Not yet / Posted**. `pick` appears only on the chosen reply and the button that sends it: one filled action per screen.

## Rules

- Do: keep the post readable first; fold what is long (quotes to 3 lines, pictures to 76px thumbnails) so the drafts arrive sooner.
- Do: show the chosen reply above the button whenever the drafts are scrolled away. He must always see what one press sends.
- Do: put rare controls (list view, type filter, redo all, find posts, replies to you, retry, block) in a ⋯ menu, not on the screen.
- Do: counts are one muted line with a 2px progress rule, not cards.
- Don't: add a second filled button, a yellow notice for normal states, or a new accent color.
- Don't: hide the learning loop. "I changed the words" opens what-you-sent and how-you-thought; Posted after a copy records the copied text as sent word for word.

## Responsive and states

Built for a 390px phone; check 360px too. The action bar sits above the tab bar and wraps to two rows when the reply preview shows. Light and dark both follow the system setting. Swipe right is Posted, left is Skip.

## Not yet in this system

LinkedIn, X DM, Scout and Settings still use the older layout (goal cards, chip rows) on the new colors. Bring them over one screen at a time.
