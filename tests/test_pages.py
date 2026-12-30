"""Unit tests for pages.py."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
import urllib.request, urllib.parse, urllib.error
from urllib.parse import urlencode, urlparse, parse_qs

from flask import get_flashed_messages
from google.cloud import ndb
from markupsafe import Markup
import requests
from webutil.testutil import NOW, requests_response
from webutil.util import json_dumps, json_loads
from werkzeug.routing import RequestRedirect

from flask_app import app
from bluesky import Bluesky, OAuthStart
import models
from oauth_dropins import bluesky as oauth_bluesky
from models import Publish, PublishedPage, SyndicatedPost
from requests_oauth2client import OAuth2Client
import util
from . import testutil
from .testutil import FakeBlogSource

import admin, app as _app, background, flask_app, flask_background

# sources etc
import flickr, github, mastodon, reddit, tumblr, twitter, wordpress_rest

# import pages after testutil so that FakeBlogSource is defined when pages
# generates its URL routes for all source classes
import pages


class PagesTest(testutil.AppTest):

  def setUp(self):
    super().setUp()
    self.sources[0].put()
    self.auth_entities[0].access_token_str = 'towkin'
    self.auth_entities[0].put()

  def test_flashed_messages(self):
    with self.client.session_transaction() as sess:
      sess['_flashes'] = [
        ('message', Markup('<a href="http://x/">y</a>')),
        ('message', 'a <b> c'),
      ]

    body = self.client.get('/about').get_data(as_text=True)
    self.assert_multiline_in("""\
<p class="message shadow"><a href="http://x/">y</a></p>
<p class="message shadow">a &lt;b&gt; c</p>
""", body, ignore_blanks=True)

  def test_front_page(self):
    resp = self.client.get('/')
    self.assertEqual(200, resp.status_code)

  def test_no_cache_logged_in(self):
    resp = self.client.get('/')
    self.assertEqual('public, max-age=86400', resp.headers['Cache-Control'])
    self.assertEqual('Cookie', resp.headers['Vary'])

    self.client.set_cookie('logins', '/fake/123?alice')
    resp = self.client.get('/')
    self.assertEqual('no-store', resp.headers['Cache-Control'])

  def test_templates_have_no_inline_js(self):
    # inline event handlers, inline <script>s, and javascript: URLs would all
    # need 'unsafe-inline' in our Content-Security-Policy
    for name in app.jinja_env.list_templates(extensions=['html']):
      source, _, _ = app.jinja_env.loader.get_source(app.jinja_env, name)
      with self.subTest(name):
        self.assertNotRegex(
          source, r'(?i)\son[a-z]+=|<script(?![^>]*\ssrc=)[^>]*>|javascript:')

  def test_csp_report(self):
    resp = self.client.post('/csp-report', data='{}',
                            content_type='application/reports+json')
    self.assertEqual(204, resp.status_code)

  def test_poll_now(self):
    key = self.sources[0].key.urlsafe().decode()

    resp = self.client.post('/poll-now', data={'key': key})
    self.assertEqual(302, resp.status_code)
    self.assertEqual(self.source_bridgy_url, resp.headers['Location'])
    self.assert_task('poll-now', source_key=key, last_polled='1970-01-01-00-00-00')

  def test_retry(self):
    source = self.sources[0]
    source.domain_urls = ['http://orig']
    source.last_hfeed_refetch = last_hfeed_refetch = NOW - timedelta(minutes=1)
    source.put()

    resp = self.responses[0]
    resp.status = 'complete'
    resp.unsent = ['http://unsent']
    resp.sent = ['http://sent']
    resp.error = ['http://error']
    resp.failed = ['http://failed']
    resp.skipped = ['https://skipped']

    # SyndicatedPost with new target URLs
    resp.activities_json = [
      json_dumps({'object': {'url': 'https://fa.ke/1'}}),
      json_dumps({'url': 'https://fa.ke/2', 'object': {'unused': 'ok'}}),
      json_dumps({'url': 'https://fa.ke/3'}),
    ]
    resp.put()
    SyndicatedPost.insert(source, 'https://fa.ke/1', 'https://orig/1')
    SyndicatedPost.insert(source, 'https://fa.ke/2', 'http://orig/2')
    SyndicatedPost.insert(source, 'https://fa.ke/3', 'http://orig/3')

    key = resp.key.urlsafe().decode()

    # cached webmention endpoint
    util.webmention_endpoint_cache['https skipped /'] = 'asdf'

    response = self.client.post('/retry', data={'key': key})
    self.assertEqual(302, response.status_code)
    self.assertEqual(self.source_bridgy_url, response.headers['Location'])

    # status and URLs should be refreshed
    got = resp.key.get()
    self.assertEqual('new', got.status)
    self.assertCountEqual(
      ['http://unsent/', 'http://sent/', 'https://skipped/', 'http://error/',
       'http://failed/', 'https://orig/1', 'http://orig/2', 'http://orig/3'],
      got.unsent)
    for field in got.sent, got.skipped, got.error, got.failed:
      self.assertEqual([], field)

    # webmention endpoints for URL domains should be refreshed
    self.assertNotIn('https skipped /', util.webmention_endpoint_cache)

    # shouldn't have refetched h-feed
    self.assertEqual(last_hfeed_refetch, source.key.get().last_hfeed_refetch)
    self.assert_task('propagate', response_key=key)

  def test_retry_redirect_to(self):
    key = self.responses[0].put().urlsafe().decode()

    response = self.client.post('/retry', data={
      'key': key,
      'redirect_to': '/foo/bar',
    })
    self.assertEqual(302, response.status_code)
    self.assertEqual('http://localhost/foo/bar', response.headers['Location'])
    self.assert_task('propagate', response_key=key)

  def test_crawl_now(self):
    source = self.sources[0]
    source.domain_urls = ['http://orig']
    source.last_hfeed_refetch = source.last_feed_syndication_url = NOW
    source.put()

    key = source.key.urlsafe().decode()

    response = self.client.post('/crawl-now', data={'key': key})
    self.assertEqual(302, response.status_code)
    self.assertEqual(self.source_bridgy_url, response.headers['Location'])

    source = source.key.get()
    self.assertEqual(models.REFETCH_HFEED_TRIGGER, source.last_hfeed_refetch)
    self.assertIsNone(source.last_feed_syndication_url)
    self.assert_task('poll-now', source_key=key, last_polled='1970-01-01-00-00-00')

  def test_poll_now_and_retry_response_missing_key(self):
    for endpoint in '/poll-now', '/retry':
      for body in {}, {'key': self.responses[0].key.urlsafe().decode()}:  # hasn't been stored
        resp = self.client.post(endpoint, data=body)
        self.assertEqual(400, resp.status_code)

  def test_delete_source_callback(self):
    key = self.sources[0].key.urlsafe().decode()

    resp = self.client.post('/delete/start', data={
      'feature': 'listen',
      'key': key,
      'callback': 'http://withknown.com/bridgy_callback',
    })

    encoded_state = urllib.parse.quote_plus(json_dumps({
      'callback': 'http://withknown.com/bridgy_callback',
      'feature': 'listen',
      'operation': 'delete',
      'source': key,
    }, sort_keys=True))

    # when silo oauth is done, it should send us back to /SOURCE/delete/finish,
    expected_auth_url = 'http://fake/auth/url?' + urlencode({
      'redirect_uri': 'http://localhost/fake/delete/finish?state=' + encoded_state,
    })

    self.assertEqual(302, resp.status_code)
    self.assertEqual(expected_auth_url, resp.headers['Location'])

    # assume that the silo auth finishes and redirects to /fake/delete/finish
    with app.test_request_context(), self.assertRaises(RequestRedirect) as e:
      util.finish_auth(testutil.FakeSource, self.auth_entities[0], encoded_state)

    resp = e.exception.get_response()
    self.assertEqual(302, resp.status_code)
    self.assertEqual(
      'http://withknown.com/bridgy_callback?' + urlencode([
        ('result', 'success'),
        ('user', 'http://localhost/fake/0123456789'),
        ('key', ndb.Key('FakeSource', '0123456789').urlsafe().decode()),
      ]), resp.headers['Location'])

    self.assertEqual([], self.sources[0].key.get().features)

  def test_delete_source_declined(self):
    key = self.sources[0].key.urlsafe().decode()
    resp = self.client.post('/delete/start', data={
      'feature': 'listen',
      'key': key,
      'callback': 'http://withknown.com/bridgy_callback',
    })

    encoded_state = urllib.parse.quote_plus(json_dumps({
      'callback': 'http://withknown.com/bridgy_callback',
      'feature': 'listen',
      'operation': 'delete',
      'source': key,
    }, sort_keys=True))

    # when silo oauth is done, it should send us back to /SOURCE/delete/finish
    expected_auth_url = 'http://fake/auth/url?' + urlencode({
      'redirect_uri': 'http://localhost/fake/delete/finish?state='
      + encoded_state,
    })
    self.assertEqual(302, resp.status_code)
    self.assertEqual(expected_auth_url, resp.headers['Location'])

    # assume that the silo auth finishes
    with app.test_request_context(), self.assertRaises(RequestRedirect) as e:
      util.finish_auth(testutil.FakeSource, None, encoded_state)

    resp = e.exception.get_response()
    self.assertEqual(302, resp.status_code)
    self.assertEqual(
      'http://withknown.com/bridgy_callback?' + urlencode([
        ('result', 'declined')
      ]), resp.headers['Location'])

    self.assertEqual(['listen'], self.sources[0].key.get().features)

  @patch.object(testutil.OAuthStart, 'redirect_url',
                side_effect=requests.ConnectionError('Connection closed unexpectedly...'))
  def test_delete_start_redirect_url_http_error(self, _):
    resp = self.client.post('/delete/start', data={
      'feature': 'listen',
      'key': self.sources[0].key.urlsafe().decode(),
    })
    self.assertEqual(302, resp.status_code)
    location = urlparse(resp.headers['Location'])
    self.assertEqual('/fake/0123456789', location.path)
    self.assertEqual(['FakeSource API error 504: Connection closed unexpectedly...'],
                     get_flashed_messages())

    self.assertEqual(['listen'], self.sources[0].key.get().features)

  @patch.object(testutil.OAuthStart, 'redirect_url',
                side_effect=ValueError('foo bar'))
  def test_delete_start_redirect_url_value_error(self, _):
    resp = self.client.post('/delete/start', data={
      'feature': 'listen',
      'key': self.sources[0].key.urlsafe().decode(),
    })
    self.assertEqual(302, resp.status_code)
    location = urlparse(resp.headers['Location'])
    self.assertEqual('/fake/0123456789', location.path)
    self.assertEqual(['Error: foo bar'], get_flashed_messages())

    self.assertEqual(['listen'], self.sources[0].key.get().features)

  def test_delete_removes_from_logins_cookie(self):
    headers = {
      'Cookie': f'logins=/fake/{self.sources[0].key.id()}?Fake%20User|/other/1?bob',
    }

    with app.test_request_context(headers=headers):
      state = util.construct_state_param_for_add(
        feature='listen', operation='delete',
        source=self.sources[0].key.urlsafe().decode())

      with self.assertRaises(RequestRedirect) as e:
        util.finish_auth(testutil.FakeSource, self.auth_entities[0], state)

    self.assertEqual('http://localhost/', e.exception.new_url)
    self.assertIn('logins=/other/1?bob;',
                  e.exception.get_response().headers['Set-Cookie'].split(' '))

    self.assertEqual([], self.sources[0].key.get().features)

  # avoid mocking all of the complicated requests_oauth2client machinery
  @patch.object(OAuthStart, 'redirect_url',
                return_value='https://bsky.social/oauth/authorize?x=1')
  def test_delete_bluesky(self, _):
    source = Bluesky(id='did:plc:foo', username='foo.com')
    source.put()

    resp = self.client.post('/delete/start', data={
      'feature': 'listen',
      'key': source.key.urlsafe().decode(),
      'handle': 'foo.com',
    })
    self.assertEqual(302, resp.status_code)
    self.assertEqual('https://bsky.social/oauth/authorize?x=1',
                     resp.headers['Location'])

  def test_delete_multiple_features(self):
    self.sources[0].features = ['listen', 'publish']
    self.sources[0].put()

    with app.test_request_context():
      state = util.construct_state_param_for_add(
        feature='listen,publish',
        operation='delete',
        source=self.sources[0].key.urlsafe().decode())

      with self.assertRaises(RequestRedirect) as e:
        util.finish_auth(testutil.FakeSource, self.auth_entities[0], state)

    self.assertEqual('http://localhost/', e.exception.new_url)

    self.assertEqual([], self.sources[0].key.get().features)

  def test_delete_finish_removed(self):
    state = util.encode_oauth_state({
      'feature': 'listen',
      'operation': 'delete',
      'source': self.sources[0].key.urlsafe().decode(),
    })
    auth_entity = self.auth_entities[0].key.urlsafe().decode()
    resp = self.client.get(
      f'/delete/finish?auth_entity={auth_entity}&state={state}')
    self.assertEqual(404, resp.status_code)

    self.assertEqual(['listen'], self.sources[0].key.get().features)

  def test_user_page(self):
    self.sources[0].last_webmention_sent = util.now()
    self.sources[0].put()
    resp = self.client.get(self.sources[0].bridgy_path())
    self.assertEqual(200, resp.status_code)

  def test_user_page_verify_preserves_concurrent_changes(self):
    source = self.sources[0]
    source.domain_urls = ['http://primary/']
    source.domains = ['primary']
    source.put()

    @ndb.transactional()
    def discover(*args, **kwargs):
      other = source.key.get()
      other.last_polled = NOW
      other.put()
      return requests_response('<link rel="webmention" href="http://web.ment/ion">')

    self.mock_get.side_effect = discover
    resp = self.client.get(source.bridgy_path())
    self.assertEqual(200, resp.status_code)

    got = source.key.get(use_cache=False)
    self.assertEqual(NOW, got.last_polled)
    self.assertEqual('http://web.ment/ion', got.webmention_endpoint)

  def test_user_page_tumblr_verify_stores_disqus_shortname(self):
    source = tumblr.Tumblr(
      id='primary', name='primary', features=['webmention'],
      domains=['primary'], domain_urls=['http://primary/'])
    source.put()

    self.mock_get.return_value = requests_response("""
<link rel="webmention" href="http://web.ment/ion">
<script>var disqus_shortname = 'my-disqus-name';</script>""")
    resp = self.client.get(source.bridgy_path())
    self.assertEqual(200, resp.status_code)

    got = source.key.get(use_cache=False)
    self.assertEqual('http://web.ment/ion', got.webmention_endpoint)
    self.assertEqual('my-disqus-name', got.disqus_shortname)

  def test_user_page_lookup_with_username_etc(self):
    self.sources[0].username = 'FooBar'
    self.sources[0].name = 'Snoøpy Barrett'
    self.sources[0].domains = ['foox.com']
    self.sources[0].put()

    for id in 'FooBar', 'Snoøpy Barrett', 'foox.com':
      resp = self.client.get(f'/fake/{urllib.parse.quote(id.encode())}')
      self.assertEqual(301, resp.status_code)
      self.assertEqual(f'http://localhost/fake/{self.sources[0].key.id()}',
                       resp.headers['Location'])

    resp = self.client.get('/fake/nope')
    self.assertEqual(404, resp.status_code)

  def test_user_page_with_no_features_404s(self):
    self.sources[0].features = []
    self.sources[0].put()

    resp = self.client.get(self.sources[0].bridgy_path())
    self.assertEqual(404, resp.status_code)

  def test_social_user_page_mf2(self):
    """Check the custom mf2 we render on social user pages."""
    self.sources[0].features = ['listen', 'publish']
    self.sources[0].put()

    # test invite with missing object and content
    resp = json_loads(self.responses[8].response_json)
    resp['verb'] = 'invite'
    resp.pop('object', None)
    resp.pop('content', None)
    self.responses[8].response_json = json_dumps(resp)

    # test that invites render the invitee, not the inviter
    # https://github.com/snarfed/bridgy/issues/754
    self.responses[9].type = 'rsvp'
    self.responses[9].response_json = json_dumps({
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
    })

    for entity in self.responses + self.publishes + self.blogposts:
      entity.put()

    user_url = self.sources[0].bridgy_path()
    response = self.client.get(user_url)
    self.assertEqual(200, response.status_code)

    parsed = util.parse_mf2(response.get_data(as_text=True), user_url)
    hcard = parsed.get('items', [])[0]
    self.assertEqual(['h-card'], hcard['type'])
    self.assertEqual(
      ['Fake User'], hcard['properties'].get('name'))
    self.assertEqual(
      ['http://fa.ke/profile/url'], hcard['properties'].get('url'))
    self.assertEqual(
      ['enabled'], hcard['properties'].get('bridgy-account-status'))
    self.assertEqual(
      ['enabled'], hcard['properties'].get('bridgy-listen-status'))
    self.assertEqual(
      ['enabled'], hcard['properties'].get('bridgy-publish-status'))

    expected_resps = self.responses[:10]
    for item, resp in zip(hcard['children'], expected_resps):
      self.assertIn('h-bridgy-response', item['type'])
      props = item['properties']
      self.assertEqual([resp.status], props['bridgy-status'])
      self.assertEqual([json_loads(resp.activities_json[0])['url']],
                       props['bridgy-original-source'])
      self.assertEqual(resp.unsent, props['bridgy-target'])

    # check invite
    self.assertIn('Ms. Guest is invited.', response.get_data(as_text=True))
    self.assertNotIn('Mrs. Host is invited.', response.get_data(as_text=True))

    publish = hcard['children'][len(expected_resps)]
    self.assertIn('h-bridgy-publish', publish['type'])
    props = publish['properties']
    self.assertEqual([self.publishes[0].key.parent().id()], props['url'])
    self.assertEqual([self.publishes[0].status], props['bridgy-status'])

  def test_user_page_recent_private_posts(self):
    self.sources[0].recent_private_posts = pages.RECENT_PRIVATE_POSTS_THRESHOLD
    self.sources[0].put()

    resp = self.client.get(self.sources[0].bridgy_path())
    self.assertEqual(200, resp.status_code)
    self.assertIn('most of your recent posts are private', resp.get_data(as_text=True))

  def test_user_page_recent_private_posts_none(self):
    self.sources[0].recent_private_posts = None
    self.sources[0].put()

    resp = self.client.get(self.sources[0].bridgy_path())
    self.assertEqual(200, resp.status_code)
    self.assertNotIn('most of your recent posts are private', resp.get_data(as_text=True))

  def test_user_page_publishes(self):
    """Check the publish mf2 we render on social user pages."""
    self.sources[0].features = ['publish']
    self.sources[0].put()

    # unicode char
    url = 'https://ptt.com/ransomw…ocks-user-access/'
    Publish(parent=PublishedPage(id=url).key,
            source=self.sources[0].key).put()

    # micropub publish, no parent
    Publish(source=self.sources[0].key,
            published={'url': 'http://foo', 'text': 'bar'}).put()

    # publish with string published property
    Publish(source=self.sources[0].key, published='foo bar').put()

    user_url = self.sources[0].bridgy_path()
    resp = self.client.get(user_url)
    self.assertEqual(200, resp.status_code)

    parsed = util.parse_mf2(resp.get_data(as_text=True), user_url)
    publish = parsed['items'][0]['children'][0]

  def test_user_page_escapes_html_chars(self):
    html = '<xyz> a&b'
    escaped = '&lt;xyz&gt; a&amp;b'

    activity = json_loads(self.responses[0].activities_json[0])
    activity['object']['content'] = escaped
    self.responses[0].activities_json = [json_dumps(activity)]

    resp = json_loads(self.responses[0].response_json)
    resp['content'] = escaped
    self.responses[0].response_json = json_dumps(resp)
    self.responses[0].status = 'processing'
    self.responses[0].put()

    resp = self.client.get(self.sources[0].bridgy_path())
    self.assertEqual(200, resp.status_code)
    self.assertNotIn(html, resp.get_data(as_text=True))
    self.assertIn(escaped, resp.get_data(as_text=True))

    self.assertNotIn('&lt;span class="glyphicon glyphicon-transfer"&gt;', resp.get_data(as_text=True))
    self.assertIn('<span class="glyphicon glyphicon-transfer">', resp.get_data(as_text=True))

  def test_user_page_rate_limited_never_successfully_polled(self):
    self.sources[0].rate_limited = True
    self.sources[0].last_poll_attempt = datetime(2019, 1, 1, tzinfo=timezone.utc)
    self.sources[0].put()

    resp = self.client.get(self.sources[0].bridgy_path())
    self.assertEqual(200, resp.status_code)
    self.assertIn('Not polled yet,', resp.get_data(as_text=True))

  def test_user_page_responses_before_after(self):
    for param in 'responses_before', 'responses_after':
      resp = self.client.get(f'{self.sources[0].bridgy_path()}?{param}=2022-05-09T10:13:28')
      self.assertEqual(200, resp.status_code)
      resp = self.client.get(f'{self.sources[0].bridgy_path()}?{param}=2022-05-09T10:13:28.597816+00:00')
      self.assertEqual(200, resp.status_code)
      resp = self.client.get(f'{self.sources[0].bridgy_path()}?{param}=2022-05-09T10:13:28.597816 00:00')
      self.assertEqual(200, resp.status_code)

  def test_bluesky_user_page_password(self):
    auth_entity = oauth_bluesky.BlueskyAuth(
      id='did:plc:alice',
      password='sekret',
      user_json=json_dumps({'handle': 'alice.com'}),
      session={'accessJwt': 'tok', 'refreshJwt': 'ref'},
    )
    auth_entity.put()
    Bluesky(id='did:plc:alice', username='alice.com',
            auth_entity=auth_entity.key, features=['publish']).put()

    # no Micropub for Bluesky yet, https://github.com/snarfed/bridgy/issues/2042
    resp = self.client.get('/bluesky/did:plc:alice')
    self.assertEqual(200, resp.status_code)
    self.assertNotIn('Get token', resp.get_data(as_text=True))

  def test_bluesky_user_page_dpop_token(self):
    auth_entity = oauth_bluesky.BlueskyAuth(
      id='did:plc:bob',
      dpop_token='towkin',
      user_json=json_dumps({'handle': 'bob.com'}),
    )
    auth_entity.put()
    Bluesky(id='did:plc:bob', username='bob.com',
            auth_entity=auth_entity.key, features=['publish']).put()

    resp = self.client.get('/bluesky/did:plc:bob')
    self.assertEqual(200, resp.status_code)
    self.assertNotIn('Get token', resp.get_data(as_text=True))

  def test_blog_user_page_strips_html(self):
    html = '<xyz> a&b'

    source = FakeBlogSource.new()
    source.features = ['webmention']
    source.put()

    self.blogposts[0].source = source.key
    self.blogposts[0].feed_item['title'] = html
    self.blogposts[0].put()

    resp = self.client.get(source.bridgy_path())
    self.assertEqual(200, resp.status_code)
    self.assertNotIn(html, resp.get_data(as_text=True))
    self.assertIn('ab', resp.get_data(as_text=True))

  def test_users_page(self):
    self.sources[1].put()

    resp = self.client.get('/users')
    for source in self.sources:
      self.assertIn(f'<a href="{source.bridgy_path()}" title="{source.label()}"',
                    resp.get_data(as_text=True))
      self.assertEqual(200, resp.status_code)

  def test_users_page_hides_deleted_and_disabled(self):
    deleted = testutil.FakeSource.new(features=[])
    deleted.put()
    disabled = testutil.FakeSource.new(status='disabled', features=['publish'])
    disabled.put()

    resp = self.client.get('/users')
    for entity in deleted, disabled:
      self.assertNotIn(
        f'<a href="{entity.bridgy_path()}" title="{entity.label()}"',
        resp.get_data(as_text=True))

  def test_logout(self):
    util.now = lambda: datetime(2000, 1, 1, tzinfo=timezone.utc)
    resp = self.client.post('/logout')
    self.assertIn('logins=;', resp.headers['Set-Cookie'])
    self.assertEqual(302, resp.status_code)
    self.assertEqual('http://localhost/', resp.headers['Location'])
    self.assertEqual(['Logged out.'], get_flashed_messages())

    cookie = self.client.get_cookie('__Host-session')
    self.assertTrue(cookie.secure)
    self.assertEqual('/', cookie.path)
    self.assertTrue(cookie.origin_only)

  def test_logout_get_not_allowed(self):
    resp = self.client.get('/logout')
    self.assertEqual(405, resp.status_code)

  def test_edit_web_sites_get(self):
    resp = self.client.get('/edit-websites', query_string={
      'source_key': self.sources[0].key.urlsafe().decode(),
      'token': 'towkin',
    })
    self.assertEqual(200, resp.status_code)
    self.assertEqual('no-referrer', resp.headers['Referrer-Policy'])

  def test_edit_web_sites_get_missing_token(self):
    resp = self.client.get('/edit-websites', query_string={
      'source_key': self.sources[0].key.urlsafe().decode(),
    })
    self.assertEqual(400, resp.status_code)

  def test_edit_web_sites_get_wrong_token(self):
    resp = self.client.get('/edit-websites', query_string={
      'source_key': self.sources[0].key.urlsafe().decode(),
      'token': 'nope',
    })
    self.assertEqual(403, resp.status_code)

  def test_edit_web_sites_add(self):
    source = self.sources[0]
    self.assertNotIn('foo.com', source.domains)

    resp = self.client.post('/edit-websites', data={
      'source_key': source.key.urlsafe().decode(),
      'token': 'towkin',
      'add': 'http://foo.com/',
    })
    self.assertEqual(302, resp.status_code)
    self.assertEqual(
      f'http://localhost/edit-websites?source_key={source.key.urlsafe().decode()}&token=towkin',
      resp.headers['Location'])
    self.assertEqual(['Added <a href="http://foo.com/">foo.com</a>.'],
                     get_flashed_messages())

    source = source.key.get()
    self.assertIn('foo.com', source.domains)
    self.assertIn('http://foo.com/', source.domain_urls)

  def test_edit_web_sites_add_preserves_concurrent_changes(self):
    source = self.sources[0]

    @ndb.transactional()
    def resolve(url, **kwargs):
      other = source.key.get()
      other.domain_urls = ['http://bar.com/']
      other.domains = ['bar.com']
      other.last_polled = NOW
      other.put()
      return requests_response('', url=url)

    self.mock_head.side_effect = resolve
    resp = self.client.post('/edit-websites', data={
      'source_key': source.key.urlsafe().decode(),
      'token': 'towkin',
      'add': 'http://foo.com/',
    })
    self.assertEqual(302, resp.status_code)

    got = source.key.get(use_cache=False)
    self.assertEqual(['http://bar.com/', 'http://foo.com/'], got.domain_urls)
    self.assertEqual(['bar.com', 'foo.com'], got.domains)
    self.assertEqual(NOW, got.last_polled)

  def test_edit_web_sites_add_wrong_token(self):
    source = self.sources[0]
    resp = self.client.post('/edit-websites', data={
      'source_key': source.key.urlsafe().decode(),
      'token': 'nope',
      'add': 'http://foo.com/',
    })
    self.assertEqual(403, resp.status_code)

    source = source.key.get()
    self.assertNotIn('foo.com', source.domains)

  def test_edit_web_sites_add_existing(self):
    source = self.sources[0]
    source.domain_urls = ['http://foo.com/']
    source.domains = ['foo.com']
    source.put()

    resp = self.client.post('/edit-websites', data={
      'source_key': source.key.urlsafe().decode(),
      'token': 'towkin',
      'add': 'http://foo.com/',
    })
    self.assertEqual(302, resp.status_code)
    self.assertEqual(
      f'http://localhost/edit-websites?source_key={source.key.urlsafe().decode()}&token=towkin',
      resp.headers['Location'])
    self.assertEqual(['<a href="http://foo.com/">foo.com</a> already exists.'],
                     get_flashed_messages())

    source = source.key.get()
    self.assertEqual(['foo.com'], source.domains)
    self.assertEqual(['http://foo.com/'], source.domain_urls)

  def test_edit_web_sites_add_bad(self):
    source = self.sources[0]
    resp = self.client.post('/edit-websites', data={
      'source_key': source.key.urlsafe().decode(),
      'token': 'towkin',
      'add': 'http://facebook.com/',
    })
    self.assertEqual(302, resp.status_code)
    self.assertEqual(
      f'http://localhost/edit-websites?source_key={source.key.urlsafe().decode()}&token=towkin',
      resp.headers['Location'])
    self.assertEqual(
      ['<a href="http://facebook.com/">facebook.com</a> doesn\'t look like your web site. Try again?'],
      get_flashed_messages())

    source = source.key.get()
    self.assertEqual([], source.domains)
    self.assertEqual([], source.domain_urls)

  def test_edit_web_sites_delete(self):
    source = self.sources[0]
    source.domain_urls = ['http://foo/', 'https://bar']
    source.domains = ['foo', 'bar']
    source.put()

    resp = self.client.post('/edit-websites', data={
      'source_key': source.key.urlsafe().decode(),
      'token': 'towkin',
      'delete': 'https://bar',
    })
    self.assertEqual(302, resp.status_code)
    self.assertEqual(
      f'http://localhost/edit-websites?source_key={source.key.urlsafe().decode()}&token=towkin',
      resp.headers['Location'])
    self.assertEqual(['Removed <a href="https://bar">bar</a>.'],
                     get_flashed_messages())

    source = source.key.get()
    self.assertEqual(['foo'], source.domains)
    self.assertEqual(['http://foo/'], source.domain_urls)

  @patch('util.pretty_link')
  def test_edit_web_sites_delete_preserves_concurrent_changes(self, mock_pretty_link):
    source = self.sources[0]
    source.domain_urls = ['http://foo/', 'https://bar']
    source.domains = ['foo', 'bar']
    source.put()

    # runs after the handler loads the source
    @ndb.transactional()
    def poll(url):
      other = source.key.get()
      other.last_polled = NOW
      other.put()
      return url

    mock_pretty_link.side_effect = poll
    resp = self.client.post('/edit-websites', data={
      'source_key': source.key.urlsafe().decode(),
      'token': 'towkin',
      'delete': 'https://bar',
    })
    self.assertEqual(302, resp.status_code)

    got = source.key.get(use_cache=False)
    self.assertEqual(['http://foo/'], got.domain_urls)
    self.assertEqual(['foo'], got.domains)
    self.assertEqual(NOW, got.last_polled)

  def test_edit_web_sites_delete_wrong_token(self):
    source = self.sources[0]
    source.domain_urls = ['http://foo/', 'https://bar']
    source.domains = ['foo', 'bar']
    source.put()

    resp = self.client.post('/edit-websites', data={
      'source_key': source.key.urlsafe().decode(),
      'token': 'nope',
      'delete': 'https://bar',
    })
    self.assertEqual(403, resp.status_code)

    source = source.key.get()
    self.assertEqual(['http://foo/', 'https://bar'], source.domain_urls)

  def test_edit_web_sites_delete_multiple_urls_same_domain(self):
    source = self.sources[0]
    source.domain_urls = ['http://foo.com/bar', 'https://foo.com/baz']
    source.domains = ['foo.com']
    source.put()

    resp = self.client.post('/edit-websites', data={
      'source_key': source.key.urlsafe().decode(),
      'token': 'towkin',
      'delete': 'https://foo.com/baz',
    })
    self.assertEqual(302, resp.status_code)
    self.assertEqual(
      f'http://localhost/edit-websites?source_key={source.key.urlsafe().decode()}&token=towkin',
      resp.headers['Location'])
    self.assertEqual(['Removed <a href="https://foo.com/baz">foo.com/baz</a>.'],
                     get_flashed_messages())

    source = source.key.get()
    self.assertEqual(['foo.com'], source.domains)
    self.assertEqual(['http://foo.com/bar'], source.domain_urls)

  def test_edit_web_sites_delete_all_urls_for_duplicate_domain(self):
    source = self.sources[0]
    source.domain_urls = ['https://foo.com/bar', 'https://foo.com/baz']
    source.domains = ['foo.com', 'foo.com']
    source.put()

    for url in 'https://foo.com/bar', 'https://foo.com/baz':
      resp = self.client.post('/edit-websites', data={
        'source_key': source.key.urlsafe().decode(),
        'token': 'towkin',
        'delete': url,
      })
      self.assertEqual(302, resp.status_code)

    source = source.key.get()
    self.assertEqual([], source.domains)
    self.assertEqual([], source.domain_urls)

  def test_edit_web_sites_errors(self):
    source_key = self.sources[0].key.urlsafe().decode()

    for data in (
        {},
        {'source_key': source_key, 'token': 'towkin'},
        {'token': 'towkin', 'add': 'http://foo'},
        {'token': 'towkin', 'delete': 'http://foo'},
        {'source_key': 'asdf', 'token': 'towkin', 'add': 'http://foo'},
        {'source_key': 'asdf', 'token': 'towkin', 'delete': 'http://foo', 'add': 'http://bar'},
        {'source_key': source_key, 'token': 'towkin', 'delete': 'http://missing'},
    ):
      resp = self.client.post('/edit-websites', data=data)
      self.assertEqual(400, resp.status_code)


class DiscoverTest(testutil.AppTest):

  def setUp(self):
    super().setUp()
    self.source = self.sources[0]
    self.source.domains = ['si.te']
    self.source.put()

  def check_discover(self, url, expected_message):
      resp = self.client.post('/discover', data={
        'source_key': self.source.key.urlsafe().decode(),
        'url': url,
      })
      self.assertEqual(302, resp.status_code)
      location = urlparse(resp.headers['Location'])
      detail = ' '.join((url, str(resp.status_code), repr(location), repr(resp.get_data(as_text=True))))
      self.assertEqual(self.source.bridgy_path(), location.path, detail)
      self.assertEqual([expected_message], get_flashed_messages())

  def check_fail(self, body, status_code=200, **kwargs):
    self.mock_get.return_value = requests_response(body, status=status_code, **kwargs)

    self.check_discover('http://si.te/123',
        'Failed to fetch <a href="http://si.te/123">si.te/123</a> or '
        'find a FakeSource syndication link.')
    self.assert_requests_get('http://si.te/123')

  def test_discover_param_errors(self):
    for url in ('/discover',
                '/discover?url=http://fa.ke/123',  # still missing key
                '/discover?key=bad',
                f'/discover?key={self.source.key.urlsafe().decode()}',
                ):
      resp = self.client.post(url)
      self.assertEqual(400, resp.status_code)

  def test_discover_url_not_site_or_silo_error(self):
    self.check_discover('http://not/site/or/silo',
                        'Please enter a URL on either your web site or FakeSource.')

  def test_discover_bad_url(self):
    self.check_discover("""12345'"\\'\\");|]*\x00{\r\n<\x00>�''💡""",
                        'Please enter a URL on either your web site or FakeSource.')

  def test_discover_url_silo_post(self):
    self.check_discover('http://fa.ke/123',
        'Discovering now. Refresh in a minute to see the results!')
    self.assert_task('discover', source_key=self.source, post_id='123')

  def test_discover_url_silo_event(self):
    self.check_discover('http://fa.ke/events/123',
                        'Discovering now. Refresh in a minute to see the results!')
    self.assert_task('discover', source_key=self.source, post_id='123',
                     type='event')

  def test_discover_url_silo_not_post_url(self):
    self.check_discover('http://fa.ke/',
        'Sorry, that doesn&#39;t look like a FakeSource post URL.')

  def test_discover_url_site_post_fetch_fails(self):
    self.check_fail('fooey', status_code=404)

  def test_discover_url_site_post_no_mf2(self):
    self.check_fail('<html><body>foo</body></html>')

  def test_discover_url_site_post_no_hentry(self):
    self.check_fail('<html><body><div class="h-card">foo</div></body></html>')

  def test_discover_url_site_post_no_syndication_links(self):
    self.check_fail('<html><body><div class="h-entry">foo</div></body></html>')

  def test_discover_url_site_post_syndication_link_to_other_silo(self):
    self.check_fail("""
<div class="h-entry">
  foo <a class="u-syndication" href="http://other/silo"></a>
</div>""")

  def test_discover_url_site_post_syndication_links(self):
    self.mock_get.return_value = requests_response("""
<div class="h-entry">
  foo
  <a class="u-syndication" href="http://fa.ke/222"></a>
  <a class="u-syndication" href="http://other/silo"></a>
  <a class="u-syndication" href="http://fa.ke/post/444"></a>
</div>""")

    self.assertEqual(0, SyndicatedPost.query().count())
    self.check_discover('http://si.te/123',
        'Discovering now. Refresh in a minute to see the results!')

    self.assertCountEqual([
      {'https://fa.ke/222': 'http://si.te/123'},
      {'https://fa.ke/post/444': 'http://si.te/123'},
      ], [{sp.syndication: sp.original} for sp in models.SyndicatedPost.query()])

    self.assert_requests_get('http://si.te/123')
    now = util.now()
    source = self.source.key.get()
    self.assertEqual(now, source.last_syndication_url)
    self.assert_tasks(
      {'queue': 'discover', 'source_key': self.source, 'post_id': '222'},
      {'queue': 'discover', 'source_key': self.source, 'post_id': '444'},
    )

  def test_discover_url_site_post_last_feed_syndication_url(self):
    now = util.now()
    self.source.last_feed_syndication_url = now
    self.source.put()

    self.mock_get.return_value = requests_response("""
<div class="h-entry">
  <a class="u-syndication" href="http://fa.ke/222"></a>
</div>""")

    self.check_discover('http://si.te/123',
        'Discovering now. Refresh in a minute to see the results!')
    self.assert_requests_get('http://si.te/123')

    source = self.source.key.get()
    self.assertEqual(now, source.last_syndication_url)
    self.assert_task('discover', source_key=self.source, post_id='222')
