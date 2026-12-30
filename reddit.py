"""Reddit source code and datastore model classes.

The Reddit API is dead. This only remains so that we can keep serving existing
webmention source pages from the datastore. https://github.com/snarfed/bridgy/issues/2255
"""
from granary import source as gr_source

import models
import util


class GrReddit(gr_source.Source):
  """Minimal stand-in for :class:`granary.reddit.Reddit`.

  Only has what we need to serve existing pages. Lets us avoid depending on praw,
  which :mod:`granary.reddit` imports.
  """
  DOMAIN = 'reddit.com'
  BASE_URL = 'https://reddit.com'
  NAME = 'Reddit'

  def user_url(self, username):
    return f'https://{self.DOMAIN}/user/{username}'


class Reddit(models.Source):
  """A Reddit account.

  The key name is the username.
  """
  GR_CLASS = GrReddit
  gr_source = GrReddit()
  SHORT_NAME = 'reddit'
  TYPE_LABELS = {
    'post': 'submission',
    'comment': 'comment',
  }
  CAN_BACKFEED = False
  CAN_PUBLISH = False
  AUTO_POLL = False
  USERNAME_KEY_ID = True
  URL_CANONICALIZER = util.UrlCanonicalizer(domain=GR_CLASS.DOMAIN)

  def silo_url(self):
    """Returns the Reddit account URL, e.g. https://reddit.com/user/foo."""
    return self.gr_source.user_url(self.username)

  def label_name(self):
    """Returns the username."""
    return self.username
