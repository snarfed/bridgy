"""Unit tests for handlers.py."""
import html
import io
import urllib.request, urllib.error, urllib.parse
from unittest.mock import patch

from webutil.testutil import enable_flask_caching, requests_response
from util import json_dumps, json_loads

from flask_app import app
import handlers
import models
from . import testutil
from .testutil import FakeGrSource, FakeSource


class HandlersTest(testutil.AppTest):

  def setUp(self):
    super().setUp()
    self.source = testutil.FakeSource.new(
      features=['listen'], domains=['or.ig', 'fa.ke'],
      domain_urls=['http://or.ig', 'https://fa.ke'])
    self.source.put()
    self.activities = [{
      'object': {
        'id': 'tag:fa.ke,2013:000',
        'url': 'http://fa.ke/000',
        'content': 'asdf http://other/link qwert',
        'author': {
          'id': self.source.user_tag_id(),
          'image': {'url': 'http://example.com/ryan/image'},
        },
        'tags': [{
          'id': 'tag:fa.ke,2013:nobody',
        }, {
          'id': self.source.user_tag_id(),
          'objectType': 'person',
        }],
        'upstreamDuplicates': ['http://or.ig/post'],
      }}]
    FakeGrSource.activities = self.activities
    self.post_html = f"""\
<article class="h-entry">
<data class="p-uid" value="tag:fa.ke,2013:000"></data>
  <span class="p-author h-card">
    <data class="p-uid" value="{self.source.user_tag_id()}"></data>
    <a class="u-url" href="http://fa.ke/{self.source.key.id()}">fa.ke/{self.source.key.id()}</a>
    <img class="u-photo" src="https://example.com/ryan/image" alt="" />
  </span>
<a class="u-url" href="http://fa.ke/000">fa.ke/000</a>
<a class="u-url" href="http://or.ig/post"></a>
  <div class="e-content p-name">
  asdf http://other/link qwert
  <a class="u-mention" aria-hidden="true" href="http://other/link"></a>
  </div>
<span class="u-category h-card">
<data class="p-uid" value="{self.source.user_tag_id()}"></data>
<a class="u-url" href="http://or.ig">or.ig</a>
<a class="u-url" href="https://fa.ke"></a>
</span>
</article>
"""
    FakeGrSource.comment = {
      'id': 'tag:fa.ke,2013:a1-b2.c3',  # test alphanumeric id (like G+)
      'content': 'qwert',
      'inReplyTo': [{'url': 'http://fa.ke/000'}],
      'author': {'image': {'url': 'http://example.com/ryan/image'}},
      'tags': self.activities[0]['object']['tags'],
    }
    FakeGrSource.event = {
      'object': {
        'id': 'tag:fa.ke,2013:123',
        'url': 'http://fa.ke/events/123',
        'content': 'Come to the next #Bridgy meetup http://other/link',
        'upstreamDuplicates': ['http://or.ig/event'],
      },
      'id': '123',
      'url': 'http://fa.ke/events/123',
    }

  def check_response(self, url_template, expected_body=None, expected_status=200):
    resp = self.client.get(url_template % self.source.key.string_id(),
                           # use an HTTPS request so that URL schemes are converted
                           base_url='https://localhost/')
    self.assertEqual(expected_status, resp.status_code)

    if expected_body:
      header_lines = len(handlers.TEMPLATE.template.splitlines()) - 2
      actual = '\n'.join(resp.get_data(as_text=True).splitlines()[header_lines:-1])
      self.assert_multiline_equals(expected_body, actual, ignore_blanks=True)

    return resp

  def test_post_html(self):
    self.check_response('/post/fake/%s/000', self.post_html)

  def test_post_json(self):
    resp = self.client.get(
      f'/post/fake/{self.source.key.string_id()}/000?format=json',
      base_url='https://localhost/')
    self.assertEqual(200, resp.status_code, resp.get_data(as_text=True))
    self.assert_equals({
      'type': ['h-entry'],
      'properties': {
        'uid': ['tag:fa.ke,2013:000'],
        'url': ['http://fa.ke/000', 'http://or.ig/post'],
        'content': [{ 'html': """\
asdf http://other/link qwert
<a class="u-mention" aria-hidden="true" href="http://other/link"></a>
""",
                      'value': 'asdf http://other/link qwert',
        }],
        'author': [{
            'type': ['h-card'],
            'properties': {
              'uid': [self.source.user_tag_id()],
              'url': [f'http://fa.ke/{self.source.key.id()}'],
              'photo': ['https://example.com/ryan/image'],
            },
        }],
        'category': [{
          'type': ['h-card'],
          'properties': {
            'uid': [self.source.user_tag_id()],
            'url': ['http://or.ig', 'https://fa.ke'],
          },
        }],
      },
    }, resp.json)

  def test_post_missing(self):
    FakeGrSource.activities = []
    self.check_response('/post/fake/%s/000', expected_status=404)

  def test_post_object_not_activity(self):
    FakeGrSource.activities[0] = FakeGrSource.activities[0]['object']
    self.check_response('/post/fake/%s/000', self.post_html)

  def test_bad_source_type(self):
    self.check_response('/post/not_a_type/%s/000', expected_status=400)

  def test_bad_user(self):
    self.check_response('/post/fake/not_a_user_%s/000', expected_status=400)

  def test_disabled_user(self):
    self.source.status = 'disabled'
    self.source.put()
    self.check_response('/post/fake/%s/000', expected_status=400)

  def test_user_without_listen_feature(self):
    self.source.features = []
    self.source.put()
    self.check_response('/post/fake/%s/000', expected_status=400)

  def test_bad_format(self):
    self.check_response('/post/fake/%s/000?format=asdf', expected_status=400)

  def test_bad_id(self):
    for url in ('/post/fake/%s/x"1', '/comment/fake/%s/123/y(2',
                '/like/fake/%s/abc/z$3'):
      with self.subTest(url):
        resp = self.check_response(url, expected_status=404)
        self.assertIn('Invalid id', resp.get_data(as_text=True))

  def test_author_uid_not_tag_uri(self):
    self.activities[0]['object']['author']['id'] = 'not a tag uri'
    resp = self.check_response('/post/fake/%s/000?format=json', expected_status=200)
    props = resp.json['properties']['author'][0]['properties']
    self.assert_equals(['not a tag uri'], props['uid'])
    self.assertNotIn('url', props)

  def test_ignore_unknown_query_params(self):
    self.check_response('/post/fake/%s/000?target=x/y/z')

  @patch.object(FakeGrSource, 'get_activities_response',
               side_effect=urllib.error.HTTPError('url', 410, 'Gone', {},
                                                  io.StringIO('Gone baby gone')))
  def test_pass_through_source_errors(self, _):
    resp = self.check_response('/post/fake/%s/000', expected_status=410)
    self.assertEqual('text/plain; charset=utf-8', resp.headers['Content-Type'])
    self.assertIn('Gone baby gone', resp.get_data(as_text=True))

  @patch.object(FakeGrSource, 'get_activities_response',
               side_effect=Exception('Connection closed unexpectedly'))
  def test_connection_failures_504(self, _):
    resp = self.check_response('/post/fake/%s/000', expected_status=504)
    self.assertIn('Connection closed unexpectedly', resp.get_data(as_text=True))

  @patch.object(FakeGrSource, 'get_activities_response',
               side_effect=models.DisableSource())
  def test_handle_disable_source(self, _):
    resp = self.check_response('/post/fake/%s/000', expected_status=401)
    self.assertIn("Bridgy's access to your account has expired",
                  html.unescape(resp.get_data(as_text=True)))

  @patch.object(FakeGrSource, 'get_activities_response',
               side_effect=ValueError('foo bar'))
  def test_handle_value_error(self, _):
    resp = self.check_response('/post/fake/%s/000', expected_status=400)
    self.assertIn('FakeSource error: foo bar', resp.get_data(as_text=True))

  def test_comment(self):
    self.check_response('/comment/fake/%s/000/a1-b2.c3', f"""\
<article class="h-entry">
<data class="p-uid" value="tag:fa.ke,2013:a1-b2.c3"></data>
  <span class="p-author h-card">
    <img class="u-photo" src="https://example.com/ryan/image" alt="" />
  </span>
  <div class="e-content p-name">
  qwert
  <a class="u-mention" aria-hidden="true" href="http://other/link"></a>
  </div>
<span class="u-category h-card">
<data class="p-uid" value="{self.source.user_tag_id()}"></data>
<a class="u-url" href="http://or.ig">or.ig</a>
<a class="u-url" href="https://fa.ke"></a>
</span>
<a class="u-in-reply-to" href="http://fa.ke/000"></a>
<a class="u-in-reply-to" href="http://or.ig/post"></a>
</article>
""")

  @patch.object(FakeGrSource, 'OPTIMIZED_COMMENTS', new=True)
  def test_comment_optimized_comments(self):
    FakeGrSource.activities = [self.activities[0]]

    self.check_response('/comment/fake/%s/000/a1')

  @patch.object(FakeGrSource, 'OPTIMIZED_COMMENTS', new=True)
  def test_comment_optimized_comments_activity_has_replies(self):
    reply = {
      'objectType': 'comment',
      'id': f'tag:source.com,2013:1_2_{id}',
      'url': 'http://fa.ke/comment/url',
      'content': 'foo bar',
    }
    self.activities[0]['object']['replies'] = {'items': [reply]}
    FakeGrSource.activities = [self.activities[0]]
    FakeGrSource.comment = reply

    self.check_response('/comment/fake/%s/000/a1')

  def test_like(self):
    FakeGrSource.like = {
      'objectType': 'activity',
      'verb': 'like',
      'id': 'tag:fa.ke,2013:111',
      'object': {'url': 'http://example.com/original/post'},
      'author': {
        'displayName': 'Alice',
        'image': {'url': 'http://example.com/ryan/image'},
      },
    }

    resp = self.check_response('/like/fake/%s/000/111', """\
<article class="h-entry">
<data class="p-uid" value="tag:fa.ke,2013:111"></data>
  <span class="p-author h-card">
    <span class="p-name">Alice</span>
    <img class="u-photo" src="https://example.com/ryan/image" alt="" />
  </span>
  <span class="p-name"></span>
  <div class="">
  </div>
  <a class="u-like-of" href="http://example.com/original/post"></a>
  <a class="u-like-of" href="http://or.ig/post"></a>
</article>
""")

  def test_reaction(self):
    FakeGrSource.reaction = {
      'objectType': 'activity',
      'verb': 'react',
      'id': 'tag:fa.ke,2013:000_scissors_by_111',
      'content': '✁',
      'object': {'url': 'http://example.com/original/post'},
      'author': {
        'displayName': 'Alice',
        'image': {'url': 'http://example.com/ryan/image'},
      },
    }

    self.check_response('/react/fake/%s/000/111/scissors', """\
<article class="h-entry">
<data class="p-uid" value="tag:fa.ke,2013:000_scissors_by_111"></data>
  <span class="p-author h-card">
    <span class="p-name">Alice</span>
    <img class="u-photo" src="https://example.com/ryan/image" alt="" />
  </span>
  <div class="e-content p-name">
  ✁
  </div>
  <a class="u-in-reply-to" href="http://example.com/original/post"></a>
  <a class="u-in-reply-to" href="http://or.ig/post"></a>
</article>
""")

  def test_repost_with_syndicated_post_and_mentions(self):
    self.activities[0]['object']['content'] += ' http://another/mention'
    models.SyndicatedPost(
      parent=self.source.key,
      original='http://or.ig/post',
      syndication='http://example.com/original/post').put()

    FakeGrSource.share = {
      'objectType': 'activity',
      'verb': 'share',
      'id': 'tag:fa.ke,2013:111',
      'object': {'url': 'http://example.com/original/post'},
      'content': 'message from sharer',
      'author': {
        'id': 'tag:fa.ke,2013:reposter_id',
        'url': 'http://personal.domain/',
        'image': {'url': 'http://example.com/ryan/image'},
      },
    }

    self.check_response('/repost/fake/%s/000/111', """\
<article class="h-entry">
<data class="p-uid" value="tag:fa.ke,2013:111"></data>
  <span class="p-author h-card">
    <data class="p-uid" value="tag:fa.ke,2013:reposter_id"></data>
    <a class="u-url" href="http://personal.domain/">personal.domain</a>
    <a class="u-url" href="http://fa.ke/reposter_id"></a>
    <img class="u-photo" src="https://example.com/ryan/image" alt="" />
  </span>
  <div class="e-content">
    message from sharer
  </div>
  <a class="u-repost-of" href="http://example.com/original/post"></a>
  <a class="u-repost-of" href="http://or.ig/post"></a>
</article>
""")

  def test_repost_not_found(self):
    FakeGrSource.share = None
    self.check_response('/repost/fake/%s/000/111', expected_status=404)

  def test_rsvp(self):
    FakeGrSource.rsvp = {
      'objectType': 'activity',
      'verb': 'rsvp-no',
      'id': 'tag:fa.ke,2013:111',
      'object': {'url': 'http://example.com/event'},
      'author': {
        'id': 'tag:fa.ke,2013:rsvper_id',
        'url': 'http://fa.ke/rsvper_id',  # same URL as FakeSource.user_url()
        'image': {'url': 'http://example.com/ryan/image'},
      },
    }

    self.check_response('/rsvp/fake/%s/000/111', """\
<article class="h-entry">
<data class="p-uid" value="tag:fa.ke,2013:111"></data>
  <span class="p-author h-card">
    <data class="p-uid" value="tag:fa.ke,2013:rsvper_id"></data>
    <a class="u-url" href="http://fa.ke/rsvper_id">fa.ke/rsvper_id</a>
    <img class="u-photo" src="https://example.com/ryan/image" alt="" />
  </span>
  <span class="p-name"><data class="p-rsvp" value="no">is not attending.</data></span>
  <div class="">
  </div>
  <a class="u-in-reply-to" href="http://example.com/event"></a>
  <a class="u-in-reply-to" href="http://or.ig/event"></a>
</article>
""")

  def test_invite(self):
    FakeGrSource.rsvp = {
      'id': 'tag:fa.ke,2013:111',
      'objectType': 'activity',
      'verb': 'invite',
      'url': 'http://fa.ke/event',
      'actor': {
        'displayName': 'Mrs. Host',
        'url': 'http://fa.ke/host',
      },
      'object': {
        'objectType': 'person',
        'displayName': 'Ms. Guest',
        'url': 'http://fa.ke/guest',
      },
    }

    self.check_response('/rsvp/fake/%s/000/111', """\
<article class="h-entry">
<data class="p-uid" value="tag:fa.ke,2013:111"></data>
  <span class="p-author h-card">
    <a class="p-name u-url" href="http://fa.ke/host">Mrs. Host</a>
  </span>
<a class="p-name u-url" href="http://fa.ke/event">invited</a>
  <div class="">
  <span class="p-invitee h-card">
    <a class="p-name u-url" href="http://fa.ke/guest">Ms. Guest</a>
  </span>
  </div>
  <a class="u-in-reply-to" href="http://or.ig/event"></a>
</article>
""")

  @patch.object(FakeGrSource, 'user_url', side_effect=NotImplementedError())
  def test_granary_source_user_url_not_implemented(self, _):
    FakeGrSource.share = {
      'objectType': 'activity',
      'verb': 'share',
      'object': {'url': 'http://example.com/original/post'},
      'author': {'id': 'tag:fa.ke,2013:reposter_id'},
    }
    resp = self.check_response('/repost/fake/%s/000/111')
    self.assertIn('<data class="p-uid" value="tag:fa.ke,2013:reposter_id">', resp.get_data(as_text=True))
    self.assertNotIn('u-url', resp.get_data(as_text=True))

  def test_original_post_urls_follow_redirects(self):
    FakeGrSource.comment = {
      'content': 'qwert',
      'inReplyTo': [{'url': 'http://fa.ke/000'}],
    }

    redirects = {
      'http://or.ig/post': 'http://or.ig/post/redirect',
      'http://other/link': 'http://other/link/redirect',
    }
    self.mock_head.side_effect = lambda url, **kw: requests_response(
      '', url=redirects.get(url, url))

    self.check_response('/comment/fake/%s/000/111', """\
<article class="h-entry">
<data class="p-uid" value=""></data>
  <div class="e-content p-name">
  qwert
  <a class="u-mention" aria-hidden="true" href="http://other/link"></a>
  <a class="u-mention" aria-hidden="true" href="http://other/link/redirect"></a>
  </div>
  <a class="u-in-reply-to" href="http://fa.ke/000"></a>
  <a class="u-in-reply-to" href="http://or.ig/post"></a>
  <a class="u-in-reply-to" href="http://or.ig/post/redirect"></a>
</article>
""")

  def test_strip_utm_query_params(self):
    self.activities[0]['object'].update({
        'content': 'asdf http://other/link?utm_source=x&utm_medium=y&a=b qwert',
        'upstreamDuplicates': ['http://or.ig/post?utm_campaign=123'],
        })
    FakeGrSource.comment = {'content': 'qwert'}
    self.check_response('/comment/fake/%s/000/111', """\
<article class="h-entry">
<data class="p-uid" value=""></data>
  <div class="e-content p-name">
  qwert
  <a class="u-mention" aria-hidden="true" href="http://other/link?a=b"></a>
  </div>
  <a class="u-in-reply-to" href="http://or.ig/post"></a>
</article>
""")

  def test_dedupe_http_and_https(self):
    self.activities[0]['object'].update({
      'content': 'X http://mention/only Y https://reply Z https://upstream '
                 'W http://all',
      'upstreamDuplicates': ['http://upstream/only',
                             'http://upstream',
                             'http://all',
                           ],
      })

    FakeGrSource.comment = {
      'inReplyTo': [{'url': 'https://reply/only'},
                    {'url': 'http://reply'},
                    {'url': 'https://all'},
                  ],
    }
    self.check_response('/comment/fake/%s/000/111', """\
<article class="h-entry">
<data class="p-uid" value=""></data>
  <div class="e-content p-name">
  <a class="u-mention" aria-hidden="true" href="http://all/"></a>
  <a class="u-mention" aria-hidden="true" href="http://mention/only"></a>
  <a class="u-mention" aria-hidden="true" href="http://upstream/only"></a>
  <a class="u-mention" aria-hidden="true" href="https://reply/"></a>
  <a class="u-mention" aria-hidden="true" href="https://upstream/"></a>
  </div>
  <a class="u-in-reply-to" href="http://reply"></a>
  <a class="u-in-reply-to" href="https://all"></a>
  <a class="u-in-reply-to" href="https://reply/only"></a>
</article>
""")

  def test_tag_without_url(self):
    self.activities[0]['object'] = {
      'id': 'tag:fa.ke,2013:000',
      'tags': [{'foo': 'bar'}],
    }
    self.check_response('/post/fake/%s/000', """\
<article class="h-entry">
<data class="p-uid" value="tag:fa.ke,2013:000"></data>
  <span class="p-name"></span>
  <div class="">
  </div>
</article>
""")

  def test_head(self):
    resp = self.client.head(f'/post/fake/{self.source.key.string_id()}/000')
    self.assertEqual(200, resp.status_code)

  def test_in_blocklist(self):
    FakeGrSource.comment = dict(FakeGrSource.comment, author={'numeric_id': 'blocked'})
    self.source.blocked_ids = ['blocked']
    self.source.put()

    self.check_response('/comment/fake/%s/000/111', expected_status=410)
