"""Unit tests for reddit.py.
"""
from google.cloud import ndb
from webutil.util import json_dumps

from models import Response
from . import testutil
from reddit import Reddit

# import after testutil so that FakeSource is defined when pages generates its URL
# routes for all source classes
import handlers, pages


class RedditTest(testutil.AppTest):

  def setUp(self):
    super().setUp()
    self.r = Reddit(username='Alice', name='Alice', features=['listen'],
                    auth_entity=ndb.Key('RedditAuth', 'my_string_id'), domains=['alice.example'],
                    domain_urls=['https://alice.example/'])
    self.r.put()

    self.post = {
      'objectType': 'activity',
      'id': 'tag:reddit.com,2013:abc',
      'url': 'https://reddit.com/r/test/comments/abc/',
      'object': {
        'objectType': 'note',
        'id': 'tag:reddit.com,2013:abc',
        'url': 'https://reddit.com/r/test/comments/abc/',
        'content': 'a post',
        'upstreamDuplicates': ['https://alice.example/post'],
      },
    }
    Response(id='tag:reddit.com,2013:abc', source=self.r.key, type='post',
             response_json=json_dumps(self.post)).put()
    Response(id='tag:reddit.com,2013:xyz', source=self.r.key, type='comment',
             activities_json=[json_dumps(self.post)],
             response_json=json_dumps({
               'objectType': 'comment',
               'id': 'tag:reddit.com,2013:xyz',
               'url': 'https://reddit.com/r/test/comments/abc/_/xyz/',
               'content': 'a comment',
               'inReplyTo': [{'url': 'https://reddit.com/r/test/comments/abc/'}],
             })).put()

  def check_post(self):
    resp = self.client.get('/post/reddit/alice/abc?format=json')
    self.assertEqual(200, resp.status_code, resp.get_data(as_text=True))
    self.assert_equals({
      'type': ['h-entry'],
      'properties': {
        'uid': ['tag:reddit.com,2013:abc'],
        'url': [
          'https://reddit.com/r/test/comments/abc/',
          'https://alice.example/post',
        ],
        'content': ['a post'],
      },
    }, resp.json)

  def test_username_key_id(self):
    self.assertEqual('alice', self.r.key.id())
    self.assertEqual('Alice (Reddit)', self.r.label())
    self.assertEqual('https://reddit.com/user/Alice', self.r.silo_url())

  def test_post_from_datastore(self):
    self.check_post()

  def test_post_from_datastore_disabled_user(self):
    self.r.status = 'disabled'
    self.r.put()
    self.check_post()

  def test_post_not_in_datastore(self):
    resp = self.client.get('/post/reddit/alice/unknown')
    self.assertEqual(404, resp.status_code)

  def test_comment_from_datastore(self):
    resp = self.client.get('/comment/reddit/alice/abc/xyz?format=json')
    self.assertEqual(200, resp.status_code, resp.get_data(as_text=True))
    self.assert_equals({
      'type': ['h-entry'],
      'properties': {
        'uid': ['tag:reddit.com,2013:xyz'],
        'url': ['https://reddit.com/r/test/comments/abc/_/xyz/'],
        'content': ['a comment'],
        'in-reply-to': [
          'https://reddit.com/r/test/comments/abc/',
          'https://alice.example/post',
        ],
      },
    }, resp.json)

  def test_comment_not_in_datastore(self):
    resp = self.client.get('/comment/reddit/alice/abc/unknown')
    self.assertEqual(404, resp.status_code)

  def test_user_page(self):
    resp = self.client.get('/reddit/alice')
    self.assertEqual(200, resp.status_code)

  def test_user_page_no_domains(self):
    self.r.domains = self.r.domain_urls = []
    self.r.put()

    resp = self.client.get('/reddit/alice')
    self.assertEqual(200, resp.status_code)
    self.assertNotIn('/reddit/start', resp.get_data(as_text=True))
