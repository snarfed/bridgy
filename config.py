"""Flask config.

https://flask.palletsprojects.com/en/latest/config/
"""
from webutil import appengine_info, util

SESSION_COOKIE_SECURE = True
SESSION_COOKIE_HTTPONLY = True
# __Host- prefix stops sibling subdomains from setting this cookie
# https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Set-Cookie#cookie_prefixes
SESSION_COOKIE_NAME = '__Host-session'
# Not strict because OAuth callbacks are cross-site redirects, and they read and
# write logins and flash messages in the session, which strict blocks.
SESSION_COOKIE_SAMESITE = 'Lax'

if appengine_info.DEBUG:
  ENV = 'development'
  CACHE_TYPE = 'NullCache'
  SECRET_KEY = 'sooper seekret'
else:
  ENV = 'production'
  CACHE_TYPE = 'SimpleCache'
  SECRET_KEY = util.read('flask_secret_key')
