"""Unit tests for bluesky.py."""
from unittest import mock
from urllib.parse import parse_qs, urlparse

from oauth_dropins import bluesky as oauth_bluesky
from webutil.testutil import requests_response
from webutil.util import json_dumps
import requests
from requests_oauth2client import (
  DPoPKey,
  DPoPToken,
  InvalidGrant,
  TokenSerializer,
)
from werkzeug.routing import RequestRedirect

import background
import bluesky
from bluesky import Bluesky, OAuthCallback, OAuthStart
from flask_app import app
from models import DisableSource
import util
from . import testutil

LISTEN_SCOPE = ' '.join(util.BLUESKY_LISTEN_SCOPES)
PUBLISH_SCOPE = ' '.join(util.BLUESKY_PUBLISH_SCOPES)


class BlueskyTest(testutil.AppTest):

  def setUp(self):
    super().setUp()
    self.auth_entity = oauth_bluesky.BlueskyAuth(
      id='did:web:alice.com',
      pds_url='https://pds.com',
      password='password',
      user_json=json_dumps({
        '$type': 'app.bsky.actor.defs#profileViewDetailed',
        'handle': 'alice.com',
        'displayName': 'Alice',
        'avatar': 'http://pi.ct/ure'
      }),
      session={
        'handle': 'alice.com',
        'did': 'did:web:alice.com',
        'accessJwt': 'towkin',
        'refreshJwt': 'reephrush',
      },
    )
    self.auth_entity.put()
    self.bsky = Bluesky.new(auth_entity=self.auth_entity)

  def test_button_html_str_form_extra(self):
    with self.assertRaises(AssertionError):
      Bluesky.button_html('listen', form_extra='<b>')

  def test_new(self):
    self.assertEqual(self.auth_entity, self.bsky.auth_entity.get())
    self.assertEqual('Alice', self.bsky.name)
    self.assertEqual('alice.com', self.bsky.username)
    self.assertEqual('did:web:alice.com', self.bsky.key.string_id())
    self.assertEqual('alice.com (Bluesky)', self.bsky.label())
    self.assertEqual('alice.com', self.bsky.label_name())
    self.assertEqual('https://bsky.app/profile/alice.com', self.bsky.url)
    self.assertEqual('http://pi.ct/ure', self.bsky.picture)

    self.assertEqual('tag:bsky.app,2013:did:web:alice.com', self.bsky.user_tag_id())
    self.assertEqual('https://bsky.app/profile/alice.com', self.bsky.silo_url())
    self.assertEqual({
      'accessJwt': 'towkin',
      'refreshJwt': 'reephrush',
    }, self.bsky.gr_source.client.session)

  def test_urls_and_domains_handle_domain(self):
    self.assertEqual(
      (['https://alice.com/'], ['alice.com']),
      self.bsky.urls_and_domains(None, None, actor={'username': 'alice.com'}))

  def test_urls_and_domains_bsky_social_handle(self):
    self.assertEqual(([], []), self.bsky.urls_and_domains(
      None, None, actor={'username': 'alice.bsky.social'}))

  def test_format_for_source_url(self):
    self.assertEqual('at%253A%252F%252Fid', self.bsky.format_for_source_url('at://id'))

  def test_post_id(self):
    good = 'at://did:web:alice.com/app.bsky.feed.post/123'
    self.assertEqual(good, self.bsky.post_id(good))
    self.assertEqual(good, self.bsky.post_id('at://alice.com/app.bsky.feed.post/123'))
    self.assertEqual(good, self.bsky.post_id('https://bsky.app/profile/alice.com/post/123'))

    # https://console.cloud.google.com/errors/detail/CI2OgbfAh-beEA?project=brid-gy
    self.assertIsNone(self.bsky.post_id('https://bsky.app/search?q=https%3A%2F%2Fangadh.com%2Fgraeberandthiel'))

  def test_canonicalize_url(self):
    for input, expected in [
        ('https://bsky.app/foo', 'https://bsky.app/foo'),
        ('http://bsky.app/foo', 'https://bsky.app/foo'),
        ('https://staging.bsky.app/foo', 'https://bsky.app/foo'),
        ('at://did:web:alice.com', 'https://bsky.app/profile/did:web:alice.com'),
        ('at://did:web:alice.com/app.bsky.feed.post/123', 'https://bsky.app/profile/did:web:alice.com/post/123'),
        ('at://did:web:alice.com/site.standard.document/123', None),
        ('at://did:plc:bob/app.bsky.feed.post/123', 'https://bsky.app/profile/did:plc:bob/post/123'),
        # https://github.com/snarfed/bridgy/issues/1923
        ('https://bsky.app/profile/alice.com', 'https://bsky.app/profile/did:web:alice.com'),
        ('https://bsky.app/profile/alice.com/post/123', 'https://bsky.app/profile/did:web:alice.com/post/123'),
        ('https://bsky.app/profile/did:web:alice.com/post/123', 'https://bsky.app/profile/did:web:alice.com/post/123'),
        ('https://bsky.app/profile/alice.com.evil/post/123', 'https://bsky.app/profile/alice.com.evil/post/123'),
        ('https://bsky.app/profile/bob.example/post/123', 'https://bsky.app/profile/bob.example/post/123'),
    ]:
      self.assertEqual(expected, self.bsky.canonicalize_url(input))

  def test_preprocess_for_publish_omits_non_post_at_uris(self):
    """https://github.com/snarfed/bridgy/issues/2248"""
    obj = {
      'objectType': 'comment',
      'inReplyTo': [
        {'url': 'http://orig.domain/baz'},
        {'url': 'at://did:plc:foo/site.standard.document/123'},
        {'url': 'https://bsky.app/profile/foo.com/post/456'},
        {'url': 'at://did:plc:foo/app.bsky.feed.post/456'},
      ],
    }
    self.bsky.preprocess_for_publish(obj)
    self.assertEqual({
      'objectType': 'comment',
      'inReplyTo': [
        {'url': 'http://orig.domain/baz'},
        {'url': 'https://bsky.app/profile/foo.com/post/456'},
        {'url': 'at://did:plc:foo/app.bsky.feed.post/456'},
      ],
    }, obj)

  def test_delete(self):
    self.bsky.features = ['listen', 'publish']
    self.bsky.put()

    state = util.encode_oauth_state({
      'operation': 'delete',
      'feature': 'listen,publish',
      'source': self.bsky.key.urlsafe().decode(),
    })
    with self.assertRaises(RequestRedirect) as redir, app.test_request_context():
      OAuthCallback('unused').finish(self.auth_entity, state=state)

    self.assertEqual('http://localhost/',
                     redir.exception.get_response().headers['Location'])
    self.assertEqual([], self.bsky.key.get().features)

  def test_get_activities(self):
    self.mock_get.return_value = requests_response(
      {'feed': []}, content_type='application/json')
    self.assertEqual([], self.bsky.get_activities())
    self.assert_requests_get(
      'https://pds.com/xrpc/app.bsky.feed.getAuthorFeed?actor=did%3Aweb%3Aalice.com')

  def test_get_activities_error(self):
    self.mock_get.return_value = requests_response(
      {}, status=400, content_type='application/json')
    with self.assertRaises(requests.HTTPError):
      self.bsky.get_activities()
    self.assert_requests_get(
      'https://pds.com/xrpc/app.bsky.feed.getAuthorFeed?actor=did%3Aweb%3Aalice.com')

  def test_get_activities_token_error(self):
    token_error = {'error': 'ExpiredToken', 'message': 'Token has been revoked'}
    self.mock_get.return_value = requests_response(
      token_error, status=400, content_type='application/json')
    self.mock_post.return_value = requests_response(
      token_error, status=400, content_type='application/json')
    with self.assertRaises(DisableSource):
      self.bsky.get_activities()
    self.assert_requests_get(
      'https://pds.com/xrpc/app.bsky.feed.getAuthorFeed?actor=did%3Aweb%3Aalice.com')
    self.assert_requests_post(
      'https://pds.com/xrpc/com.atproto.server.refreshSession')

  def _poll_invalid_grant(self, retry_count):
    self.bsky.features = ['listen']
    self.bsky.put()
    self.mock_get.side_effect = InvalidGrant(requests_response(''), 'foo', 'bar')

    resp = background.app.test_client().post('/_ah/queue/poll', data={
      'source_key': self.bsky.key.urlsafe().decode(),
      'last_polled': self.bsky.last_polled.strftime(util.POLL_TASK_DATETIME_FORMAT),
    }, headers={bluesky.TASK_RETRIES_HEADER: retry_count})
    self.assert_requests_get(
      'https://pds.com/xrpc/app.bsky.feed.getAuthorFeed?actor=did%3Aweb%3Aalice.com&limit=30')
    return resp

  def test_poll_oauth_invalid_grant_first_attempt_retries(self):
    resp = self._poll_invalid_grant('0')
    self.assertEqual(502, resp.status_code)

    source = self.bsky.key.get(use_cache=False)
    self.assertEqual('enabled', source.status)
    self.assertEqual(self.bsky.last_polled, source.last_polled)

  def test_poll_oauth_invalid_grant_on_retry_disables(self):
    resp = self._poll_invalid_grant('1')
    self.assertEqual(200, resp.status_code)
    self.assertEqual('disabled', self.bsky.key.get(use_cache=False).status)

  def test_bluesky_client_metadata(self):
    resp = app.test_client().get('/oauth-client-metadata.json')
    self.assertEqual(200, resp.status_code)
    # the template's auth fields depend on whether there's a
    # bluesky_oauth_private_jwk file
    self.assert_equals({
      **oauth_bluesky.CLIENT_METADATA_TEMPLATE,
      'client_id': 'http://localhost/oauth-client-metadata.json',
      'client_name': 'Bridgy',
      'client_uri': 'http://localhost/',
      'redirect_uris': [
        'http://localhost/bluesky/oauth/callback',
        'http://localhost/bluesky/delete/finish',
        'http://localhost/micropub-token/bluesky/finish',
        'http://localhost/publish/bluesky/finish',
      ],
      'scope': 'atproto rpc?lxm=app.bsky.feed.getAuthorFeed&lxm=app.bsky.feed.getPostThread&lxm=app.bsky.feed.getLikes&lxm=app.bsky.feed.getRepostedBy&lxm=app.bsky.actor.getProfile&aud=did:web:api.bsky.app%23bsky_appview repo:app.bsky.feed.post repo:app.bsky.feed.like repo:app.bsky.feed.repost repo:app.bsky.graph.follow repo:app.bsky.graph.block blob:*/*',
    }, resp.get_json())

  @mock.patch.object(oauth_bluesky.OAuthStart, 'redirect_url', autospec=True,
                     return_value='https://bsky.social/oauth/authorize')
  def test_oauth_start_scopes(self, mock_redirect_url):
    self.bsky.features = ['listen', 'publish']
    self.bsky.put()
    source_key = self.bsky.key.urlsafe().decode()

    for state, scope in (
        ({'operation': 'add', 'feature': 'listen'}, LISTEN_SCOPE),
        ({'operation': 'add', 'feature': 'publish'}, PUBLISH_SCOPE),
        ({'operation': 'add', 'feature': 'listen,publish'}, PUBLISH_SCOPE),
        # publish via the website
        ({'source_key': source_key}, PUBLISH_SCOPE),
        # delete one feature, keep scopes for the other
        ({'operation': 'delete', 'feature': 'publish', 'source': source_key},
         LISTEN_SCOPE),
        ({'operation': 'delete', 'feature': 'listen', 'source': source_key},
         PUBLISH_SCOPE),
    ):
      with self.subTest(state=state), app.test_request_context():
        start = OAuthStart('/bluesky/oauth/callback')
        self.assertEqual('https://bsky.social/oauth/authorize',
                         start.redirect_url(state=util.encode_oauth_state(state)))
        self.assertEqual(scope, mock_redirect_url.call_args.args[0].SCOPE)

  def test_oauth_callback_add(self):
    self.mock_get.return_value = requests_response('')

    state = util.encode_oauth_state({'operation': 'add', 'feature': 'listen'})
    with self.assertRaises(RequestRedirect) as redir, app.test_request_context('/'):
      OAuthCallback('unused').finish(self.auth_entity, state=state)

    location = urlparse(redir.exception.get_response().headers['Location'])
    self.assertEqual('/bluesky/did:web:alice.com', location.path)
    self.assert_requests_get('https://alice.com/')

  def test_oauth_callback_delete(self):
    self.bsky.features = ['listen', 'publish']
    self.bsky.put()

    state = util.encode_oauth_state({
      'operation': 'delete',
      'feature': 'listen,publish',
      'source': self.bsky.key.urlsafe().decode(),
    })

    with self.assertRaises(RequestRedirect) as redir, app.test_request_context():
      OAuthCallback('unused').finish(self.auth_entity, state=state)

    self.assertEqual('http://localhost/',
                     redir.exception.get_response().headers['Location'])
    self.assertEqual([], self.bsky.key.get().features)

  def test_oauth_callback_no_auth_entity(self):
    with self.assertRaises(RequestRedirect) as redir, app.test_request_context('/'):
      OAuthCallback('unused').finish(None)

    location = urlparse(redir.exception.get_response().headers['Location'])
    self.assertEqual('/', location.path)

  @mock.patch('oauth_dropins.bluesky.oauth_client_for_pds')
  def test_gr_source_oauth(self, _):
    dpop_token = DPoPToken(access_token='towkin', _dpop_key=DPoPKey.generate())
    auth_entity = oauth_bluesky.BlueskyAuth(
      id='did:plc:alice',
      pds_url='https://bsky.social',
      dpop_token=TokenSerializer().dumps(dpop_token),
      user_json=json_dumps({
        '$type': 'app.bsky.actor.defs#profileViewDetailed',
        'handle': 'alice.bsky.social',
      }),
    )
    auth_entity.put()
    bsky = Bluesky(id='did:plc:alice', auth_entity=auth_entity.key,
                   username='alice.bsky.social')

    with app.test_request_context('/'):
      gr = bsky.gr_source

    self.assertIsNotNone(gr.client.auth)
    self.assertIsNone(gr._app_password)
