"""Twitter source code and datastore model classes.

The Twitter API is dead. This only remains so that we can keep serving existing
webmention source pages from the datastore.
"""
from granary import source as gr_source

import models
import util


class GrTwitter(gr_source.Source):
  """Minimal stand-in for :class:`granary.twitter.Twitter`.

  Only has what we need to serve existing pages. Lets us avoid depending on
  tweepy, which :mod:`granary.twitter` imports.
  """
  DOMAIN = 'twitter.com'
  BASE_URL = 'https://twitter.com/'
  NAME = 'Twitter'

  def user_url(self, username):
    return f'https://{self.DOMAIN}/{username}'


class Twitter(models.Source):
  """A Twitter account.

  The key name is the username.
  """
  GR_CLASS = GrTwitter
  gr_source = GrTwitter()
  SHORT_NAME = 'twitter'
  TYPE_LABELS = {
    'post': 'tweet',
    'comment': '@-reply',
    'repost': 'retweet',
    'like': 'favorite',
  }
  CAN_BACKFEED = False
  CAN_PUBLISH = False
  AUTO_POLL = False
  USERNAME_KEY_ID = True
  URL_CANONICALIZER = util.UrlCanonicalizer(
    domain=GR_CLASS.DOMAIN,
    approve=r'https://twitter\.com/[^/?]+/status/[^/?]+$',
    reject=r'https://twitter\.com/.+\?protected_redirect=true')

  def silo_url(self):
    """Returns the Twitter account URL, e.g. https://twitter.com/foo."""
    return self.gr_source.user_url(self.username)

  def label_name(self):
    """Returns the username."""
    return self.username

  def canonicalize_url(self, url, activity=None, **kwargs):
    """Normalize ``/statuses/`` to ``/status/``.

    https://github.com/snarfed/bridgy/issues/618
    """
    url = url.replace('/statuses/', '/status/')
    return super().canonicalize_url(url, **kwargs)
