import unittest
import tempfile
import os
import requests
from unittest.mock import Mock, patch
from datetime import datetime
from zoneinfo import ZoneInfo

from bot import load_translation_cache, save_translation_cache, classify, collect, fetch_rockstar_posts, get_weekly_source, is_current_source_block, is_gta_online_post, is_preview_content, is_editorial_noise, item_matches_week, parse_rockstar_date, parse_source_window, weekly_window, ROCKSTAR_MAX_POSTS, split_translation_segments, translate_text, create_report, TranslationError, split_discord_messages, send_to_discord

TZ = ZoneInfo("Europe/Berlin")


class DiscordDeliveryTests(unittest.TestCase):
    def test_long_report_is_split_at_discord_limit(self):
        messages = split_discord_messages("A" * 1500 + "\n" + "B" * 1000)
        self.assertEqual(len(messages), 2)
        self.assertTrue(all(len(message) <= 2000 for message in messages))

    @patch("bot.requests.post")
    def test_report_is_sent_with_bot_auth_and_mentions_disabled(self, post):
        response = Mock()
        response.raise_for_status.return_value = None
        post.return_value = response

        send_to_discord("SIGNAL-REPORT Testmeldung", "secret-token", "123456789")

        post.assert_called_once()
        self.assertEqual(
            post.call_args.kwargs["headers"]["Authorization"],
            "Bot secret-token",
        )
        self.assertEqual(
            post.call_args.kwargs["json"]["allowed_mentions"],
            {"parse": []},
        )


class TranslationCacheTests(unittest.TestCase):
    def test_translation_cache_survives_reload(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "translation_cache.json")
            original = {"Double GTA$ this week": "Doppelte GTA$ diese Woche"}
            save_translation_cache(original, path)
            self.assertEqual(load_translation_cache(path), original)


class TranslationTests(unittest.TestCase):
    def test_long_paragraph_is_split_below_api_byte_limit(self):
        parts = split_translation_segments(" ".join(["GTA Online update"] * 40))
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(part.encode("utf-8")) <= 500 for part in parts))

    @patch("bot.requests.get")
    def test_translates_one_segment_to_german(self, get):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "responseStatus": 200,
            "responseData": {"translatedText": "Doppelte GTA$ für Missionen."},
        }
        get.return_value = response

        result = translate_text("Double GTA$ for missions.", cache={}, budget=[0])

        self.assertEqual(result, "Doppelte GTA$ für Missionen.")
        get.assert_called_once()
        self.assertEqual(get.call_args.kwargs["params"]["langpair"], "en|de")

    @patch("bot.requests.get")
    def test_aborts_translation_when_service_fails(self, get):
        get.side_effect = requests.RequestException("offline")

        with self.assertRaises(TranslationError):
            translate_text("Double GTA$ for missions.", cache={}, budget=[0])
        get.assert_called_once()

    def test_aborts_translation_when_report_budget_is_exceeded(self):
        with self.assertRaises(TranslationError):
            translate_text("Double GTA$ for missions.", cache={}, budget=[4500])

    def test_report_can_use_injected_translator_without_network(self):
        source = {
            "name": "Rockstar Newswire",
            "blocks": [{
                "text": "Earn double GTA$ on all featured missions this week.",
                "context": ["Rockstar Newswire", "Weekly Bonuses"],
                "preview": False,
            }],
        }
        report = create_report(
            [source],
            now=datetime(2026, 12, 24, 12, 0, tzinfo=TZ),
            translator=lambda value: "DE: " + value,
        )
        self.assertIn("DE: Earn double GTA$", report)
        self.assertNotIn("Rockstar Newswire > Weekly Bonuses", report)


class ReportLimitTests(unittest.TestCase):
    def test_max_items_is_a_global_report_limit(self):
        blocks = []
        for number in range(6):
            blocks.append({
                "text": f"Earn double GTA$ on featured missions number {number} this week.",
                "context": ["Weekly Bonuses"],
                "preview": False,
            })
        for number in range(6):
            blocks.append({
                "text": f"Claim free reward number {number} in GTA Online this week.",
                "context": ["Free Offers"],
                "preview": False,
            })
        blocks.append({
            "text": "Get 30% off selected vehicles this week.",
            "context": ["Discounts"],
            "preview": False,
        })

        translated = []
        report = create_report(
            [{"name": "GTA BOOM", "blocks": blocks}],
            now=datetime(2026, 12, 24, 12, 0, tzinfo=TZ),
            translator=lambda value: translated.append(value) or "DE: " + value,
        )

        self.assertEqual(len(translated), 12)
        self.assertNotIn("30% off selected vehicles", report)


class WeeklyWindowTests(unittest.TestCase):
    def test_christmas_rotation_starts_on_december_23(self):
        start, end = weekly_window(datetime(2026, 12, 24, 12, 0, tzinfo=TZ))
        self.assertEqual(start, datetime(2026, 12, 23, 0, 0, tzinfo=TZ))
        self.assertEqual(end, datetime(2026, 12, 30, 0, 0, tzinfo=TZ))

    def test_new_year_rotation_starts_on_december_30(self):
        start, end = weekly_window(datetime(2026, 12, 31, 12, 0, tzinfo=TZ))
        self.assertEqual(start, datetime(2026, 12, 30, 0, 0, tzinfo=TZ))
        self.assertEqual(end, datetime(2027, 1, 7, 0, 0, tzinfo=TZ))

    def test_normal_thursday_starts_new_week(self):
        start, end = weekly_window(datetime(2027, 1, 7, 12, 0, tzinfo=TZ))
        self.assertEqual(start, datetime(2027, 1, 7, 0, 0, tzinfo=TZ))
        self.assertEqual(end, datetime(2027, 1, 14, 0, 0, tzinfo=TZ))



class SourceWindowTests(unittest.TestCase):
    def test_current_explicit_date_range_is_parsed(self):
        window = parse_source_window(
            "GTA Online Weekly Update: December 23, 2026 – December 29, 2026",
            datetime(2026, 12, 24, 12, 0, tzinfo=TZ),
        )
        self.assertEqual(
            window,
            (
                datetime(2026, 12, 23, 0, 0, tzinfo=TZ),
                datetime(2026, 12, 30, 0, 0, tzinfo=TZ),
            ),
        )

    def test_expired_date_range_is_rejected(self):
        window = parse_source_window(
            "GTA Online Weekly Update: December 17, 2026 – December 22, 2026",
            datetime(2026, 12, 24, 12, 0, tzinfo=TZ),
        )
        self.assertIsNone(window)


    def test_gta_boom_live_hub_confirms_period_from_explicit_live_until_date(self):
        window = parse_source_window(
            "Offers live until Jan 6, 2027. GTA Online Weekly Hub. "
            "Everything live in GTA Online right now, with the end date on every card.",
            datetime(2026, 12, 27, 12, 0, tzinfo=TZ),
        )
        self.assertEqual(
            window,
            (
                datetime(2026, 12, 23, 0, 0, tzinfo=TZ),
                datetime(2026, 12, 30, 0, 0, tzinfo=TZ),
            ),
        )

    def test_current_dated_gtabase_title_confirms_current_week(self):
        window = parse_source_window(
            "GTA Online Weekly Update (December 24, 2026), Bonuses & Discounts",
            datetime(2026, 12, 24, 12, 0, tzinfo=TZ),
        )
        self.assertEqual(
            window,
            (
                datetime(2026, 12, 23, 0, 0, tzinfo=TZ),
                datetime(2026, 12, 30, 0, 0, tzinfo=TZ),
            ),
        )

    def test_old_dated_gtabase_title_is_rejected(self):
        window = parse_source_window(
            "GTA Online Weekly Update (December 23, 2026), Bonuses & Discounts",
            datetime(2026, 12, 24, 12, 0, tzinfo=TZ),
        )
        self.assertIsNone(window)

    def test_unrelated_or_ambiguous_dates_are_rejected(self):
        window = parse_source_window(
            "Latest news updated December 23, 2026",
            datetime(2026, 12, 24, 12, 0, tzinfo=TZ),
        )
        self.assertIsNone(window)

class RockstarBatchFetchTests(unittest.TestCase):
    @patch("bot.requests.post")
    def test_requests_large_newsire_batch_without_page_parameter(self, post):
        response = Mock()
        response.status_code = 200
        response.json.return_value = {
            "data": {"posts": {"results": [{"title": "GTA Online update"}]}}
        }
        post.return_value = response

        posts, last_response = fetch_rockstar_posts()

        self.assertEqual(len(posts), 1)
        self.assertIs(last_response, response)
        post.assert_called_once()
        variables = post.call_args.kwargs["json"]["variables"]
        self.assertEqual(variables["locale"], "en_us")
        self.assertEqual(variables["limit"], ROCKSTAR_MAX_POSTS)
        self.assertNotIn("page", variables)
        self.assertNotIn("$page", post.call_args.kwargs["json"]["query"])

    @patch("bot.requests.post")
    def test_rejects_graphql_errors(self, post):
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"errors": [{"message": "bad query"}]}
        post.return_value = response

        with self.assertRaises(RuntimeError):
            fetch_rockstar_posts()

    @patch("bot.requests.post")
    def test_rejects_missing_results_list(self, post):
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"data": {"posts": {}}}
        post.return_value = response

        with self.assertRaises(RuntimeError):
            fetch_rockstar_posts()


class RockstarGameFilterTests(unittest.TestCase):
    def test_accepts_explicit_gta_online_title(self):
        self.assertTrue(is_gta_online_post("GTA Online Weekly Update"))

    def test_accepts_gta_online_slug_when_title_is_generic(self):
        self.assertTrue(is_gta_online_post("Weekly Update", "/gta-online/news/example"))

    def test_rejects_gta_plus_without_gta_online_reference(self):
        self.assertFalse(is_gta_online_post("GTA+ Members Get New Benefits"))

    def test_rejects_gta_vi(self):
        self.assertFalse(is_gta_online_post("Grand Theft Auto VI Trailer"))

    def test_rejects_red_dead(self):
        self.assertFalse(is_gta_online_post("Red Dead Online Update"))


class RockstarDateTests(unittest.TestCase):
    def test_rockstar_date_format_is_parsed(self):
        parsed = parse_rockstar_date("12/23/26, 3:00 PM")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.year, 2026)
        self.assertEqual(parsed.month, 12)
        self.assertEqual(parsed.day, 23)

    def test_rockstar_display_date_keeps_timezone_unknown(self):
        parsed = parse_rockstar_date("12/23/26, 3:00 PM")
        self.assertIsNone(parsed.tzinfo)

    def test_iso_date_with_timezone_is_parsed(self):
        parsed = parse_rockstar_date("2026-12-23T15:00:00Z")
        self.assertIsNotNone(parsed.tzinfo)
        self.assertEqual(parsed.hour, 16)

    def test_iso_date_without_timezone_stays_naive(self):
        parsed = parse_rockstar_date("2026-12-23T15:00:00")
        self.assertIsNone(parsed.tzinfo)

    def test_invalid_date_is_ignored(self):
        self.assertIsNone(parse_rockstar_date("not a date"))


class SourcePriorityTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 24, 12, 0, tzinfo=TZ)
        self.current_window = weekly_window(self.now)

    def test_gtabase_is_not_loaded_when_gta_boom_has_current_window(self):
        fetch_page = Mock(return_value={
            "name": "GTA BOOM",
            "blocks": [],
            "window": self.current_window,
        })
        result = get_weekly_source(fetch_page, now=self.now)
        self.assertEqual(result["name"], "GTA BOOM")
        fetch_page.assert_called_once_with(
            "GTA BOOM",
            "https://www.gtaboom.com/gta-online-weekly-updates",
        )

    def test_gtabase_is_used_when_gta_boom_fails(self):
        fetch_page = Mock(side_effect=[
            None,
            {
                "name": "GTABase",
                "blocks": [],
                "window": self.current_window,
            },
        ])
        result = get_weekly_source(fetch_page, now=self.now)
        self.assertEqual(result["name"], "GTABase")
        self.assertEqual(fetch_page.call_count, 2)
        fetch_page.assert_any_call(
            "GTABase",
            "https://www.gtabase.com/gta-online/weekly-update-bonuses-discounts",
        )

    def test_stale_weekly_page_is_rejected(self):
        stale_window = (
            datetime(2026, 12, 17, 0, 0, tzinfo=TZ),
            datetime(2026, 12, 23, 0, 0, tzinfo=TZ),
        )
        fetch_page = Mock(side_effect=[
            {"name": "GTA BOOM", "blocks": [], "window": stale_window},
            {"name": "GTABase", "blocks": [], "window": stale_window},
        ])
        result = get_weekly_source(fetch_page, now=self.now)
        self.assertIsNone(result)
        self.assertEqual(fetch_page.call_count, 2)


class PreviewContentTests(unittest.TestCase):
    def test_editorial_disclaimer_is_not_a_preview(self):
        self.assertFalse(is_preview_content(
            "Individual dates and payout rates are not confirmed."
        ))

    def test_confirmed_announcement_remains_a_preview(self):
        self.assertTrue(is_preview_content(
            "GTA Online: New bonuses coming this week"
        ))


class EditorialNoiseTests(unittest.TestCase):
    def test_long_multi_week_summary_is_rejected(self):
        from bot import is_editorial_noise, MAX_BLOCK_CHARS
        summary = "GTA Online weekly update details " * 30
        self.assertGreater(len(summary), MAX_BLOCK_CHARS)
        self.assertTrue(is_editorial_noise(summary))

    def test_generic_page_intro_is_rejected(self):
        from bot import is_editorial_noise
        self.assertTrue(is_editorial_noise(
            "On this page, you can always stay up to date with the latest GTA Online weekly update."
        ))

    def test_navigation_heading_is_rejected(self):
        from bot import is_editorial_noise
        self.assertTrue(is_editorial_noise("GTA$ & RP Bonuses"))

    def test_short_fragment_is_rejected(self):
        from bot import is_editorial_noise
        self.assertTrue(is_editorial_noise("Main Info"))

    def test_real_offer_is_not_editorial_noise(self):
        from bot import is_editorial_noise
        self.assertFalse(is_editorial_noise("Pizza This... pays 5x GTA$ and RP this week."))

    def test_heading_context_does_not_turn_generic_text_into_bonus(self):
        self.assertIsNone(classify(
            "This page is updated every week with the latest information.",
            ["Rockstar Newswire", "GTA Online Weekly Update", "Weekly Bonuses"],
        ))


class ClassificationContextTests(unittest.TestCase):
    def test_rockstar_section_heading_classifies_article_paragraph(self):
        category = classify(
            "Earn double GTA$ on all featured missions this week.",
            ["Rockstar Newswire", "GTA Online Weekly Update", "Weekly Bonuses"],
        )
        self.assertEqual(category, "💰 Boni und GTA$ / RP")


class CurrentSectionFilterTests(unittest.TestCase):
    def test_gta_boom_available_now_section_is_kept(self):
        self.assertTrue(is_current_source_block(
            "GTA BOOM",
            {"context": ["GTA Online Weekly Hub", "Available now"]},
        ))

    def test_gta_boom_event_lineup_section_is_kept(self):
        self.assertTrue(is_current_source_block(
            "GTA BOOM",
            {"context": ["GTA Online Weekly Hub", "Event lineup"]},
        ))

    def test_gta_boom_announced_boosts_are_excluded(self):
        self.assertFalse(is_current_source_block(
            "GTA BOOM",
            {"context": ["GTA Online Weekly Hub", "Announced boosts"]},
        ))

    def test_gta_plus_monthly_section_is_excluded(self):
        self.assertFalse(is_current_source_block(
            "GTA BOOM",
            {"context": ["GTA Online Weekly Hub", "GTA+ monthly benefits"]},
        ))

    def test_gtabase_exact_current_week_section_is_kept(self):
        window = weekly_window(datetime(2026, 12, 27, 12, 0, tzinfo=TZ))
        self.assertTrue(is_current_source_block(
            "GTABase",
            {"context": ["This Week's GTA Online Bonuses & Discount",
                         "GTA Online Weekly Update (December 23 - December 29)",
                         "GTA$ & RP Bonuses"]},
            window,
        ))

    def test_gtabase_overlapping_multiweek_event_section_is_kept(self):
        window = weekly_window(datetime(2026, 12, 27, 12, 0, tzinfo=TZ))
        self.assertTrue(is_current_source_block(
            "GTABase",
            {"context": ["GTA Online Weekly Update (December 27, 2026), Bonuses & Discounts",
                         "GTA Online Weekly Update (December 17 - January 6)",
                         "GTA$ & RP Bonuses"]},
            window,
        ))

    def test_gtabase_previous_rotation_section_is_excluded(self):
        window = weekly_window(datetime(2026, 12, 27, 12, 0, tzinfo=TZ))
        self.assertFalse(is_current_source_block(
            "GTABase",
            {"context": ["GTA Online Weekly Update (December 17 - December 22)"]},
            window,
        ))

    def test_gtabase_future_rotation_section_is_excluded(self):
        window = weekly_window(datetime(2026, 12, 27, 12, 0, tzinfo=TZ))
        self.assertFalse(is_current_source_block(
            "GTABase",
            {"context": ["GTA Online Weekly Update (December 30 - January 6)"]},
            window,
        ))

    def test_gtabase_monthly_gta_plus_section_is_excluded(self):
        self.assertFalse(is_current_source_block(
            "GTABase",
            {"context": ["GTA+ Members This Month", "Free Benefits"]},
        ))

    def test_gtabase_next_week_section_is_excluded(self):
        self.assertFalse(is_current_source_block(
            "GTABase",
            {"context": ["Next Week", "Weekly Challenge"]},
        ))

    def test_gtabase_previous_week_section_is_excluded(self):
        self.assertFalse(is_current_source_block(
            "GTABase",
            {"context": ["Previous Week", "Weekly Challenge"]},
        ))

    def test_gtabase_unscoped_block_is_excluded(self):
        self.assertFalse(is_current_source_block(
            "GTABase",
            {"text": "Pizza pays 5x GTA$ this week.", "context": []},
        ))

    def test_gtabase_monthly_gta_plus_section_is_excluded(self):
        self.assertFalse(is_current_source_block(
            "GTABase",
            {"text": "Free for GTA+ members: Widowmaker and Railgun.",
             "context": ["This Week's GTA Online Bonuses", "Free Offers"]},
        ))

    def test_other_sources_keep_existing_handling(self):
        self.assertTrue(is_current_source_block(
            "Rockstar Newswire",
            {"context": ["Weekly Bonuses"]},
        ))


class CollectionTests(unittest.TestCase):
    def test_january_offer_is_excluded_from_december_week(self):
        window = weekly_window(datetime(2026, 12, 27, 12, 0, tzinfo=TZ))
        self.assertFalse(item_matches_week(
            "Free MonstroCiti: Claim in January from Southern San Andreas Super Autos",
            window,
        ))

    def test_history_navigation_text_is_editorial_noise(self):
        self.assertTrue(is_editorial_noise(
            "In our news section you can browse the history of all previous GTA 5 weekly updates and bonuses."
        ))

    def test_preview_item_is_also_kept_in_main_collection(self):
        sources = [{
            "name": "Rockstar Newswire",
            "blocks": [{
                "text": "GTA Online: New bonuses coming this week",
                "context": ["Rockstar Newswire"],
                "preview": True,
                "url": "https://www.rockstargames.com/newswire/example",
            }],
        }]
        items, previews = collect(sources)
        self.assertTrue(previews)
        self.assertTrue(items)

    def test_preview_disclaimer_is_not_collected(self):
        sources = [{
            "name": "GTA BOOM",
            "blocks": [{
                "text": "Individual dates and payout rates are not confirmed.",
                "context": ["Announced Boosts"],
                "preview": True,
            }],
        }]
        items, previews = collect(sources)
        self.assertFalse(previews)

    def test_old_and_future_dated_items_are_excluded(self):
        source = {"name": "GTABase", "window": weekly_window(datetime(2026, 12, 27, 12, 0, tzinfo=TZ)), "blocks": [
            {"text": "December 17-22: Win five modes for 200000 GTA$", "context": ["This Week's GTA Online Bonuses"], "preview": False},
            {"text": "December 23-29: Win five snowball deathmatches for 200000 GTA$", "context": ["This Week's GTA Online Bonuses"], "preview": False},
            {"text": "December 30, 2026 - January 6, 2027: Complete ten pizza deliveries", "context": ["This Week's GTA Online Bonuses"], "preview": False},
        ]}
        items, _ = collect([source])
        texts = [entry["text"] for entry in items.values()]
        self.assertEqual(len(texts), 1)
        self.assertIn("December 23-29", texts[0])

    def test_duplicate_multiplier_is_cleaned(self):
        from bot import clean_repeated_multipliers
        self.assertEqual(clean_repeated_multipliers("Pizza pays 5x 5x GTA$"), "Pizza pays 5x GTA$")

    def test_multiweek_christmas_roundup_is_rejected(self):
        from bot import is_editorial_noise
        self.assertTrue(is_editorial_noise(
            "The holidays are coming to GTA Online. Log in for gifts, earn weekly challenge rewards each week, and get 5X for pizza deliveries plus 3X for snowball deathmatches."
        ))

    def test_near_identical_text_from_same_source_is_deduplicated(self):
        sources = [{
            "name": "GTABase",
            "blocks": [
                {"text": "Christmas event offers double GTA$ on MonstroCiti missions this week.",
                 "context": ["This Week's GTA Online Bonuses"], "preview": False},
                {"text": "The Christmas event offers double GTA$ on MonstroCiti missions this week!",
                 "context": ["This Week's GTA Online Bonuses"], "preview": False},
            ],
        }]
        items, _ = collect(sources)
        self.assertEqual(len(items), 1)

    def test_near_duplicate_with_different_multiplier_is_kept(self):
        sources = [{
            "name": "GTABase",
            "blocks": [
                {"text": "Pizza This pays 5x GTA$ and RP this week.",
                 "context": ["This Week's GTA Online Bonuses"], "preview": False},
                {"text": "Pizza This pays 3x GTA$ and RP this week.",
                 "context": ["This Week's GTA Online Bonuses"], "preview": False},
            ],
        }]
        items, _ = collect(sources)
        self.assertEqual(len(items), 2)

    def test_identical_text_from_two_sources_is_deduplicated(self):
        text = "Double GTA$ on selected missions this week"
        sources = [
            {"name": "Rockstar Newswire", "blocks": [
                {"text": text, "context": [], "preview": False}
            ]},
            {"name": "GTA BOOM", "blocks": [
                {"text": text, "context": ["Weekly Bonuses"], "preview": False}
            ]},
        ]
        items, _ = collect(sources)
        self.assertEqual(len(items), 1)
        entry = next(iter(items.values()))
        self.assertEqual(set(entry["sources"]), {"Rockstar Newswire", "GTA BOOM"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
