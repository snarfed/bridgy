"""Unit tests for twitter.py.
"""
from google.cloud import ndb
from webutil.util import json_dumps

from models import Response
from . import testutil
from twitter import Twitter

# import after testutil so that FakeSource is defined when pages generates its URL
# routes for all source classes
import handlers, pages


class TwitterTest(testutil.AppTest):

  def setUp(self):
    super().setUp()
    self.tw = Twitter(username='Alice', name='Alice', features=['listen'],
                      auth_entity=ndb.Key('TwitterAuth', 'my_string_id'),
                      domains=['alice.example'],
                      domain_urls=['https://alice.example/'])
    self.tw.put()

    self.post = {
      'objectType': 'activity',
      'id': 'tag:twitter.com,2013:123',
      'url': 'https://twitter.com/alice/status/123',
      'object': {
        'objectType': 'note',
        'id': 'tag:twitter.com,2013:123',
        'url': 'https://twitter.com/alice/status/123',
        'content': 'a post',
        'upstreamDuplicates': ['https://alice.example/post'],
      },
    }
    self.store('123', 'post', self.post)

  def store(self, id, type, obj):
    Response(id=f'tag:twitter.com,2013:{id}', source=self.tw.key, type=type,
             activities_json=[json_dumps(self.post)],
             response_json=json_dumps(obj)).put()

  def check(self, path, expected):
    resp = self.client.get(f'{path}?format=json')
    self.assertEqual(200, resp.status_code, resp.get_data(as_text=True))
    self.assert_equals(expected, resp.json)

  def check_post(self):
    self.check('/post/twitter/alice/123', {
      'type': ['h-entry'],
      'properties': {
        'uid': ['tag:twitter.com,2013:123'],
        'url': [
          'https://twitter.com/alice/status/123',
          'https://alice.example/post',
        ],
        'content': ['a post'],
      },
    })

  def test_username_key_id(self):
    self.assertEqual('alice', self.tw.key.id())
    self.assertEqual('Alice (Twitter)', self.tw.label())
    self.assertEqual('https://twitter.com/Alice', self.tw.silo_url())
    self.assertEqual('tag:twitter.com,2013:alice', self.tw.user_tag_id())

  def test_canonicalize_url(self):
    good = 'https://twitter.com/x/status/123'
    self.assertEqual(good, self.tw.canonicalize_url(good))
    self.assertEqual(good, self.tw.canonicalize_url(
      'https://twitter.com/x/statuses/123'))
    self.assertEqual(good, self.tw.canonicalize_url(
      'https://twitter.com/x/status/123/'))
    self.assertIsNone(self.tw.canonicalize_url(
      'https://twitter.com/x?protected_redirect=true'))

  def test_post_from_datastore(self):
    self.check_post()

  def test_post_from_datastore_disabled_user(self):
    self.tw.status = 'disabled'
    self.tw.put()
    self.check_post()

  def test_comment_from_datastore(self):
    self.store('456', 'comment', {
      'objectType': 'comment',
      'id': 'tag:twitter.com,2013:456',
      'url': 'https://twitter.com/bob/status/456',
      'content': 'a comment',
      'inReplyTo': [{'url': 'https://twitter.com/alice/status/123'}],
    })
    self.check('/comment/twitter/alice/123/456', {
      'type': ['h-entry'],
      'properties': {
        'uid': ['tag:twitter.com,2013:456'],
        'url': ['https://twitter.com/bob/status/456'],
        'content': ['a comment'],
        'in-reply-to': [
          'https://twitter.com/alice/status/123',
          'https://alice.example/post',
        ],
      },
    })

  def test_like_from_datastore(self):
    self.store('123_favorited_by_789', 'like', {
      'objectType': 'activity',
      'verb': 'like',
      'id': 'tag:twitter.com,2013:123_favorited_by_789',
      'url': 'https://twitter.com/alice/status/123#favorited-by-789',
      'object': {'url': 'https://twitter.com/alice/status/123'},
    })
    self.check('/like/twitter/alice/123/789', {
      'type': ['h-entry'],
      'properties': {
        'uid': ['tag:twitter.com,2013:123_favorited_by_789'],
        'url': ['https://twitter.com/alice/status/123#favorited-by-789'],
        'like-of': [
          'https://twitter.com/alice/status/123',
          'https://alice.example/post',
        ],
      },
    })

  def test_repost_from_datastore(self):
    self.store('456', 'repost', {
      'objectType': 'activity',
      'verb': 'share',
      'id': 'tag:twitter.com,2013:456',
      'url': 'https://twitter.com/bob/status/456',
      'object': {'url': 'https://twitter.com/alice/status/123'},
    })
    self.check('/repost/twitter/alice/123/456', {
      'type': ['h-entry'],
      'properties': {
        'uid': ['tag:twitter.com,2013:456'],
        'url': ['https://twitter.com/bob/status/456'],
        'repost-of': [
          'https://twitter.com/alice/status/123',
          'https://alice.example/post',
        ],
      },
    })

  def test_not_in_datastore(self):
    for path in (
        '/post/twitter/alice/999',
        '/comment/twitter/alice/123/999',
        '/like/twitter/alice/123/999',
        '/repost/twitter/alice/123/999',
    ):
      with self.subTest(path=path):
        self.assertEqual(404, self.client.get(path).status_code)

  def test_user_page(self):
    resp = self.client.get('/twitter/alice')
    self.assertEqual(200, resp.status_code)

  def test_user_page_no_domains(self):
    self.tw.domains = self.tw.domain_urls = []
    self.tw.put()

    resp = self.client.get('/twitter/alice')
    self.assertEqual(200, resp.status_code)
    self.assertNotIn('/twitter/start', resp.get_data(as_text=True))
