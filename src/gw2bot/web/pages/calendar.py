"""The guild event calendar page.

Dynamic data reaches the page only through JSON APIs and is inserted
with ``textContent`` on the client, never as an HTML string.
"""

from __future__ import annotations

from gw2bot.web.pages.shared import (
    DASHBOARD_HEADER_STYLE,
    PAGE_JS,
    SHARED_STYLE,
    SIGNOUT_CONTROLS,
    document_head,
)

CALENDAR_PAGE = (
    document_head("Guild Events")
    + SHARED_STYLE
    + DASHBOARD_HEADER_STYLE
    + """
body {
  display: flex;
  flex-direction: column;
  height: 100vh;
  /* The layout is a fixed-height app: the header is pinned and only <main>
     scrolls, so the page itself must never grow a scrollbar of its own. */
  overflow: hidden;
}
.controls, .views { display: flex; gap: 0.25rem; }
#period { font-weight: 600; font-size: 0.95rem; min-width: 11rem; }
main {
  /* min-height:0 lets this flex child shrink to the viewport so its own
     overflow scrolls, instead of pushing the page past 100vh. A column flex
     box so the month grid can flex to leave room for the status line. */
  flex: 1;
  min-height: 0;
  overflow: auto;
  padding: 0 1rem;
  display: flex;
  flex-direction: column;
}
#grid { display: grid; }
#grid.month {
  gap: 4px;
  /* Take the space left after the status line instead of a fixed height, so
     the grid and the status line together never spill past main. */
  flex: 1;
  margin: 0.75rem 0;
  min-height: 24rem;
  grid-template-columns: repeat(7, minmax(6rem, 1fr));
  grid-template-rows: auto repeat(6, minmax(5.5rem, 1fr));
}
/* Day and week are time grids: an hour gutter down the left, one column per
   day, and every event positioned and sized from its own start and duration.
   --hour-h is the height of one hour; the script converts minutes to pixels
   against it, so the two must stay in step. */
#grid.timegrid {
  --hour-h: 48px;
  --gutter: 3.75rem;
  grid-template-rows: auto 1fr;
  align-content: start;
}
#grid.timegrid.day { grid-template-columns: var(--gutter) 1fr; }
#grid.timegrid.week {
  grid-template-columns: var(--gutter) repeat(7, minmax(4.5rem, 1fr));
}
/* In day view a single column is offset by the hour gutter, which pushes its
   header off-centre. Drop the empty corner and let the header span the whole
   width so the date sits centred over the view. */
#grid.timegrid.day .tg-corner { display: none; }
#grid.timegrid.day .tg-head { grid-column: 1 / -1; }
/* The day headers stay put while the 24-hour body scrolls under them. */
.tg-corner, .tg-head {
  position: sticky;
  top: 0;
  z-index: 3;
  background: var(--bg);
  border-bottom: 1px solid var(--border);
  padding: 0.3rem 0.25rem 0.35rem;
  text-align: center;
}
.tg-dow {
  color: var(--muted);
  font-size: 0.72rem;
  text-transform: uppercase;
  letter-spacing: 0.06em;
}
.tg-daynum { font-size: 1rem; font-weight: 600; }
.tg-head.today .tg-dow, .tg-head.today .tg-daynum {
  color: var(--accent-on-dark);
}
/* In the week view the header is a button, and hovering it lifts the
   background to --border, where the purple above reads at 3.9:1. The light
   tint keeps today's date at 6.3:1 there. */
.tg-head.today:hover .tg-dow, .tg-head.today:hover .tg-daynum {
  color: var(--accent-light);
}
.tg-head.clickable {
  border: 0;
  border-bottom: 1px solid var(--border);
  border-radius: 0;
  color: inherit;
  font: inherit;
  cursor: pointer;
}
.tg-hour { height: var(--hour-h); border-top: 1px solid var(--border); }
.tg-gutter .tg-hour {
  border-top-color: transparent;
  color: var(--muted);
  font-size: 0.7rem;
  text-align: right;
  padding: 0.1rem 0.4rem 0 0;
  white-space: nowrap;
}
.tg-col {
  position: relative;
  background: var(--panel);
  border-left: 1px solid var(--border);
}
.tg-col:last-child { border-right: 1px solid var(--border); }
.tg-col.today { background: var(--panel-2); }
.chip.tg-ev {
  position: absolute;
  /* A short event has room for only one line. Keep the title beside the time
     so both survive the minimum-height clamp. */
  flex-direction: row;
  align-items: center;
  gap: 0.3rem;
  margin: 0;
  padding: 0.1rem 0.3rem;
  line-height: 1.25;
  z-index: 1;
}
.chip.tg-ev .time { font-size: 0.7rem; }
.chip.tg-ev .name { min-width: 0; max-width: 100%; }
.tg-now {
  position: absolute;
  left: 0;
  right: 0;
  border-top: 2px solid var(--full);
  z-index: 2;
  pointer-events: none;
}
.tg-now::before {
  content: "";
  position: absolute;
  left: -3px;
  top: -4px;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--full);
}
/* The list is one column of days, each with its events beneath it. It is as
   wide as a line of text needs, not as wide as the page. */
#grid.list {
  display: block;
  width: 100%;
  max-width: 48rem;
  margin: 0 auto;
}
/* The day a reader is scrolling through stays named at the top. */
.list-day h2 {
  position: sticky;
  top: 0;
  z-index: 3;
  background: var(--bg);
  border-bottom: 1px solid var(--border);
}
.list-day button {
  border: 0;
  background: transparent;
  width: 100%;
  padding: 0.7rem 0.2rem 0.4rem;
  text-align: left;
  font-size: 0.95rem;
  font-weight: 600;
}
.list-day button:hover, .list-day.today button {
  color: var(--accent-on-dark);
}
.list-events { padding: 0.4rem 0 0.5rem; }
#grid.list .chip {
  gap: 0.6rem;
  padding: 0.5rem 0.65rem;
  margin-bottom: 0.3rem;
  font-size: 0.9rem;
}
/* Every time takes the same width so the titles line up, which the check
   mark would undo if it stayed in front of the time. */
#grid.list .chip .time {
  min-width: 4.4rem;
  font-variant-numeric: tabular-nums;
}
#grid.list .chip .mine-mark { order: 1; margin-left: auto; }
.filters { position: relative; display: flex; gap: 0.25rem; }
#filter-panel {
  position: absolute;
  top: calc(100% + 0.4rem);
  left: 0;
  /* Over the sticky day headings, under an event's details. */
  z-index: 8;
  width: 17rem;
  padding: 0.6rem;
  background: var(--panel-2);
  border: 1px solid var(--border);
  border-radius: 8px;
  box-shadow: 0 6px 18px rgba(0, 0, 0, 0.45);
}
#filter-panel[hidden] { display: none; }
#filter-search {
  width: 100%;
  margin: 0.5rem 0;
  padding: 0.4rem 0.5rem;
  background: var(--bg);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 6px;
  font: inherit;
  font-size: 0.85rem;
  /* The dark spelling of the browser's own clear button. */
  color-scheme: dark;
}
/* However many groups there are, the list scrolls inside the panel. */
#filter-groups {
  max-height: min(15rem, 40vh);
  overflow-y: auto;
  overscroll-behavior: contain;
}
.filter-option {
  display: flex;
  align-items: center;
  gap: 0.5rem;
  padding: 0.35rem 0.3rem;
  border-radius: 5px;
  font-size: 0.88rem;
  cursor: pointer;
}
.filter-option[hidden] { display: none; }
.filter-option:hover { background: var(--border); }
.filter-option input {
  flex-shrink: 0;
  width: 1rem;
  height: 1rem;
  accent-color: var(--accent);
}
.filter-option span { min-width: 0; overflow-wrap: anywhere; }
#filter-none { color: var(--muted); font-size: 0.85rem; padding: 0.35rem 0.3rem; }
#filter-search:focus-visible, .filter-option input:focus-visible {
  outline: 2px solid var(--accent-on-dark);
  outline-offset: 1px;
}
.dow {
  text-align: center;
  color: var(--muted);
  font-size: 0.75rem;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  padding: 0.2rem 0;
}
.cell {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 0.25rem;
  display: grid;
  grid-template-rows: auto minmax(0, 1fr);
  overflow: hidden;
  min-height: 0;
}
.cell.outside { opacity: 0.45; }
.cell.today { border-color: var(--accent-on-dark); }
.cell-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.25rem;
  min-width: 0;
}
.day-link {
  border: 0;
  border-radius: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  padding: 0;
  cursor: pointer;
}
.day-link:hover, .more:hover { background: transparent; }
.day-link:hover .daynum { color: var(--accent-on-dark); }
.daynum {
  font-size: 0.75rem;
  color: var(--muted);
  padding: 0 0.2rem 0.15rem;
}
.more {
  border: 0;
  border-radius: 0;
  background: transparent;
  color: var(--accent-on-dark);
  font-size: 0.7rem;
  font-weight: 600;
  padding: 0 0.2rem 0.15rem;
  white-space: nowrap;
}
.cell.today .daynum { color: var(--accent-on-dark); font-weight: 700; }
.cell-events { min-height: 0; overflow: hidden; }
.chip {
  display: flex;
  align-items: center;
  gap: 0.3rem;
  width: 100%;
  text-align: left;
  background: var(--panel-2);
  border: 1px solid var(--border);
  border-left-width: 4px;
  border-radius: 5px;
  padding: 0.15rem 0.35rem;
  margin-bottom: 0.2rem;
  font-size: 0.78rem;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  cursor: pointer;
}
/* The month overflow pass toggles the hidden attribute while measuring. This
   explicit rule must outrank .chip's display:flex or every chip stays in the
   layout and the +N counter incorrectly reaches the day's total. */
.chip[hidden] { display: none; }
.chip .time { color: var(--muted); flex-shrink: 0; }
.chip .name { overflow: hidden; text-overflow: ellipsis; }
/* The stripe mirrors the Discord embed color for the event's status. */
.chip.st-open { border-left-color: var(--open); }
.chip.st-ongoing { border-left-color: var(--ongoing); }
.chip.st-full { border-left-color: var(--full); }
.chip.st-over { border-left-color: var(--over-embed); }
.chip.st-scheduled { border-left-color: var(--scheduled); }
.chip.over { opacity: 0.45; }
.chip.projected { border-style: dashed; border-left-style: solid; }
/* A run the reader is on the roster of, seated or waitlisted, or a projected
   one their automatic sign-up will put them on. Only the color changes, so a
   projection keeps the dashes above and the status stripe stays as it is; the
   check mark says the same thing without leaning on color. */
.chip.mine {
  border-top-color: var(--accent-on-dark);
  border-right-color: var(--accent-on-dark);
  border-bottom-color: var(--accent-on-dark);
}
.chip .mine-mark {
  color: var(--accent-on-dark);
  flex-shrink: 0;
  font-weight: 700;
}
#tooltip {
  position: fixed;
  z-index: 10;
  max-width: 22rem;
  background: var(--panel-2);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 0.6rem 0.75rem;
  font-size: 0.82rem;
  box-shadow: 0 6px 18px rgba(0, 0, 0, 0.45);
  pointer-events: none;
  display: none;
  /* A long description scrolls inside the details once they are pinned,
     rather than running past the bottom of a page that cannot scroll. */
  max-height: calc(100vh - 16px);
  overflow-y: auto;
  overscroll-behavior: contain;
}
#tooltip h2 { font-size: 0.95rem; margin-bottom: 0.15rem; }
#tooltip .meta { color: var(--muted); margin-bottom: 0.35rem; }
#tooltip .desc { margin-bottom: 0.35rem; white-space: pre-wrap; }
#tooltip .sep { border-top: 1px solid var(--border); margin: 0.45rem 0; }
#tooltip .row { color: var(--text); }
#tooltip .row.mine { color: var(--accent-on-dark); font-weight: 600; }
#tooltip .desc code,
#tooltip .desc pre {
  font-family: ui-monospace, Consolas, "Courier New", monospace;
  font-size: 0.78rem;
  background: var(--bg);
  border-radius: 4px;
}
#tooltip .desc code { padding: 0 0.25rem; }
#tooltip .desc pre {
  padding: 0.35rem 0.5rem;
  margin: 0.25rem 0;
  overflow-x: auto;
  white-space: pre-wrap;
}
#tooltip .desc .md-h1 { font-size: 1rem; font-weight: 700; }
#tooltip .desc .md-h2 { font-size: 0.95rem; font-weight: 700; }
#tooltip .desc .md-h3 { font-size: 0.88rem; font-weight: 700; }
#tooltip .desc .md-li { padding-left: 0.9rem; position: relative; }
#tooltip .desc .md-li::before {
  content: "\\2022";
  position: absolute;
  left: 0.25rem;
  color: var(--muted);
}
#tooltip .desc .md-quote {
  border-left: 3px solid var(--border);
  padding-left: 0.5rem;
  color: var(--muted);
}
#tooltip .desc .md-subtext {
  color: var(--muted);
  font-size: 0.74rem;
  line-height: 1.25;
}
#tooltip .desc .md-gap { height: 0.4rem; }
#tooltip .desc .spoiler {
  background: var(--bg);
  border-radius: 3px;
  padding: 0 0.2rem;
}
#tooltip .desc .md-link { overflow-wrap: anywhere; }
#tooltip.pinned { pointer-events: auto; }
.badge {
  display: inline-block;
  border-radius: 4px;
  padding: 0 0.35rem;
  font-size: 0.72rem;
  font-weight: 700;
  color: #1b1e21;
  margin-left: 0.35rem;
  vertical-align: 1px;
}
.badge.open { background: var(--open); }
.badge.ongoing { background: var(--ongoing); }
.badge.full { background: var(--full); }
.badge.over { background: var(--over); }
.badge.scheduled { background: var(--scheduled); }
#status { color: var(--muted); font-size: 0.85rem; padding: 0.5rem 0.2rem; }
.chip:focus-visible, #tooltip:focus-visible,
#tooltip .md-link:focus-visible {
  outline: 2px solid var(--accent-on-dark);
  outline-offset: 1px;
}
@media (max-width: 640px) {
  /* Three-row header: the title is centred with the sign-out control pinned
     to the right, the view switch sits on its own row beneath, and the
     filters share the last row with the profit link. */
  header { position: relative; }
  .views { grid-column: 1 / -1; grid-row: 2; justify-self: center; }
  .filters {
    position: static;
    grid-column: 1 / -1;
    grid-row: 3;
    justify-self: start;
  }
  header > a { grid-column: 1 / -1; grid-row: 3; justify-self: end; }
  /* The panel hangs from the header and takes the screen's width. */
  #filter-panel { left: 0.6rem; right: 0.6rem; width: auto; }
  /* iOS zooms the whole page into a field whose text is smaller than this. */
  #filter-search { font-size: 1rem; }
  .filter-option { padding: 0.55rem 0.3rem; font-size: 0.95rem; }
  #grid.list .chip { padding: 0.65rem 0.6rem; }
  /* Swiping changes the period with no other cue in the month grid, which
     shows bare day numbers, so the period label keeps the top-left corner in
     a compact form. It must not widen past its column or it would push the
     centred title off centre. */
  #period {
    grid-column: 1;
    grid-row: 1;
    justify-self: start;
    min-width: 0;
    max-width: 100%;
    font-size: 0.78rem;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  /* Navigation is by swipe on mobile and the username adds nothing on a
     narrow screen, so the stepper and username are dropped. */
  .controls { display: none; }
  main { padding: 0 0.3rem; overflow-x: hidden; }
  #grid.month {
    grid-template-columns: repeat(7, minmax(0, 1fr));
    grid-template-rows: auto repeat(6, minmax(0, 1fr));
    gap: 2px;
    margin: 0.4rem 0;
    min-height: 0;
    /* The whole month fits the viewport, so nothing scrolls. */
    overflow: hidden;
  }
  #grid.timegrid { --gutter: 2.5rem; }
  #grid.timegrid.day {
    grid-template-columns: var(--gutter) minmax(0, 1fr);
  }
  #grid.timegrid.week {
    grid-template-columns: var(--gutter) repeat(3, minmax(0, 1fr));
  }
  .cell { padding: 0.1rem; border-radius: 5px; overflow: hidden; }
  .daynum { font-size: 0.72rem; padding: 0 0.15rem 0.1rem; }
  .dow { font-size: 0.72rem; padding: 0.15rem 0; }
  #grid.month .chip {
    font-size: 0.62rem;
    padding: 0.05rem 0.2rem;
    margin-bottom: 0.1rem;
  }
  /* A month chip this small holds only a few letters of its title, so the
     outline alone marks the reader's runs rather than spend one on the
     check mark. */
  #grid.month .chip .mine-mark { display: none; }
}
</style>
</head>
<body>
<header>
  <h1 id="brand">Guild Events</h1>
  <nav class="views" aria-label="Calendar view">
    <button type="button" data-view="day">Day</button>
    <button type="button" data-view="week" id="week-view">Week</button>
    <button type="button" data-view="month">Month</button>
    <button type="button" data-view="list">List</button>
  </nav>
  <div class="controls">
    <button type="button" id="prev" aria-label="Previous period">&lsaquo;</button>
    <button type="button" id="today">Today</button>
    <button type="button" id="next" aria-label="Next period">&rsaquo;</button>
  </div>
  <span id="period" aria-live="polite"></span>
  <div class="filters">
    <button type="button" id="filter-toggle" aria-expanded="false"
      aria-controls="filter-panel">Filters</button>
    <button type="button" id="filter-clear" hidden>Clear all filters</button>
    <div id="filter-panel" role="dialog" aria-label="Event filters" hidden>
      <label class="filter-option">
        <input type="checkbox" id="filter-mine">
        <span>Only events I'm signed up for</span>
      </label>
      <input type="search" id="filter-search" placeholder="Search groups"
        aria-label="Search groups" autocomplete="off">
      <div id="filter-groups" role="group" aria-label="Groups"></div>
      <p id="filter-none" role="status"></p>
    </div>
  </div>
  <span class="spacer"></span>
  <a href="/profit">Profit</a>
"""
    + SIGNOUT_CONTROLS
    + """
</header>
<main>
  <div id="grid" class="month" aria-label="Guild event calendar"></div>
  <div id="status" role="status" aria-live="polite"></div>
</main>
<div id="tooltip" role="tooltip" tabindex="-1"></div>
<script>
"use strict";
(function () {
"""
    + PAGE_JS
    + """
  var grid = document.getElementById("grid");
  var scroller = document.querySelector("main");
  var tooltip = document.getElementById("tooltip");
  var periodLabel = document.getElementById("period");
  var statusLine = document.getElementById("status");
  var filterBox = document.querySelector(".filters");
  var filterToggle = document.getElementById("filter-toggle");
  var filterClear = document.getElementById("filter-clear");
  var filterPanel = document.getElementById("filter-panel");
  var filterMine = document.getElementById("filter-mine");
  var filterSearch = document.getElementById("filter-search");
  var filterGroups = document.getElementById("filter-groups");
  var filterNone = document.getElementById("filter-none");
  var state = {
    view: "month",
    anchor: startOfDay(new Date()),
    // The chosen groups' ids, kept as text: a Discord id is larger than a
    // JavaScript number holds exactly.
    groups: [],
    mine: false
  };
  var entries = [];
  // The groups the server offers, or null until it has first answered.
  var knownGroups = null;
  // Counts the loads started, so an answer that a newer click has overtaken
  // is dropped instead of drawn over the newer one.
  var loadSerial = 0;
  var pinnedChip = null;
  var tooltipChip = null;
  var collapseFrame = 0;

  // The one breakpoint drives every behavioural difference on small screens:
  // the 3-day week, single-letter month, tap-to-open days and swipe steps.
  // The week view collapses to three days on mobile so it never scrolls
  // sideways; the step size follows the same span.
  function weekSpan() { return isMobile() ? 3 : 7; }

  function startOfDay(date) {
    return new Date(date.getFullYear(), date.getMonth(), date.getDate());
  }
  function addDays(date, days) {
    return new Date(
      date.getFullYear(), date.getMonth(), date.getDate() + days);
  }
  function startOfWeek(date) {
    return addDays(startOfDay(date), -date.getDay());
  }
  function sameDay(a, b) {
    return a.getFullYear() === b.getFullYear() &&
      a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
  }
  function pad(number) {
    return (number < 10 ? "0" : "") + number;
  }
  function isoDate(date) {
    return date.getFullYear() + "-" + pad(date.getMonth() + 1) + "-" +
      pad(date.getDate());
  }

  function rangeFor() {
    if (state.view === "day") {
      var dayStart = startOfDay(state.anchor);
      return { start: dayStart, end: addDays(dayStart, 1) };
    }
    if (state.view === "week") {
      if (isMobile()) {
        var base = startOfDay(state.anchor);
        return { start: base, end: addDays(base, weekSpan()) };
      }
      var weekStart = startOfWeek(state.anchor);
      return { start: weekStart, end: addDays(weekStart, 7) };
    }
    if (state.view === "list") {
      return { start: startOfDay(state.anchor), end: null };
    }
    var first = new Date(
      state.anchor.getFullYear(), state.anchor.getMonth(), 1);
    var gridStart = startOfWeek(first);
    return { start: gridStart, end: addDays(gridStart, 42) };
  }

  // The address holds the view, its date and the filters, so a refresh or a
  // shared link opens on the same events and a plain visit shows them all. A
  // list that starts today leaves the date out, so a bookmark of it keeps
  // starting today.
  function readHash() {
    var match = /^#(day|week|month|list)(?:\\/(\\d{4})-(\\d{2})(?:-(\\d{2}))?)?(?:\\?(.*))?$/
      .exec(location.hash);
    if (!match) { return; }
    state.view = match[1];
    state.anchor = match[2]
      ? new Date(
          Number(match[2]), Number(match[3]) - 1, Number(match[4] || 1))
      : startOfDay(new Date());
    var filters = new URLSearchParams(match[5] || "");
    state.mine = filters.get("mine") === "1";
    state.groups = (filters.get("groups") || "").split(",").filter(
      function (id, index, ids) {
        return /^\\d{1,20}$/.test(id) && ids.indexOf(id) === index;
      }).slice(0, MAX_GROUPS);
  }
  function writeHash() {
    var hash = "#" + state.view;
    if (state.view === "month") {
      hash += "/" + state.anchor.getFullYear() + "-" +
        pad(state.anchor.getMonth() + 1);
    } else if (state.view !== "list" || !sameDay(state.anchor, new Date())) {
      hash += "/" + isoDate(state.anchor);
    }
    var filters = filterQuery();
    if (filters) { hash += "?" + filters.slice(1); }
    if (location.hash !== hash) {
      history.replaceState(null, "", hash);
    }
  }

  // The most groups the server takes in one filter, which is also the most
  // it can offer.
  var MAX_GROUPS = 25;

  function filterCount() {
    return state.groups.length + (state.mine ? 1 : 0);
  }
  // The filters as they follow the other parameters of a request.
  function filterQuery() {
    return (state.groups.length ? "&groups=" + state.groups.join(",") : "") +
      (state.mine ? "&mine=1" : "");
  }

  // A link can name a group that events no longer ping. It still filters, so
  // it is listed for the reader to see and untick.
  function filterOptions() {
    if (knownGroups === null) { return []; }
    var known = knownGroups.map(function (group) { return group.id; });
    return knownGroups.concat(state.groups.filter(function (id) {
      return known.indexOf(id) < 0;
    }).map(function (id) {
      return { id: id, name: "Unlisted group" };
    }));
  }

  // The checkboxes are only rebuilt when the groups themselves change, so
  // ticking one keeps its focus and the list's scroll position.
  var drawnOptions = "";
  function syncFilterControls() {
    var options = filterOptions();
    var drawing = JSON.stringify(options);
    if (drawing !== drawnOptions) {
      drawnOptions = drawing;
      filterGroups.replaceChildren();
      options.forEach(function (group) {
        var label = el("label", "filter-option");
        var box = el("input");
        box.type = "checkbox";
        box.value = group.id;
        label.appendChild(box);
        label.appendChild(el("span", null, group.name));
        filterGroups.appendChild(label);
      });
    }
    filterGroups.querySelectorAll("input").forEach(function (box) {
      box.checked = state.groups.indexOf(box.value) >= 0;
    });
    filterMine.checked = state.mine;
    var count = filterCount();
    filterToggle.textContent = count ? "Filters (" + count + ")" : "Filters";
    filterToggle.classList.toggle("active", count > 0);
    filterClear.hidden = count === 0;
    searchGroups();
  }

  function searchGroups() {
    var wanted = filterSearch.value.trim().toLowerCase();
    var labels = filterGroups.querySelectorAll("label");
    var shown = 0;
    labels.forEach(function (label) {
      label.hidden = label.textContent.toLowerCase().indexOf(wanted) < 0;
      if (!label.hidden) { shown += 1; }
    });
    filterNone.textContent = shown || knownGroups === null
      ? ""
      : labels.length
        ? "No groups match."
        : "No groups are set up for event pings.";
  }

  function openFilters() {
    filterPanel.hidden = false;
    filterToggle.setAttribute("aria-expanded", "true");
    // On a phone, focusing the search would raise the keyboard over the list.
    if (!isMobile()) { filterSearch.focus(); }
  }
  function closeFilters() {
    if (filterPanel.hidden) { return; }
    filterPanel.hidden = true;
    filterToggle.setAttribute("aria-expanded", "false");
    filterSearch.value = "";
    searchGroups();
  }
  function applyFilters() {
    syncFilterControls();
    refresh();
  }

  function step(direction) {
    if (state.view === "day") {
      state.anchor = addDays(state.anchor, direction);
    } else if (state.view === "week") {
      state.anchor = addDays(state.anchor, weekSpan() * direction);
    } else if (state.view === "list") {
      state.anchor = addDays(state.anchor, 7 * direction);
    } else {
      state.anchor = new Date(
        state.anchor.getFullYear(),
        state.anchor.getMonth() + direction,
        1);
    }
    refresh();
  }

  function formatTime(date) {
    return date.toLocaleTimeString(
      undefined, { hour: "numeric", minute: "2-digit" });
  }
  function formatDuration(minutes) {
    var hours = Math.floor(minutes / 60);
    var rest = minutes % 60;
    if (hours && rest) { return hours + "h " + rest + "m"; }
    if (hours) { return hours + "h"; }
    return rest + "m";
  }
  function statusLabel(status) {
    return status.charAt(0).toUpperCase() + status.slice(1);
  }
  var statusClasses = {
    open: "st-open",
    ongoing: "st-ongoing",
    full: "st-full",
    over: "st-over",
    scheduled: "st-scheduled"
  };

  // Renders the Discord markdown subset used in event descriptions by
  // building DOM nodes directly. Event text only ever becomes text nodes,
  // so descriptions cannot inject markup.
  //
  // A rule with an `address` is one of Discord's three link forms: a masked
  // [text](https://...), an address in angle brackets, and a bare one, whose
  // trailing punctuation and unmatched ")" stay text as they do in Discord
  // while a balanced "(...)" such as a wiki page's stays in the address. The
  // group it names is the only event text that reaches an attribute, and
  // only once linkAddress has read it as http or https.
  var inlineRules = [
    { re: /^`([^`]+)`/, tag: "code", raw: true },
    {
      re: /^\\[([^\\[\\]\\n]+)\\]\\(\\s*<?(https?:\\/\\/(?:[^\\s()<>]|\\([^\\s()<>]*\\))+)>?\\s*\\)/i,
      address: 2
    },
    { re: /^<(https?:\\/\\/[^\\s<>]+)>/i, address: 1, raw: true },
    {
      re: /^(https?:\\/\\/(?:[^\\s<()]|\\([^\\s<()]*\\))*(?:[^\\s<().,:;"'\\]]|\\([^\\s<()]*\\)))/i,
      address: 1,
      raw: true
    },
    { re: /^\\*\\*([\\s\\S]+?)\\*\\*(?!\\*)/, tag: "strong" },
    { re: /^__([\\s\\S]+?)__(?!_)/, tag: "u" },
    { re: /^~~([\\s\\S]+?)~~/, tag: "s" },
    { re: /^\\|\\|([\\s\\S]+?)\\|\\|/, tag: "span", cls: "spoiler" },
    { re: /^\\*([^*\\n]+)\\*/, tag: "em" },
    { re: /^_([^_\\n]+)_/, tag: "em" }
  ];

  // The address a link may open, or null. The rules already ask for http or
  // https; parsing it again leaves the final word to the browser, so nothing
  // it would read as another scheme ever becomes an href.
  function linkAddress(text) {
    var parsed;
    try {
      parsed = new URL(text);
    } catch (error) {
      return null;
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return null;
    }
    return parsed.href;
  }

  // inLink is set inside a masked link's text, where Discord draws an
  // address as plain text rather than nesting a second link.
  function appendInline(parent, text, inLink) {
    var plain = "";
    var i = 0;
    while (i < text.length) {
      var matched = null;
      var rest = text.slice(i);
      for (var r = 0; r < inlineRules.length; r += 1) {
        var rule = inlineRules[r];
        if (rule.address && inLink) { continue; }
        var m = rule.re.exec(rest);
        var href = m && rule.address ? linkAddress(m[rule.address]) : null;
        if (m && (!rule.address || href)) {
          matched = { rule: rule, groups: m, href: href };
          break;
        }
      }
      if (!matched) {
        plain += text.charAt(i);
        i += 1;
        continue;
      }
      if (plain) {
        parent.appendChild(document.createTextNode(plain));
        plain = "";
      }
      var node;
      if (matched.href) {
        node = el("a", "md-link");
        node.href = matched.href;
        node.target = "_blank";
        node.rel = "noopener noreferrer";
      } else {
        node = el(matched.rule.tag, matched.rule.cls || null);
      }
      if (matched.rule.raw) {
        node.textContent = matched.groups[1];
      } else {
        appendInline(node, matched.groups[1], inLink || !!matched.href);
      }
      parent.appendChild(node);
      i += matched.groups[0].length;
    }
    if (plain) { parent.appendChild(document.createTextNode(plain)); }
  }

  function appendMarkdown(parent, text) {
    var lines = text.replace(/\\r\\n/g, "\\n").split("\\n");
    var i = 0;
    while (i < lines.length) {
      var line = lines[i];
      if (/^\\s*```/.test(line)) {
        var code = [];
        i += 1;
        while (i < lines.length && !/^\\s*```/.test(lines[i])) {
          code.push(lines[i]);
          i += 1;
        }
        i += 1;
        parent.appendChild(el("pre", null, code.join("\\n")));
        continue;
      }
      var heading = /^(#{1,3})\\s+(.*)$/.exec(line);
      var subtext = /^-#\\s+(.*)$/.exec(line);
      var listItem = /^\\s*[-*]\\s+(.*)$/.exec(line);
      var quote = /^>\\s?(.*)$/.exec(line);
      var row;
      if (line.trim() === "") {
        parent.appendChild(el("div", "md-gap"));
      } else if (heading) {
        row = el("div", "md-h" + heading[1].length);
        appendInline(row, heading[2]);
        parent.appendChild(row);
      } else if (subtext) {
        row = el("div", "md-subtext");
        appendInline(row, subtext[1]);
        parent.appendChild(row);
      } else if (listItem) {
        row = el("div", "md-li");
        appendInline(row, listItem[1]);
        parent.appendChild(row);
      } else if (quote) {
        row = el("div", "md-quote");
        appendInline(row, quote[1]);
        parent.appendChild(row);
      } else {
        row = el("div", "md-line");
        appendInline(row, line);
        parent.appendChild(row);
      }
      i += 1;
    }
  }

  function chipFor(entry, index, hideTime) {
    var start = new Date(entry.start_epoch * 1000);
    var chip = el("div",
      "chip " + (statusClasses[entry.status] || "st-scheduled"));
    if (entry.status === "over") { chip.classList.add("over"); }
    if (entry.projected) { chip.classList.add("projected"); }
    chip.setAttribute("data-i", String(index));
    chip.setAttribute("tabindex", "0");
    chip.setAttribute("role", "button");
    chip.setAttribute("aria-haspopup", "dialog");
    chip.setAttribute("aria-expanded", "false");
    if (entry.viewer_signup) {
      chip.classList.add("mine");
      var mark = el("span", "mine-mark", "\\u2713");
      mark.setAttribute("role", "img");
      mark.setAttribute("aria-label", entry.viewer_signup.automatic
        ? "Automatic sign-up"
        : "Signed up");
      chip.appendChild(mark);
    }
    if (!hideTime) {
      chip.appendChild(el("span", "time", formatTime(start)));
    }
    chip.appendChild(el("span", "name", entry.title));
    return chip;
  }

  // Month cells and week headers open the complete day breakdown.
  function openDay(date) {
    state.view = "day";
    state.anchor = startOfDay(date);
    syncViewButtons();
    refresh();
  }

  // On mobile the chips are hidden from assistive tech, so the day button's
  // label includes their titles. A screen-reader user can therefore tell
  // which dates hold events without opening all 42 cells.
  function monthCellLabel(date, dayEntries) {
    var dateName = date.toLocaleDateString(
      undefined, { weekday: "long", month: "long", day: "numeric" });
    if (dayEntries.length === 0) {
      return dateName + ", no events";
    }
    var count = dayEntries.length === 1
      ? "1 event"
      : dayEntries.length + " events";
    var titles = dayEntries.map(function (entry) {
      if (!entry.viewer_signup) { return entry.title; }
      return entry.title + (entry.viewer_signup.automatic
        ? " (automatic sign-up)"
        : " (signed up)");
    });
    return dateName + ", " + count + ": " + titles.join(", ");
  }

  function buildCell(date, monthIndex) {
    var cell = el("div", "cell");
    if (date.getMonth() !== monthIndex) { cell.classList.add("outside"); }
    if (sameDay(date, new Date())) { cell.classList.add("today"); }
    var mobile = isMobile();
    var next = addDays(date, 1);
    var dayEntries = entries.filter(function (entry) {
      var start = new Date(entry.start_epoch * 1000);
      return start >= date && start < next;
    });
    var target = date;
    var cellHead = el("div", "cell-head");
    var dayLink = el("button", "day-link");
    dayLink.type = "button";
    dayLink.setAttribute("aria-label", "Open " + monthCellLabel(
      date, dayEntries));
    dayLink.appendChild(el("span", "daynum", String(date.getDate())));
    dayLink.addEventListener("click", function () { openDay(target); });
    cellHead.appendChild(dayLink);
    var more = el("button", "more");
    more.type = "button";
    more.hidden = true;
    more.addEventListener("click", function () { openDay(target); });
    cellHead.appendChild(more);
    cell.appendChild(cellHead);
    var eventList = el("div", "cell-events");
    entries.forEach(function (entry, index) {
      var start = new Date(entry.start_epoch * 1000);
      if (start >= date && start < next) {
        var chip = chipFor(entry, index, mobile);
        // The date button's label already names these events on mobile, so the
        // chip is neither a focus stop nor a separate node exposed to
        // assistive tech there.
        if (mobile) {
          chip.removeAttribute("tabindex");
          chip.setAttribute("aria-hidden", "true");
        }
        eventList.appendChild(chip);
      }
    });
    cell.appendChild(eventList);
    return cell;
  }

  // Month row heights change with the viewport. Measure each event list after
  // layout, hide only the chips that do not fit, and expose their count beside
  // the day number instead of allowing a nested scrollbar.
  function collapseMonthCell(cell) {
    var eventList = cell.querySelector(".cell-events");
    var more = cell.querySelector(".more");
    var chips = Array.prototype.slice.call(
      eventList.querySelectorAll(".chip"));
    chips.forEach(function (chip) { chip.hidden = false; });
    more.hidden = true;
    var hiddenCount = 0;
    while (chips.length - hiddenCount > 0 &&
        eventList.scrollHeight > eventList.clientHeight + 1) {
      hiddenCount += 1;
      var hiddenChip = chips[chips.length - hiddenCount];
      if (hiddenChip === pinnedChip) { unpinTooltip(); }
      hiddenChip.hidden = true;
    }
    if (hiddenCount) {
      more.textContent = "+" + hiddenCount;
      more.title = hiddenCount + (hiddenCount === 1
        ? " more event"
        : " more events");
      more.setAttribute("aria-label", more.title + "; open day view");
      more.hidden = false;
    }
  }

  function collapseMonthCells() {
    if (state.view !== "month") { return; }
    grid.querySelectorAll(".cell").forEach(collapseMonthCell);
  }

  function scheduleMonthCollapse() {
    if (collapseFrame) { cancelAnimationFrame(collapseFrame); }
    collapseFrame = requestAnimationFrame(function () {
      collapseFrame = 0;
      collapseMonthCells();
    });
  }

  var dayNames = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
  var dayInitials = ["S", "M", "T", "W", "T", "F", "S"];
  var dayFull = [
    "Sunday", "Monday", "Tuesday", "Wednesday",
    "Thursday", "Friday", "Saturday"
  ];

  // Must match --hour-h in the stylesheet: an event's offset and height are
  // computed in pixels against the hour rows drawn from it.
  var HOUR_PX = 48;
  var MINUTES_PER_DAY = 1440;
  // A 15-minute event would otherwise be too short to read its own title.
  var MIN_EVENT_PX = 20;
  // The same floor in minutes. A block is never drawn shorter than this, so
  // lane-packing must treat a short event as occupying at least this span or
  // two back-to-back short events get full width yet overlap on screen.
  var MIN_EVENT_MIN = MIN_EVENT_PX * 60 / HOUR_PX;
  var DEFAULT_SCROLL_HOUR = 8;

  function minutesIntoDay(date) {
    return date.getHours() * 60 + date.getMinutes();
  }
  function pixelsFor(minutes) {
    return minutes * HOUR_PX / 60;
  }
  function formatHour(hour) {
    // Local hour labels, in the browser's own 12/24-hour convention.
    return new Date(2000, 0, 1, hour).toLocaleTimeString(
      undefined, { hour: "numeric" });
  }

  // The events that start on this day, each with the span it occupies in the
  // column. start_epoch is an absolute instant, so every offset below is the
  // event's local wall-clock time in the viewer's own time zone. An event
  // running past midnight is clipped to the end of the day; it is only ever
  // drawn in the column it starts in.
  function dayItems(date) {
    var next = addDays(date, 1);
    var items = [];
    entries.forEach(function (entry, index) {
      var start = new Date(entry.start_epoch * 1000);
      if (start < date || start >= next) { return; }
      var startMin = minutesIntoDay(start);
      var endMin = Math.min(
        MINUTES_PER_DAY,
        startMin + Math.max(1, entry.duration_minutes));
      items.push({
        entry: entry,
        index: index,
        startMin: startMin,
        endMin: endMin,
        // The extent the block occupies once clamped to the minimum height.
        // Clustering, lane-packing and the rendered height all read this, so
        // the reserved and drawn spans match (except that the render clips to
        // the day boundary, which only ever reserves a little extra at the very
        // end of the day, where nothing starts after it).
        layoutEnd: Math.max(endMin, startMin + MIN_EVENT_MIN),
        column: 0,
        columns: 1
      });
    });
    items.sort(function (a, b) {
      return a.startMin - b.startMin || b.layoutEnd - a.layoutEnd;
    });
    return items;
  }

  // Pack one run of transitively overlapping events into as few side-by-side
  // lanes as it needs, reusing a lane as soon as its last event has ended.
  // Every event in the run is then drawn at the same width, so no lane hangs
  // over an event that does not overlap it.
  function assignLanes(cluster) {
    var laneEnds = [];
    cluster.forEach(function (item) {
      var lane = 0;
      while (lane < laneEnds.length && laneEnds[lane] > item.startMin) {
        lane += 1;
      }
      laneEnds[lane] = item.layoutEnd;
      item.column = lane;
    });
    cluster.forEach(function (item) { item.columns = laneEnds.length; });
  }

  function layoutDay(items) {
    var cluster = [];
    var clusterEnd = -1;
    items.forEach(function (item) {
      if (cluster.length && item.startMin >= clusterEnd) {
        assignLanes(cluster);
        cluster = [];
        clusterEnd = -1;
      }
      cluster.push(item);
      clusterEnd = Math.max(clusterEnd, item.layoutEnd);
    });
    if (cluster.length) { assignLanes(cluster); }
    return items;
  }

  function timeBlock(item) {
    var chip = chipFor(item.entry, item.index);
    chip.classList.add("tg-ev");
    var width = 100 / item.columns;
    chip.style.top = pixelsFor(item.startMin) + "px";
    // layoutEnd carries the minimum-height floor, but that floor can push a
    // late event past the end of the day; clip the drawn height at the day
    // boundary so the block never bleeds below the 24-hour column.
    chip.style.height = pixelsFor(
      Math.min(item.layoutEnd, MINUTES_PER_DAY) - item.startMin) + "px";
    chip.style.left = "calc(" + (item.column * width) + "% + 2px)";
    chip.style.width = "calc(" + width + "% - 4px)";
    return chip;
  }

  function hourGutter() {
    var gutter = el("div", "tg-gutter");
    for (var hour = 0; hour < 24; hour += 1) {
      var cell = el("div", "tg-hour");
      cell.appendChild(el("span", null, formatHour(hour)));
      gutter.appendChild(cell);
    }
    return gutter;
  }

  function dayHeader(date, longName, clickable) {
    var head = el(clickable ? "button" : "div", "tg-head");
    if (sameDay(date, new Date())) { head.classList.add("today"); }
    if (clickable) {
      head.type = "button";
      head.classList.add("clickable");
      head.setAttribute("aria-label", "Open " + date.toLocaleDateString(
        undefined, { weekday: "long", month: "long", day: "numeric" }));
      head.addEventListener("click", function () { openDay(date); });
    }
    head.appendChild(el("div", "tg-dow", date.toLocaleDateString(
      undefined, { weekday: longName ? "long" : "short" })));
    head.appendChild(el("div", "tg-daynum", String(date.getDate())));
    return head;
  }

  function dayColumn(date, items) {
    var column = el("div", "tg-col");
    var now = new Date();
    for (var hour = 0; hour < 24; hour += 1) {
      column.appendChild(el("div", "tg-hour"));
    }
    items.forEach(function (item) {
      column.appendChild(timeBlock(item));
    });
    if (sameDay(date, now)) {
      column.classList.add("today");
      var marker = el("div", "tg-now");
      marker.style.top = pixelsFor(minutesIntoDay(now)) + "px";
      column.appendChild(marker);
    }
    return column;
  }

  function renderTimeGrid(range, days) {
    var dates = [];
    for (var offset = 0; offset < days; offset += 1) {
      dates.push(addDays(range.start, offset));
    }
    grid.appendChild(el("div", "tg-corner"));
    dates.forEach(function (date) {
      grid.appendChild(dayHeader(date, days === 1, days > 1));
    });
    grid.appendChild(hourGutter());
    var earliest = null;
    dates.forEach(function (date) {
      var items = layoutDay(dayItems(date));
      grid.appendChild(dayColumn(date, items));
      items.forEach(function (item) {
        if (earliest === null || item.startMin < earliest) {
          earliest = item.startMin;
        }
      });
    });
    // A 24-hour day is taller than the viewport, so open it where the events
    // are rather than at midnight.
    var target = earliest === null ? DEFAULT_SCROLL_HOUR * 60 : earliest;
    scroller.scrollTop = Math.max(0, pixelsFor(target) - HOUR_PX / 2);
  }

  // The list loads a page at a time: the next one is asked for as soon as
  // one of the last LIST_LOAD_AHEAD events on it scrolls into view.
  var LIST_LOAD_AHEAD = 10;
  var list = {
    // Where the next page picks up, as the server named it, or null.
    next: null,
    loading: false,
    // A page that failed waits for the reader rather than being asked for
    // again on every scroll.
    failed: false,
    reachedLimit: false,
    // The last day drawn and the box its events go in, which a page that
    // starts partway through that day carries on filling.
    day: null,
    dayEvents: null,
    // The event whose appearance asks for the next page.
    trigger: null
  };

  function listDay(date) {
    var section = el("section", "list-day");
    if (sameDay(date, new Date())) { section.classList.add("today"); }
    var options = { weekday: "long", month: "long", day: "numeric" };
    if (date.getFullYear() !== new Date().getFullYear()) {
      options.year = "numeric";
    }
    var name = date.toLocaleDateString(undefined, options);
    var heading = el("h2");
    var open = el("button", null, name);
    open.type = "button";
    open.title = "Open day view";
    open.addEventListener("click", function () { openDay(date); });
    heading.appendChild(open);
    section.appendChild(heading);
    list.day = date;
    list.dayEvents = el("div", "list-events");
    section.appendChild(list.dayEvents);
    grid.appendChild(section);
  }

  // Draws the entries from this index on, under the days they start on. A
  // day with no events gets no heading, because nothing asks for one.
  function appendListEntries(from) {
    entries.slice(from).forEach(function (entry, offset) {
      var date = startOfDay(new Date(entry.start_epoch * 1000));
      if (!list.day || !sameDay(list.day, date)) { listDay(date); }
      list.dayEvents.appendChild(chipFor(entry, from + offset));
    });
    var chips = grid.querySelectorAll(".chip");
    list.trigger = chips[Math.max(0, chips.length - LIST_LOAD_AHEAD)] || null;
    renderListStatus();
    loadMoreWhenNear();
  }

  function renderListStatus() {
    if (list.failed) {
      statusLine.textContent = "Could not load more events. ";
      var retry = el("button", null, "Try again");
      retry.type = "button";
      retry.addEventListener("click", loadMore);
      statusLine.appendChild(retry);
    } else if (!entries.length) {
      statusLine.textContent = filterCount()
        ? "No events match your filters."
        : "No events to list.";
    } else if (list.reachedLimit) {
      statusLine.textContent = "End of the list. It stops at " +
        entries.length.toLocaleString() + " events.";
    } else if (!list.next) {
      statusLine.textContent = "End of the list. It covers one year.";
    } else {
      statusLine.textContent = list.loading ? "Loading more events\\u2026" : "";
    }
  }

  function takeListPage(payload) {
    list.next = payload.next;
    list.reachedLimit = payload.reached_limit;
  }

  // Compares against the bottom edge alone, so jumping straight past the
  // trigger - the End key, a dragged scrollbar - still loads the next page.
  function loadMoreWhenNear() {
    if (state.view !== "list" || !list.trigger || list.failed) { return; }
    if (list.trigger.getBoundingClientRect().top <
        scroller.getBoundingClientRect().bottom) {
      loadMore();
    }
  }

  function loadMore() {
    if (!list.next || list.loading) { return; }
    var serial = loadSerial;
    list.loading = true;
    list.failed = false;
    renderListStatus();
    fetchJson(listUrl() + "&after=" + list.next + "&loaded=" + entries.length)
      .then(function (payload) {
        if (serial !== loadSerial) { return; }
        var from = entries.length;
        list.loading = false;
        entries = entries.concat(payload.entries);
        takeListPage(payload);
        appendListEntries(from);
      })
      .catch(function () {
        if (serial !== loadSerial) { return; }
        list.loading = false;
        list.failed = true;
        renderListStatus();
      });
  }

  function listUrl() {
    return "/api/events/list?start=" +
      Math.floor(startOfDay(state.anchor).getTime() / 1000) + filterQuery();
  }

  function render() {
    grid.className = state.view === "week" || state.view === "day"
      ? "timegrid " + state.view
      : state.view;
    grid.replaceChildren();
    unpinTooltip();
    var range = rangeFor();
    if (state.view === "list") {
      list.day = null;
      scroller.scrollTop = 0;
      renderPeriodLabel(range);
      appendListEntries(0);
      return;
    }
    if (state.view === "month") {
      var mobile = isMobile();
      dayNames.forEach(function (name, index) {
        var cell = el("div", "dow", mobile ? dayInitials[index] : name);
        // The single-letter mobile heading stays legible to assistive tech.
        cell.setAttribute("aria-label", dayFull[index]);
        grid.appendChild(cell);
      });
      for (var offset = 0; offset < 42; offset += 1) {
        grid.appendChild(buildCell(
          addDays(range.start, offset), state.anchor.getMonth()));
      }
      scheduleMonthCollapse();
    } else {
      renderTimeGrid(range, state.view === "day" ? 1 : weekSpan());
    }
    renderPeriodLabel(range);
    statusLine.textContent = entries.length
      ? ""
      : filterCount()
        ? "No events match your filters in this period."
        : "No events in this period.";
  }

  function renderPeriodLabel(range) {
    if (isMobile()) {
      renderMobilePeriodLabel(range);
    } else if (state.view === "month") {
      periodLabel.textContent = state.anchor.toLocaleDateString(
        undefined, { month: "long", year: "numeric" });
    } else if (state.view === "week") {
      var last = addDays(range.start, weekSpan() - 1);
      periodLabel.textContent = range.start.toLocaleDateString(
        undefined, { month: "short", day: "numeric" }) + " \\u2013 " +
        last.toLocaleDateString(
          undefined, { month: "short", day: "numeric", year: "numeric" });
    } else if (state.view === "list") {
      periodLabel.textContent = "From " + range.start.toLocaleDateString(
        undefined, { month: "short", day: "numeric", year: "numeric" });
    } else {
      periodLabel.textContent = state.anchor.toLocaleDateString(
        undefined,
        { weekday: "long", month: "long", day: "numeric", year: "numeric" });
    }
    // The mobile label is ellipsised when the column is too narrow, so the
    // full text stays reachable on a long press. Reassigning on every render
    // keeps a desktop label from holding a stale mobile tooltip.
    periodLabel.title = periodLabel.textContent;
  }

  // The mobile label shares row one with the title and the sign-out button, so
  // it is abbreviated to fit: the month always shows, and the year is dropped
  // from the day and week views where the grid already carries the dates.
  function renderMobilePeriodLabel(range) {
    var text;
    if (state.view === "month") {
      text = state.anchor.toLocaleDateString(
        undefined, { month: "short", year: "numeric" });
    } else if (state.view === "week") {
      var last = addDays(range.start, weekSpan() - 1);
      var tail = last.getMonth() === range.start.getMonth()
        ? String(last.getDate())
        : last.toLocaleDateString(undefined, { month: "short", day: "numeric" });
      text = range.start.toLocaleDateString(
        undefined, { month: "short", day: "numeric" }) + " \\u2013 " + tail;
    } else if (state.view === "list") {
      text = "From " + range.start.toLocaleDateString(
        undefined, { month: "short", day: "numeric" });
    } else {
      text = state.anchor.toLocaleDateString(
        undefined, { weekday: "short", month: "short", day: "numeric" });
    }
    periodLabel.textContent = text;
  }

  // The reader's own place on the roster: the seat they hold, that they are
  // waiting for one, or, on a projection, the role their automatic sign-up
  // will ask for. A role-less event seats nobody in a role, so it only says
  // they are on it.
  function viewerSignupText(signup, over) {
    var asRole = signup.role ? " as " + signup.role : "";
    if (signup.automatic) {
      return "You'll be signed up automatically" + asRole + ".";
    }
    if (signup.waitlisted) {
      return over ? "You were on the waitlist." : "You're on the waitlist.";
    }
    return (over ? "You were signed up" : "You're signed up") + asRole +
      ".";
  }

  function tooltipContent(entry) {
    tooltip.replaceChildren();
    var title = el("h2", null, entry.title);
    var badge = el("span", "badge " + entry.status,
      statusLabel(entry.status));
    title.appendChild(badge);
    tooltip.appendChild(title);
    var start = new Date(entry.start_epoch * 1000);
    var end = new Date(
      (entry.start_epoch + entry.duration_minutes * 60) * 1000);
    tooltip.appendChild(el("div", "meta",
      entry.category + " \\u00b7 " + start.toLocaleDateString(
        undefined,
        { weekday: "short", month: "short", day: "numeric" }) +
      " " + formatTime(start) + " \\u2013 " + formatTime(end) +
      " (" + formatDuration(entry.duration_minutes) + ")"));
    if (entry.description) {
      var desc = el("div", "desc");
      appendMarkdown(desc, entry.description);
      tooltip.appendChild(desc);
    }
    var reqs = el("div", "desc");
    reqs.appendChild(el("div", "md-h3", "Requirements"));
    appendMarkdown(reqs, entry.requirements || "None");
    tooltip.appendChild(reqs);
    tooltip.appendChild(el("div", "sep"));
    if (entry.viewer_signup) {
      tooltip.appendChild(el("div", "row mine",
        viewerSignupText(entry.viewer_signup, entry.status === "over")));
    }
    tooltip.appendChild(el("div", "row",
      "Leader: " + entry.leader_name));
    if (entry.projected) {
      tooltip.appendChild(el("div", "row",
        "Projected \\u2014 signups open when posted."));
      return;
    }
    tooltip.appendChild(el("div", "row",
      "Participants: " + entry.active_count +
      (entry.capacity_total === null ? "" : "/" + entry.capacity_total)));
    // Only the seats the event's category has: a dungeon lists no healer and
    // PvP no boons. A role-less event sends none, and gets no row.
    if (entry.roles.length) {
      tooltip.appendChild(el("div", "row",
        entry.roles.map(function (role) {
          return role.label + " " + role.count;
        }).join(" \\u00b7 ")));
    }
    if (entry.waitlist_count > 0) {
      tooltip.appendChild(el("div", "row",
        "Waitlist: " + entry.waitlist_count));
    }
  }

  function showTooltip(chip) {
    var entry = entries[Number(chip.getAttribute("data-i"))];
    if (!entry) { return; }
    if (tooltipChip && tooltipChip !== chip) {
      tooltipChip.setAttribute("aria-expanded", "false");
    }
    tooltipChip = chip;
    chip.setAttribute("aria-expanded", "true");
    tooltipContent(entry);
    // Hovered details let the pointer through to the chips beneath them;
    // pinned ones take it, so a link in the description can be clicked.
    // Pinned, they also hold focus and links, so they are a dialog named for
    // the event rather than a tooltip, which assistive tech treats as inert.
    var pinned = chip === pinnedChip;
    tooltip.classList.toggle("pinned", pinned);
    tooltip.setAttribute("role", pinned ? "dialog" : "tooltip");
    if (pinned) {
      tooltip.setAttribute("aria-label", entry.title);
    } else {
      tooltip.removeAttribute("aria-label");
    }
    tooltip.style.display = "block";
    // The same box shows every event, so a long one scrolled down would
    // otherwise open the next one partway through.
    tooltip.scrollTop = 0;
    placeTooltip(chip);
  }
  function placeTooltip(chip) {
    var rect = chip.getBoundingClientRect();
    var box = tooltip.getBoundingClientRect();
    var left = Math.min(
      rect.left, window.innerWidth - box.width - 12);
    var top = rect.bottom + 6;
    if (top + box.height > window.innerHeight - 8) {
      top = Math.max(8, rect.top - box.height - 6);
    }
    tooltip.style.left = Math.max(8, left) + "px";
    tooltip.style.top = top + "px";
  }
  // The list is read by scrolling, so there the details keep to their event
  // and close once it leaves the screen, rather than hang over other days.
  function followListScroll() {
    if (state.view !== "list") { return; }
    if (tooltipChip) {
      var rect = tooltipChip.getBoundingClientRect();
      var frame = scroller.getBoundingClientRect();
      if (rect.bottom < frame.top || rect.top > frame.bottom) {
        unpinTooltip();
      } else {
        placeTooltip(tooltipChip);
      }
    }
    loadMoreWhenNear();
  }
  scroller.addEventListener("scroll", followListScroll, { passive: true });
  function hideTooltip() {
    tooltip.style.display = "none";
    tooltip.classList.remove("pinned");
    if (tooltipChip) {
      tooltipChip.setAttribute("aria-expanded", "false");
      tooltipChip = null;
    }
  }
  function pinTooltip(chip) {
    if (pinnedChip && pinnedChip !== chip) {
      pinnedChip.classList.remove("pinned");
    }
    pinnedChip = chip;
    pinnedChip.classList.add("pinned");
    showTooltip(chip);
  }
  function unpinTooltip() {
    if (pinnedChip) { pinnedChip.classList.remove("pinned"); }
    pinnedChip = null;
    hideTooltip();
  }

  grid.addEventListener("mouseover", function (event) {
    var chip = event.target.closest(".chip");
    if (chip && !chip.contains(event.relatedTarget) && !pinnedChip) {
      showTooltip(chip);
    }
  });
  grid.addEventListener("mouseout", function (event) {
    var chip = event.target.closest(".chip");
    if (chip && !chip.contains(event.relatedTarget) && !pinnedChip) {
      hideTooltip();
    }
  });
  grid.addEventListener("focusin", function (event) {
    var chip = event.target.closest(".chip");
    if (chip && !pinnedChip) { showTooltip(chip); }
  });
  grid.addEventListener("focusout", function (event) {
    if (event.target.closest(".chip") && !pinnedChip) { hideTooltip(); }
  });
  grid.addEventListener("click", function (event) {
    var chip = event.target.closest(".chip");
    if (!chip) { return; }
    event.stopPropagation();
    if (pinnedChip === chip) {
      unpinTooltip();
    } else {
      pinTooltip(chip);
    }
  });
  grid.addEventListener("keydown", function (event) {
    var chip = event.target.closest(".chip");
    if (chip && (event.key === "Enter" || event.key === " ")) {
      event.preventDefault();
      chip.click();
    }
    if (!chip || chip !== pinnedChip) { return; }
    var stops = tooltipStops();
    if (event.key === "Escape") {
      unpinTooltip();
    } else if (event.key === "Tab" && !event.shiftKey && stops.length) {
      event.preventDefault();
      stops[0].focus();
    }
  });

  // The details sit after the whole grid in the document, so Tab would only
  // reach a pinned event's links after every later event. Tab from the
  // pinned event steps into them instead, stepping past either end of them
  // lands beside the event again, and Escape closes them back onto it. When
  // a long description runs past the box, the box itself is the first stop,
  // so the arrow keys can scroll it even where it holds no link.
  function tooltipStops() {
    if (!pinnedChip) { return []; }
    var stops = Array.prototype.slice.call(
      tooltip.querySelectorAll("a[href]"));
    if (tooltip.scrollHeight > tooltip.clientHeight) {
      stops.unshift(tooltip);
    }
    return stops;
  }
  function focusStopAfter(node) {
    var stops = Array.prototype.filter.call(
      grid.querySelectorAll("button, [tabindex]"),
      function (stop) {
        return stop.tabIndex >= 0 && stop.getClientRects().length > 0;
      });
    return stops[stops.indexOf(node) + 1] || null;
  }
  tooltip.addEventListener("keydown", function (event) {
    var chip = pinnedChip;
    if (!chip) { return; }
    if (event.key === "Escape") {
      event.preventDefault();
      // Focus first: on an event still pinned, the grid's focusin leaves the
      // details alone, where after unpinning it would show them again.
      chip.focus();
      unpinTooltip();
      return;
    }
    if (event.key !== "Tab") { return; }
    var stops = tooltipStops();
    var at = stops.indexOf(document.activeElement);
    if (event.shiftKey) {
      // Backwards is steered at every stop: the box's tabindex of -1 keeps
      // it out of the browser's own order, which would skip from the first
      // link past it to the end of the grid.
      event.preventDefault();
      (at > 0 ? stops[at - 1] : chip).focus();
    } else if (at === stops.length - 1) {
      var next = focusStopAfter(chip);
      if (next) {
        event.preventDefault();
        next.focus();
      }
    }
  });
  // A click inside the pinned details, on a link or the box it scrolls, is
  // not the click elsewhere that closes them. A link opened with Enter would
  // otherwise leave focus on a hidden element.
  tooltip.addEventListener("click", function (event) {
    event.stopPropagation();
  });
  document.addEventListener("click", function () {
    if (pinnedChip) { unpinTooltip(); }
  });

  // A horizontal swipe steps to the previous or next set of events. The
  // gesture is only claimed when it is clearly horizontal, so vertical
  // scrolling of the day and 3-day time grids is left untouched.
  var swipeStartX = 0;
  var swipeStartY = 0;
  var swipeStartTime = 0;
  var swipeTracking = false;
  scroller.addEventListener("touchstart", function (event) {
    if (event.touches.length !== 1) { swipeTracking = false; return; }
    var touch = event.touches[0];
    swipeStartX = touch.clientX;
    swipeStartY = touch.clientY;
    swipeStartTime = Date.now();
    swipeTracking = true;
  }, { passive: true });
  scroller.addEventListener("touchend", function (event) {
    if (!swipeTracking) { return; }
    swipeTracking = false;
    // The list has no neighbouring period to turn to, and a slanted scroll
    // must not throw away how far down it the reader is.
    if (state.view === "list") { return; }
    var touch = event.changedTouches[0];
    var dx = touch.clientX - swipeStartX;
    var dy = touch.clientY - swipeStartY;
    if (Date.now() - swipeStartTime > 700) { return; }
    if (Math.abs(dx) < 60) { return; }
    if (Math.abs(dx) < Math.abs(dy) * 1.5) { return; }
    hideTooltip();
    step(dx < 0 ? 1 : -1);
  }, { passive: true });

  function refresh() {
    writeHash();
    var range = rangeFor();
    var listing = state.view === "list";
    loadSerial += 1;
    var serial = loadSerial;
    list.next = null;
    list.loading = false;
    list.failed = false;
    list.reachedLimit = false;
    statusLine.textContent = "Loading\\u2026";
    fetchJson(listing ? listUrl() : "/api/events?start=" +
      Math.floor(range.start.getTime() / 1000) + "&end=" +
      Math.floor(range.end.getTime() / 1000) + filterQuery())
      .then(function (payload) {
        if (serial !== loadSerial) { return; }
        entries = payload.entries || [];
        knownGroups = payload.groups || [];
        syncFilterControls();
        if (listing) { takeListPage(payload); }
        render();
      })
      .catch(function () {
        if (serial === loadSerial &&
            statusLine.textContent === "Loading\\u2026") {
          statusLine.textContent = "Could not load events.";
        }
      });
  }

  // The list only runs forward, so it opens on today when the period on
  // screen holds today - a month's first day would put weeks of finished
  // events ahead of the next one - and at the start of that period otherwise.
  function openList() {
    if (state.view === "list") { return; }
    var today = startOfDay(new Date());
    var start = state.view === "month"
      ? new Date(state.anchor.getFullYear(), state.anchor.getMonth(), 1)
      : rangeFor().start;
    var end = state.view === "month"
      ? new Date(state.anchor.getFullYear(), state.anchor.getMonth() + 1, 1)
      : rangeFor().end;
    state.anchor = today >= start && today < end ? today : start;
    state.view = "list";
  }

  document.querySelectorAll("[data-view]").forEach(function (button) {
    button.addEventListener("click", function () {
      var view = button.getAttribute("data-view");
      if (view === "list") { openList(); } else { state.view = view; }
      syncViewButtons();
      refresh();
    });
  });
  function syncViewButtons() {
    document.querySelectorAll("[data-view]").forEach(function (button) {
      var active = button.getAttribute("data-view") === state.view;
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", active ? "true" : "false");
    });
    var weekButton = document.getElementById("week-view");
    if (weekButton) {
      weekButton.textContent = isMobile() ? "3 Day" : "Week";
    }
  }
  document.getElementById("prev").addEventListener("click", function () {
    step(-1);
  });
  document.getElementById("next").addEventListener("click", function () {
    step(1);
  });
  document.getElementById("today").addEventListener("click", function () {
    state.anchor = startOfDay(new Date());
    refresh();
  });
  filterToggle.addEventListener("click", function () {
    if (filterPanel.hidden) { openFilters(); } else { closeFilters(); }
  });
  filterClear.addEventListener("click", function () {
    state.groups = [];
    state.mine = false;
    // The button hides itself, so focus moves to the one that stays.
    filterToggle.focus();
    applyFilters();
  });
  filterMine.addEventListener("change", function () {
    state.mine = filterMine.checked;
    applyFilters();
  });
  filterGroups.addEventListener("change", function (event) {
    var id = event.target.value;
    state.groups = state.groups.filter(function (group) {
      return group !== id;
    });
    if (event.target.checked) { state.groups.push(id); }
    applyFilters();
  });
  filterSearch.addEventListener("input", searchGroups);
  filterBox.addEventListener("keydown", function (event) {
    if (event.key !== "Escape" || filterPanel.hidden) { return; }
    event.preventDefault();
    closeFilters();
    filterToggle.focus();
  });
  // A press or a tab stop anywhere else closes the panel. The press is caught
  // on its way down because a click on an event never reaches the document.
  document.addEventListener("pointerdown", function (event) {
    if (!filterBox.contains(event.target)) { closeFilters(); }
  }, true);
  filterBox.addEventListener("focusout", function (event) {
    if (event.relatedTarget && !filterBox.contains(event.relatedTarget)) {
      closeFilters();
    }
  });
  window.addEventListener("hashchange", function () {
    readHash();
    syncFilterControls();
    syncViewButtons();
    refresh();
  });
  // Crossing the breakpoint changes the week span, the month layout and the
  // view labels, so re-sync and reload whenever it flips.
  mobileQuery.addEventListener("change", function () {
    syncViewButtons();
    // The list is laid out the same at any width, so turning a phone keeps
    // the reader's place in it.
    if (state.view === "list") {
      renderPeriodLabel(rangeFor());
      return;
    }
    refresh();
  });
  window.addEventListener("resize", scheduleMonthCollapse);
  window.addEventListener("resize", loadMoreWhenNear);

  showWhoami();
  readHash();
  syncFilterControls();
  syncViewButtons();
  refresh();
})();
</script>
</body>
</html>
"""
)
