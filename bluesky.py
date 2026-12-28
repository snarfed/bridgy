import logging
from urllib.parse import quote

from flask import request
from google.cloud import ndb
from granary import as1
from granary import bluesky as gr_bluesky
from lexrpc.base import AT_URI_RE
import lexrpc.client
from markupsafe import Markup
from oauth_dropins import bluesky as oauth_bluesky
from webutil.flask_util import error, flash, FlashErrors
from webutil.util import json_loads
import requests
from requests_oauth2client import InvalidGrant

from flask_app import app
import models
import util

logger = logging.getLogger(__name__)

TASK_RETRIES_HEADER = 'X-AppEngine-TaskRetryCount'


class Bluesky(models.Source):
  """A Bluesky account. Key id is DID."""
  SHORT_NAME = 'bluesky'
  GR_CLASS = gr_bluesky.Bluesky
  CAN_PUBLISH = True
  OAUTH_START = oauth_bluesky.OAuthStart
  AUTH_MODEL = oauth_bluesky.BlueskyAuth
  MICROPUB_TOKEN_PROPERTY = 'password'
  URL_CANONICALIZER = util.UrlCanonicalizer(
          domain=GR_CLASS.DOMAIN,
          # Bluesky does not support HEAD requests.
          redirects=False)

  @staticmethod
  def new(auth_entity, **kwargs):
    """Creates and returns a :class:`Bluesky` entity.

    Args:
      auth_entity: :class:`oauth_bluesky.BlueskyAuth`
      kwargs: property values
    """
    assert 'username' not in kwargs
    assert 'id' not in kwargs
    user = json_loads(auth_entity.user_json)
    handle = user.get('handle')
    return Bluesky(id=auth_entity.key_id(),
                   username=handle,
                   auth_entity=auth_entity.key,
                   name=user.get('displayName'),
                   picture=user.get('avatar'),
                   url=gr_bluesky.Bluesky.user_url(handle),
                   **kwargs)

  def urls_and_domains(self, auth_entity, user_url, actor=None, **kwargs):
    """Adds the handle domain as a URL, unless it's on ``bsky.social``."""
    if not actor:
      actor = self.gr_source.to_as1_actor(json_loads(auth_entity.user_json))

    handle = actor.get('username')
    if handle and not util.domain_or_parent_in(handle, [gr_bluesky.DEFAULT_PDS_DOMAIN]):
      logger.info(f'Adding handle domain {handle} to URLs')
      actor = {
        **actor,
        'urls': [*as1.get_objects(actor, 'urls'), {'value': f'https://{handle}/'}],
      }

    return super().urls_and_domains(auth_entity, user_url, actor=actor, **kwargs)

  def silo_url(self):
    """Returns the Bluesky account URL, e.g. ``https://bsky.app/profile/foo.com``."""
    # could use self.gr_source here, but that goes through heavyweight OAuth client
    # setup, which we want to avoid
    return gr_bluesky.Bluesky.user_url(self.username)

  def label_name(self):
    """Returns the Bluesky handle."""
    return self.username

  def format_for_source_url(self, id):
    """
    Bluesky keys (AT URIs) contain slashes, so must be double-encoded.
    This is due to a particular behaviour in WSGI:
    https://github.com/pallets/flask/issues/900
    They do not need to be decoded correspondingly.
    """
    return quote(quote(id, safe=''))

  def post_id(self, url):
    if url.startswith('at://'):
      # Bluesky can't currently resolve AT URIs containing handles,
      # even though they are technically valid. Replace it with DID.
      return url.replace(f'at://{self.username}', f'at://{self.key_id()}')

    try:
      return gr_bluesky.web_url_to_at_uri(url, did=self.key_id(), handle=self.username)
    except ValueError:
      return None

  @classmethod
  def button_html(cls, feature, form_extra=Markup(''), source=None, **kwargs):
    """Override to POST directly to /bluesky/oauth/start with encoded state."""
    assert isinstance(form_extra, Markup), form_extra
    state = util.encode_oauth_state({'operation': 'add', 'feature': feature})

    return cls.OAUTH_START.button_html(
        '/bluesky/oauth/start',
        form_extra=form_extra +
          Markup('\n<input name="state" type="hidden" value="{}" />').format(state),
        image_prefix='/oauth_dropins_static/',
        handle=source.username if source and source.username else None,
        **kwargs)

  def canonicalize_url(self, url, **kwargs):
    """Canonicalizes a post or object URL.

    Overrides :class:`Source`'s to convert ``staging.bsky.app`` to ``bsky.app``,
    to convert at:// URIs to bsky.app URLs, and to replace this user's handle
    with their DID.

    https://github.com/snarfed/bridgy/issues/1923
    """
    if url.startswith('at://'):
      url = gr_bluesky.at_uri_to_web_url(url)
      if not url:
        return None

    url = url.replace('https://staging.bsky.app/', 'https://bsky.app/')
    url = super().canonicalize_url(url)

    handle_url = f'https://bsky.app/profile/{self.username}'
    if url and self.username and (url == handle_url
                                  or url.startswith(f'{handle_url}/')):
      url = f'https://bsky.app/profile/{self.key_id()}{url.removeprefix(handle_url)}'

    return url

  def preprocess_for_publish(self, obj):
    """Extends :meth:`Source.preprocess_for_publish` to omit at:// URIs for
    records that aren't ``app.bsky.feed.post``.

    https://github.com/snarfed/bridgy/issues/2248
    """
    super().preprocess_for_publish(obj)

    for field in ('inReplyTo', 'object'):
      objs = as1.get_objects(obj, field)
      posts = [o for o in objs
               if not (match := AT_URI_RE.fullmatch(o.get('url') or o.get('id') or ''))
               or match['collection'] == 'app.bsky.feed.post']
      if len(posts) < len(objs):
        logger.info(f'Omitting non-post at:// URIs from {field}')
        obj[field] = posts

  def get_activities_response(self, *args, **kwargs):
    """Raise DisableSource if we get a 400 with a token error.

    https://atproto.com/specs/xrpc#summary-of-http-status-codes ...but not
    explicitly mentioned there, or in https://atproto.com/specs/lexicon , or
    anywhere else similar. Some discussion in
    https://github.com/bluesky-social/atproto/discussions/1711#discussioncomment-7203160

    OAuth refresh tokens are single use, so if our token is rejected, another
    request may have just refreshed it. The first time, return HTTP 502 so that the
    task retries with the new token, if there is one. If a retry's token is also
    rejected, raise DisableSource.
    """
    try:
      return super().get_activities_response(*args, **kwargs)
    except InvalidGrant as e:
      logging.warning(e)
      if int(request.headers.get(TASK_RETRIES_HEADER, 0)) == 0:
        error('OAuth token was rejected, another request may have refreshed it', status=502)
      raise models.DisableSource()
    except requests.HTTPError as e:
      util.interpret_http_exception(e)
      if util.content_type(e.response) == 'application/json':
        resp = e.response.json()
        msg = resp.get('message') or ''
        if (resp.get('error') in lexrpc.client.TOKEN_ERRORS
            or msg == 'Profile not found'
            or msg.startswith('Could not find user info ')):
          raise models.DisableSource()
      raise


class OAuthStart(FlashErrors, oauth_bluesky.OAuthStart):
  ON_ERROR_REDIRECT_TO = '/'

  @property
  def CLIENT_METADATA(self):
    return util.bluesky_oauth_client_metadata()

  def redirect_url(self, state=None, **kwargs):
    """Requests scopes for all features the source will have afterward.

    Each login overwrites the auth entity's token, and scopes are per token.
    https://github.com/snarfed/bridgy/issues/1909
    """
    state_obj = util.decode_oauth_state(state)
    features = (state_obj.get('feature') or '').split(',')

    source_key = state_obj.get('source') or state_obj.get('source_key')
    if source_key and (source := ndb.Key(urlsafe=source_key).get()):
      if state_obj.get('operation') == 'delete':
        features = [f for f in source.features if f not in features]
      else:
        features += source.features

    self.SCOPE = ' '.join(util.BLUESKY_PUBLISH_SCOPES if 'publish' in features
                          else util.BLUESKY_LISTEN_SCOPES)
    logger.info(f'Requesting scopes for features {features}')
    return super().redirect_url(state=state, **kwargs)


class OAuthCallback(FlashErrors, oauth_bluesky.OAuthCallback):
  ON_ERROR_REDIRECT_TO = '/'

  @property
  def CLIENT_METADATA(self):
    return util.bluesky_oauth_client_metadata()

  def finish(self, auth_entity, state=None):
    util.finish_auth(Bluesky, auth_entity, state)


Bluesky.OAUTH_START = OAuthStart


@app.get('/oauth-client-metadata.json')
def bluesky_client_metadata():
  """https://docs.bsky.app/docs/advanced-guides/oauth-client#client-and-server-metadata"""
  return util.bluesky_oauth_client_metadata()


app.add_url_rule('/bluesky/oauth/start',
                 view_func=OAuthStart.as_view('bluesky_oauth_start', '/bluesky/oauth/callback'),
                 methods=['POST'])
app.add_url_rule('/bluesky/oauth/callback',
                 view_func=OAuthCallback.as_view('bluesky_oauth_callback', 'unused'))
app.add_url_rule('/bluesky/delete/finish',
                 view_func=OAuthCallback.as_view('bluesky_delete_finish', 'unused'))
app.add_url_rule('/bluesky/publish/start',
                 view_func=OAuthStart.as_view('bluesky_publish_finish', '/publish/bluesky/finish'), methods=['POST'])
