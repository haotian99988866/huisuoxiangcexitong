import unittest

from api_server import build_delivery_posts


def row(id_, media_type, group=None, caption=""):
    return {"id": id_, "media_type": media_type, "media_group_id": group, "caption": caption}


class BuildDeliveryPostsTest(unittest.TestCase):
    def test_photo_and_video_group_without_caption_stay_separate(self):
        posts = build_delivery_posts([row(2, "video", "g1"), row(1, "photo", "g1")])
        self.assertEqual(len(posts), 2)
        self.assertEqual([p["media"][0]["type"] for p in posts], ["video", "photo"])

    def test_photos_only_group_without_caption_stay_separate(self):
        posts = build_delivery_posts([row(2, "photo", "g1"), row(1, "photo", "g1")])
        self.assertEqual(len(posts), 2)

    def test_splitting_mixed_album_keeps_historical_video_age_protection(self):
        posts = build_delivery_posts([
            {**row(2, "video", "g1"), "person_id": 42},
            {**row(1, "photo", "g1"), "person_id": 43, "age": 17},
            {**row(3, "video", "other"), "person_id": 44},
        ])
        self.assertEqual([post["media"] for post in posts], [[{"id": 3, "type": "video"}]])

    def test_captioned_group_merges_with_caption(self):
        posts = build_delivery_posts([row(2, "photo", "g1"), row(1, "photo", "g1", "hi")])
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["description"], "hi")

    def test_same_description_never_merges_different_personnel(self):
        posts = build_delivery_posts([row(2, "photo", caption="新人"), row(1, "photo", caption="新人")])
        self.assertEqual(len(posts), 2)

    def test_same_person_republications_keep_new_media_in_one_card(self):
        rows = [
            {**row(3, "photo"), "person_id": 42, "file_unique_id": "old"},
            {**row(2, "video"), "person_id": 42, "file_unique_id": "video"},
            {**row(1, "photo"), "person_id": 42, "file_unique_id": "old"},
        ]
        posts = build_delivery_posts(rows)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["media"], [{"id": 3, "type": "photo"}, {"id": 2, "type": "video"}])

    def test_channel_scopes_captioned_album_identity(self):
        rows = [{**row(2, "photo", "group", "A"), "channel_id": "a"},
                {**row(1, "photo", "group", "B"), "channel_id": "b"}]
        self.assertEqual(len(build_delivery_posts(rows)), 2)


if __name__ == "__main__":
    unittest.main()
