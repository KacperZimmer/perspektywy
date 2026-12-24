"""Unit tests for the `load_database` Django management command."""

from contextlib import contextmanager
from io import StringIO
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import SimpleTestCase
import numpy as np

from stories.management.commands.load_database import (
    ArticleRecord,
    ClusterEnricher,
    SUMMARY_MAX_LENGTH,
    aggregate_news_articles,
    build_article_record,
    clean_html,
    extract_tags,
    fetch_rss_entries,
    iter_rss_articles,
    print_db_clusters,
    process_batch,
    save_data_to_postgres,
)


def make_fake_db(cursor: MagicMock) -> MagicMock:
    """Create a mock DatabaseManager whose `get_cursor` yields the given cursor."""
    db = MagicMock()

    @contextmanager
    def _get_cursor():
        yield cursor

    db.get_cursor.side_effect = _get_cursor
    return db


class TextHelpersTests(SimpleTestCase):
    """Tests for HTML cleaning and tag extraction helpers."""

    def test_clean_html_strips_tags_and_collapses_whitespace(self) -> None:
        raw = "<p>Hello   <b>world</b></p>\n\t<span>!</span>"
        self.assertEqual(clean_html(raw), "Hello world !")

    def test_clean_html_handles_empty_and_none(self) -> None:
        self.assertEqual(clean_html(None), "")
        self.assertEqual(clean_html(""), "")

    def test_extract_tags_from_list(self) -> None:
        self.assertEqual(
            extract_tags([" Polityka ", "", None, "Polska"]),
            ["Polityka", "Polska"],
        )

    def test_extract_tags_from_json_string(self) -> None:
        self.assertEqual(extract_tags('["Świat", "UE"]'), ["Świat", "UE"])

    def test_extract_tags_from_wrapped_llm_text(self) -> None:
        raw = 'Oto tagi:\n["Gospodarka", "NBP"]\nKoniec.'
        self.assertEqual(extract_tags(raw), ["Gospodarka", "NBP"])

    def test_extract_tags_returns_empty_on_invalid_input(self) -> None:
        self.assertEqual(extract_tags("not json"), [])
        self.assertEqual(extract_tags('{"key": "value"}'), [])
        self.assertEqual(extract_tags(None), [])


class RssIngestionTests(SimpleTestCase):
    """Tests for RSS entry normalization, fetching, and batching."""

    def test_build_article_record_returns_none_without_link(self) -> None:
        record = build_article_record({"title": "No link"}, {"name": "Onet"}, 1)
        self.assertIsNone(record)

    def test_build_article_record_normalizes_and_truncates_summary(self) -> None:
        long_summary = "a" * (SUMMARY_MAX_LENGTH + 50)
        entry = {
            "link": "https://example.com/1",
            "title": "Headline",
            "summary": f"<p>{long_summary}</p>",
            "description": "<div>Desc  text</div>",
        }
        source = {"id": "src-1", "name": "Onet", "bias": 0.2}

        record = build_article_record(entry, source, publisher_id=7)

        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record["publisher_db_id"], 7)
        self.assertEqual(record["source_name"], "Onet")
        self.assertEqual(record["description"], "Desc text")
        self.assertTrue(record["text_for_embedding"].endswith("..."))
        self.assertEqual(
            len(record["text_for_embedding"]),
            len("Headline. ") + SUMMARY_MAX_LENGTH + 3,
        )

    def test_build_article_record_defaults(self) -> None:
        record = build_article_record(
            {"link": "https://example.com/2"},
            {"name": "PAP"},
            publisher_id=3,
        )
        assert record is not None
        self.assertEqual(record["title"], "Brak tytułu")
        self.assertEqual(record["bias"], "unknown")

    def test_fetch_rss_entries_returns_empty_on_network_error(self) -> None:
        session = MagicMock()
        session.get.side_effect = RuntimeError("timeout")

        with self.assertLogs("stories.management.commands.load_database", level="WARNING"):
            entries = fetch_rss_entries(session, {"name": "Onet", "url": "https://onet.pl/rss"})

        self.assertEqual(entries, [])

    @patch("stories.management.commands.load_database.fetch_rss_entries")
    def test_iter_rss_articles_filters_non_rss_and_unknown_publishers(
        self,
        mock_fetch: MagicMock,
    ) -> None:
        mock_fetch.return_value = [
            {"link": "https://example.com/a", "title": "A"},
            {"title": "Missing link"},
        ]
        sources = [
            {"type": "api", "name": "Onet", "url": "https://api.example.com"},
            {"type": "rss", "name": "UnknownPub", "url": "https://unknown.example.com/rss"},
            {"type": "rss", "name": "Onet", "url": "https://onet.example.com/rss"},
        ]
        publisher_map = {"Onet": 10}

        records = list(iter_rss_articles(sources, publisher_map))

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["url"], "https://example.com/a")
        self.assertEqual(records[0]["publisher_db_id"], 10)
        mock_fetch.assert_called_once()

    @patch("stories.management.commands.load_database.process_batch")
    @patch("stories.management.commands.load_database.iter_rss_articles")
    def test_aggregate_news_articles_batches_records(
        self,
        mock_iter: MagicMock,
        mock_process_batch: MagicMock,
    ) -> None:
        db = MagicMock()
        db.get_publisher_map.return_value = {"Onet": 1}
        mock_iter.return_value = iter([{"url": f"https://ex.com/{i}"} for i in range(5)])

        aggregate_news_articles(db, sources=[], batch_size=2, distance_threshold=0.25)

        self.assertEqual(mock_process_batch.call_count, 3)
        batch_sizes = [len(call.args[1]) for call in mock_process_batch.call_args_list]
        self.assertEqual(batch_sizes, [2, 2, 1])
        self.assertEqual(
            mock_process_batch.call_args_list[0].kwargs["distance_threshold"],
            0.25,
        )


class PersistenceAndBatchTests(SimpleTestCase):
    """Tests for batch processing and pgvector cluster assignment."""

    @patch("stories.management.commands.load_database.save_data_to_postgres")
    @patch("stories.management.commands.load_database.generate_embeddings")
    @patch("stories.management.commands.load_database.prepare_texts_for_embedding")
    def test_process_batch_noop_when_empty(
        self,
        mock_prepare: MagicMock,
        mock_embed: MagicMock,
        mock_save: MagicMock,
    ) -> None:
        process_batch(MagicMock(), [])
        mock_prepare.assert_not_called()
        mock_embed.assert_not_called()
        mock_save.assert_not_called()

    def test_save_data_to_postgres_reuses_and_creates_clusters(self) -> None:
        cursor = MagicMock()
        # Article 1: matches existing cluster 10 (distance 0.12 <= 0.30)
        # Article 2: nearest cluster is too far (distance 0.85 > 0.30) -> creates cluster 99
        cursor.fetchone.side_effect = [
            (10, 0.12),
            (10, 0.85),
            (99,),
        ]
        db = make_fake_db(cursor)

        articles: list[ArticleRecord] = [
            ArticleRecord(
                source_id="1",
                source_name="Onet",
                publisher_db_id=1,
                bias=0.0,
                title="First",
                url="https://example.com/1",
                text_for_embedding="First. Summary",
                description="Desc 1",
            ),
            ArticleRecord(
                source_id="2",
                source_name="PAP",
                publisher_db_id=2,
                bias=0.0,
                title="Second",
                url="https://example.com/2",
                text_for_embedding="Second. Summary",
                description="Desc 2",
            ),
        ]
        embeddings = np.array([[0.1, 0.2], [0.9, 0.8]])

        save_data_to_postgres(db, embeddings, articles, distance_threshold=0.30)

        executed_sql = [call.args[0].strip() for call in cursor.execute.call_args_list]
        self.assertTrue(any("UPDATE clusters SET updated_at" in sql for sql in executed_sql))
        self.assertTrue(any("INSERT INTO clusters (centroid)" in sql for sql in executed_sql))

        insert_article_calls = [
            call for call in cursor.execute.call_args_list
            if "INSERT INTO embedded_articles" in call.args[0]
        ]
        self.assertEqual(len(insert_article_calls), 2)
        self.assertEqual(insert_article_calls[0].args[1][0], 10)
        self.assertEqual(insert_article_calls[1].args[1][0], 99)


class ClusterEnricherTests(SimpleTestCase):
    """Tests for LLM-driven cluster enrichment."""

    def test_enrich_summaries_updates_clusters(self) -> None:
        cursor = MagicMock()
        cursor.fetchall.return_value = [(1, ["desc1", "desc2"])]
        db = make_fake_db(cursor)
        llm = MagicMock()
        llm.generate_summary.return_value = "- Fact 1"

        ClusterEnricher(db, llm).enrich_summaries(min_articles=2)

        llm.generate_summary.assert_called_once_with(["desc1", "desc2"])
        cursor.executemany.assert_called_once_with(
            "UPDATE clusters SET ai_summary = %s WHERE id = %s;",
            [("- Fact 1", 1)],
        )

    def test_enrich_titles_skips_update_when_no_clusters(self) -> None:
        cursor = MagicMock()
        cursor.fetchall.return_value = []
        db = make_fake_db(cursor)
        llm = MagicMock()

        ClusterEnricher(db, llm).enrich_titles(min_articles=5)

        llm.generate_title.assert_not_called()
        cursor.executemany.assert_not_called()

    def test_enrich_tags_parses_and_skips_empty_tag_responses(self) -> None:
        cursor = MagicMock()
        cursor.fetchall.return_value = [(1, "Summary A"), (2, "Summary B")]
        db = make_fake_db(cursor)
        llm = MagicMock()
        llm.tag_cluster.side_effect = ['["Polityka", "Polska"]', "invalid"]

        ClusterEnricher(db, llm).enrich_tags(min_articles=5)

        cursor.executemany.assert_called_once_with(
            "UPDATE clusters SET tags = %s WHERE id = %s;",
            [(["Polityka", "Polska"], 1)],
        )


class PrintDbClustersTests(SimpleTestCase):
    """Tests for cluster ranking and output formatting."""

    def test_print_db_clusters_ranks_and_formats_labels(self) -> None:
        cursor = MagicMock()
        cursor.fetchall.return_value = [
            (1, "Onet", "Single article"),
            (2, "PAP", "Blindspot 1"),
            (2, "PAP", "Blindspot 2"),
            (3, "Onet", "Main 1"),
            (3, "PAP", "Main 2"),
        ]
        db = make_fake_db(cursor)
        lines: list[str] = []

        print_db_clusters(db, write=lines.append)

        output = "\n".join(lines)
        self.assertIn("GŁÓWNY TEMAT (ID: 3) [2 źródeł, 2 artykułów]:", output)
        self.assertIn("ŚLEPY PUNKT [PAP] (ID: 2):", output)
        self.assertIn("POJEDYNCZY NEWS (ID: 1):", output)
        # Main topic should appear before blindspot, which appears before single news.
        self.assertLess(output.index("GŁÓWNY TEMAT"), output.index("ŚLEPY PUNKT"))
        self.assertLess(output.index("ŚLEPY PUNKT"), output.index("POJEDYNCZY NEWS"))


class LoadDatabaseCommandTests(SimpleTestCase):
    """Tests for the Django `load_database` management command CLI."""

    @patch("stories.management.commands.load_database.print_db_clusters")
    @patch("stories.management.commands.load_database.ClusterEnricher")
    @patch("stories.management.commands.load_database.News_LLM")
    @patch("stories.management.commands.load_database.aggregate_news_articles")
    def test_command_runs_full_pipeline_with_options(
        self,
        mock_aggregate: MagicMock,
        mock_llm_cls: MagicMock,
        mock_enricher_cls: MagicMock,
        mock_print: MagicMock,
    ) -> None:
        out = StringIO()

        call_command(
            "load_database",
            "--batch-size",
            "10",
            "--min-articles",
            "3",
            "--model",
            "test-model",
            "--distance-threshold",
            "0.25",
            stdout=out,
        )

        mock_aggregate.assert_called_once()
        self.assertEqual(mock_aggregate.call_args.kwargs["batch_size"], 10)
        self.assertEqual(mock_aggregate.call_args.kwargs["distance_threshold"], 0.25)

        mock_llm_cls.assert_called_once_with("test-model")
        enricher = mock_enricher_cls.return_value
        enricher.enrich_summaries.assert_called_once_with(min_articles=3)
        enricher.enrich_titles.assert_called_once_with(min_articles=3)
        enricher.enrich_tags.assert_called_once_with(min_articles=3)
        mock_print.assert_called_once()
        self.assertIn("Database loading pipeline completed.", out.getvalue())

    @patch("stories.management.commands.load_database.print_db_clusters")
    @patch("stories.management.commands.load_database.ClusterEnricher")
    @patch("stories.management.commands.load_database.aggregate_news_articles")
    def test_command_respects_skip_enrichment_and_no_print(
        self,
        mock_aggregate: MagicMock,
        mock_enricher_cls: MagicMock,
        mock_print: MagicMock,
    ) -> None:
        call_command(
            "load_database",
            "--skip-enrichment",
            "--no-print",
            stdout=StringIO(),
        )

        mock_aggregate.assert_called_once()
        mock_enricher_cls.assert_not_called()
        mock_print.assert_not_called()
