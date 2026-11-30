import unittest
from unittest.mock import MagicMock, patch
import uuid

import pymysql

from db import get_conn
import movies
from movies import parse_caption


class ParseCaptionTests(unittest.TestCase):
    def test_episode_numbers_reject_ambiguous_ranges_and_seasons(self):
        for title, expected in [
            ("《剧》第１２集", 12), ("《剧》第一百零二话", 102),
            ("《剧》第1集-第3集", None), ("《剧》第1集至3集", None),
            ("《剧》第二季第1集", None), ("《剧》第十百集", None),
            ("《剧》花絮", None),
        ]:
            with self.subTest(title=title):
                self.assertEqual(movies._episode_number(title), expected)

    def test_episode_with_footer(self):
        text = "《莫语者》第七集07 #4K #莫语者 #电视剧\n\n来这选择🎞电视剧  综艺  电影"
        self.assertEqual(
            parse_caption(text),
            {
                "title": "《莫语者》第七集07",
                "series": "莫语者",
                "category": "电视剧",
                "tags": "4K,莫语者,电视剧",
            },
        )

    def test_season_name_kept_from_title(self):
        parsed = parse_caption("《令人心动的offer第八季》20261021上 #4K #令人心动的offer #综艺")
        self.assertEqual(parsed["series"], "令人心动的offer第八季")
        self.assertEqual(parsed["category"], "综艺")

    def test_category_aliases(self):
        self.assertEqual(parse_caption("《A》1 #韩剧")["category"], "日韩剧")
        self.assertEqual(parse_caption("《A》1 #日漫")["category"], "动漫/日漫")
        self.assertEqual(parse_caption("《A》1 #美剧")["category"], "英/美剧")

    def test_series_from_tag_when_no_brackets(self):
        parsed = parse_caption("第3集 #1080P #某某剧 #网剧")
        self.assertEqual((parsed["series"], parsed["category"]), ("某某剧", "网剧"))

    def test_no_category_and_untitled(self):
        self.assertEqual(parse_caption("《A》1 #4K")["category"], "其他")
        self.assertIsNone(parse_caption("#4K #电影"))
        self.assertIsNone(parse_caption(""))

class CatalogBatchTests(unittest.TestCase):
    def test_batch_counts_match_filters_and_uses_offset_with_stable_order(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {"n": 49}
        cursor.fetchall.side_effect = [
            [{"category": "电影", "n": 500}],
            [{"series": "测试", "category": "电影", "episodes": 1, "first_id": 88, "last_id": 88}],
            [{"message_id": 88, "thumb_file_id": None, "thumb_url": None}],
        ]
        with patch.object(movies, "get_conn", return_value=connection):
            result = movies.movie_catalog("电影", "测试", limit=24, page=2)
        self.assertEqual((result["matching_total"], result["total"], result["has_more"]), (49, 500, True))
        batch = cursor.execute.call_args_list[2]
        self.assertIn("ORDER BY last_id DESC,series,category", batch.args[0])
        self.assertEqual(batch.args[1][-2:], [24, 24])
        self.assertEqual(cursor.execute.call_args_list[1].args[1],
                         [movies.MOVIE_CHANNEL_ID, "电影", "%测试%", "%测试%", "%测试%"])

    def test_invalid_batch_parameters_fail_before_database(self):
        with patch.object(movies, "get_conn") as connect:
            for page in (0, True, "2", 10001):
                with self.assertRaises(ValueError):
                    movies.movie_catalog(page=page)
            for limit in (0, True, 201, "24"):
                with self.assertRaises(ValueError):
                    movies.movie_catalog(limit=limit)
            connect.assert_not_called()

    def test_movie_api_accepts_batch_parameters_and_reports_invalid_values(self):
        import api_server
        client = api_server.app.test_client()
        with patch.object(api_server, "movie_catalog", return_value={"series": [], "has_more": False}) as catalog:
            response = client.post("/webhook", json={"action": "get_movies", "page": 2, "limit": 24})
            self.assertEqual(response.status_code, 200)
            catalog.assert_called_once_with(None, None, limit=24, page=2)
        with patch.object(api_server, "movie_catalog", side_effect=ValueError("页码无效")):
            self.assertEqual(client.post("/webhook", json={"action": "get_movies", "page": False}).status_code, 400)

    def test_episode_api_passes_category_and_keeps_legacy_requests(self):
        import api_server
        client = api_server.app.test_client()
        with patch.object(api_server, "movie_episodes", return_value=[]) as episodes:
            response = client.post("/webhook", json={
                "action": "get_movie_series", "series": "海", "category": "电视剧"
            })
            self.assertEqual(response.status_code, 200)
            episodes.assert_called_with("海", category="电视剧")
            response = client.post("/webhook", json={"action": "get_movie_series", "series": "海"})
            self.assertEqual(response.status_code, 200)
            episodes.assert_called_with("海", category=None)


class MovieCatalogDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = get_conn()
        cls.database = "test_movies_" + uuid.uuid4().hex[:16]
        with cls.root.cursor() as cur:
            cur.execute(f"CREATE DATABASE `{cls.database}` CHARACTER SET utf8mb4")
        cls.addClassCleanup(cls.cleanup_database)

        def connect():
            return pymysql.connect(host=cls.root.host, port=cls.root.port, user=cls.root.user,
                                   password=cls.root.password, database=cls.database,
                                   charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor)

        patcher = patch.object(movies, "get_conn", side_effect=connect)
        patcher.start()
        cls.addClassCleanup(patcher.stop)
        movies.ensure_tables()
        conn = connect()
        try:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO movie_videos(channel_id,message_id,title,series,category,tags) "
                    "VALUES(%s,%s,%s,%s,%s,%s)",
                    [
                        (movies.MOVIE_CHANNEL_ID, 10, "《海》第十集10", "海", "电视剧", "别名"),
                        (movies.MOVIE_CHANNEL_ID, 11, "《海》花絮", "海", "电视剧", ""),
                        (movies.MOVIE_CHANNEL_ID, 12, "《海》第二集02", "海", "电视剧", ""),
                        (movies.MOVIE_CHANNEL_ID, 13, "《海》第二集02", "海", "电视剧", ""),
                        (movies.MOVIE_CHANNEL_ID, 20, "《海》电影版", "海", "电影", ""),
                    ],
                )
            conn.commit()
        finally:
            conn.close()

    @classmethod
    def cleanup_database(cls):
        with cls.root.cursor() as cur:
            cur.execute(f"DROP DATABASE `{cls.database}`")
        cls.root.close()

    def test_episode_search_returns_complete_series_not_single_video(self):
        result = movies.movie_catalog(query="别名 第二集")
        self.assertEqual(result["matching_total"], 1)
        self.assertEqual(result["series"][0]["episodes"], 3)
        self.assertIsNone(result["series"][0]["url"])

    def test_category_filters_out_same_named_other_work_and_sorts_known_episodes(self):
        episodes = movies.movie_episodes("海", category="电视剧")
        self.assertEqual([item["title"] for item in episodes],
                         ["《海》第二集02", "《海》花絮", "《海》第十集10"])
        self.assertEqual([item["episode_number"] for item in episodes], [2, None, 10])
        self.assertTrue(episodes[0]["url"].endswith("/13"))
        self.assertEqual([item["title"] for item in movies.movie_episodes("海", category="电影")],
                         ["《海》电影版"])

    def test_search_treats_wildcards_as_literal_characters(self):
        self.assertEqual(movies.movie_catalog(query="%")["matching_total"], 0)


if __name__ == "__main__":
    unittest.main()

