import re

from gw2bot.web.pages import (
    CALENDAR_PAGE,
    EVENTS_OFFICER_ONLY_PAGE,
    EVENTS_PAGE,
    FOOD_PAGE,
    GOLD_OFFICER_ONLY_PAGE,
    GOLD_PAGE,
    LOGIN_FAILED_PAGE,
    MEMBERS_ONLY_PAGE,
    OFFICER_ONLY_PAGE,
    ROSTER_OFFICER_ONLY_PAGE,
    ROSTER_PAGE,
    SERVICE_UNAVAILABLE_PAGE,
    SIGN_IN_PAGE,
    SIGNED_OUT_PAGE,
    sign_in_page,
)
from gw2bot.web.pages.shared import (
    CHART_HOVER_JS,
    CHART_MODE_JS,
    CHART_PAGE_STYLE,
    COIN_JS,
    DASHBOARD_JS,
    HISTORY_JS,
    HISTORY_STYLE,
    LEGEND_STYLE,
    PAGE_JS,
    SHARED_STYLE,
    SIGNOUT_CONTROLS,
    UTILITY_STYLE,
    compact_script,
    compact_style,
)
from gw2bot.settings.definitions import MAX_EVENT_PING_ROLES
from gw2bot.web.server import MAX_CUSTOM_WINDOW_SECONDS
from gw2bot.web.pages.profit import (
    PAGE_SIZE_DEFAULT,
    PAGE_SIZE_LIMIT,
    PROFIT_PAGE,
    _pagination_nav,
)

# The dashboards that draw a history over a picked window, and so share the
# range picker.
RANGE_DASHBOARDS = (FOOD_PAGE, ROSTER_PAGE, GOLD_PAGE, EVENTS_PAGE)

# Every document the site serves.
ALL_PAGES = (
    CALENDAR_PAGE,
    PROFIT_PAGE,
    *RANGE_DASHBOARDS,
    SIGN_IN_PAGE,
    SIGNED_OUT_PAGE,
    MEMBERS_ONLY_PAGE,
    LOGIN_FAILED_PAGE,
    SERVICE_UNAVAILABLE_PAGE,
    OFFICER_ONLY_PAGE,
    ROSTER_OFFICER_ONLY_PAGE,
    GOLD_OFFICER_ONLY_PAGE,
    EVENTS_OFFICER_ONLY_PAGE,
)


def _call_arguments(source: str, name: str) -> list[list[str]]:
    """Return the argument list of every ``name(...)`` call in ``source``.

    Arguments are split on top-level commas with runs of whitespace collapsed,
    so a call spread over several lines reads the same as an inline one.
    """
    calls: list[list[str]] = []
    for match in re.finditer(r"\b" + re.escape(name) + r"\(", source):
        if source[:match.start()].rstrip().endswith("function"):
            continue  # the declaration's parameter list, not a call
        depth = 1
        index = match.end()
        while depth and index < len(source):
            if source[index] == "(":
                depth += 1
            elif source[index] == ")":
                depth -= 1
            index += 1
        assert not depth, "unbalanced call to %s" % name
        inner = source[match.end():index - 1]
        args: list[str] = []
        depth = 0
        current = ""
        for char in inner:
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            if char == "," and not depth:
                args.append(current)
                current = ""
            else:
                current += char
        args.append(current)
        calls.append([" ".join(arg.split()) for arg in args])
    return calls


class TestCalendarMarkdown:
    def test_renders_discord_subtext_lines(self) -> None:
        assert 'var subtext = /^-#\\s+(.*)$/.exec(line);' in CALENDAR_PAGE
        assert 'el("div", "md-subtext")' in CALENDAR_PAGE
        assert "#tooltip .desc .md-subtext" in CALENDAR_PAGE

    def test_renders_discord_links_as_anchors_opening_a_new_tab(self) -> None:
        # A masked [text](address), then an address in angle brackets or bare.
        assert "address: 2\n" in CALENDAR_PAGE
        assert CALENDAR_PAGE.count("address: 1,") == 2
        assert 'node = el("a", "md-link");' in CALENDAR_PAGE
        assert "node.href = matched.href;" in CALENDAR_PAGE
        assert 'node.target = "_blank";' in CALENDAR_PAGE
        assert 'node.rel = "noopener noreferrer";' in CALENDAR_PAGE

    def test_only_web_addresses_become_links(self) -> None:
        # The scheme is read without regard to case, as the browser reads it.
        rules = re.findall(r"re: (/\^[^\n]*/i),\s*address:", CALENDAR_PAGE)
        assert len(rules) == 3
        assert all("(https?:\\/\\/" in rule for rule in rules)
        # The browser's own parse has the last word on the scheme, and a
        # rule whose address it refuses leaves the text as typed.
        assert (
            'if (parsed.protocol !== "http:" && parsed.protocol !== "https:")'
            in CALENDAR_PAGE
        )
        assert (
            "var href = m && rule.address ? linkAddress(m[rule.address]) : null;"
            in CALENDAR_PAGE
        )
        assert "if (m && (!rule.address || href)) {" in CALENDAR_PAGE

    def test_link_text_never_nests_a_second_link(self) -> None:
        assert "if (rule.address && inLink) { continue; }" in CALENDAR_PAGE
        assert (
            "appendInline(node, matched.groups[1], inLink || !!matched.href);"
            in CALENDAR_PAGE
        )

    def test_event_text_never_becomes_markup(self) -> None:
        assert "innerHTML" not in CALENDAR_PAGE

    def test_a_bare_address_keeps_its_balanced_parentheses(self) -> None:
        # A wiki page's "_(mathematics)" stays in the address, while an
        # unmatched ")" or a closing full stop stays text.
        assert (
            r"""re: /^(https?:\/\/(?:[^\s<()]|\([^\s<()]*\))*"""
            r"""(?:[^\s<().,:;"'\]]|\([^\s<()]*\)))/i,"""
            in CALENDAR_PAGE
        )

    def test_a_long_address_wraps_inside_the_details(self) -> None:
        assert "#tooltip .desc .md-link { overflow-wrap: anywhere; }" in (
            CALENDAR_PAGE
        )


class TestCalendarTooltip:
    def test_long_details_scroll_inside_the_viewport(self) -> None:
        tooltip = re.search(r"#tooltip \{(.*?)\n\}", CALENDAR_PAGE, re.S)
        assert tooltip is not None
        assert "max-height: calc(100vh - 16px);" in tooltip.group(1)
        assert "overflow-y: auto;" in tooltip.group(1)
        # Every event opens at the top, whatever the last one was scrolled to.
        # A hidden box has no scroll position to reset, so it is shown first.
        shown = CALENDAR_PAGE.index('tooltip.style.display = "block";')
        assert CALENDAR_PAGE.index("tooltip.scrollTop = 0;") > shown

    def test_the_keyboard_reaches_a_pinned_events_links(self) -> None:
        # Tab from the pinned event steps into its links rather than past
        # every later event, and back out beside it at either end.
        assert '} else if (event.key === "Tab" && !event.shiftKey && ' in (
            CALENDAR_PAGE
        )
        assert "stops[0].focus();" in CALENDAR_PAGE
        # Backwards is steered at every stop, since the box's tabindex of -1
        # keeps it out of the browser's own order.
        assert "(at > 0 ? stops[at - 1] : chip).focus();" in CALENDAR_PAGE
        assert "} else if (at === stops.length - 1) {" in CALENDAR_PAGE
        assert "var next = focusStopAfter(chip);" in CALENDAR_PAGE
        # A long description that runs past the box makes the box itself
        # the first stop, so the arrow keys can scroll it without a link.
        assert '<div id="tooltip" role="tooltip" tabindex="-1"></div>' in (
            CALENDAR_PAGE
        )
        assert (
            "if (tooltip.scrollHeight > tooltip.clientHeight) {\n"
            "      stops.unshift(tooltip);" in CALENDAR_PAGE
        )
        # Escape closes the details from the event or from inside them.
        assert CALENDAR_PAGE.count('event.key === "Escape"') == 2
        # Focus returns while the event is still pinned, so the grid's
        # focusin does not show the details again straight after.
        assert "chip.focus();\n      unpinTooltip();\n      return;" in (
            CALENDAR_PAGE
        )

    def test_only_pinned_details_take_the_pointer(self) -> None:
        # Hovered details let clicks through to the chips beneath them;
        # pinned ones must take them, or their links could not be followed.
        tooltip = re.search(r"#tooltip \{(.*?)\}", CALENDAR_PAGE, re.S)
        assert tooltip is not None
        assert "pointer-events: none;" in tooltip.group(1)
        assert "#tooltip.pinned { pointer-events: auto; }" in CALENDAR_PAGE
        assert "var pinned = chip === pinnedChip;" in CALENDAR_PAGE
        assert 'tooltip.classList.toggle("pinned", pinned);' in CALENDAR_PAGE
        assert 'tooltip.classList.remove("pinned");' in CALENDAR_PAGE

    def test_pinned_details_are_a_dialog_named_for_the_event(self) -> None:
        # Pinned details hold focus and links, which a tooltip must not.
        assert (
            'tooltip.setAttribute("role", pinned ? "dialog" : "tooltip");'
            in CALENDAR_PAGE
        )
        assert 'tooltip.setAttribute("aria-label", entry.title);' in (
            CALENDAR_PAGE
        )
        assert 'tooltip.removeAttribute("aria-label");' in CALENDAR_PAGE
        assert 'chip.setAttribute("aria-haspopup", "dialog");' in CALENDAR_PAGE

    def test_a_click_inside_pinned_details_leaves_them_open(self) -> None:
        # Enter on a link clicks it, and the click must not reach the
        # document's close-on-click and hide the focused link.
        assert (
            'tooltip.addEventListener("click", function (event) {\n'
            "    event.stopPropagation();" in CALENDAR_PAGE
        )

    def test_lists_the_seat_kinds_the_server_sends(self) -> None:
        # Which seats an event has is the category's to say, so the tooltip
        # draws the list it is given rather than naming seats of its own.
        assert "entry.roles.map(" in CALENDAR_PAGE
        for field in ("healers", "quickness", "alacrity", "has_roles"):
            assert f"entry.{field}" not in CALENDAR_PAGE

    def test_says_where_the_reader_sits(self) -> None:
        assert 'el("div", "row mine",' in CALENDAR_PAGE
        assert "viewerSignupText(entry.viewer_signup," in CALENDAR_PAGE
        assert '"You\'re on the waitlist."' in CALENDAR_PAGE
        assert '"You\'ll be signed up automatically" + asRole' in CALENDAR_PAGE


class TestCalendarSignedUpChips:
    def test_outlines_the_readers_runs_but_keeps_the_status_stripe(
        self,
    ) -> None:
        rule = re.search(r"\.chip\.mine \{(.*?)\}", CALENDAR_PAGE, re.S)
        assert rule is not None
        # border-color would repaint the left stripe the status draws, so
        # only the other three sides take the accent.
        assert rule.group(1).split() == [
            "border-top-color:",
            "var(--accent-on-dark);",
            "border-right-color:",
            "var(--accent-on-dark);",
            "border-bottom-color:",
            "var(--accent-on-dark);",
        ]

    def test_a_projection_keeps_its_dashes_in_the_accent(self) -> None:
        # The outline sets only colors, so a projection the reader's
        # automatic sign-up will seat them on stays dashed - now in purple.
        assert (
            ".chip.projected { border-style: dashed; "
            "border-left-style: solid; }" in CALENDAR_PAGE
        )
        rule = re.search(r"\.chip\.mine \{(.*?)\}", CALENDAR_PAGE, re.S)
        assert rule is not None
        assert "style" not in rule.group(1)

    def test_marks_the_chip_without_relying_on_color(self) -> None:
        assert 'chip.classList.add("mine");' in CALENDAR_PAGE
        assert 'el("span", "mine-mark", "\\u2713")' in CALENDAR_PAGE
        assert _call_arguments(CALENDAR_PAGE, "mark.setAttribute") == [
            ['"role"', '"img"'],
            [
                '"aria-label"',
                'entry.viewer_signup.automatic ? "Automatic sign-up" : '
                '"Signed up"',
            ],
        ]

    def test_mobile_day_label_names_the_readers_runs(self) -> None:
        # Mobile month chips are hidden from assistive tech, so the date
        # button's label is the only place the mark can be read.
        assert '" (automatic sign-up)"' in CALENDAR_PAGE
        assert '" (signed up)"' in CALENDAR_PAGE

    def test_mobile_month_chips_keep_their_room_for_the_title(self) -> None:
        mobile = CALENDAR_PAGE.split("@media (max-width: 640px)", 1)[1]
        assert "#grid.month .chip .mine-mark { display: none; }" in mobile


class TestProfitPage:
    def test_contains_all_profit_reports_and_unclaimed_delivery(self) -> None:
        assert "Summary" in PROFIT_PAGE
        assert "Realized Profit by Item" in PROFIT_PAGE
        assert "Realized Profit by Day" in PROFIT_PAGE
        assert "Unrealized Profit" in PROFIT_PAGE
        assert "Open Orders" in PROFIT_PAGE
        assert "Unclaimed Trading Post" in PROFIT_PAGE
        assert "Unclaimed Trading Post Gold" not in PROFIT_PAGE
        assert 'id="unclaimed-coins"' in PROFIT_PAGE
        assert 'id="delivery-key-help" hidden' in PROFIT_PAGE
        assert "coin(delivery.coins)" in PROFIT_PAGE
        assert "delivery.coins === null" in PROFIT_PAGE
        assert 'coins.textContent = "Unavailable";' in PROFIT_PAGE
        assert "help.hidden = false;" in PROFIT_PAGE
        assert 'fetchSection("delivery", "/api/profit/delivery"' in PROFIT_PAGE
        assert 'fetchSection("report", reportUrl(forced), renderReport)' in (
            PROFIT_PAGE
        )

    def test_delivery_lists_each_waiting_item_instead_of_one_count(
        self,
    ) -> None:
        assert "Items available to collect" in PROFIT_PAGE
        assert 'id="delivery-table" data-sort-table="delivery"' in PROFIT_PAGE
        assert 'id="delivery-body"' in PROFIT_PAGE
        assert 'id="delivery-foot"' in PROFIT_PAGE
        assert "var items = delivery.items;" in PROFIT_PAGE
        assert "quantity += item.quantity;" in PROFIT_PAGE
        assert '"No items are waiting for pickup."' in PROFIT_PAGE
        # The old single-count row is gone rather than kept alongside it.
        assert 'id="unclaimed-items"' not in PROFIT_PAGE

    def test_unrealized_profit_shows_your_price_against_the_market(
        self,
    ) -> None:
        assert '>Your Price</button>' in PROFIT_PAGE
        assert 'data-sort-key="listing-price"' in PROFIT_PAGE
        assert 'data-sort-key="lowest-sell"' in PROFIT_PAGE
        assert 'cell(row, coin(item.unit_price), "", item.unit_price);' in (
            PROFIT_PAGE
        )
        # An unpriced item shows a dash rather than a missing cell, the way
        # an open order without a market price does.
        assert "optionalCoinCell(row, item.sell_price);" in PROFIT_PAGE
        # The footer spans the two added columns.
        assert 'emptyRow(body, 8, "No currently listed' in PROFIT_PAGE

    def test_delivery_shows_both_market_sides_with_a_projection(
        self,
    ) -> None:
        assert 'id="delivery-table" data-sort-table="delivery"' in PROFIT_PAGE
        for heading in (
            ">Your Price<",
            ">Cost<",
            ">Highest Buy<",
            ">Lowest Sell<",
            ">Projected Sale<",
            ">Projected Profit<",
            ">Projected ROI<",
        ):
            assert heading in PROFIT_PAGE
        assert "optionalCoinCell(row, item.unit_price);" in PROFIT_PAGE
        assert "optionalCoinCell(row, item.buy_price);" in PROFIT_PAGE
        assert "optionalCoinCell(row, item.projected_sale);" in PROFIT_PAGE
        assert "optionalProfitCell(row, item.projected_profit);" in PROFIT_PAGE
        # The footer and the empty row span every added column.
        assert 'emptyRow(body, 9, "No items are waiting' in PROFIT_PAGE

    def test_delivery_totals_cover_the_fully_costed_rows_only(self) -> None:
        assert 'id="delivery-unpriced" hidden' in PROFIT_PAGE
        assert (
            "if (item.projected_profit === null || item.cost === null) {"
            in PROFIT_PAGE
        )
        assert 'document.getElementById("delivery-unpriced").hidden' not in (
            PROFIT_PAGE
        )
        assert "unpriced.hidden = partial === 0;" in PROFIT_PAGE
        # A dashed cost says why, rather than leaving the reader guessing.
        assert "costCell.title = \"Your purchases cover only \"" in PROFIT_PAGE

    def test_market_columns_are_named_the_short_way(self) -> None:
        # One name per side across every table that quotes the market.
        assert "Highest Buy Order" not in PROFIT_PAGE
        assert "Lowest Sell Listing" not in PROFIT_PAGE
        assert PROFIT_PAGE.count(">Highest Buy<") == 2
        assert PROFIT_PAGE.count(">Lowest Sell<") == 3

    def test_open_orders_shows_both_market_sides_with_profit_and_roi(
        self,
    ) -> None:
        assert 'id="orders-table" data-sort-table="orders"' in PROFIT_PAGE
        assert ">Your Price<" in PROFIT_PAGE
        assert ">Highest Buy<" in PROFIT_PAGE
        assert ">Lowest Sell<" in PROFIT_PAGE
        assert ">Profit / Unit<" in PROFIT_PAGE
        assert ">ROI<" in PROFIT_PAGE
        assert "optionalCoinCell(row, order.buy_price);" in PROFIT_PAGE
        assert "optionalCoinCell(row, order.sell_price);" in PROFIT_PAGE
        assert "optionalProfitCell(row, order.profit);" in PROFIT_PAGE
        assert "percentCell(row, order.roi_percent);" in PROFIT_PAGE
        assert 'id="orders-key-help" hidden' in PROFIT_PAGE
        assert "help.hidden = ordersAvailable;" in PROFIT_PAGE

    def test_open_order_totals_cover_the_priced_rows_only(self) -> None:
        assert 'id="orders-unpriced" hidden' in PROFIT_PAGE
        assert "if (order.total_profit === null) {" in PROFIT_PAGE
        assert "unpriced += 1;" in PROFIT_PAGE
        assert 'document.getElementById("orders-unpriced").hidden' in (
            PROFIT_PAGE
        )
        assert "percent(cost ? profit / cost * 100 : null)" in PROFIT_PAGE

    def test_open_orders_hiding_is_saved_and_restorable(self) -> None:
        assert 'path: "/api/profit/exclusions",' in PROFIT_PAGE
        assert 'method: "POST",' in PROFIT_PAGE
        assert (
            "JSON.stringify({ item_id: item.item_id, excluded: excluded })"
            in PROFIT_PAGE
        )
        assert "function renderHidden(group)" in PROFIT_PAGE
        assert "function restoreButton(name, restore)" in PROFIT_PAGE
        assert "return row.has_order && !row.excluded;" in PROFIT_PAGE
        # Open Orders is summed in the browser, so it redraws from the rows
        # already on screen rather than asking for them again.
        assert "function applyOrderExclusion(item, excluded)" in PROFIT_PAGE

    def test_realized_items_hiding_is_saved_and_redraws_the_report(
        self,
    ) -> None:
        assert 'path: "/api/profit/item-exclusions",' in PROFIT_PAGE
        assert 'subject: "your realized profit"' in PROFIT_PAGE
        assert "excludedItems = data.excluded_items;" in PROFIT_PAGE
        assert 'setExclusion("items", item, true, button)' in PROFIT_PAGE
        # The summary, the charts, the day table and Your Picks all move with
        # it, and every one of them is summed by the server.
        assert "function applyItemExclusion(item, excluded)" in PROFIT_PAGE
        assert "function reloadReport()" in PROFIT_PAGE
        # Quiet, so the cards keep their numbers instead of collapsing to
        # spinners and carrying the row the member just clicked off screen.
        assert (
            'fetchSection("report", reportUrl(false), renderReport, true)'
            in PROFIT_PAGE
        )
        # The two tables hide independently, each into its own stored set.
        assert 'if (group === "items") { return excludedItems.slice(); }' in (
            PROFIT_PAGE
        )

    def test_hidden_items_live_behind_each_section_menu(self) -> None:
        assert 'id="orders-menu" class="icon-button"' in PROFIT_PAGE
        assert 'id="items-menu" class="icon-button"' in PROFIT_PAGE
        assert 'aria-haspopup="dialog"' in PROFIT_PAGE
        # Three dots, drawn rather than typed so they line up at any size,
        # once for each of the three sections that can hide a row.
        assert PROFIT_PAGE.count('<circle cx="12" cy="5" r="2">') == 3
        assert PROFIT_PAGE.count('<circle cx="12" cy="12" r="2">') == 3
        assert PROFIT_PAGE.count('<circle cx="12" cy="19" r="2">') == 3
        for group in ("orders", "items"):
            assert f'<dialog id="{group}-hidden-dialog"' in PROFIT_PAGE
            assert (
                f'<h2 id="{group}-hidden-title">Hidden items</h2>'
                in PROFIT_PAGE
            )
        # The window is stamped twice, so it is styled by class rather than id.
        assert ".hidden-count { padding: 0 1rem 0.6rem; }" in PROFIT_PAGE
        assert "dialog.showModal();" in PROFIT_PAGE
        assert "function openHidden(group)" in PROFIT_PAGE
        assert 'document.getElementById(group + "-hidden-dialog").close();' in (
            PROFIT_PAGE
        )
        # The old always-on chip list is gone, not merely hidden.
        assert "Excluded items" not in PROFIT_PAGE
        assert 'id="orders-excluded-list"' not in PROFIT_PAGE

    def test_restoring_answers_at_once_in_both_hidden_windows(self) -> None:
        # One Restore button, one handler, one immediate redraw, whichever
        # window the member opened. The items list is corrected by the
        # reloaded report when it lands, so a failed reload cannot leave a
        # restored row sitting in the window.
        assert PROFIT_PAGE.count("setExclusion(group, item, false, button)") == 1
        assert 'restoreButton(item.name, function (button) {' in PROFIT_PAGE
        assert 'renderHidden("items");\n    // The tables and totals' in (
            PROFIT_PAGE
        )
        assert "excludedItems = data.excluded_items;" in PROFIT_PAGE
        assert "renderOrders();" in PROFIT_PAGE

    def test_realized_items_can_be_searched_and_filtered_by_category(
        self,
    ) -> None:
        assert 'id="items-search" type="search"' in PROFIT_PAGE
        assert '<select id="items-category">' in PROFIT_PAGE
        assert '<option value="">All categories</option>' in PROFIT_PAGE
        assert 'id="items-filter-clear"' in PROFIT_PAGE
        assert "function refreshItemCategories()" in PROFIT_PAGE
        assert "function filteredItems()" in PROFIT_PAGE
        assert "function applyItemsFilter()" in PROFIT_PAGE
        assert "initializeItemsFilter();" in PROFIT_PAGE
        # Both halves narrow the same table, so either alone is a filter.
        assert (
            'return itemsFilter.search !== "" || itemsFilter.category !== "";'
            in PROFIT_PAGE
        )
        assert (
            "item.name.toLowerCase().indexOf(itemsFilter.search) !== -1"
            in PROFIT_PAGE
        )
        assert (
            "if (itemsFilter.category && item.category !== "
            "itemsFilter.category) {" in PROFIT_PAGE
        )
        # The category comes from the server with the row rather than being
        # guessed from its name.
        assert "seen[item.category] = true;" in PROFIT_PAGE

    def test_a_filtered_item_table_pages_and_totals_the_rows_it_kept(
        self,
    ) -> None:
        # A ruled-out row is on no page, so it neither shows nor counts
        # towards how many pages the table has.
        assert 'return row.dataset.filtered !== "1";' in PROFIT_PAGE
        assert (
            'if (row.dataset.filtered === "1") { row.hidden = true; }'
            in PROFIT_PAGE
        )
        assert "pagers.items.page = 1;" in PROFIT_PAGE
        # The footer is the window's own total until a filter narrows it, and
        # is added up from the kept rows once one does.
        assert "function renderItemsTotal(kept)" in PROFIT_PAGE
        assert '"Filtered total", units, coin(cost)' in PROFIT_PAGE
        assert (
            "percent(summary.profit ? profit / summary.profit * 100 : null)"
            in PROFIT_PAGE
        )
        assert 'id="items-filter-empty" hidden' in PROFIT_PAGE

    def test_the_restore_button_is_a_word_rather_than_an_icon(self) -> None:
        # The icon styling leaves a button no line box, which closed the
        # Restore button to a sliver and spilled its text past the edges.
        assert 'button.className = "row-action text-action";' in PROFIT_PAGE
        assert ".text-action {" in PROFIT_PAGE
        assert "  line-height: 1.2;" in PROFIT_PAGE

    def test_the_hidden_items_window_fills_the_height_it_can(self) -> None:
        assert "  height: calc(100vh - 4rem);" in PROFIT_PAGE
        assert "  max-height: calc(100vh - 4rem);" in PROFIT_PAGE
        # The rows are what grows inside it.
        assert ".modal-scroll {\n  flex: 1;\n  min-height: 0;" in PROFIT_PAGE

    def test_matched_trades_are_listed_a_page_at_a_time(self) -> None:
        assert "<h2>Matched Trades</h2>" in PROFIT_PAGE
        assert 'id="trades-table" data-server-sort="trades"' in PROFIT_PAGE
        for heading in (
            "Bought", "Buy Price", "Sold", "Sell Price", "Held",
        ):
            assert f">{heading}</button>" in PROFIT_PAGE
        # The newest sale opens the list, the way the server orders it.
        assert (
            '<th aria-sort="descending"><button class="sort-button" '
            'type="button" data-sort-key="sold" '
            'data-sort-default="descending">Sold</button></th>'
        ) in PROFIT_PAGE
        # Its pages are cut on the server, so moving one asks for it rather
        # than uncovering rows already drawn.
        assert (
            'trades: { page: 1, size: 10, pages: 1, body: "trades-body", '
            "server: true }"
        ) in PROFIT_PAGE
        assert "if (pager.server) {\n      loadTrades(true);" in PROFIT_PAGE
        assert 'id="trades-pages-top"' in PROFIT_PAGE
        assert 'id="trades-pages-bottom"' in PROFIT_PAGE
        assert 'return "/api/profit/trades?" + query;' in PROFIT_PAGE
        # They are asked for between the instants the report on screen was
        # built between, not by naming its window for the clock to be read
        # again: 24h read a few seconds later is a different 24 hours.
        assert '"since=" + encodeURIComponent(String(tradesBounds.since)),' in (
            PROFIT_PAGE
        )
        assert "until: data.window.closed ? data.window.end : null" in (
            PROFIT_PAGE
        )
        assert "if (tradesBounds === null) {" in PROFIT_PAGE
        # A page overtaken by a later one is not drawn over it.
        assert "if (request !== tradesView.request) {" in PROFIT_PAGE

    def test_matched_trades_wait_for_the_report_they_read(self) -> None:
        # The trades read the matches the report's load brings up to date,
        # so they are asked for once it lands and not alongside it.
        assert "    loadTrades(tradesQuiet);\n  }" in PROFIT_PAGE
        assert 'markSection("trades", "loading");' in PROFIT_PAGE
        assert 'fetchSection("trades", "/api/profit/trades' not in PROFIT_PAGE
        # A report that never lands takes the trades down with it rather than
        # leaving them spinning.
        assert 'markSection("trades", "failed", missingKey' in PROFIT_PAGE
        # A redraw after hiding something keeps the rows on screen.
        assert "    tradesQuiet = true;\n    return fetchSection(" in (
            PROFIT_PAGE
        )

    def test_matched_trades_are_searched_on_the_server(self) -> None:
        assert 'id="trades-search" type="search"' in PROFIT_PAGE
        assert 'id="trades-filter-clear"' in PROFIT_PAGE
        assert "var TRADES_SEARCH_DELAY_MS = 250;" in PROFIT_PAGE
        assert '"search=" + encodeURIComponent(tradesView.search)' in (
            PROFIT_PAGE
        )
        assert 'searched ? "Filtered total" : "Total"' in PROFIT_PAGE

    def test_a_trade_is_hidden_by_the_pair_it_matched(self) -> None:
        assert 'fetch("/api/profit/trade-exclusions", {' in PROFIT_PAGE
        assert "sell_transaction_id: trade.sell_transaction_id," in PROFIT_PAGE
        assert "buy_transaction_id: trade.buy_transaction_id," in PROFIT_PAGE
        assert "setTradeExclusion(trade, true, button);" in PROFIT_PAGE
        assert "setTradeExclusion(trade, false, button);" in PROFIT_PAGE
        # Every figure on the page moves with it, so the report is redrawn.
        assert (
            "      renderHiddenTrades();\n"
            "      // A trade moves the summary"
        ) in PROFIT_PAGE
        assert 'id="trades-menu" class="icon-button"' in PROFIT_PAGE
        assert '<dialog id="trades-hidden-dialog"' in PROFIT_PAGE
        assert '<h2 id="trades-hidden-title">Hidden trades</h2>' in PROFIT_PAGE
        assert 'id="trades-hidden-search" type="search"' in PROFIT_PAGE
        assert '"You have not hidden any trades yet."' in PROFIT_PAGE
        assert ".wide-dialog { width: min(42rem, calc(100vw - 2rem)); }" in (
            PROFIT_PAGE
        )

    def test_trade_times_are_read_from_the_string_in_utc(self) -> None:
        # As with the dates elsewhere, a Date round trip would print them in
        # the viewer's zone; the note above the table says they are UTC.
        assert (
            'return shortDate(text.slice(0, 10), withYear) + " " '
            "+ text.slice(11, 16);"
        ) in PROFIT_PAGE
        assert "Times are UTC" in PROFIT_PAGE
        # A purchase can predate the window by years, so a date outside the
        # window's year says which year it is.
        assert "text.slice(0, 4) !== String(windowEndDate).slice(0, 4)" in (
            PROFIT_PAGE
        )

    def test_hidden_items_are_searchable_in_a_table(self) -> None:
        for group in ("orders", "items"):
            assert f'id="{group}-hidden-search" type="search"' in PROFIT_PAGE
            assert f'<table id="{group}-hidden-table"' in PROFIT_PAGE
            assert f'id="{group}-hidden-body"' in PROFIT_PAGE
        assert "item.name.toLowerCase().indexOf(search) !== -1" in PROFIT_PAGE
        assert '"No hidden items match that search."' in PROFIT_PAGE
        assert '"You have not hidden any items yet."' in PROFIT_PAGE
        assert '"input", function () { renderHidden(group); }' in PROFIT_PAGE

    def test_hiding_a_row_uses_an_icon_rather_than_a_word(self) -> None:
        # Open Orders, Realized Profit by Item and Matched Trades carry it.
        assert PROFIT_PAGE.count('<th class="actions">Hide</th>') == 3
        # The heading and the icon under it share an alignment.
        assert "th.actions, td.actions { text-align: center; }" in PROFIT_PAGE
        assert "<th>Exclude</th>" not in PROFIT_PAGE
        assert "function hideButton(name, hide)" in PROFIT_PAGE
        assert 'button.title = "Hide " + name;' in PROFIT_PAGE
        assert 'button.setAttribute("aria-label", "Hide " + name);' in (
            PROFIT_PAGE
        )
        # An eye with a line struck through it, so the row keeps its width.
        assert 'd: "M14.12 14.12a3 3 0 1 1-4.24-4.24"' in PROFIT_PAGE
        assert 'svgNode("line", {x1: 2, y1: 2, x2: 22, y2: 22})' in PROFIT_PAGE

    def test_report_window_follows_the_remembered_choice(self) -> None:
        # The header follows the window the server served rather than the
        # other way round, and the address bar carries it afterwards.
        assert (
            "adoptRange(data.range, data.window.start, data.window.end);"
        ) in PROFIT_PAGE
        assert (
            'history.replaceState(null, "", "/profit" + windowQuery());'
        ) in PROFIT_PAGE
        assert "function load(forced)" in PROFIT_PAGE
        # The first load names no window at all, which is what asks for the
        # remembered one.
        assert "  load(false);\n}());" in PROFIT_PAGE
        assert "function readInitialRange()" in PROFIT_PAGE

    def test_the_report_offers_the_same_windows_as_every_other_page(
        self,
    ) -> None:
        for key in ("24h", "7d", "30d", "custom"):
            assert f'data-range="{key}"' in PROFIT_PAGE
        assert 'id="custom-start"' in PROFIT_PAGE
        assert 'id="custom-end"' in PROFIT_PAGE
        assert 'id="custom-apply"' in PROFIT_PAGE
        # The realized tables group by UTC sale date, so the picker works in
        # UTC days rather than the reader's own.
        assert "return new Date(Date.UTC(year, month - 1, day));" in (
            PROFIT_PAGE
        )
        assert "date.getUTCFullYear() + \"-\" +" in PROFIT_PAGE
        # A picked pair is named by its dates; a preset by its length, and
        # the one preset measured in hours by those.
        assert 'if (data.range === "custom") {' in PROFIT_PAGE
        assert '} else if (data.range === "24h") {' in PROFIT_PAGE
        assert 'windowLabel = "Last 24 hours";' in PROFIT_PAGE
        # A length no button stands for stays a length - in the request, in
        # the address bar and in the browser's copy - so a reload keeps asking
        # for the last sixty days rather than for the dates they fell on.
        assert '"?days=" + encodeURIComponent(String(linkedDays))' in (
            PROFIT_PAGE
        )
        assert "function windowQuery()" in PROFIT_PAGE
        assert (
            'history.replaceState(null, "", "/profit" + windowQuery());'
        ) in PROFIT_PAGE
        assert "days: linkedDays," in PROFIT_PAGE
        # The length comes from the answer, so a window remembered as one is
        # kept as one even on a browser that has never seen it before.
        assert (
            "linkedDays = data.rolling_days === undefined "
            "? null : data.rolling_days;"
        ) in PROFIT_PAGE
        # Picking a window replaces the length a link gave the reader.
        assert "function refresh() {\n    linkedDays = null;" in PROFIT_PAGE
        # A length one of the buttons stands for is that button instead.
        assert 'var PRESET_DAYS = { "24h": 1, "7d": 7, "30d": 30 };' in (
            PROFIT_PAGE
        )

    def test_each_section_loads_on_its_own_with_a_spinner(self) -> None:
        assert PROFIT_PAGE.count('class="section-spinner"') == 9
        assert PROFIT_PAGE.count('data-source="report"') == 6
        assert PROFIT_PAGE.count('data-source="orders"') == 1
        assert PROFIT_PAGE.count('data-source="delivery"') == 1
        assert PROFIT_PAGE.count('data-source="trades"') == 1
        assert '<section class="card loading"' in PROFIT_PAGE
        assert "function markSection(source, state, message)" in PROFIT_PAGE
        assert (
            "function fetchSection(source, url, render, quiet, quietFailure)"
            in PROFIT_PAGE
        )
        assert 'if (!quiet) { markSection(source, "loading"); }' in PROFIT_PAGE
        # All three requests go out together rather than one after another.
        assert "Promise.all([" in PROFIT_PAGE
        assert 'fetchSection("orders", "/api/profit/orders"' in PROFIT_PAGE
        assert 'fetchSection("delivery", "/api/profit/delivery"' in PROFIT_PAGE
        assert "@keyframes profit-spin" in PROFIT_PAGE
        assert "prefers-reduced-motion" in PROFIT_PAGE

    def test_prices_follow_the_market_without_a_reload(self) -> None:
        assert "var PRICE_REFRESH_MS = 60000;" in PROFIT_PAGE
        assert "setInterval(refreshPrices, PRICE_REFRESH_MS);" in PROFIT_PAGE
        assert "function refreshPrices()" in PROFIT_PAGE
        # A hidden tab costs nothing, and coming back catches up at once.
        assert "if (missingKey || document.hidden) { return; }" in PROFIT_PAGE
        assert 'addEventListener("visibilitychange"' in PROFIT_PAGE
        # The beat rides the cache; only Reload asks for a live read.
        assert 'beat("/api/profit/orders", "orders"' in PROFIT_PAGE
        # Delivery carries live market columns now, so it rides the beat too.
        assert 'beat("/api/profit/delivery", "delivery"' in PROFIT_PAGE
        assert 'fetch(path).then' in PROFIT_PAGE

    def test_a_refused_beat_is_traced_with_its_section(self) -> None:
        # A non-2xx answer is a failure, not an empty one, and one helper
        # now serves two sections, so every trace has to say which.
        assert (
            'trace("prices-refresh-refused-" + section, response.status);'
            in PROFIT_PAGE
        )
        assert 'trace("prices-refreshed-" + section, rows);' in PROFIT_PAGE
        assert 'trace("prices-refresh-failed-" + section, 0);' in PROFIT_PAGE

    def test_load_asks_delivery_for_a_live_read_too(self) -> None:
        # Delivery quotes the market now, so Load has to bypass the price
        # cache there as well, or one section redraws with an older quote.
        assert (
            'fetchSection("delivery", "/api/profit/delivery"\n'
            '        + (refresh ? "?" + refresh : ""), renderDelivery)'
            in PROFIT_PAGE
        )
        assert 'var refresh = forced ? "refresh=1" : "";' in PROFIT_PAGE

    def test_only_the_reload_button_asks_for_a_live_read(self) -> None:
        # The address bar carries a window after every render, so naming one
        # must not be what decides a forced refresh.
        assert 'var refresh = forced ? "refresh=1" : "";' in PROFIT_PAGE
        assert "function load(forced)" in PROFIT_PAGE
        assert (
            'document.getElementById("reload").addEventListener'
            '("click", function () {\n    load(true);'
        ) in PROFIT_PAGE
        # Picking a window is not asking for a live read of the Trading Post.
        assert "    linkedDays = null;\n    load(false);" in PROFIT_PAGE
        assert "  load(false);\n}());" in PROFIT_PAGE
        assert "        load(false);\n        return;" in PROFIT_PAGE

    def test_unrealized_profit_is_not_described_as_windowed(self) -> None:
        assert "from all your stored history" in PROFIT_PAGE
        assert "Unmatched purchases from the selected window" not in (
            PROFIT_PAGE
        )

    def test_a_lost_window_is_restored_from_the_browser(self) -> None:
        assert 'STORED_RANGE_KEY = "gw2bot-profit-range"' in PROFIT_PAGE
        assert "function readStoredRange(keyGeneration)" in PROFIT_PAGE
        assert "function writeStoredRange(keyGeneration)" in PROFIT_PAGE
        # A pair of dates is put back as the pair it was, not as a window of
        # the same length.
        assert "function restoreStoredRange(saved)" in PROFIT_PAGE
        assert "function sameStoredRange(saved, data)" in PROFIT_PAGE
        # A window saved under a deleted key is not put back: deletekey is
        # documented to forget it.
        assert "saved.key !== keyGeneration" in PROFIT_PAGE
        assert "if (data.remembered_window) {" in PROFIT_PAGE
        # One repair per page load, so a storage write that silently fails
        # cannot put the page in a loop.
        assert "restoredWindow = true;" in PROFIT_PAGE
        assert "} else if (!restoredWindow) {" in PROFIT_PAGE
        # Reading and writing both survive a browser that refuses storage.
        assert PROFIT_PAGE.count("} catch (error) {") >= 2

    def test_the_window_reaches_past_the_gw2_history_limit(self) -> None:
        # The page and the API have to agree, so the bound is stamped in from
        # the store rather than written twice. The report reaches as far back
        # as the bot has collected, so its custom pair is not held to the
        # year the history dashboards cap at.
        assert "var MAX_CUSTOM_DAYS = 3650;" in PROFIT_PAGE
        assert "__MAX_DAYS__" not in PROFIT_PAGE
        assert "days <= MAX_CUSTOM_DAYS" in PROFIT_PAGE
        assert "historyStart = data.history_start_date;" in PROFIT_PAGE

    def test_dates_are_short_and_carry_a_year_only_across_years(self) -> None:
        assert "function shortDate(iso, withYear)" in PROFIT_PAGE
        assert "function spansYears(startIso, endIso)" in PROFIT_PAGE
        # One decision for the whole report, taken from the window.
        assert (
            "showYear = spansYears(data.window.start_date, "
            "data.window.end_date);"
        ) in PROFIT_PAGE
        # Every rendering site formats; sorting still uses the ISO value.
        assert 'cell(row, shortDate(day.date, showYear), "", day.date);' in (
            PROFIT_PAGE
        )
        assert 'tooltipNode("tip-date", shortDate(column.date, showYear))' in (
            PROFIT_PAGE
        )
        assert "shortDate(points[0].date, showYear)" in PROFIT_PAGE
        assert "shortDate(points[points.length - 1].date, showYear)" in (
            PROFIT_PAGE
        )
        assert "shortDate(entry.date, showYear)" in PROFIT_PAGE
        # The string is parsed directly: a Date round trip would print UTC
        # midnight in the viewer's zone, a day early west of Greenwich.
        assert 'String(iso).split("-")' in PROFIT_PAGE
        # "Held since" pairs with the window end, not with the window start.
        assert (
            "spansYears(historyStart, data.window.end_date)" in PROFIT_PAGE
        )

    def test_daily_profit_opens_with_the_most_recent_day_first(self) -> None:
        # The first page of a 90-day window should be this week, not the
        # start of the window, so the date column starts descending.
        assert (
            '<th aria-sort="descending"><button class="sort-button" '
            'type="button" data-sort-index="0" data-sort-kind="text" '
            'data-sort-key="date" data-sort-default="descending">Date</button>'
        ) in PROFIT_PAGE
        assert 'data-sort-key="date"' in PROFIT_PAGE
        assert (
            '<th aria-sort="ascending"><button class="sort-button" '
            'type="button" data-sort-index="0" data-sort-kind="text" '
            'data-sort-key="date"'
        ) not in PROFIT_PAGE

    def test_daily_profit_has_adjustable_pagination(self) -> None:
        assert 'id="days-page-size" type="number" min="1" max="90" value="10"' in PROFIT_PAGE
        assert 'id="days-pages-top"' in PROFIT_PAGE
        assert 'id="days-pages-bottom"' in PROFIT_PAGE
        assert "function paginate(key)" in PROFIT_PAGE
        assert 'days: { page: 1, size: 10, pages: 1, body: "days-body" }' in (
            PROFIT_PAGE
        )

    def test_realized_profit_by_item_is_paginated_like_the_day_table(
        self,
    ) -> None:
        # The two tables run on one paginator rather than a copy each, so the
        # item table is a row in `pagers` and a pair of bars in the markup.
        assert 'items: { page: 1, size: 10, pages: 1, body: "items-body" },' in (
            PROFIT_PAGE
        )
        assert 'id="items-pages-top"' in PROFIT_PAGE
        assert 'id="items-pages-bottom"' in PROFIT_PAGE
        assert (
            f'id="items-page-size" type="number" min="1"'
            f' max="{PAGE_SIZE_LIMIT}" value="{PAGE_SIZE_DEFAULT}"'
        ) in PROFIT_PAGE
        assert PROFIT_PAGE.count('class="page-size-input"') == 3
        # Totals are in the foot, which no page hides.
        assert 'tr[data-sort-row]"))' in PROFIT_PAGE

    def test_page_pickers_step_to_the_ends_and_take_a_typed_page(self) -> None:
        # Six bars - three tables, above and below - each with first,
        # previous, a typeable page box, next and last.
        for step in ("first", "previous", "next", "last"):
            assert PROFIT_PAGE.count(f'data-page-step="{step}"') == 6
        assert PROFIT_PAGE.count("&#171;") == 6
        assert PROFIT_PAGE.count("&#8249;") == 6
        assert PROFIT_PAGE.count("&#8250;") == 6
        assert PROFIT_PAGE.count("&#187;") == 6
        assert PROFIT_PAGE.count('class="page-input"') == 6
        assert ">Page number</label>" in PROFIT_PAGE
        assert "function commitTypedPage(input)" in PROFIT_PAGE
        assert "function goToPage(key, page)" in PROFIT_PAGE
        # Numbered page links are gone; the box replaces them.
        assert 'button.setAttribute("aria-current", "page")' not in PROFIT_PAGE

    def test_page_picker_refuses_a_page_outside_the_table(self) -> None:
        assert (
            "if (!Number.isInteger(typed) || typed < 1 "
            "|| typed > pager.pages) {"
        ) in PROFIT_PAGE
        assert 'trace(key + "-refuse-page", 0);' in PROFIT_PAGE
        assert 'trace(key + "-refuse-page-size", 0);' in PROFIT_PAGE
        # The ends stop being offered once the reader is already there.
        assert 'var backwards = button.dataset.pageStep === "first"' in (
            PROFIT_PAGE
        )
        assert "? pager.page <= 1" in PROFIT_PAGE
        assert ": pager.page >= pager.pages;" in PROFIT_PAGE

    def test_page_picker_leaves_a_box_being_typed_in_alone(self) -> None:
        assert "if (document.activeElement !== input) {" in PROFIT_PAGE
        # A nav is not a form, so Enter is wired rather than left to submit.
        assert 'if (event.key === "Enter") {' in PROFIT_PAGE

    def test_pagination_bars_are_written_once_for_both_tables(self) -> None:
        top = _pagination_nav("items", "top", "Item pages")
        bottom = _pagination_nav("items", "bottom", "Item pages and page size")
        assert 'aria-label="Item pages"' in top
        assert 'class="page-size"' not in top
        # Only the bottom bar carries the rows-per-page control.
        assert 'id="items-page-size"' in bottom
        assert 'id="items-page-top"' in top
        assert 'id="items-page-bottom"' in bottom
        # Four steps, the page box and its total carry the group; the bottom
        # bar's rows-per-page control is the seventh.
        assert top.count('data-page-group="items"') == 6
        assert bottom.count('data-page-group="items"') == 7

    def test_your_picks_ranks_by_column_sort_rather_than_a_toggle(
        self,
    ) -> None:
        # The ROI/Profit buttons are gone; the columns rank the picks now.
        assert 'id="picks-roi"' not in PROFIT_PAGE
        assert 'id="picks-profit"' not in PROFIT_PAGE
        assert "picksMetric" not in PROFIT_PAGE
        assert "pick-toggle" not in PROFIT_PAGE
        assert 'id="picks-table" data-sort-table="picks"' in PROFIT_PAGE
        for key in ("item", "buy-price", "sell-price", "pick-profit",
                    "pick-roi"):
            assert f'data-sort-key="{key}"' in PROFIT_PAGE
        # It opens on the ranking the ROI button used to hold.
        assert (
            '<th aria-sort="descending"><button class="sort-button" '
            'type="button" data-sort-index="4" data-sort-kind="number" '
            'data-sort-key="pick-roi" data-sort-default="descending">ROI'
            "</button>"
        ) in PROFIT_PAGE
        assert 'applySort("picks-table");' in PROFIT_PAGE

    def test_your_picks_keeps_the_top_rows_of_whatever_sort_is_chosen(
        self,
    ) -> None:
        # Every pick is rendered and sorted; only the rows the sort puts on
        # top are shown, so sorting by profit or ROI lists the highest of it.
        assert "var PICKS_LIMIT = 10;" in PROFIT_PAGE
        assert "function limitPicks()" in PROFIT_PAGE
        assert "row.hidden = index >= PICKS_LIMIT;" in PROFIT_PAGE
        assert ").slice(0, 10).forEach(" not in PROFIT_PAGE
        # Sorting reaches the trim and the pagers through one hook.
        assert "function afterSort(key)" in PROFIT_PAGE
        assert '} else if (key === "picks") {' in PROFIT_PAGE
        # Picks are sortable rows now, so ties fall back on render order.
        assert "var row = sortableRow(index);" in PROFIT_PAGE
        assert 'cell(row, coin(item.buy_price), "", item.buy_price);' in (
            PROFIT_PAGE
        )

    def test_dynamic_trading_post_values_never_become_markup(self) -> None:
        assert "innerHTML" not in PROFIT_PAGE
        assert "textContent" in PROFIT_PAGE

    def test_item_names_link_to_their_gw2bltc_page(self) -> None:
        assert 'link.className = "item-link";' in PROFIT_PAGE
        assert (
            'link.href = "https://www.gw2bltc.com/" + BLTC_LANGUAGE '
            '+ "/item/"\n      + encodeURIComponent(item.item_id);'
            in PROFIT_PAGE
        )
        # The name stays text rather than becoming part of the address:
        # GW2BLTC rewrites the id to carry it.
        assert "link.textContent = item.name;" in PROFIT_PAGE
        assert 'link.target = "_blank";' in PROFIT_PAGE
        assert 'link.rel = "noopener noreferrer";' in PROFIT_PAGE
        # Every table that names an item, and the hidden-item windows.
        assert PROFIT_PAGE.count('cell(row, itemLink(item), "name"') == 5
        assert 'cell(row, itemLink(order), "name", order.name);' in PROFIT_PAGE
        # The summary's best and worst items are the same link.
        assert "label.appendChild(itemLink(entry));" in PROFIT_PAGE

    def test_item_links_keep_the_name_unstyled(self) -> None:
        assert ".item-link { color: inherit; text-decoration: none; }" in (
            PROFIT_PAGE
        )
        assert (
            ".item-link:hover { color: inherit; text-decoration: none; }"
            in PROFIT_PAGE
        )
        assert ".item-link:focus-visible {" in PROFIT_PAGE
        assert "outline: 2px solid var(--accent-on-dark);" in PROFIT_PAGE

    def test_item_links_follow_the_browsers_language(self) -> None:
        assert 'var BLTC_LANGUAGES = ["en", "de", "es", "fr"];' in PROFIT_PAGE
        assert "navigator.languages && navigator.languages.length" in (
            PROFIT_PAGE
        )
        assert "[navigator.language]" in PROFIT_PAGE
        # A region drops off: "en-GB" and "en" name the same pages.
        assert (
            'String(asked[index] || "").toLowerCase().split("-")[0]'
            in PROFIT_PAGE
        )
        assert "if (BLTC_LANGUAGES.indexOf(tag) !== -1) { return tag; }" in (
            PROFIT_PAGE
        )
        # A language GW2BLTC does not publish is sent to English.
        assert 'return "en";' in PROFIT_PAGE
        assert "var BLTC_LANGUAGE = bltcLanguage();" in PROFIT_PAGE

    def test_a_cell_takes_a_node_as_well_as_a_value(self) -> None:
        assert "if (value instanceof Node) {" in PROFIT_PAGE
        assert "node.appendChild(value);" in PROFIT_PAGE
        assert "node.textContent = String(value);" in PROFIT_PAGE

    def test_missing_key_points_to_the_prefixed_command(self) -> None:
        assert "/profit setkey" in PROFIT_PAGE

    def test_expired_session_login_preserves_the_profit_window(self) -> None:
        assert 'location.href = "/login?next=" + encodeURIComponent(' in (
            PROFIT_PAGE
        )
        assert "location.pathname + location.search" in PROFIT_PAGE

    def test_detail_tables_have_accessible_sort_buttons(self) -> None:
        assert PROFIT_PAGE.count('data-sort-table="') == 6
        # Matched Trades is sorted on the server, so its eleven buttons sit
        # outside the tables the page sorts itself.
        assert PROFIT_PAGE.count('data-server-sort="') == 1
        assert PROFIT_PAGE.count('class="sort-button"') == 56
        assert 'id="items-table" data-sort-table="items"' in PROFIT_PAGE
        assert 'id="days-table" data-sort-table="days"' in PROFIT_PAGE
        assert (
            'id="unrealized-table" data-sort-table="unrealized"'
            in PROFIT_PAGE
        )
        assert 'id="orders-table" data-sort-table="orders"' in PROFIT_PAGE
        assert 'id="delivery-table" data-sort-table="delivery"' in PROFIT_PAGE
        assert 'th[aria-sort="ascending"]' in PROFIT_PAGE
        assert 'th[aria-sort="descending"]' in PROFIT_PAGE

    def test_sorting_uses_raw_values_and_leaves_totals_out(self) -> None:
        assert 'node.dataset.sortValue = String(sortValue);' in PROFIT_PAGE
        assert 'body.querySelectorAll("tr[data-sort-row]")' in PROFIT_PAGE
        assert 'row.dataset.sortRow = "true";' in PROFIT_PAGE
        assert 'var rows = Array.prototype.slice.call(' in PROFIT_PAGE
        assert 'rows.forEach(function (row) { body.appendChild(row); });' in (
            PROFIT_PAGE
        )

    def test_a_new_report_keeps_each_tables_selected_sort(self) -> None:
        assert 'applySort("picks-table");' in PROFIT_PAGE
        assert 'applySort("items-table");' in PROFIT_PAGE
        assert 'applySort("days-table");' in PROFIT_PAGE
        assert 'applySort("unrealized-table");' in PROFIT_PAGE
        assert 'var sortStates = {};' in PROFIT_PAGE

    def test_profit_metrics_are_visible_and_sortable(self) -> None:
        for heading in (
            "ROI",
            "Avg Hold",
            "Profit Share",
            "Projected ROI",
        ):
            assert f">{heading}</button>" in PROFIT_PAGE
        assert "item.hold_seconds" in PROFIT_PAGE
        assert "item.profit_share_percent" in PROFIT_PAGE
        assert "item.roi_percent" in PROFIT_PAGE

    def test_summary_contains_best_and_worst_highlights(self) -> None:
        assert '["Best item", itemHighlight(bestItem)' in PROFIT_PAGE
        assert '["Worst item", itemHighlight(worstItem)' in PROFIT_PAGE
        assert (
            '["Best trading day", highlight(bestDay, dayLabel)'
            in PROFIT_PAGE
        )
        assert (
            '["Worst trading day", highlight(worstDay, dayLabel)'
            in PROFIT_PAGE
        )
        assert '["Realized ROI", percent(summary.roi_percent)' in PROFIT_PAGE
        assert '["Unrealized ROI", percent(unrealized.roi_percent)' in (
            PROFIT_PAGE
        )

    def test_daily_trend_charts_include_zero_days_and_rolling_profit(
        self,
    ) -> None:
        assert "Daily Profit and Average" in PROFIT_PAGE
        assert "7-Day Rolling Average" in PROFIT_PAGE
        assert "Cumulative Profit" in PROFIT_PAGE
        assert 'id="daily-profit-chart"' in PROFIT_PAGE
        assert 'id="rolling-profit-chart"' in PROFIT_PAGE
        assert 'id="cumulative-profit-chart"' in PROFIT_PAGE
        assert 'profitByDate[date] : 0' in PROFIT_PAGE
        # One bar per UTC date between the window's two bounds. The window's
        # length in days does not decide that: 24h is one day long and falls
        # on two dates unless it is read exactly at midnight.
        assert (
            "var dates = Math.round((end - start) / 86400000) + 1;"
        ) in PROFIT_PAGE
        assert "expectedStart" not in PROFIT_PAGE
        assert (
            "for (var bucket = 0; bucket < buckets; bucket += 1)"
            in PROFIT_PAGE
        )
        assert "cumulative += profit;" in PROFIT_PAGE
        assert 'document.createElementNS(SVG_NS, name)' in PROFIT_PAGE

    def test_the_rolling_average_starts_on_the_windows_first_date(
        self,
    ) -> None:
        # The dates before the window are read into the same profit map and
        # walked before it, so every date the window draws has a whole week
        # behind it rather than only its seventh onwards.
        assert "var ROLLING_DAYS = 7;" in PROFIT_PAGE
        assert "(data.trailing_days || []).forEach(function (day) {" in (
            PROFIT_PAGE
        )
        assert (
            "cursor.setUTCDate(cursor.getUTCDate() - (ROLLING_DAYS - 1));"
            in PROFIT_PAGE
        )
        assert "var buckets = dates + ROLLING_DAYS - 1;" in PROFIT_PAGE
        assert "if (trailing.length > ROLLING_DAYS) {" in PROFIT_PAGE
        assert "rolling: trailingTotal / ROLLING_DAYS," in PROFIT_PAGE
        assert "if (bucket >= ROLLING_DAYS - 1) {" in PROFIT_PAGE
        # Nothing is drawn a week in any more, so the chart no longer has a
        # message for a window too short to fill one.
        assert "Seven date buckets are needed." not in PROFIT_PAGE

    def test_the_rolling_chart_draws_whenever_its_own_series_has_sales(
        self,
    ) -> None:
        # A quiet window after a profitable one has a trailing average worth
        # drawing and no bars, so the average is decided apart from them.
        assert (
            "var hasWindow = points.length && data.days_table.length;"
            in PROFIT_PAGE
        )
        assert (
            "var hasTrailing = points.length "
            "&& (data.trailing_days || []).length;"
        ) in PROFIT_PAGE
        assert "if (!hasTrailing) {" in PROFIT_PAGE
        assert (
            '"No realized profit in the seven days behind this window."'
            in PROFIT_PAGE
        )
        # The bars read the window's own table and the average reads the
        # series summed across the stretch behind it.
        assert "trailingByDate[date] : 0" in PROFIT_PAGE
        assert "profitByDate[date] : 0" in PROFIT_PAGE
        # Each skipped chart still says so in the console.
        assert 'trace("charts-window-empty"' in PROFIT_PAGE
        assert 'trace("charts-trailing-empty"' in PROFIT_PAGE

    def test_chart_axes_are_round_coin_steps_that_fit_their_gutter(
        self,
    ) -> None:
        # Four gridlines a round step apart, with zero always one of them,
        # in the largest denomination the chart's own numbers reach.
        assert "var AXIS_INTERVALS = 3;" in PROFIT_PAGE
        assert (
            "var STEP_MULTIPLIERS = [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10];"
            in PROFIT_PAGE
        )
        # A multiplier that would make the step a fraction of a coin is
        # skipped rather than rounded, so 1.5g never becomes a step.
        assert "if (coins !== Math.round(coins)) { continue; }" in PROFIT_PAGE
        assert 'suffix: "g" }' in PROFIT_PAGE
        assert 'suffix: "s" }' in PROFIT_PAGE
        assert 'suffix: "c" }' in PROFIT_PAGE
        assert (
            "Math.round(value / unit.copper).toLocaleString() + unit.suffix"
            in PROFIT_PAGE
        )
        # The three gaps are shared between what the series reached above
        # zero and what it reached below it.
        assert "var under = Math.ceil(below / step);" in PROFIT_PAGE
        assert "var over = AXIS_INTERVALS - under;" in PROFIT_PAGE
        assert '"class": value === 0 ? "chart-zero" : "chart-gridline"' in (
            PROFIT_PAGE
        )
        # The gutter is measured from the labels, so a long reading widens
        # it instead of being drawn off the edge of the viewBox.
        assert "function labelWidth(svg, text) {" in PROFIT_PAGE
        assert "node.getComputedTextLength" in PROFIT_PAGE
        assert "var left = Math.max(40, Math.min(112, Math.ceil(" in (
            PROFIT_PAGE
        )
        # The old scale drew the highest, halfway and lowest readings with
        # their whole copper tails, which is what overran the gutter.
        assert "coin(Math.round(value))" not in PROFIT_PAGE

    def test_profit_dashboard_and_charts_fill_the_available_width(self) -> None:
        assert "main { width: 100%; margin: 0; padding: 1rem; }" in PROFIT_PAGE
        assert "width: min(100%, 88rem)" not in PROFIT_PAGE
        assert "grid-template-columns: repeat(3, minmax(0, 1fr));" in (
            PROFIT_PAGE
        )

    def test_profit_chart_hover_shows_the_nearest_date_values(self) -> None:
        assert 'class="profit-chart"' in PROFIT_PAGE
        assert '"class": "chart-crosshair"' in PROFIT_PAGE
        assert '"class": "chart-hover-ring"' in PROFIT_PAGE
        assert 'tooltipNode("chart-tooltip")' in PROFIT_PAGE
        assert "function nearestColumn(vbX)" in PROFIT_PAGE
        assert 'overlay.addEventListener("pointermove"' in PROFIT_PAGE
        assert 'overlay.addEventListener("pointerleave"' in PROFIT_PAGE
        for label in ("Daily profit", "Daily average"):
            assert f'label: "{label}"' in PROFIT_PAGE
        assert "label: valueLabel" in PROFIT_PAGE
        assert '"7-day average", "#58a6ff"' in PROFIT_PAGE
        assert '"Cumulative profit", "#74dc9a"' in PROFIT_PAGE

    def test_profit_chart_taps_pin_values_and_can_be_dismissed(self) -> None:
        assert 'overlay.addEventListener("pointerdown"' in PROFIT_PAGE
        assert 'overlay.addEventListener("pointerup"' in PROFIT_PAGE
        assert 'overlay.addEventListener("pointercancel"' in PROFIT_PAGE
        assert 'event.pointerType === "mouse"' in PROFIT_PAGE
        assert "if (moved > tapSlop)" in PROFIT_PAGE
        assert "pinned = true;\n      showHover(column, point.y);" in PROFIT_PAGE
        assert 'dismissPinned("outside")' in PROFIT_PAGE
        assert 'dismissPinned("wheel")' in PROFIT_PAGE
        assert 'dismissPinned("scroll")' in PROFIT_PAGE
        assert 'dismissPinned("escape")' in PROFIT_PAGE
        assert 'dismissPinned("blur")' in PROFIT_PAGE
        assert 'dismissPinned("cancelled")' in PROFIT_PAGE

    def test_profit_chart_tap_listeners_are_released_on_redraw(self) -> None:
        assert "var chartHoverCleanups = [];" in PROFIT_PAGE
        assert "return function () {" in PROFIT_PAGE
        assert "chartHoverCleanups.push(attachChartHover" in PROFIT_PAGE
        assert "chartHoverCleanups.forEach(function (cleanup)" in PROFIT_PAGE

    def test_profit_chart_tap_diagnostics_do_not_log_values(self) -> None:
        assert '"profit chart selection:"' in PROFIT_PAGE
        assert "action, reason, columns.length" in PROFIT_PAGE

    def test_profit_chart_tooltips_stay_inside_their_panel(self) -> None:
        assert "width: max-content;" in PROFIT_PAGE
        assert "min-width: min(9rem, calc(100% - 1rem));" in PROFIT_PAGE
        assert (
            "var tooltipWidth = tooltip.getBoundingClientRect().width;"
            in PROFIT_PAGE
        )
        assert "var minimumLeft = edgePadding + tooltipWidth / 2;" in (
            PROFIT_PAGE
        )
        assert (
            "var maximumLeft = containerWidth - edgePadding "
            "- tooltipWidth / 2;"
        ) in PROFIT_PAGE
        assert 'tooltip.style.left = leftPixels + "px";' in PROFIT_PAGE
        assert "Math.max(\n        10, Math.min(90" not in PROFIT_PAGE

    def test_sign_in_target_is_escaped_before_becoming_markup(self) -> None:
        document = sign_in_page('"><script>target-secret</script>')

        assert "<script>target-secret</script>" not in document
        assert "&quot;&gt;&lt;script&gt;target-secret&lt;/script&gt;" in document

    def test_calendar_and_profit_pages_link_to_each_other(self) -> None:
        assert '<a href="/profit">Profit</a>' in CALENDAR_PAGE
        assert '<a href="/calendar">Calendar</a>' in PROFIT_PAGE


class TestDashboardHeaders:
    def test_every_dashboard_uses_the_same_sign_out_control(self) -> None:
        for page in (
            CALENDAR_PAGE,
            PROFIT_PAGE,
            FOOD_PAGE,
            ROSTER_PAGE,
            GOLD_PAGE,
            EVENTS_PAGE,
        ):
            assert page.count(
                '<button type="submit" class="signout" '
                'aria-label="Sign out">'
            ) == 1
            assert page.count(
                '<span class="signout-label">Sign out</span>'
            ) == 1
            assert page.count('class="signout-icon"') == 1
            assert "Log out" not in page

    def test_every_dashboard_uses_the_shared_header_dimensions(self) -> None:
        for page in (
            CALENDAR_PAGE,
            PROFIT_PAGE,
            FOOD_PAGE,
            ROSTER_PAGE,
            GOLD_PAGE,
            EVENTS_PAGE,
        ):
            assert "padding: 0.6rem 1rem;" in page
            assert "padding: 0.35rem 0.7rem;" in page
            assert 'header form[action="/logout"] {' in page
            assert '<h1 id="brand">' in page


class TestDashboardChartHover:
    """The four history dashboards are built from one shared frame."""

    PAGES = (FOOD_PAGE, ROSTER_PAGE, GOLD_PAGE, EVENTS_PAGE)
    SUBJECTS = {
        "feast": FOOD_PAGE,
        "roster": ROSTER_PAGE,
        "gold": GOLD_PAGE,
        "events": EVENTS_PAGE,
    }

    def test_every_chart_dashboard_carries_the_shared_code_once(
        self,
    ) -> None:
        for page in self.PAGES:
            assert page.count(compact_script(PAGE_JS)) == 1
            assert page.count(compact_script(DASHBOARD_JS)) == 1
            assert page.count(compact_script(CHART_HOVER_JS)) == 1
            assert page.count(compact_style(CHART_PAGE_STYLE)) == 1
            assert page.count(SIGNOUT_CONTROLS) == 1

    def test_dashboards_go_out_without_comments(self) -> None:
        # The comments are for the source's readers and were a third of each
        # page. The code they sat beside is all still there.
        for page in self.PAGES:
            assert "/*" not in page
            assert not re.search(r"(?m)^\s*//", page)
        assert compact_script("  // note\n  var a = 1;\n\n  // more\n") == (
            "  var a = 1;\n"
        )
        assert compact_style("/* a\n   b */\n.x { color: red; }\n") == (
            ".x { color: red; }\n"
        )

    def test_the_optional_parts_reach_the_pages_that_use_them(self) -> None:
        def part(js: str, subject: str) -> str:
            return js.replace("__SUBJECT__", subject)

        for subject, page in self.SUBJECTS.items():
            # Every trace a shared part writes names the page it runs on.
            assert "__SUBJECT__" not in page
            has_mode = subject != "events"
            mode_js = compact_script(part(CHART_MODE_JS, subject))
            assert (page.count(mode_js) == 1) is has_mode
            assert (page.count(compact_style(LEGEND_STYLE)) == 1) is has_mode
            coins = subject in ("feast", "gold")
            assert (page.count(compact_script(COIN_JS)) == 1) is coins
            history = subject in ("gold", "roster")
            assert (page.count(compact_script(HISTORY_JS)) == 1) is history
            assert (page.count(compact_style(HISTORY_STYLE)) == 1) is history
        # The events chart draws one colour, so it has no legend to style.
        assert ".legend" not in EVENTS_PAGE
        assert FOOD_PAGE.count(compact_style(UTILITY_STYLE)) == 1
        assert PROFIT_PAGE.count(UTILITY_STYLE) == 1
        assert CALENDAR_PAGE.count(PAGE_JS) == 1
        assert CALENDAR_PAGE.count(SIGNOUT_CONTROLS) == 1
        assert PROFIT_PAGE.count(SIGNOUT_CONTROLS) == 1

    def test_no_page_defines_a_function_or_variable_twice(self) -> None:
        # A second definition would quietly win over the shared one inside the
        # page's closure, which is how the copies drifted apart before.
        for page in (*self.PAGES, CALENDAR_PAGE):
            functions = re.findall(r"(?m)^  function (\w+)\(", page)
            variables = re.findall(r"(?m)^  var (\w+) =", page)
            assert len(functions) == len(set(functions)), sorted(
                name for name in functions if functions.count(name) > 1)
            assert len(variables) == len(set(variables)), sorted(
                name for name in variables if variables.count(name) > 1)

    def test_no_dashboard_restates_a_shared_rule(self) -> None:
        # A page's own rules follow CHART_PAGE_STYLE, so it may still override
        # one of them, but a full second copy is the drift this replaced.
        for page in self.PAGES:
            own = page.replace(compact_style(CHART_PAGE_STYLE), "").replace(
                compact_style(LEGEND_STYLE), "")
            assert ".card {\n" not in own
            assert ".chart-svg .x-label {" not in own
            assert ".chart-svg .x-label.first" not in own
            assert ".chart-tooltip {\n  position: absolute;" not in own
            assert ".pager {\n" not in own
            assert "border-collapse: collapse;" not in own
            assert ".chart-heading {" not in own
            assert ".legend {" not in own
            assert "main { padding: 0.6rem 0.5rem; }" not in own
            assert "fill: none; stroke-width: 2;" not in own
        for page, utility in (
            (FOOD_PAGE, compact_style(UTILITY_STYLE)),
            (PROFIT_PAGE, UTILITY_STYLE),
        ):
            own = page.replace(utility, "")
            assert ".visually-hidden {" not in own
            assert ".table-scroll { overflow-x: auto; }" not in own

    def test_each_dashboard_supplies_the_hover_hooks(self) -> None:
        for page in self.PAGES:
            hover = page.split("  function attachHover(", 1)[1]
            hover = hover.split("\n  }", 1)[0]
            assert "return attachChartHover(canvas, " in hover
            assert "host: " in hover
            assert "ringColor: function (" in hover
            assert "fillTooltip: function (tooltip, column, " in hover
            # The reason a skipped tap is traced with must be a fixed name,
            # never a value read off the payload.
            assert re.search(r'emptyReason: "[a-z-]+",', hover), hover

    def test_shared_text_never_becomes_markup(self) -> None:
        for js in (
            PAGE_JS,
            DASHBOARD_JS,
            CHART_HOVER_JS,
            CHART_MODE_JS,
            COIN_JS,
            HISTORY_JS,
        ):
            assert "innerHTML" not in js
            assert "insertAdjacentHTML" not in js
        assert "if (text !== undefined) { node.textContent = text; }" in PAGE_JS
        assert "cell.textContent = read(row);" in DASHBOARD_JS

    def test_every_chart_tucks_its_outermost_time_labels(self) -> None:
        # Centred on the plot's edges, the first and last labels hang half
        # off the chart and the browser clips them.
        for page in self.PAGES:
            own = page.replace(DASHBOARD_JS, "")
            assert own.count("drawTimeAxis(canvas, true);") == 1
            assert "drawTimeAxis(canvas, false)" not in own

    def test_every_numeric_heading_sits_over_its_figures(self) -> None:
        # A heading takes its column's class unless the column names a head
        # of its own, and only the account column and the feast's User do.
        assert "table.data-table th.num, table.data-table td.num {" in (
            CHART_PAGE_STYLE
        )
        for page in self.PAGES:
            plain = re.findall(r'head: null,\n\s*className: "(\w+)",', page)
            assert len(plain) == page.count("head: null,")
            assert "num" not in plain
        assert 'heading: "Members",\n      className: "num",' in ROSTER_PAGE

    def test_every_table_is_built_by_the_shared_pager(self) -> None:
        # The Prev and Next buttons are written once, in renderPager.
        assert DASHBOARD_JS.count('el("button", null, "Prev")') == 1
        for page in self.PAGES:
            own = page.replace(compact_script(DASHBOARD_JS), "")
            assert '"Prev"' not in own
            assert "renderPagedTable({" in own

    def test_every_dashboard_loads_through_one_json_read(self) -> None:
        # The signed-out redirect is written once, in fetchJson.
        for page, page_js in (
            *((page, compact_script(PAGE_JS)) for page in self.PAGES),
            (CALENDAR_PAGE, PAGE_JS),
        ):
            own = page.replace(page_js, "")
            assert "response.status === 401" not in own
            assert "fetch(" not in own


def _relative_luminance(hex_color: str) -> float:
    channels = [int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [
        c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
        for c in channels
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(first: str, second: str) -> float:
    lighter, darker = sorted(
        (_relative_luminance(first), _relative_luminance(second)),
        reverse=True,
    )
    return (lighter + 0.05) / (darker + 0.05)


class TestPalette:
    def _tokens(self) -> dict[str, str]:
        root = re.search(r":root \{(.*?)\n\}", SHARED_STYLE, re.S)
        assert root is not None
        return dict(re.findall(r"--([\w-]+): (#[0-9a-f]{6});", root.group(1)))

    def test_the_purple_is_defined_once_in_the_shared_stylesheet(
        self,
    ) -> None:
        tokens = self._tokens()
        assert tokens["accent"] == "#964cf0"
        assert tokens["accent-on-dark"] == "#bc8bec"
        assert tokens["on-accent"] == "#ffffff"
        assert tokens["accent-dark"] == "#330d62"
        assert tokens["accent-light"] == "#edb9ff"
        # Every page carries the stylesheet once, so a page that spelled a
        # purple out for itself would show it twice.
        for page in ALL_PAGES:
            for value in ("#964cf0", "#bc8bec", "#330d62", "#edb9ff"):
                assert page.lower().count(value) == 1

    def test_the_fill_shade_never_draws_text_or_lines(self) -> None:
        # --accent is too dark to read as text or show as an outline on the
        # panels, so it is only ever the fill and edge of a filled control.
        # accent-color is the fill of a ticked checkbox.
        for page in ALL_PAGES:
            properties = re.findall(r"([\w-]+):\s*var\(--accent\)", page)
            assert properties
            assert set(properties) <= {
                "accent-color",
                "background",
                "border-color",
            }

    def test_the_purple_meets_wcag_aa_on_the_panels_it_sits_on(self) -> None:
        tokens = self._tokens()
        # Text on a selected range button, Reload, or the sign-in button.
        assert _contrast(tokens["on-accent"], tokens["accent"]) >= 4.5
        # Those fills against the header and the card they sit on.
        assert _contrast(tokens["accent"], tokens["panel"]) >= 3
        # Links, today's date, the roster check mark and the tooltip line.
        for surface in ("bg", "panel", "panel-2"):
            assert _contrast(tokens["accent-on-dark"], tokens[surface]) >= 4.5
        # A purple edge must still stand apart from an ordinary border.
        assert _contrast(tokens["accent-on-dark"], tokens["border"]) >= 3
        # Today's date on a hovered week-view header.
        assert _contrast(tokens["accent-light"], tokens["border"]) >= 4.5

    def test_keyboard_focus_shows_in_the_purple_on_every_page(self) -> None:
        ring = "outline: 2px solid var(--accent-on-dark);"
        for page in (CALENDAR_PAGE, PROFIT_PAGE, *RANGE_DASHBOARDS):
            assert "button:focus-visible {\n  " + ring in page
        assert (
            ".chip:focus-visible, #tooltip:focus-visible,\n"
            "#tooltip .md-link:focus-visible {\n  " + ring
            in CALENDAR_PAGE
        )
        assert ".button:focus-visible {\n  " + ring in SIGN_IN_PAGE

    def test_todays_week_header_keeps_its_date_readable_on_hover(
        self,
    ) -> None:
        assert (
            ".tg-head.today:hover .tg-dow, .tg-head.today:hover .tg-daynum {\n"
            "  color: var(--accent-light);" in CALENDAR_PAGE
        )


class TestCalendarTimeGrid:
    def test_day_and_week_render_an_hour_gutter(self) -> None:
        assert (
            'renderTimeGrid(range, state.view === "day" ? 1 : weekSpan())'
            in CALENDAR_PAGE
        )
        assert "function hourGutter()" in CALENDAR_PAGE
        assert "#grid.timegrid.day" in CALENDAR_PAGE
        assert "#grid.timegrid.week" in CALENDAR_PAGE

    def test_events_are_positioned_and_sized_from_their_own_times(
        self,
    ) -> None:
        assert 'chip.style.top = pixelsFor(item.startMin) + "px";' in (
            CALENDAR_PAGE
        )
        assert (
            "Math.min(item.layoutEnd, MINUTES_PER_DAY) - item.startMin"
            in CALENDAR_PAGE
        )

    def test_short_events_keep_the_time_and_title_on_one_line(self) -> None:
        assert (
            ".chip.tg-ev {\n"
            "  position: absolute;\n"
            "  /* A short event has room for only one line. Keep the title "
            in CALENDAR_PAGE
        )
        assert "  flex-direction: row;" in CALENDAR_PAGE
        assert ".chip.tg-ev .name { min-width: 0; max-width: 100%; }" in (
            CALENDAR_PAGE
        )

    def test_late_events_are_clipped_to_the_day_boundary(self) -> None:
        # The minimum-height floor in layoutEnd can exceed MINUTES_PER_DAY for
        # an event that starts in the last few minutes of the day. The rendered
        # height must clip there so the block never bleeds below the 24-hour
        # column into the content underneath the grid.
        assert (
            "chip.style.height = pixelsFor(\n"
            "      Math.min(item.layoutEnd, MINUTES_PER_DAY) - item.startMin)"
            in CALENDAR_PAGE
        )

    def test_overlapping_events_are_placed_side_by_side(self) -> None:
        assert "function assignLanes(cluster)" in CALENDAR_PAGE
        assert 'chip.style.width = "calc(" + width + "% - 4px)";' in (
            CALENDAR_PAGE
        )

    def test_short_events_reserve_their_clamped_height_when_packing(
        self,
    ) -> None:
        # A block is never drawn shorter than the pixel floor, so two
        # back-to-back short events overlap on screen. Clustering and
        # lane-packing must reserve that clamped span (layoutEnd), not the raw
        # end, or they would give both full width and draw one over the other.
        assert (
            "layoutEnd: Math.max(endMin, startMin + MIN_EVENT_MIN)"
            in CALENDAR_PAGE
        )
        assert "var MIN_EVENT_MIN = MIN_EVENT_PX * 60 / HOUR_PX;" in (
            CALENDAR_PAGE
        )
        # Both the lane occupancy and the cluster boundary read layoutEnd.
        assert "laneEnds[lane] = item.layoutEnd;" in CALENDAR_PAGE
        assert "clusterEnd = Math.max(clusterEnd, item.layoutEnd);" in (
            CALENDAR_PAGE
        )

    def test_hour_height_matches_the_stylesheet(self) -> None:
        # The script converts minutes to pixels against the hour rows the
        # stylesheet draws, so the two constants must not drift apart.
        css = re.search(r"--hour-h: (\d+)px;", CALENDAR_PAGE)
        script = re.search(r"var HOUR_PX = (\d+);", CALENDAR_PAGE)
        assert css is not None and script is not None
        assert css.group(1) == script.group(1)


class TestCalendarBrowserTime:
    def test_event_times_come_from_the_browser_clock(self) -> None:
        # start_epoch is an absolute instant; every rendered time is derived
        # from it through the browser's own clock and locale.
        assert "new Date(entry.start_epoch * 1000)" in CALENDAR_PAGE
        assert "date.getHours() * 60 + date.getMinutes()" in CALENDAR_PAGE
        assert 'toLocaleTimeString(\n      undefined, { hour: "numeric" })' in (
            CALENDAR_PAGE
        )

    def test_the_time_zone_banner_is_not_shown(self) -> None:
        # The "Times in ..." banner was removed from both the mobile and the
        # regular layout; times are still rendered in the browser's own zone.
        assert "Intl.DateTimeFormat().resolvedOptions().timeZone" not in (
            CALENDAR_PAGE
        )
        assert "Times in " not in CALENDAR_PAGE
        assert 'id="tz"' not in CALENDAR_PAGE


class TestCalendarInteraction:
    def test_month_overflow_becomes_a_count_without_a_scrollbar(self) -> None:
        assert ".cell-events { min-height: 0; overflow: hidden; }" in (
            CALENDAR_PAGE
        )
        # The event area has a content-independent grid height. Hiding one chip
        # must not shrink the area and make the loop hide every remaining chip.
        assert "grid-template-rows: auto minmax(0, 1fr);" in CALENDAR_PAGE
        assert "function collapseMonthCell(cell)" in CALENDAR_PAGE
        assert (
            "eventList.scrollHeight > eventList.clientHeight + 1"
            in CALENDAR_PAGE
        )
        assert 'more.textContent = "+" + hiddenCount;' in CALENDAR_PAGE
        assert "scheduleMonthCollapse();" in CALENDAR_PAGE
        # .chip's display:flex would otherwise keep hidden chips in layout,
        # making the measuring loop count every event rather than only those
        # that do not fit.
        assert ".chip[hidden] { display: none; }" in CALENDAR_PAGE

    def test_month_dates_and_week_headers_open_day_view(self) -> None:
        assert 'var cellHead = el("div", "cell-head");' in CALENDAR_PAGE
        assert 'var dayLink = el("button", "day-link");' in CALENDAR_PAGE
        assert 'var more = el("button", "more");' in CALENDAR_PAGE
        assert 'dayLink.addEventListener("click", function () {' in CALENDAR_PAGE
        assert 'more.addEventListener("click", function () {' in CALENDAR_PAGE
        assert 'cell.addEventListener("click"' not in CALENDAR_PAGE
        assert "dayHeader(date, days === 1, days > 1)" in CALENDAR_PAGE
        assert 'head.addEventListener("click", function () { openDay(date); });' in (
            CALENDAR_PAGE
        )

    def test_month_date_hover_highlights_only_the_number(self) -> None:
        assert ".day-link:hover, .more:hover { background: transparent; }" in (
            CALENDAR_PAGE
        )
        assert (
            ".day-link:hover .daynum { color: var(--accent-on-dark); }"
            in CALENDAR_PAGE
        )

    def test_event_details_can_be_pinned_and_replaced(self) -> None:
        assert "var pinnedChip = null;" in CALENDAR_PAGE
        assert "function pinTooltip(chip)" in CALENDAR_PAGE
        assert "if (pinnedChip === chip)" in CALENDAR_PAGE
        assert "pinTooltip(chip);" in CALENDAR_PAGE
        assert 'document.addEventListener("click", function () {' in (
            CALENDAR_PAGE
        )
        assert "if (chip && !pinnedChip) { showTooltip(chip); }" in (
            CALENDAR_PAGE
        )


class TestCalendarMobile:
    def test_a_single_breakpoint_drives_mobile_behaviour(self) -> None:
        assert 'window.matchMedia("(max-width: 640px)")' in CALENDAR_PAGE
        assert "function isMobile()" in CALENDAR_PAGE
        assert "@media (max-width: 640px)" in CALENDAR_PAGE

    def test_week_collapses_to_three_days_on_mobile(self) -> None:
        # The week view spans three days on mobile so it never scrolls sideways,
        # and the button is relabelled to match.
        assert "function weekSpan() { return isMobile() ? 3 : 7; }" in (
            CALENDAR_PAGE
        )
        assert 'isMobile() ? "3 Day" : "Week"' in CALENDAR_PAGE
        assert (
            "#grid.timegrid.week {\n"
            "    grid-template-columns: var(--gutter) repeat(3, minmax(0, 1fr));"
            in CALENDAR_PAGE
        )

    def test_month_fits_a_single_page_with_single_letter_headings(
        self,
    ) -> None:
        assert 'var dayInitials = ["S", "M", "T", "W", "T", "F", "S"];' in (
            CALENDAR_PAGE
        )
        assert "mobile ? dayInitials[index] : name" in CALENDAR_PAGE
        # Six week rows share the height instead of forcing a scroll.
        assert (
            "grid-template-rows: auto repeat(6, minmax(0, 1fr));"
            in CALENDAR_PAGE
        )

    def test_month_hides_times_and_opens_the_day_on_tap(self) -> None:
        # chipFor drops the time span on mobile month cells, and the date button
        # opens that day.
        assert "chipFor(entry, index, mobile)" in CALENDAR_PAGE
        assert "if (!hideTime) {" in CALENDAR_PAGE
        assert "function openDay(date)" in CALENDAR_PAGE
        assert 'var dayLink = el("button", "day-link");' in CALENDAR_PAGE

    def test_horizontal_swipes_step_the_period(self) -> None:
        assert 'scroller.addEventListener("touchstart"' in CALENDAR_PAGE
        assert 'scroller.addEventListener("touchend"' in CALENDAR_PAGE
        assert "step(dx < 0 ? 1 : -1);" in CALENDAR_PAGE
        # A swipe is only claimed when it is clearly horizontal, so the day and
        # 3-day time grids keep scrolling vertically.
        assert "Math.abs(dx) < Math.abs(dy) * 1.5" in CALENDAR_PAGE

    def test_top_bar_uses_a_sign_out_icon_button(self) -> None:
        assert '<button type="submit" class="signout" aria-label="Sign out">' in (
            CALENDAR_PAGE
        )
        assert 'class="signout-icon"' in CALENDAR_PAGE
        # The stepper and username are hidden on mobile; the period label is
        # not, so the month stays on screen.
        assert ".controls { display: none; }" in CALENDAR_PAGE
        assert "#whoami { display: none; }" in CALENDAR_PAGE

    def test_period_label_keeps_the_top_left_corner_on_mobile(self) -> None:
        # Swiping changes the period and the month grid shows bare day numbers,
        # so the label is the only thing naming the month on a phone. It sits
        # in the first header column, opposite the sign-out button.
        assert (
            "#period {\n"
            "    grid-column: 1;\n"
            "    grid-row: 1;\n"
            "    justify-self: start;" in CALENDAR_PAGE
        )
        # It must not widen its column, or the centred title drifts off centre.
        assert "text-overflow: ellipsis;" in CALENDAR_PAGE

    def test_period_label_is_abbreviated_on_mobile(self) -> None:
        # The label shares a row with the title and sign-out button, so it is
        # rendered in a shorter form there while still naming the month.
        assert "function renderMobilePeriodLabel(range)" in CALENDAR_PAGE
        assert "renderMobilePeriodLabel(range);" in CALENDAR_PAGE
        assert 'undefined, { month: "short", year: "numeric" });' in (
            CALENDAR_PAGE
        )


class TestCalendarFilters:
    def test_offers_a_searchable_scrolling_checkbox_list(self) -> None:
        assert 'type="search" id="filter-search"' in CALENDAR_PAGE
        assert 'box.type = "checkbox";' in CALENDAR_PAGE
        rule = re.search(r"#filter-groups \{(.*?)\}", CALENDAR_PAGE, re.S)
        assert rule is not None
        assert "max-height:" in rule.group(1)
        assert "overflow-y: auto;" in rule.group(1)

    def test_clear_button_shows_only_while_a_filter_is_on(self) -> None:
        assert (
            '<button type="button" id="filter-clear" hidden>'
            "Clear all filters</button>" in CALENDAR_PAGE
        )
        assert "filterClear.hidden = count === 0;" in CALENDAR_PAGE

    def test_every_view_sends_the_filters(self) -> None:
        assert (
            "Math.floor(range.end.getTime() / 1000) + filterQuery())"
            in CALENDAR_PAGE
        )
        assert (
            "Math.floor(startOfDay(state.anchor).getTime() / 1000)"
            " + filterQuery();" in CALENDAR_PAGE
        )

    def test_an_overtaken_answer_is_dropped(self) -> None:
        # Two quick ticks start two loads, and the first may answer last.
        assert (
            CALENDAR_PAGE.count("if (serial !== loadSerial) { return; }") == 3
        )

    def test_group_limit_matches_the_servers(self) -> None:
        assert f"var MAX_GROUPS = {MAX_EVENT_PING_ROLES};" in CALENDAR_PAGE

    def test_search_is_large_enough_not_to_zoom_ios(self) -> None:
        mobile = CALENDAR_PAGE.split("@media (max-width: 640px)", 1)[1]
        assert "#filter-search { font-size: 1rem; }" in mobile


class TestCalendarList:
    def test_list_is_one_of_the_views(self) -> None:
        assert (
            '<button type="button" data-view="list">List</button>'
            in CALENDAR_PAGE
        )
        assert "/^#(day|week|month|list)" in CALENDAR_PAGE

    def test_next_page_loads_ten_events_from_the_end(self) -> None:
        assert "var LIST_LOAD_AHEAD = 10;" in CALENDAR_PAGE
        assert "chips.length - LIST_LOAD_AHEAD" in CALENDAR_PAGE

    def test_a_failed_page_waits_for_the_reader(self) -> None:
        assert "|| list.failed) { return; }" in CALENDAR_PAGE
        assert 'el("button", null, "Try again")' in CALENDAR_PAGE

    def test_swiping_does_not_restart_the_list(self) -> None:
        touchend = CALENDAR_PAGE.split('addEventListener("touchend"', 1)[1]
        guard = touchend.index('if (state.view === "list") { return; }')
        assert guard < touchend.index("step(dx < 0 ? 1 : -1);")


class TestFoodPage:
    def test_offers_all_three_ranges(self) -> None:
        assert 'data-range="24h"' in FOOD_PAGE
        assert 'data-range="7d"' in FOOD_PAGE
        assert 'data-range="30d"' in FOOD_PAGE

    def test_chart_y_axis_grows_with_the_counts_it_draws(self) -> None:
        # The axis is no longer capped: it is computed from the samples that
        # are actually drawn, so a stock above fifty is not flattened against
        # a fixed ceiling.
        assert "var Y_MAX" not in FOOD_PAGE
        assert "function computeScale()" in FOOD_PAGE
        assert "if (point.count > high) { high = point.count; }" in FOOD_PAGE
        assert "state.scale = computeScale();" in FOOD_PAGE

    def test_chart_y_axis_only_measures_the_visible_feasts(self) -> None:
        # A feast switched off in the legend is left out of the drawing, so it
        # must not hold the axis up either.
        assert (
            "  function computeScale() {\n"
            "    var high = MIN_TOP;\n"
            "    visibleFeasts().forEach(function (feast) {" in FOOD_PAGE
        )

    def test_chart_y_axis_keeps_a_zero_baseline_and_a_floor(self) -> None:
        # Several feasts share the axis and running out is what the page is
        # read for, so zero stays on the floor of the chart, and a quiet window
        # still spans at least MIN_TOP rather than a count or two.
        assert "var MIN_TOP = 10;" in FOOD_PAGE
        assert (
            "return { low: 0, high: step * Math.ceil(span / step), step: step };"
            in FOOD_PAGE
        )
        # The shared scaleY holds a value to the scale's ends, here zero.
        assert (
            "var held = Math.max(scale.low, Math.min(scale.high, value));"
            in DASHBOARD_JS
        )

    def test_chart_y_axis_lands_on_round_counts(self) -> None:
        # Gridlines step through the computed scale on a 1, 2 or 5 times a
        # power of ten step, so the labels read as round counts.
        assert "function niceStep(span, target)" in DASHBOARD_JS
        assert "var step = niceStep(span, 6);" in FOOD_PAGE
        assert "drawGrid(canvas, state.scale, scaleY, String);" in FOOD_PAGE
        assert (
            "var lines = Math.round((scale.high - scale.low) / scale.step);"
            in DASHBOARD_JS
        )
        assert "for (var line = 0; line <= lines; line += 1)" in DASHBOARD_JS

    def test_chart_axis_margin_fits_a_wider_count(self) -> None:
        # An uncapped axis can label counts of three or four digits, which do
        # not fit the margin a two-digit ceiling allowed.
        assert "left: 34" not in FOOD_PAGE
        assert "top: 16, right: 14, bottom: 36, left: 40, ticks: 4" in FOOD_PAGE
        assert "top: 16, right: 16, bottom: 32, left: 40, ticks: 6" in FOOD_PAGE

    def test_chart_times_come_from_the_browser_clock(self) -> None:
        # Every timestamp is an absolute instant rendered through the browser's
        # own clock and locale.
        assert "new Date(t * 1000)" in FOOD_PAGE
        assert "toLocaleString(" in FOOD_PAGE
        assert "toLocaleTimeString(" in FOOD_PAGE

    def test_the_time_zone_banner_is_not_shown(self) -> None:
        assert 'id="tz"' not in FOOD_PAGE
        assert "Times in " not in FOOD_PAGE

    def test_calendar_link_is_removed(self) -> None:
        # The cross-link back to the calendar is dropped from every layout.
        assert '<a href="/calendar">Calendar</a>' not in FOOD_PAGE

    def test_graph_is_taller_on_mobile(self) -> None:
        # A taller viewBox on mobile makes the graph read large on a phone,
        # where the SVG scales to the narrow screen width.
        assert "function metrics()" in FOOD_PAGE
        assert "w: 480, h: 620" in FOOD_PAGE
        assert "w: 960, h: 380" in FOOD_PAGE

    def test_legend_sits_below_the_chart_as_tappable_swatches(self) -> None:
        # The legend follows the chart in the DOM and each entry is a button
        # that switches its feast off and back on.
        chart_index = FOOD_PAGE.index('<div id="chart" class="chart-box">')
        legend_index = FOOD_PAGE.index('<div id="legend"')
        assert chart_index < legend_index
        assert 'var item = el("button", hidden ? "item off" : "item");' in (
            FOOD_PAGE
        )
        assert 'item.setAttribute("aria-pressed", hidden ? "false" : "true")' in (
            FOOD_PAGE
        )

    def test_the_legend_switches_a_feast_off_and_back_on(self) -> None:
        # Clicking an entry drops its feast out of the drawing entirely, so
        # the hover and the tooltip lose it too rather than leaving an
        # invisible line still selectable.
        assert "if (isHidden(feast)) { return; }" in FOOD_PAGE
        assert "state.hidden[feast.id] = true;" in FOOD_PAGE
        assert "delete state.hidden[feast.id];" in FOOD_PAGE
        assert "renderLegend();\n        renderChart();" in FOOD_PAGE

    def test_a_switched_off_feast_keeps_its_place_in_the_legend(self) -> None:
        # It is dimmed with its colour reduced to an outline, so what is
        # missing from the chart is still named and one click puts it back.
        assert ".legend .item.off { opacity: 0.55; }" in FOOD_PAGE
        assert 'swatch.style.boxShadow = "inset 0 0 0 2px " + color;' in (
            FOOD_PAGE
        )
        mobile = FOOD_PAGE[FOOD_PAGE.index("@media (max-width: 640px)"):]
        # On a phone the names stay hidden, except on a feast switched off:
        # a tap still answers "which one is this?", by taking the line away
        # and labelling what went.
        assert ".legend .legend-name { display: none; }" in mobile
        assert ".legend .item.off .legend-name { display: inline; }" in mobile
        assert "show-name" not in FOOD_PAGE

    def test_an_all_off_legend_says_so_instead_of_reading_as_no_data(
        self,
    ) -> None:
        # An empty window and a legend switched all the way off are different
        # states, and only one of them is worth waiting for more data over.
        assert "function chartStatusText(plottedCount) {" in FOOD_PAGE
        assert "if (feasts().length && !visibleFeasts().length) {" in FOOD_PAGE
        assert '"Every feast is switched off. Click one in the legend to draw "' in (
            FOOD_PAGE
        )

    def test_every_recorded_sample_is_plotted(self) -> None:
        # A point is drawn for every sample; the series is never downsampled,
        # so even the 30d window keeps all of its points.
        assert "points.forEach(function (point) {" in FOOD_PAGE
        assert '"class": "series-dot"' in FOOD_PAGE

    def test_hover_draws_a_crosshair_and_shows_point_values(self) -> None:
        # Hovering snaps a thin translucent vertical line to the nearest sample
        # and shows that column's values in an HTML tooltip.
        assert '"class": "crosshair"' in FOOD_PAGE
        assert "rgba(128, 128, 128, 0.45)" in FOOD_PAGE
        assert 'addEventListener("pointermove"' in FOOD_PAGE
        assert 'addEventListener("pointerleave"' in FOOD_PAGE
        assert '"chart-tooltip"' in FOOD_PAGE

    def test_a_tap_selects_a_point_instead_of_hovering_it(self) -> None:
        # A finger gets one pointermove at the tap point and then a
        # pointerleave as it lifts, which made the crosshair flash and vanish.
        # Touch and pen are routed to a pointerdown selection instead and are
        # filtered out of the move and leave handlers.
        assert "function isHoverPointer(event) {" in FOOD_PAGE
        assert (
            'return !event.pointerType || event.pointerType === "mouse";'
            in FOOD_PAGE
        )
        assert 'overlay.addEventListener("pointerdown", function (event) {' in (
            FOOD_PAGE
        )
        assert "if (isHoverPointer(event)) { return; }" in FOOD_PAGE
        # The leave that ends a mouse hover must not end a touch selection.
        assert 'if (isHoverPointer(event)) { release("pointer-leave"); }' in (
            FOOD_PAGE
        )

    def test_a_tapped_selection_stays_until_the_next_interaction(self) -> None:
        # While a selection is pinned the page is watched for anything else the
        # reader does, and each of those listeners is dropped again on release
        # so a hover from a mouse never leaves one behind.
        for event_name in ("pointerdown", "wheel", "keydown"):
            assert (
                'document.addEventListener("%s", dismiss, true);' % event_name
                in FOOD_PAGE
            )
            assert (
                'document.removeEventListener("%s", dismiss, true);'
                % event_name in FOOD_PAGE
            )
        assert 'window.addEventListener("blur", dismiss);' in FOOD_PAGE
        assert 'window.removeEventListener("blur", dismiss);' in FOOD_PAGE
        # A tap on another point reaches the overlay after the page-level
        # listener, so the overlay's own handler is left to move the selection
        # rather than the dismissal wiping it first.
        assert "if (isRetargetingTap(event)) {" in FOOD_PAGE

    def test_only_a_tap_is_exempt_from_dismissing_the_selection(self) -> None:
        # The exemption is what keeps a second tap from clearing the selection
        # it is meant to move. It must cover nothing else: a wheel over the
        # plot and a mouse press on it are aimed at the overlay too, but the
        # overlay's pointerdown handler ignores both, so exempting them would
        # strand the selection on screen with nothing left to clear it.
        assert "function isRetargetingTap(event) {" in FOOD_PAGE
        body = FOOD_PAGE.split("function isRetargetingTap(event) {", 1)[1]
        body = body.split("\n    }", 1)[0]
        # A wheel carries no pointerType, so the hover test alone rejects it;
        # the type test is what rejects a press from a mouse.
        assert 'event.type === "pointerdown"' in body
        assert "event.target === overlay" in body
        assert "!isHoverPointer(event)" in body

    def test_a_scrolling_finger_drops_the_selection(self) -> None:
        # A touch that travels past the tap slop, or that the browser claims
        # for a scroll outright, is not a point selection.
        assert "var TAP_SLOP = 12;" in FOOD_PAGE
        assert (
            'if (Math.sqrt(dx * dx + dy * dy) > TAP_SLOP) { release("drag"); }'
            in FOOD_PAGE
        )
        assert 'overlay.addEventListener("pointercancel"' in FOOD_PAGE
        assert 'if (!isHoverPointer(event)) { release("pointer-cancel"); }' in (
            FOOD_PAGE
        )

    def test_a_redraw_releases_the_previous_charts_listeners(self) -> None:
        # attachHover hands back its teardown so the page-level listeners of a
        # pinned selection cannot outlive the canvas that opened them.
        assert "detachHover = attachHover(canvas, plotted);" in FOOD_PAGE
        assert "if (detachHover) { detachHover(); detachHover = null; }" in (
            FOOD_PAGE
        )
        assert 'return function () { release("redraw"); };' in FOOD_PAGE

    def test_every_touch_selection_outcome_is_traced(self) -> None:
        # A tap can pin, open, move, skip or release a selection, and each
        # outcome names itself in the console so a trace explains why a chart
        # selection appeared or went away.
        assert "function traceSelection(action, reason, count) {" in FOOD_PAGE
        traced = _call_arguments(FOOD_PAGE, "traceSelection")
        actions = {call[0] for call in traced}
        assert actions == {
            '"release"',
            '"keep"',
            '"pin"',
            '"skip"',
            'moved ? "move" : "open"',
        }
        # Every way a pinned selection can end reaches release() with a fixed
        # reason name, so none of them can clear the chart untraced.
        released = {call[0] for call in _call_arguments(FOOD_PAGE, "release")}
        assert released == {
            '"drag"',
            '"pointer-leave"',
            '"pointer-cancel"',
            '"skipped-tap"',
            '"redraw"',
            '"page-" + eventKind(event)',
        }
        # Each skip a tap can take has its own reason rather than a shared
        # "nothing happened".
        assert 'emptyReason: "no-samples",' in FOOD_PAGE
        assert "return { column: null, reason: options.emptyReason };" in (
            FOOD_PAGE
        )
        assert '{ column: null, reason: "unsized-canvas" }' in FOOD_PAGE
        assert '{ column: null, reason: "no-nearest" }' in FOOD_PAGE

    def test_selection_traces_carry_no_payload_or_coordinates(self) -> None:
        # The trace must stay sanitized: fixed action and reason names plus a
        # count of drawn elements. A pointer coordinate, a sample timestamp, a
        # stock value or a feast name must never be passed to it.
        allowed = re.compile(
            r"""^(
                "[a-z-]+"                        # fixed action or reason name
                | moved\ \?\ "move"\ :\ "open"   # which of the two a tap was
                | kind | reason | action | count # narrowed or forwarded names
                | tapped\.reason                 # fixed name from resolveColumn
                | columns\.length                # count of drawn columns
                | tapped\.column\.points\.length # count of dots in the column
            )$""",
            re.X,
        )
        for call in _call_arguments(FOOD_PAGE, "traceSelection"):
            assert len(call) == 3, call
            for arg in call:
                assert allowed.match(arg), arg
        for call in _call_arguments(FOOD_PAGE, "release"):
            assert len(call) == 1, call
            assert allowed.match(call[0]) or call[0] == (
                '"page-" + eventKind(event)'
            ), call

    def test_legend_traces_carry_no_feast_name_or_count(self) -> None:
        # The legend trace is held to the same rule: a fixed action name and a
        # count of the feasts left on, never a feast name or a stock value.
        assert "function traceLegend(action, count) {" in FOOD_PAGE
        for call in _call_arguments(FOOD_PAGE, "traceLegend"):
            assert call == [
                'hidden ? "show" : "hide"',
                "visibleFeasts().length",
            ], call

    def test_traced_pointer_and_event_names_are_narrowed(self) -> None:
        # pointerType and type are reflected into the console, so both are
        # mapped onto a closed set of spec names first.
        assert "function pointerKind(event) {" in FOOD_PAGE
        assert "function eventKind(event) {" in FOOD_PAGE
        for helper in ("pointerKind", "eventKind"):
            body = FOOD_PAGE.split("function %s(event) {" % helper, 1)[1]
            body = body.split("\n  }", 1)[0]
            assert 'return "other";' in body
        assert (
            'if (kind === "mouse" || kind === "pen" || kind === "touch") {'
            in FOOD_PAGE
        )
        assert 'if (name === "pointerdown" || name === "wheel" ||' in FOOD_PAGE
        assert 'name === "keydown" || name === "blur" ||' in FOOD_PAGE
        assert 'name === "scroll" || name === "resize") {' in FOOD_PAGE

    def test_the_page_only_logs_through_its_sanitized_call_sites(self) -> None:
        # Every console call is a sanitized workflow trace, or one of the two
        # failures that log an error's type and message.
        assert re.findall(r"console\.\w+", FOOD_PAGE) == [
            "console.error",
            "console.debug",
            "console.debug",
            "console.debug",
            "console.debug",
            "console.debug",
        ]
        assert _call_arguments(FOOD_PAGE, "console.debug") == [
            ['"feast chart selection:"', "action", "reason", "count"],
            ['"feast chart mode:"', "mode", "count"],
            ['"feast chart range:"', "action", "reason", "days"],
            ['"feast chart legend:"', "action", "count"],
            ['"feast cost:"', "action", "outcome"],
        ]
        # The one error call is logFailure's, and every failure it is handed
        # is named by a fixed string.
        assert _call_arguments(FOOD_PAGE, "logFailure") == [
            ['what + " load"', "error"],
            ['"feast cost save"', "error"],
        ]
        assert [
            call[:3] for call in _call_arguments(FOOD_PAGE, "loadWindow")
        ] == [['"/api/food"', '"feast usage"', '"Could not load feast usage."']]

    def test_hover_geometry_uses_the_active_layout_metrics(self) -> None:
        # The hover was written against fixed chart constants that the mobile
        # layout replaced with metrics(). Any survivor is an undefined global
        # that throws inside renderChart and blanks the page, so none may
        # remain.
        for dead in (
            "VB_W",
            "VB_H",
            "PAD_TOP",
            "PAD_LEFT",
            "PAD_RIGHT",
            "PAD_BOTTOM",
            "PLOT_W",
            "PLOT_H",
        ):
            assert dead not in FOOD_PAGE
        # The hover reads the metrics its canvas was drawn with, so a
        # breakpoint flip cannot leave it measuring against the other layout.
        assert "var m = M;" in FOOD_PAGE

    def test_a_render_fault_is_reported_to_the_console(self) -> None:
        # render() runs inside the fetch chain, so a drawing fault surfaces as
        # the same generic message as a failed request. Logging the error type
        # keeps it traceable; no request, response or payload is logged.
        assert 'logFailure(what + " load", error);' in DASHBOARD_JS
        assert (
            'what + " failed:", error && error.name, error && error.message);'
            in DASHBOARD_JS
        )
        assert 'loadWindow("/api/food", "feast usage",' in FOOD_PAGE

    def test_table_pages_five_removals_at_a_time(self) -> None:
        assert "var TABLE_PAGE_SIZE = 5;" in FOOD_PAGE

    def test_dynamic_values_never_become_markup(self) -> None:
        # Like the calendar, feast names and rows are only ever set through
        # textContent or attributes, never innerHTML.
        assert "innerHTML" not in FOOD_PAGE


class TestFoodDailyCharts:
    """The five day-by-day charts below the stock graph."""

    def test_every_chart_has_its_own_box_status_and_legend(self) -> None:
        # Each is a card with a chart, a status line, and - except the total,
        # which sums the others - a legend of its own.
        for chart_id in (
            "usage-avg",
            "cost-avg",
            "cost-by-day",
            "total-cost",
            "cost-by-food",
        ):
            assert f'<div id="chart-{chart_id}" class="chart-box"></div>' in (
                FOOD_PAGE
            )
            assert f'<div id="status-{chart_id}" class="status-line"' in (
                FOOD_PAGE
            )
            expected = chart_id != "total-cost"
            assert (
                f'<div id="legend-{chart_id}" class="legend"' in FOOD_PAGE
            ) is expected

    def test_each_chart_names_the_value_it_plots(self) -> None:
        # A rolling average, a daily figure and a running total look alike
        # drawn and are not, so each heading has a line under it saying which
        # it is.
        for heading in (
            "<h2>Food usage &ndash; 7-day rolling average</h2>",
            "<h2>Food cost &ndash; 7-day rolling average</h2>",
            "<h2>Food cost by day</h2>",
            "<h2>Total food cost</h2>",
            "<h2>Food cost by food</h2>",
        ):
            assert heading in FOOD_PAGE
        assert FOOD_PAGE.count('<p class="chart-note">') == 5

    def test_the_charts_read_the_days_the_server_bucketed(self) -> None:
        # The averages are worked out over the week before the window, which
        # the page is never sent, so it plots what it is given rather than
        # deriving it.
        for reader in (
            "return day.used_avg;",
            "return day.cost_avg;",
            "return day.cost;",
        ):
            assert reader in FOOD_PAGE
        assert "function dayGrid() {" in FOOD_PAGE
        # The cost a day is charged is what the feasts eaten that day had
        # cost, worked out on the server; the price per feast the page used
        # to divide out of what was bought is gone.
        assert "unit_cost" not in FOOD_PAGE

    def test_a_day_with_no_answer_is_a_gap_rather_than_a_zero(self) -> None:
        # Every chart has a value on every day today, but one arriving
        # without one is left out of the line rather than drawn as zero.
        body = FOOD_PAGE.split("function perFeastSeries(spec) {", 1)[1]
        body = body.split("\n  }", 1)[0]
        assert 'if (typeof value !== "number") { return; }' in body

    def test_the_total_is_the_running_sum_of_the_drawn_feasts(self) -> None:
        # Switching a feast off answers "what did the rest cost?" rather than
        # leaving the total unchanged.
        body = FOOD_PAGE.split("function totalSeries(spec, grid) {", 1)[1]
        body = body.split("\n  }", 1)[0]
        assert "if (!visibleFeasts().length) { return []; }" in body
        assert "visibleFeasts().forEach(function (feast) {" in body
        assert "running += spent;" in body
        # The hover names the running total and what the day alone cost.
        assert (
            'formatCoins(running) + " (+" + formatCoins(spent) + ")"' in body
        )

    def test_cost_by_food_is_each_feasts_running_total(self) -> None:
        # The per-feast counterpart of the total: each line adds up what that
        # feast's eaten stock cost, and its hover names what the day added.
        spec = FOOD_PAGE.split('id: "cost-by-food",', 1)[1].split("}", 1)[0]
        assert "cumulative: true," in spec
        body = FOOD_PAGE.split("function perFeastSeries(spec) {", 1)[1]
        body = body.split("\n  }", 1)[0]
        assert "if (spec.cumulative) {" in body
        assert "running += value;" in body
        assert (
            'formatCoins(running) + " (+" + formatCoins(value) + ")"' in body
        )

    def test_the_days_cost_hover_names_only_the_cost(self) -> None:
        # The hover reads as the day's cost alone, not how it was worked out.
        spec = FOOD_PAGE.split('id: "cost-by-day",', 1)[1]
        spec = spec.split('id: "total-cost",', 1)[0]
        assert "return day.cost;" in spec
        assert "text:" not in spec
        assert "×" not in FOOD_PAGE

    def test_a_days_grid_covers_the_quiet_days_too(self) -> None:
        # A running total that skips a day reads as though the window were
        # shorter than it is.
        assert "var points = grid.map(function (t) {" in FOOD_PAGE
        assert "var spent = perDay[t] || 0;" in FOOD_PAGE

    def test_a_day_is_named_by_the_utc_date_the_server_cut_it_on(self) -> None:
        # Formatting it locally would show a reader west of Greenwich the day
        # before the one the figure belongs to.
        assert 'timeZone: "UTC"' in FOOD_PAGE
        assert "function formatDay(t) {" in FOOD_PAGE

    def test_money_axes_are_written_in_coins(self) -> None:
        assert "function formatCoinAxis(copper) {" in FOOD_PAGE
        assert "if (copper >= COPPER_PER_GOLD) {" in FOOD_PAGE
        assert "if (copper >= COPPER_PER_SILVER) {" in FOOD_PAGE
        assert 'left: spec.money ? base.left + 18 : base.left,' in FOOD_PAGE

    def test_an_axis_shows_the_decimals_its_own_step_needs(self) -> None:
        # A rolling average rarely lands on a whole feast, so an axis stepping
        # in fifths has to say so rather than labelling three gridlines "0".
        assert "function decimalsFor(step) {" in FOOD_PAGE
        assert "if (step >= 1) { return 0; }" in FOOD_PAGE
        assert "return value.toFixed(decimals);" in FOOD_PAGE

    def test_every_chart_starts_at_zero(self) -> None:
        # A day nothing was used or spent on is the reading these charts are
        # read for, so it sits on the floor rather than part-way up the axis.
        body = FOOD_PAGE.split("function dailyScale(series) {", 1)[1]
        body = body.split("\n  }", 1)[0]
        assert "var high = 0;" in body
        assert "if (!(high > 0)) { return { low: 0, high: 1, step: 1 }; }" in body
        assert "var step = niceStep(span, 5);" in body

    def test_a_redraw_releases_each_charts_hover_listeners(self) -> None:
        # The same teardown the stock chart keeps, one per daily chart, so a
        # pinned selection cannot outlive the canvas that opened it.
        assert "var detach = dailyHandles[spec.id];" in FOOD_PAGE
        assert "if (detach) { detach(); }" in FOOD_PAGE
        assert (
            "dailyHandles[spec.id] = attachHover(canvas, plotted, host, "
            "formatDay);" in FOOD_PAGE
        )

    def test_the_legend_switches_a_feast_off_on_every_chart(self) -> None:
        # There is one notion of which feasts the reader is looking at, so a
        # click redraws the stock chart and all five below it.
        assert "renderLegend();\n        renderChart();\n" \
            "        renderDailyCharts();" in FOOD_PAGE
        assert "if (legendBox) { renderLegend(legendBox); }" in FOOD_PAGE
        assert "renderDailyCharts();\n    renderTabs();" in FOOD_PAGE

    def test_a_line_is_drawn_only_between_neighbouring_days(self) -> None:
        # A day nothing was priced on has no cost per feast, so carrying the
        # line across it would assert a price on a day nobody bought
        # anything. The runs are split there and the dots are left to stand
        # on their own.
        assert (
            "if (previousDay !== null && point.t - previousDay > "
            "SECONDS_PER_DAY) {" in FOOD_PAGE
        )
        assert "runs.push(run);\n          run = [];" in FOOD_PAGE
        assert "runs.forEach(function (coords) {" in FOOD_PAGE
        assert "if (coords.length > 1) {" in FOOD_PAGE

    def test_a_saved_cost_re_reads_the_window_for_the_charts(self) -> None:
        # The daily cost charts are drawn from days the server bucketed and
        # averaged, so a price recorded in the dialog reaches them only
        # through another read - and the officer who saved it keeps the tab
        # and page they were working down.
        assert "refresh({ keepPlace: true });" in FOOD_PAGE
        assert "var keepPlace = !!(options && options.keepPlace);" in (
            FOOD_PAGE
        )
        assert (
            "if (!keepPlace) {\n          state.tablePage = 0;\n"
            "          state.additionPage = 0;\n        }" in FOOD_PAGE
        )

    def test_an_all_off_legend_says_so_on_the_daily_charts_too(self) -> None:
        # The total has no legend of its own, so it points at the ones it is
        # summing rather than at a legend that is not there.
        assert "function dailyStatusText(spec, plottedCount) {" in FOOD_PAGE
        assert (
            '"Every feast is switched off in the legends above."'
            in FOOD_PAGE
        )
        # A cost is charged as feasts are used, so a window nobody ate in has
        # nothing on any of the charts, costs included.
        assert FOOD_PAGE.count(
            'empty: "No feasts were used in this period.",'
        ) == 5

    def test_the_daily_charts_tuck_their_outermost_day_labels(self) -> None:
        # They label real days rather than calling drawTimeAxis, so they
        # set the same classes themselves. A window of one day puts its
        # only label mid-plot, where it stays centred.
        loop = FOOD_PAGE.split(
            "var ticks = Math.min(m.ticks, grid.length - 1);", 1
        )[1].split("canvas.appendChild(xLabel);", 1)[0]
        assert (
            'if (ticks > 0 && tick === 0) { xLabel.classList.add("first"); }'
            in loop
        )
        assert (
            'if (ticks > 0 && tick === ticks) '
            '{ xLabel.classList.add("last"); }' in loop
        )


class TestFoodAdditionsSection:
    """The Additions table and the cost editor an officer fills it in with."""

    def test_the_section_carries_its_own_tabs_and_pager(self) -> None:
        # An officer pricing a restock is reading a different question than
        # the removals above, so the section keeps its own feast and page.
        assert "<h2>Additions</h2>" in FOOD_PAGE
        assert '<div id="add-tabs" class="tabs"></div>' in FOOD_PAGE
        assert '<div id="add-table"></div>' in FOOD_PAGE
        assert '<div id="add-pager" class="pager"></div>' in FOOD_PAGE
        assert "activeAddition: 0, additionPage: 0," in FOOD_PAGE

    def test_the_table_names_its_six_columns(self) -> None:
        body = FOOD_PAGE.split("var ADDITION_COLUMNS = [", 1)[1]
        body = body.split("\n  ];", 1)[0]
        assert body.startswith("\n    TIME_COLUMN,")
        assert re.findall(r'heading: "(\w+)"|countColumn\("(\w+)"', body) == [
            ("User", ""), ("", "Added"), ("", "Remaining"), ("Cost", ""),
            ("Edit", ""),
        ]
        # Every heading but User's takes its column's class, so the counts
        # and the cost are headed at the right, over their figures.
        assert body.count("head: null,") == 1
        assert 'heading: "User",\n      head: null,' in body
        assert 'heading: "Cost",\n      className: "num",' in body
        count = FOOD_PAGE.split("function countColumn(heading, key) {", 1)[1]
        assert "      heading: heading,\n      className: \"num\"," in (
            count.split("\n  }", 1)[0]
        )
        assert 'heading: "Edit",\n      className: "actions",' in body

    def test_a_restock_nobody_has_priced_is_marked(self) -> None:
        # The tint is what an officer scans for, so the row carries a class
        # and the stylesheet gives it the light red behind it.
        assert (
            'return typeof row.cost === "number" ? null : "unpriced";'
            in FOOD_PAGE
        )
        assert 'var line = el("tr", spec.rowClass ? spec.rowClass(row) : null);' in (
            DASHBOARD_JS
        )
        assert (
            "table.additions tr.unpriced td "
            "{ background: rgba(231, 76, 60, 0.22); }"
        ) in FOOD_PAGE

    def test_the_edit_button_opens_the_cost_dialog(self) -> None:
        assert 'edit.setAttribute("aria-haspopup", "dialog");' in FOOD_PAGE
        assert 'edit.setAttribute("aria-label", "Edit cost");' in FOOD_PAGE
        assert "edit.appendChild(pencilIcon());" in FOOD_PAGE
        assert "openCostDialog(additionFeast(), row);" in FOOD_PAGE
        assert "costDialog.showModal();" in FOOD_PAGE

    def test_the_dialog_asks_for_gold_silver_and_copper_in_one_row(
        self,
    ) -> None:
        assert '<dialog id="cost-dialog"' in FOOD_PAGE
        row = FOOD_PAGE.split('<div class="cost-row">', 1)[1].split(
            "</div>", 1
        )[0]
        assert row.index('id="cost-gold"') < row.index('id="cost-silver"')
        assert row.index('id="cost-silver"') < row.index('id="cost-copper"')
        for unit in ("g", "s", "c"):
            assert (
                f'<span class="coin-unit" aria-hidden="true">{unit}</span>'
                in row
            )

    def test_a_blank_box_is_zero_and_a_zero_opens_blank(self) -> None:
        # Both halves of the same rule: nothing typed is nothing paid, and a
        # price that does not reach a unit leaves that box empty rather than
        # showing a 0 to delete.
        assert 'if (raw === "") { return 0; }' in FOOD_PAGE
        assert "var coins = splitCoins(cost);" in FOOD_PAGE
        assert (
            'costFields.gold.value = coins.gold ? String(coins.gold) : "";'
            in FOOD_PAGE
        )
        assert (
            'costFields.silver.value = coins.silver ? String(coins.silver) : "";'
            in FOOD_PAGE
        )
        assert (
            'costFields.copper.value = coins.copper ? String(coins.copper) : "";'
            in FOOD_PAGE
        )
        assert 'if (typeof cost !== "number") {' in FOOD_PAGE

    def test_a_price_is_refused_rather_than_rounded(self) -> None:
        assert "if (!/^[0-9]+$/.test(raw)) { return null; }" in FOOD_PAGE
        assert "var MAX_COST_COPPER = 2000000 * COPPER_PER_GOLD;" in FOOD_PAGE
        assert "if (total > MAX_COST_COPPER) {" in FOOD_PAGE

    def test_the_cost_is_saved_as_whole_copper(self) -> None:
        assert 'fetchJson("/api/food/cost", {' in FOOD_PAGE
        assert (
            "body: JSON.stringify({ log_id: addition.log_id, "
            "cost: read.cost })"
        ) in FOOD_PAGE
        assert (
            "var total = goldCoins * COPPER_PER_GOLD +\n"
            "      silverCoins * COPPER_PER_SILVER + copperCoins;"
        ) in FOOD_PAGE

    def test_a_reloaded_window_closes_the_dialog_over_it(self) -> None:
        # The rows the dialog was opened over have just been replaced.
        assert "closeCostDialog();\n        render();" in FOOD_PAGE

    def test_a_late_close_event_leaves_a_reopened_dialog_alone(self) -> None:
        # The close event is queued, so it can land after the dialog has been
        # opened again. Clearing the edit then would leave Save returning
        # early with nothing to save, so only a dialog still shut clears it.
        listener = FOOD_PAGE.split(
            'costDialog.addEventListener("close", function () {', 1
        )[1].split("\n  });", 1)[0]
        assert listener.strip() == (
            "if (!costDialog.open) { state.editing = null; }"
        )
        assert "if (!editing) { return; }" in FOOD_PAGE


class TestCustomRangePicker:
    """Every history dashboard offers the same picker, so they are all
    checked together."""

    def test_both_dashboards_offer_a_custom_range(self) -> None:
        for page in RANGE_DASHBOARDS:
            assert 'data-range="custom"' in page
            assert 'id="custom-start"' in page
            assert 'id="custom-end"' in page
            assert 'id="custom-apply"' in page

    def test_the_picker_stays_hidden_until_the_button_reveals_it(self) -> None:
        for page in RANGE_DASHBOARDS:
            assert ".custom {\n  display: none;" in page
            assert ".custom.open { display: flex; }" in page
            assert 'if (picked === "custom") {' in page
            assert (
                "toggleCustomPanel(!customPanel.classList.contains(\"open\"));"
            ) in page

    def test_a_picked_pair_covers_whole_local_days(self) -> None:
        # The window opens at midnight on the first day and closes on the last
        # second of the second, so one day picked twice is that whole day. The
        # day after is built from its own parts rather than added on in
        # seconds, because a local day is 23 or 25 hours long where clocks
        # change.
        for page in RANGE_DASHBOARDS:
            assert "var since = Math.floor(from.getTime() / 1000);" in page
            assert (
                "var until = Math.floor(nextDay(to).getTime() / 1000) - 1;"
            ) in page
            assert (
                "return new Date("
                "date.getFullYear(), date.getMonth(), date.getDate() + 1);"
            ) in page

    def test_a_range_that_cannot_be_drawn_is_named_not_fetched(self) -> None:
        for page in RANGE_DASHBOARDS:
            assert 'error: "Pick a start and an end date."' in page
            assert 'error: "The end date is before the start date."' in page
            assert 'error: "The start date is in the future."' in page
            # The refusal is traced, reaches the reader, and returns before
            # any request is made.
            refusal = page.split("if (picked.error) {", 1)[1]
            refusal = refusal.split("    }", 1)[0]
            assert 'traceRange("refuse", picked.reason, 0);' in refusal
            assert "customError.textContent = picked.error;" in refusal
            assert "return;" in refusal
            assert "fetch(" not in refusal

    def test_untouched_defaults_cover_the_window_in_whole_days(self) -> None:
        # The fields hold days and nothing finer, so the defaults are the
        # whole local days the drawn window falls inside rather than a copy of
        # it. Applying an untouched 24h default reads a few hours wider than
        # the button it came from, which is the right way to miss: the
        # narrower pair would drop hours the reader can already see.
        for page in RANGE_DASHBOARDS:
            assert "var span = windowSpan() || 24 * 60 * 60;" in page
            assert (
                "customStart.value = "
                "dayValue(new Date(today.getTime() - span * 1000));"
            ) in page
            assert "customEnd.value = dayValue(today);" in page

    def test_a_refused_range_is_traced_with_a_fixed_reason(self) -> None:
        # A refusal ends the workflow in the browser, without a request, so
        # this trace is the only place a console can say the reader asked for
        # a window and did not get one.
        for page in RANGE_DASHBOARDS:
            assert "function traceRange(action, reason, days) {" in page
            traced = _call_arguments(page, "traceRange")
            assert traced == [
                ['"refuse"', "picked.reason", "0"],
                [
                    '"apply"',
                    '"ok"',
                    "Math.round((picked.until - picked.since) / 86400)",
                ],
                [
                    '"reopen"',
                    'key === "custom" ? "dates" : "preset"',
                    "Math.round((until - since) / 86400)",
                ],
            ], traced
            # Every way pickedWindow can refuse names itself, so none of them
            # reaches the trace as an undefined reason.
            for reason in (
                '"no-dates"',
                '"backwards"',
                '"too-wide"',
                '"future-start"',
            ):
                assert "reason: %s" % reason in page

    def test_range_traces_carry_no_dates_the_reader_entered(self) -> None:
        # The trace is held to the same rule as the selection and legend ones:
        # a fixed action name, a fixed reason name and a count of days. The
        # picked dates and the sentence shown to the reader stay out of it.
        allowed = re.compile(
            r"""^(
                "(refuse|apply|ok|reopen)"
                | picked\.reason
                | 0
                | key\ ===\ "custom"\ \?\ "dates"\ :\ "preset"
                | Math\.round\(\(picked\.until\ -\ picked\.since\)\ /\ 86400\)
                | Math\.round\(\(until\ -\ since\)\ /\ 86400\)
            )$""",
            re.X,
        )
        for page in RANGE_DASHBOARDS:
            for call in _call_arguments(page, "traceRange"):
                assert len(call) == 3, call
                for arg in call:
                    assert allowed.match(arg), arg

    def test_the_first_load_asks_for_the_remembered_window(self) -> None:
        # No range until the server answers: naming one would write the
        # default over the choice the member made last time.
        for page in RANGE_DASHBOARDS:
            assert "range: null, data: null" in page
            assert "if (state.range === null) { return \"\"; }" in page
            assert (
                "adoptRange(payload.range, payload.since, payload.now);"
            ) in page

    def test_a_remembered_window_is_adopted_once_and_only_once(self) -> None:
        # The answer to a request that named a window is not a window to
        # adopt, so the reader's own dates are never rewritten under them.
        for page in (*RANGE_DASHBOARDS, PROFIT_PAGE):
            assert "function adoptRange(key, since, until) {" in page
            adopt = page.split("function adoptRange(key, since, until) {", 1)
            adopt = adopt[1].split("\n  }", 1)[0]
            assert "if (state.range !== null) { return; }" in adopt
            # A remembered pair of dates comes back with the panel open and
            # the fields holding the days it was picked for.
            assert "customStart.value = dayValue(new Date(since * 1000));" in (
                adopt
            )
            assert "customEnd.value = dayValue(new Date(until * 1000));" in (
                adopt
            )
            assert "toggleCustomPanel(true);" in adopt

    def test_the_picker_mirrors_the_servers_own_ceiling(self) -> None:
        for page in RANGE_DASHBOARDS:
            assert "var MAX_CUSTOM_DAYS = 366;" in page
        assert MAX_CUSTOM_WINDOW_SECONDS == 366 * 24 * 60 * 60

    def test_an_applied_pair_is_sent_as_epoch_seconds(self) -> None:
        for page in RANGE_DASHBOARDS:
            assert '"?range=custom&start=" +' in page
            assert (
                'encodeURIComponent(String(customWindow.since))'
            ) in page
        assert "fetchJson(path + rangeQuery())" in DASHBOARD_JS
        assert 'loadWindow("/api/food", ' in FOOD_PAGE
        assert "loadWindow(path, what, failure, function () {" in HISTORY_JS
        assert 'loadHistory("/api/roster", ' in ROSTER_PAGE
        assert 'loadHistory("/api/gold", ' in GOLD_PAGE
        assert 'loadWindow("/api/admin/events", ' in EVENTS_PAGE

    def test_axis_labels_follow_the_windows_width(self) -> None:
        # A custom window has no preset name to key the label format off, so
        # the span decides: about a day or less reads off the clock.
        for page in RANGE_DASHBOARDS:
            assert "if (windowSpan() <= 48 * 60 * 60) {" in page
            assert 'if (state.range === "24h") {' not in page


class TestDashboardChartModes:
    def test_regular_lines_are_the_default_and_the_header_toggle_is_shared(
        self,
    ) -> None:
        for page in (FOOD_PAGE, ROSTER_PAGE, GOLD_PAGE):
            assert 'id="chart-mode" class="chart-mode"' in page
            assert 'title="Regular line graph">╱</button>' in page
            assert "staircase: false" in page
            assert "state.staircase = !state.staircase;" in page
            assert 'state.staircase ? "⎿" : "╱"' in page
            assert "justify-content: space-between;" in page

    def test_staircase_vertices_are_only_added_in_staircase_mode(self) -> None:
        for page in (FOOD_PAGE, ROSTER_PAGE):
            assert "state.staircase &&" in page
        assert "if (state.staircase) {" in GOLD_PAGE

    def test_mode_changes_are_traced_without_chart_values(self) -> None:
        expectations = (
            (FOOD_PAGE, '"feast chart mode:"', "feasts().length"),
            (ROSTER_PAGE, '"roster chart mode:"', "points().length"),
            (GOLD_PAGE, '"gold chart mode:"', "points().length"),
        )
        for page, message, count in expectations:
            assert "function traceMode(mode, count) {" in page
            assert f"console.debug({message}, mode, count);" in page
            assert (
                "bindChartMode(function () { return " + count + "; }, "
            ) in page
        assert (
            'traceMode(state.staircase ? "staircase" : "regular", count());'
            in CHART_MODE_JS
        )

    def test_feast_mode_can_change_before_data_loads(self) -> None:
        handler = FOOD_PAGE.split(
            "bindChartMode(function () { return feasts().length; }, ", 1
        )[1].split("\n  });", 1)[0]
        assert "if (state.data) { renderChart(); }" in handler
        assert "renderChart();\n" not in handler.replace(
            "if (state.data) { renderChart(); }", ""
        )


class TestRosterChart:
    def test_hover_uses_both_pointer_coordinates(self) -> None:
        # Joins and leaves recorded moments apart sit almost on top of each
        # other horizontally, so picking by x alone made the dot a finger
        # actually landed on unreachable.
        assert "function nearestColumn(vbX, vbY)" in ROSTER_PAGE
        assert "var dx = point.x - vbX;" in ROSTER_PAGE
        assert "var dy = point.y - vbY;" in ROSTER_PAGE
        assert "nearestColumn(at.x, at.y)" in ROSTER_PAGE
        assert "nearestColumn(at.x)" not in ROSTER_PAGE


class TestRosterTable:
    def test_a_long_account_name_wraps_instead_of_widening_the_table(
        self,
    ) -> None:
        # A guild account name has no spaces to break at, so without this the
        # table grows past its card and carries the rest of the row off the
        # page. `anywhere` is what also shrinks the column's minimum width,
        # which is the width the table lays itself out from.
        assert "table.data-table td.name { overflow-wrap: anywhere; }" in (
            CHART_PAGE_STYLE
        )
        assert "table.changes td.by { overflow-wrap: anywhere; }" in ROSTER_PAGE
        assert 'className: "name",' in HISTORY_JS
        assert "fill: textFill(function (row) { return row.name; })" in (
            HISTORY_JS
        )
        assert ".chart-tooltip .tip-row .name { overflow-wrap: anywhere; }" in (
            ROSTER_PAGE
        )

    def test_a_phone_shows_the_change_as_its_dot_alone(self) -> None:
        # The word beside the dot says nothing the colour does not, and it
        # costs the account column width a phone has none of to spare.
        assert 'el("span", "change-label", kindOf(change.kind).label)' in (
            ROSTER_PAGE
        )
        mobile = ROSTER_PAGE[ROSTER_PAGE.index("@media (max-width: 640px)"):]
        assert "table.changes .change-label {" in mobile
        # Out of sight rather than out of the document, so a screen reader
        # still reads each row's change out.
        assert "clip-path: inset(50%);" in mobile
        assert "display: none" not in mobile.split(
            "table.changes .change-label {"
        )[1].split("}")[0]

    def test_the_lone_dot_sits_under_its_heading(self) -> None:
        # With only the dot left in the cell, the column is centred so it
        # reads as a column of dots; the heading carries the same class so
        # the two stay over each other.
        assert 'heading: "Change",\n      className: "change",' in ROSTER_PAGE
        # A column without a head of its own gives its heading its class.
        assert "var headClass = column.head === undefined" in DASHBOARD_JS
        mobile = ROSTER_PAGE[ROSTER_PAGE.rindex("@media (max-width: 640px)"):]
        assert "table.changes .change { text-align: center; }" in mobile
        assert "table.changes .change .dot { margin-right: 0; }" in mobile
        desktop = ROSTER_PAGE[: ROSTER_PAGE.rindex("@media (max-width: 640px)")]
        assert "text-align: center" not in desktop.replace(SHARED_STYLE, "")

    def test_the_desktop_layout_keeps_the_word(self) -> None:
        desktop = ROSTER_PAGE[: ROSTER_PAGE.index("@media (max-width: 640px)")]
        assert "change-label" not in desktop


class TestRosterPendingInvites:
    def test_the_section_is_on_the_page_with_its_own_heading(self) -> None:
        assert "<h2>Pending invites" in ROSTER_PAGE
        assert (
            "These accounts have been invited in-game but have not" in
            ROSTER_PAGE
        )
        assert 'id="pending"' in ROSTER_PAGE
        assert 'id="pending-status"' in ROSTER_PAGE

    def test_the_list_is_loaded_once_rather_than_per_range(self) -> None:
        # The invites are the guild's state now, not a window of history, so
        # the range buttons do not reload them.
        assert 'fetchJson("/api/pending")' in ROSTER_PAGE
        assert "function loadPending()" in ROSTER_PAGE
        assert "  loadPending();\n})();" in ROSTER_PAGE
        assert "loadPending" not in ROSTER_PAGE[
            ROSTER_PAGE.index("function refresh()"):
            ROSTER_PAGE.index("document.querySelectorAll(\"[data-range]\")")
        ]

    def test_an_unmatched_invite_says_so_instead_of_showing_a_blank(
        self,
    ) -> None:
        assert '"No application matched"' in ROSTER_PAGE
        assert 'el("td", "discord unmatched", matched' in ROSTER_PAGE
        assert "table.changes td.unmatched { color: var(--muted); }" in (
            ROSTER_PAGE
        )

    def test_an_empty_list_and_a_disabled_section_read_differently(
        self,
    ) -> None:
        # Nobody waiting is a fact about the guild; an unconfigured GW2 API is
        # a fact about the bot, and the reader is told which they are seeing.
        assert "No invites are waiting to be accepted." in ROSTER_PAGE
        assert "The pending invites are off until " in ROSTER_PAGE
        assert "Could not load the pending invites." in ROSTER_PAGE

    def test_the_disabled_section_names_the_settings_it_needs(self) -> None:
        # A feature that needs a setting says which /settings subcommand turns
        # it on, rather than sending the reader to the README for it.
        assert 'var missing = payload.missing || [];' in ROSTER_PAGE
        assert 'return "/settings " + name;' in ROSTER_PAGE

    def test_an_unread_forum_is_not_called_a_non_match(self) -> None:
        # Every row comes back unmatched when the application forum could not
        # be read, and saying "no application matched" there would assert
        # something the server never established.
        assert 'var matched = payload.matched !== false;' in ROSTER_PAGE
        assert '"Could not be checked"' in ROSTER_PAGE
        assert (
            "The Trial application forum could not be read in full, so an "
            in ROSTER_PAGE
        )

    def test_the_discord_column_survives_the_phone_layout(self) -> None:
        # The membership table hides its "By" column on a phone, and this
        # table's second column is the section's whole point, so it is not
        # that column.
        assert 'el("table", "data-table changes pending")' in ROSTER_PAGE
        assert 'el("td", "discord", invite.discord_name)' in ROSTER_PAGE
        # The table rules live in the last of the page's mobile blocks.
        mobile = ROSTER_PAGE[
            ROSTER_PAGE.rindex("@media (max-width: 640px)"):
            ROSTER_PAGE.index("</style>")
        ]
        assert "table.changes .by { display: none; }" in mobile
        assert "discord" not in mobile
        # A Discord display name is bounded like an account name, so a long
        # one wraps instead of widening the table.
        assert "table.changes td.discord { overflow-wrap: anywhere; }" in (
            ROSTER_PAGE
        )

    def test_each_invite_says_when_it_was_sent(self) -> None:
        # A short date is as much as the column has room for, so the rest of
        # the moment rides in the box it opens rather than being dropped.
        assert 'el("th", null, "Invite sent")' in ROSTER_PAGE
        assert "function inviteSentCell(sentAt)" in ROSTER_PAGE
        assert (
            'el("button", "tip-trigger", formatShortDate(sentAt))'
            in ROSTER_PAGE
        )
        assert "function formatShortDate(t)" in ROSTER_PAGE
        assert 'undefined, { month: "short", day: "numeric" });' in ROSTER_PAGE
        # Two words that must not be split across lines for the sake of three
        # characters, in a cell that positions the box it opens.
        assert (
            "table.changes td.invited { position: relative; "
            "white-space: nowrap; }" in ROSTER_PAGE
        )

    def test_the_box_opens_by_tap_and_keypress_as_well_as_hover(self) -> None:
        # A tooltip a mouse has to hover reaches nobody on a phone and nobody
        # working by keyboard, so the date is a button that opens the box on
        # a click, a tap or a keypress, and on a mouse's hover as before.
        assert "trigger.type = \"button\";" in ROSTER_PAGE
        assert 'trigger.addEventListener("click", function () {' in ROSTER_PAGE
        assert "showInviteTip(trigger, formatMomentWithAge(sentAt));" in (
            ROSTER_PAGE
        )
        assert 'if (isHoverPointer(event)) {' in ROSTER_PAGE
        # Tapping the date again closes the box it opened.
        assert "if (inviteTipTrigger === trigger) {" in ROSTER_PAGE
        assert 'hideInviteTip("toggle");' in ROSTER_PAGE
        # A screen reader is told about the box only while it is on screen.
        assert 'trigger.setAttribute("aria-describedby", inviteTip.id);' in (
            ROSTER_PAGE
        )
        assert 'inviteTip.setAttribute("role", "tooltip");' in ROSTER_PAGE

    def test_anything_but_the_box_itself_closes_it(self) -> None:
        # A press inside the box is someone reading it; everything else - a
        # press elsewhere, a scroll either way, a wheel, a key, a resize, or
        # the window losing focus - puts it away.
        assert "function dismissInviteTip(event)" in ROSTER_PAGE
        assert (
            "if (target && target.nodeType && inviteTip.contains(target)) "
            "{ return; }" in ROSTER_PAGE
        )
        for listener in [
            'document.addEventListener("pointerdown", dismissInviteTip, true)',
            'document.addEventListener("wheel", dismissInviteTip, true)',
            'document.addEventListener("scroll", dismissInviteTip, true)',
            'document.addEventListener("keydown", dismissInviteTip, true)',
            'window.addEventListener("blur", dismissInviteTip)',
            'window.addEventListener("resize", dismissInviteTip)',
        ]:
            assert listener + ";" in ROSTER_PAGE
            assert listener.replace("add", "remove") + ";" in ROSTER_PAGE
        # A press on a date is left to that date's own click, or the click
        # would reopen the box the press meant to dismiss.
        assert 'target.closest(".tip-trigger")' in ROSTER_PAGE
        # A redraw replaces the cell the box hangs off, so it goes first.
        assert 'hideInviteTip("redraw");' in ROSTER_PAGE

    def test_the_box_stays_on_screen_on_the_last_rows(self) -> None:
        # A box below the last row of a phone screen would hang off the
        # bottom, and scrolling it into view is not open to the reader
        # because scrolling is one of the things that puts it away.
        assert "function placeInviteTip(trigger)" in ROSTER_PAGE
        assert "placeInviteTip(trigger);" in ROSTER_PAGE
        assert "if (box.bottom <= viewport) { return; }" in ROSTER_PAGE
        assert (
            "if (cell.top - box.height >= 0) "
            '{ inviteTip.classList.add("above"); }' in ROSTER_PAGE
        )
        assert (
            ".cell-tip.above { top: auto; bottom: calc(100% - 0.25rem); }"
            in ROSTER_PAGE
        )

    def test_an_invitation_from_another_year_says_which(self) -> None:
        # An invitation can sit unanswered across New Year, and "Jun 17,
        # 9:30 PM" would then be read as this June rather than last.
        assert "function formatMomentWithYear(t)" in ROSTER_PAGE
        assert (
            "if (date.getFullYear() === new Date().getFullYear()) {"
            in ROSTER_PAGE
        )
        assert 'year: "numeric",' in ROSTER_PAGE
        assert 'return formatMomentWithYear(t) + " | " +' in ROSTER_PAGE

    def test_tip_tracing_carries_no_date_or_account(self) -> None:
        # Only a fixed action name and a narrowed event name reach the
        # console.
        assert 'console.debug("roster invite tip:", action, reason || "")' in (
            ROSTER_PAGE
        )
        assert 'hideInviteTip("page-" + eventKind(event));' in ROSTER_PAGE
        assert (
            'name === "scroll" || name === "resize") {' in ROSTER_PAGE
        )

    def test_the_box_reads_as_a_moment_and_an_age(self) -> None:
        # "Sep 20, 9:30 PM | 7 days ago": the same moment the membership
        # table's Time column shows, and how long ago it was.
        assert "function formatMomentWithAge(t)" in ROSTER_PAGE
        # The membership table's own moment, with a year added only when the
        # invitation is not from this one.
        assert "return formatMoment(t);" in ROSTER_PAGE
        assert 'return formatMomentWithYear(t) + " | " +' in ROSTER_PAGE
        assert (
            "formatAge(Math.max(0, Math.floor(Date.now() / 1000 - t)));"
            in ROSTER_PAGE
        )
        # Minutes, hours and days, and a singular unit counted as one.
        assert 'if (seconds < 60) { return "just now"; }' in ROSTER_PAGE
        assert 'countedAge(Math.floor(seconds / 60), "minute")' in ROSTER_PAGE
        assert 'countedAge(Math.floor(seconds / 3600), "hour")' in ROSTER_PAGE
        assert 'countedAge(Math.floor(seconds / 86400), "day")' in ROSTER_PAGE
        assert (
            'return value + " " + unit + (value === 1 ? "" : "s") + " ago";'
            in ROSTER_PAGE
        )

    def test_an_invitation_with_no_recorded_event_is_not_given_a_date(
        self,
    ) -> None:
        # The guild log only reaches so far back, and a date drawn from
        # somewhere else would be an assertion the server never made.
        assert (
            'row.appendChild(typeof invite.invited_at === "number"'
            in ROSTER_PAGE
        )
        assert 'el("td", "invited undated", "Unknown")' in ROSTER_PAGE
        assert "table.changes td.undated { color: var(--muted); }" in (
            ROSTER_PAGE
        )

    def test_tracing_carries_no_account_or_discord_name(self) -> None:
        # Only a fixed action name and a row count reach the console.
        assert 'console.debug("roster pending invites:", action, count)' in (
            ROSTER_PAGE
        )
        assert (
            'tracePending(matched ? "render" : "unmatched", invites.length)'
            in ROSTER_PAGE
        )
        assert 'tracePending("unavailable", missing.length)' in ROSTER_PAGE


class TestGoldPage:
    def test_coin_values_match_the_profit_pages_spaced_denominations(self) -> None:
        assert GOLD_PAGE.count(compact_script(COIN_JS)) == 1
        assert "function formatCoins(copper)" in COIN_JS
        assert 'parts.push(coins.gold.toLocaleString() + "g")' in COIN_JS
        assert 'parts.push(coins.silver + "s")' in COIN_JS
        assert 'parts.push(coins.copper + "c")' in COIN_JS
        assert 'return parts.join(" ");' in COIN_JS
        assert "formatGold" not in GOLD_PAGE

    def test_axis_keeps_compact_coin_labels_inside_its_margin(self) -> None:
        assert "function formatAxisCoins(copper)" in GOLD_PAGE
        assert (
            "function (value) { return formatAxisCoins(value * COPPER_PER_GOLD); }"
            in GOLD_PAGE
        )
        assert "return formatCoins(value * COPPER_PER_GOLD)" not in GOLD_PAGE
        # A bank in six figures of gold outgrows the fixed margin, so the
        # margin is widened to the labels rather than cutting them off at
        # the edge of the viewBox. It is only ever widened, and the widening
        # lands before the first coordinate reads it.
        assert "var Y_LABEL_CHAR_WIDTH = 6.6;" in GOLD_PAGE
        assert (
            "M.left = Math.max(M.left, "
            "Math.ceil(widest * Y_LABEL_CHAR_WIDTH) + 10);"
        ) in GOLD_PAGE
        chart = GOLD_PAGE.split("function renderChart() {", 1)[1]
        assert chart.index("M.left = Math.max(M.left,") < chart.index(
            "drawGrid(canvas, state.scale,"
        )

    def test_table_amount_is_only_an_ascii_sign_and_value(self) -> None:
        assert 'operation === "withdraw" ? "-" : "+"' in GOLD_PAGE
        assert 'el("span", "amount-label"' not in GOLD_PAGE
        assert 'el("span", "dot")' not in GOLD_PAGE

    def test_hover_uses_both_pointer_coordinates(self) -> None:
        assert "function nearestColumn(vbX, vbY)" in GOLD_PAGE
        assert "var dx = point.x - vbX;" in GOLD_PAGE
        assert "var dy = point.y - vbY;" in GOLD_PAGE
        assert "nearestColumn(at.x, at.y)" in GOLD_PAGE

    def test_movements_in_a_minute_share_one_cumulative_dot_and_tooltip(
        self,
    ) -> None:
        assert "function movementMinutes()" in GOLD_PAGE
        assert "Math.floor(movement.t / 60) * 60" in GOLD_PAGE
        assert "minute.after = movement.after;" in GOLD_PAGE
        assert "minute.movements.push(movement);" in GOLD_PAGE
        assert "movementMinutes().forEach(function (minute)" in GOLD_PAGE
        assert "emphasized.movements.forEach(function (movement)" in GOLD_PAGE

    def test_grouped_dot_and_hover_use_the_combined_balance_change(self) -> None:
        assert "netChangeColor(previousCoins, minute.after)" in GOLD_PAGE
        assert "drawDot(canvas, point.x, point.y, 4, point.color);" in GOLD_PAGE
        assert "ringColor: function (point) { return point.color; }" in GOLD_PAGE
        assert "finalMovement" not in GOLD_PAGE

    def test_balance_line_uses_only_combined_minute_points(self) -> None:
        assert "var linePoints = [{ t: points()[0].t" in GOLD_PAGE
        assert "plotted.forEach(function (point)" in GOLD_PAGE
        assert "linePoints.slice(1).forEach(function (point, index)" in GOLD_PAGE
        assert "netChangeColor(previous.coins, point.coins)" in GOLD_PAGE

    def test_balance_segments_are_painted_before_combined_dots(self) -> None:
        segment_loop = GOLD_PAGE.index(
            "linePoints.slice(1).forEach(function (point, index)"
        )
        dot_loop = GOLD_PAGE.index('plotted.forEach(function (point) {', segment_loop)
        assert segment_loop < dot_loop
        assert "drawLine(canvas, coords," in GOLD_PAGE[segment_loop:dot_loop]
        assert "drawDot(canvas, point.x, point.y, 4," in GOLD_PAGE[dot_loop:]

    def test_legend_describes_net_balance_changes(self) -> None:
        assert 'label: "Increase"' in GOLD_PAGE
        assert 'label: "Decrease"' in GOLD_PAGE
        assert '{ color: "#D9D9D9", label: "Net Zero" }' in GOLD_PAGE
        legend = GOLD_PAGE.split("function renderLegend()", 1)[1].split(
            "function renderTotals()", 1
        )[0]
        assert "renderKeyLegend(NET_CHANGES);" in legend
        assert "OPERATION_ORDER" not in GOLD_PAGE

    def test_net_zero_lines_and_dots_use_the_neutral_legend_colour(self) -> None:
        colour_picker = GOLD_PAGE.split(
            "function netChangeColor(before, after)", 1
        )[1].split("function movements()", 1)[0]
        assert "if (after === before) { return NET_CHANGES[2].color; }" in (
            colour_picker
        )

    def test_minute_grouping_restores_tied_api_order(self) -> None:
        assert "movements().slice().reverse().forEach(function (movement)" in (
            GOLD_PAGE
        )
        assert "left.t - right.t" not in GOLD_PAGE


class TestEventsPage:
    def test_the_page_fetches_its_own_api(self) -> None:
        assert 'loadWindow("/api/admin/events", ' in EVENTS_PAGE
        # /api/events is the calendar's, and nothing about it is drawn here.
        assert '"/api/events' not in EVENTS_PAGE

    def test_every_asked_for_figure_has_its_place(self) -> None:
        for element in (
            'id="tile-runs"',
            'id="tile-time"',
            'id="tile-participants"',
            'id="tile-commander"',
            'id="chart"',
            'id="commanders-table"',
            'id="mentees-table"',
            'id="no-mentee-table"',
            'id="no-requirements-table"',
        ):
            assert element in EVENTS_PAGE
        for heading in (
            "Cumulative event runs",
            "Event runs by commander",
            "Mentees",
            "Events without a mentee",
            "Events with no requirements",
        ):
            assert f"<h2>{heading}</h2>" in EVENTS_PAGE

    def test_placeholders_are_dashes_rather_than_escape_text(self) -> None:
        # Markup outside the script cannot read a JavaScript escape, so the
        # tiles' empty state is written as an entity.
        markup = EVENTS_PAGE.split("<script>", 1)[0]
        assert "\\u2014" not in markup
        assert markup.count(">&mdash;</div>") == 4

    def test_the_line_is_a_staircase_from_zero_across_the_window(
        self,
    ) -> None:
        chart = EVENTS_PAGE.split("function renderChart()", 1)[1].split(
            "function isHoverPointer(event)", 1
        )[0]
        assert "vertex(state.data.since, 0);" in chart
        assert "vertex(point.t, previous);" in chart
        assert "vertex(point.t, point.count);" in chart
        assert "vertex(state.data.now, previous);" in chart

    def test_the_axis_counts_whole_runs_from_zero(self) -> None:
        assert "return { low: 0, high: step * Math.ceil(high / step)" in (
            EVENTS_PAGE
        )
        # A count has no fractions, so the shared step is held to one run.
        assert "var step = Math.max(1, niceStep(high, 4));" in EVENTS_PAGE

    def test_an_unknown_all_time_count_is_not_shown_as_none(self) -> None:
        assert "row.completed_all_time === null" in EVENTS_PAGE
        assert 'cell.classList.add("unknown");' in EVENTS_PAGE

    def test_hover_and_tap_select_the_nearest_run(self) -> None:
        assert 'overlay.addEventListener("pointermove"' in EVENTS_PAGE
        assert 'overlay.addEventListener("pointerdown"' in EVENTS_PAGE
        # Every run is its own column and the nearest dot is picked in both
        # directions, so two runs minutes apart are told apart by height.
        assert "return { t: point.t, x: point.x, points: [point] };" in (
            CHART_HOVER_JS
        )
        hover = EVENTS_PAGE.split("function attachHover(canvas, plotted) {", 1)[1]
        hover = hover.split("\n  }", 1)[0]
        assert "attachChartHover(canvas, pointColumns(plotted), {" in hover
        assert "nearestByX" not in hover
        # A redraw drops the previous chart's page-level listeners.
        assert "if (detachHover) { detachHover(); detachHover = null; }" in (
            EVENTS_PAGE
        )

    def test_the_page_only_logs_through_its_sanitized_call_sites(self) -> None:
        assert re.findall(r"console\.\w+", EVENTS_PAGE) == [
            "console.error",
            "console.debug",
            "console.debug",
        ]
        assert _call_arguments(EVENTS_PAGE, "console.debug") == [
            ['"events chart selection:"', "action", "reason", "count"],
            ['"events chart range:"', "action", "reason", "days"],
        ]
        assert _call_arguments(EVENTS_PAGE, "logFailure") == [
            ['what + " load"', "error"],
        ]

    def test_dynamic_values_never_become_markup(self) -> None:
        assert "innerHTML" not in EVENTS_PAGE
        assert "insertAdjacentHTML" not in EVENTS_PAGE

    def test_the_commander_table_is_just_commander_and_count(self) -> None:
        tables = EVENTS_PAGE.split("function renderTables()", 1)[1].split(
            "function render()", 1
        )[0]
        commanders = tables.split('renderTable("commanders"', 1)[1].split(
            "renderTable(", 1
        )[0]
        assert re.findall(r"heading: \"(\w+)\"", commanders) == ["Count"]
        assert "COMMANDER_COLUMN," in commanders
        assert "formatCount(row.runs)" in commanders

    def test_a_partial_commander_list_says_so(self) -> None:
        # Commanders who led nothing can only be listed from Discord's member
        # list, so a table without them must not read as if they had none.
        assert "data.commanders_complete === false" in EVENTS_PAGE
        assert 'id="commanders-note"' in EVENTS_PAGE

    def test_an_empty_window_does_not_claim_every_run_passed(self) -> None:
        tables = EVENTS_PAGE.split("function renderTables()", 1)[1].split(
            "function render()", 1
        )[0]
        assert "var noRuns = !data.runs;" in tables
        assert (
            "noRuns\n        ? NO_RUNS_TEXT\n"
            '        : "Every run in this period offered a mentee slot.",'
        ) in tables
