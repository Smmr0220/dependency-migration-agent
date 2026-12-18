import unittest

from s2.models import S2Topic


class TopicTest(unittest.TestCase):
    def test_partial_topic(self):
        topic = S2Topic(topic="ocean")
        self.assertEqual((topic.topic, topic.topicId, topic.url), ("ocean", None, None))

    def test_supplied_id(self):
        topic = S2Topic(topic="ocean", topicId="t-1", url=None)
        self.assertEqual(topic.topicId, "t-1")
