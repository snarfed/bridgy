"""Unit tests for mastodon.py.
"""
from unittest.mock import patch

from flask import get_flashed_messages
from granary.mastodon import API_BLOCKS
from oauth_dropins import mastodon as oauth_mastodon
from webutil.testutil import requests_response
from webutil.util import json_dumps

from . import testutil
from mastodon import Mastodon


class MastodonTest(testutil.AppTest):

  def setUp(self):
    super().setUp()

    app = oauth_mastodon.MastodonApp(instance='https://foo.com', data='')
    app.put()
    self.auth_entity = oauth_mastodon.MastodonAuth(
      id='@ME@foo.com', access_token_str='towkin', app=app.key, user_json=json_dumps({
        'id': '123',
        'username': 'ME',
        'acct': 'ME',
        'url': 'https://foo.com/@ME',
        'display_name': 'Ryan Barrett',
        'avatar': 'http://pi.ct/ure',
      }))
    self.auth_entity.put()
    self.m = Mastodon.new(auth_entity=self.auth_entity)

  @patch.object(oauth_mastodon.Start, 'redirect_url',
                side_effect=ValueError('Bad <b> http://foo.com/x?a=1&b=2'))
  def test_start_bad_instance_escapes_error(self, _):
    resp = self.client.post('/mastodon/start', data={
      'instance': 'foo.com',
      'feature': 'listen',
    })
    self.assertEqual(302, resp.status_code)
    self.assertEqual(['Bad &lt;b&gt; <a href="http://foo.com/x?a=1&amp;b=2">foo.com/x?a=1&amp;b=2</a>'],
                     get_flashed_messages())

  def test_new(self):
    self.assertEqual(self.auth_entity, self.m.auth_entity.get())
    self.assertEqual('towkin', self.m.gr_source.access_token)
    self.assertEqual('@me@foo.com', self.m.key.string_id())
    self.assertEqual('http://pi.ct/ure', self.m.picture)
    self.assertEqual('Ryan Barrett', self.m.name)
    self.assertEqual('https://foo.com/@ME', self.m.url)
    self.assertEqual('https://foo.com/@ME', self.m.silo_url())
    self.assertEqual('tag:foo.com,2013:me', self.m.user_tag_id())
    self.assertEqual('@ME@foo.com (Mastodon)', self.m.label())

  def test_canonicalize_url(self):
    good = 'https://foo.com/@x/123'
    self.assertEqual(good, self.m.canonicalize_url(good))
    self.assertEqual(good, self.m.canonicalize_url('http://foo.com/@x/123/'))

  def test_load_blocklist_missing_scope(self):
    self.m.updates = {}
    self.mock_get.return_value = requests_response('', status=403)
    self.m.load_blocklist()
    self.assert_requests_get('https://foo.com' + API_BLOCKS)
    self.assertEqual([], self.m.blocked_ids)
    self.assertEqual({'blocked_ids': []}, self.m.updates)
    self.assertFalse(self.m.is_blocked({'numeric_id': 123}))

  def test_gr_class_with_max_toot_chars(self):
    app = self.auth_entity.app.get()
    app.instance_info = '{"max_toot_chars": 999}'
    app.put()
    self.assert_equals(999, self.m.gr_source.TRUNCATE_TEXT_LENGTH)

  def test_gr_class_with_max_characters(self):
    app = self.auth_entity.app.get()
    app.instance_info = '{"configuration": {"statuses": {"max_characters": 888}}}'
    app.put()
    self.assert_equals(888, self.m.gr_source.TRUNCATE_TEXT_LENGTH)
