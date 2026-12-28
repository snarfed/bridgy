"""Unit tests for publish.py."""
import html
import socket
import urllib.request, urllib.parse, urllib.error

from flask import get_flashed_messages
from granary import source as gr_source
import grpc
from oauth_dropins import bluesky as oauth_bluesky
from unittest.mock import ANY, patch
from webutil.appengine_config import error_reporting_client
from webutil.testutil import requests_response
from webutil.util import json_dumps, json_loads
import requests
from requests_oauth2client import InvalidGrant
from werkzeug.exceptions import BadRequest

from bluesky import Bluesky
from flask_app import app
from models import Publish, PublishedPage
import publish
from . import testutil
from .testutil import FakeSource
import util


class FakeSend(publish.Send):
  # populated in setUp()
  auth_entity = None
  oauth_state = None

  def dispatch_request(self):
    state = (util.encode_oauth_state(self.oauth_state)
             if self.oauth_state else None)
    return self.finish(self.auth_entity, state)

app.add_url_rule('/publish/fake', view_func=FakeSend.as_view('test_publish_fake'))


class GrpcContentionError(Exception):
  def code(self):
    return grpc.StatusCode.ABORTED
  def details(self):
    return 'too much contention on these datastore entities...'


class PublishTest(testutil.AppTest):

  def setUp(self):
    super().setUp()
    publish.SOURCES['fake'] = FakeSource
    publish.SOURCE_DOMAINS['fa.ke'] = FakeSource

    self.auth_entity = FakeSend.auth_entity = testutil.FakeAuthEntity(id='0123456789')
    self.source = FakeSource(
      id='foo.com', features=['publish'], domains=['foo.com'],
      domain_urls=['http://foo.com/'], auth_entity=self.auth_entity.key)
    self.source.put()

    FakeSend.oauth_state = {
      'source_url': 'http://foo.com/bar',
      'target_url': 'https://brid.gy/publish/fake',
      'source_key': self.source.key.urlsafe().decode(),
      'include_link': gr_source.INCLUDE_LINK,
    }
    self.post_html = '<article class="h-entry"><p class="e-content">%s</p></article>'
    self.backlink = '\n<a href="http://localhost/publish/fake"></a>'

  def get_response(self, source=None, target=None, preview=False,
                   interactive=False, params=None):
    if params is None:
      params = {}
    params.update({
      'source': source or 'http://foo.com/bar',
      'target': target or 'https://brid.gy/publish/fake',
      'source_key': self.source.key.urlsafe().decode(),
      })

    assert not (preview and interactive)
    if interactive:
      return self.client.get('/publish/fake', data=params)
    elif preview:
      return self.client.post('/publish/preview', data=params)
    else:
      return self.client.post('/publish/webmention', data=params)

  def _get_response(self, url, body='', backlink=None, **kwargs):
    """Builds a requests_response with the backlink HTML appended, like a real
    bridgy response would have.
    """
    return requests_response(
      body + (self.backlink if backlink is None else backlink), url=url, **kwargs)

  def assert_response(self, expected, status=None, preview=False,
                      interactive=False, **kwargs):
    resp = self.get_response(preview=preview, interactive=interactive, **kwargs)
    body = html.unescape(resp.get_data(as_text=True))
    self.assertEqual(status, resp.status_code,
                     f'{status} != {resp.status_code}: {body}')
    if preview:
      self.assertIn(expected, body,
                    f'{expected!r}\n\n=== vs ===\n\n{body!r}')
    elif interactive:
      for exp, got in zip([expected] if isinstance(expected, str) else expected,
                          get_flashed_messages()):
        self.assertIn(exp, html.unescape(got))
    else:
      if resp.headers['Content-Type'].startswith('application/json'):
        body = json_loads(body)['content' if status < 300 else 'error']
      self.assertIn(expected, body)

    return resp

  def assert_success(self, expected, interactive=False, **kwargs):
    status = 302 if interactive else 200
    return self.assert_response(expected, status=status,
                                interactive=interactive, **kwargs)

  def assert_created(self, expected, interactive=False, **kwargs):
    status = 302 if interactive else 201
    return self.assert_response(expected, status=status,
                                interactive=interactive, **kwargs)

  def assert_error(self, expected, status=400, interactive=False, **kwargs):
    status = 302 if interactive else status
    return self.assert_response(expected, status=status, interactive=interactive,
                                **kwargs)

  def _check_entity(self, url='http://foo.com/bar', content='foo',
                    html_content=None, expected_html=None):
    if html_content is None:
      html_content = content
    self.assertTrue(PublishedPage.get_by_id(url))
    publish = Publish.query().get()
    self.assertEqual(self.source.key, publish.source)
    self.assertEqual('complete', publish.status)
    self.assertEqual('post', publish.type)
    self.assertEqual('FakeSource post label', publish.type_label())
    if expected_html is None:
      expected_html = (self.post_html % html_content)
    self.assertEqual(expected_html + self.backlink, publish.html)
    self.assertEqual({
      'id': 'fake id',
      'url': 'http://fake/url',
      'content': f'{content} - {url}',
      'granary_message': 'granary message',
    }, publish.published)

  def test_webmention_success(self):
    self.mock_get.return_value = self._get_response(
      'http://foo.com/bar', self.post_html % 'foo')
    resp = self.assert_created('foo - http://foo.com/bar', interactive=False)
    self.assertEqual('http://fake/url', resp.headers['Location'])
    self._check_entity()

  def test_interactive_success(self):
    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % 'foo')

    resp = self.get_response(interactive=True)
    self.assertEqual(302, resp.status_code)

    loc = urllib.parse.unquote_plus(resp.headers['Location'])
    self.assertEqual('http://localhost/fake/foo.com', loc)
    self.assertEqual(['Done! <a href="http://fake/url">Click here to view.</a>',
                      'granary message'],
                     get_flashed_messages())

    self._check_entity()

  def test_interactive_from_wrong_user_page(self):
    other_source = FakeSource.new().put()
    FakeSend.oauth_state['source_key'] = other_source.urlsafe().decode()

    resp = self.assert_error('Please log into FakeSource as fake to publish that page.',
                             interactive=True)
    self.assertEqual(f'http://localhost/fake/{other_source.id()}',
                     resp.headers['Location'])
    self.assertIsNone(Publish.query().get())

  def test_interactive_oauth_decline(self):
    FakeSend.auth_entity = None
    resp = self.assert_error(
      'If you want to publish or preview, please approve the prompt.',
      interactive=True)
    self.assertEqual('http://localhost/fake/foo.com', resp.headers['Location'])
    self.assertIsNone(Publish.query().get())

  def test_interactive_no_state(self):
    """https://github.com/snarfed/bridgy/issues/449"""
    FakeSend.oauth_state = None
    resp = self.assert_error(
      'If you want to publish or preview, please approve the prompt.',
      interactive=True)
    self.assertEqual('http://localhost/', resp.headers['Location'])

    self.assertIsNone(Publish.query().get())

  def test_success_domain_translates_to_lowercase(self):
    self.mock_get.return_value = self._get_response('http://FoO.cOm/Bar', self.post_html % 'foo')
    self.assert_created('foo - http://FoO.cOm/Bar', source='http://FoO.cOm/Bar')

  def test_success_domain_http_vs_https(self):
    self.mock_get.return_value = self._get_response('https://foo.com/bar', self.post_html % 'foo')
    self.assert_created('foo - https://foo.com/bar', source='https://foo.com/bar')

  def test_already_published(self):
    """We shouldn't allow duplicating an existing, *completed* publish."""
    page = PublishedPage(id='http://foo.com/bar')

    # these are all fine
    Publish(parent=page.key, source=self.source.key, status='failed').put()
    Publish(parent=page.key, source=self.source.key, status='complete',
            type='preview', published={'content': 'foo'}).put()

    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % 'foo')

    # first attempt should work
    self.assert_success('preview of foo - http://foo.com/bar', preview=True)
    created = self.assert_created('foo - http://foo.com/bar')
    self.assertEqual(4, Publish.query().count())
    self.assertEqual(3, Publish.query(Publish.status == 'complete').count())

    completed = list(Publish.query(Publish.status == 'complete',
                                   Publish.type == 'post'))
    self.assertEqual(1, len(completed))
    completed = completed[0]
    orig_published = completed.published

    # now that there's a complete Publish entity, more attempts should fail
    resp = self.assert_error("Sorry, you've already published that page")
    self.assertEqual(json_loads(created.get_data(as_text=True)),
                     json_loads(resp.get_data(as_text=True))['original'])
    self.assertEqual('complete', completed.key.get().status)

    # try again to test for a bug we had where a second try would succeed
    self.assert_error("Sorry, you've already published that page")

    # should still be able to preview, but the preview shouldn't modify the
    # Publish entity.
    self.assert_success('preview of foo', preview=True)
    self.assertEqual(orig_published, completed.key.get().published)

  def test_already_published_interactive(self):
    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % 'foo')

    page = PublishedPage(id='http://foo.com/bar')
    Publish(parent=page.key, source=self.source.key, status='complete',
            type='post', published={'content': 'foo'}).put()

    resp = self.assert_error("Sorry, you've already published that page",
                             interactive=True)

  def test_publish_entity_collision(self):
    page = PublishedPage(id='http://foo.com/bar')
    Publish(parent=page.key, source=self.source.key, status='new').put()
    self.assert_error("You're already publishing that post in another request.",
                      status=429)

  @patch.object(publish.PublishBase, '_get_or_add_publish_entity',
               side_effect=GrpcContentionError())
  def test_publish_entity_too_much_contention(self, _):
    self.assert_error("You're already publishing that post in another request.",
                      status=429)

  def test_already_published_then_preview_feed_with_no_items(self):
    page = PublishedPage(id='http://foo.com/bar')
    Publish(parent=page.key, source=self.source.key, status='complete',
            type='post', published={'content': 'foo'}).put()

    self.mock_get.return_value = self._get_response('http://foo.com/bar', '<div class="h-feed"></div>')
    self.assert_success('', preview=True)

  def test_more_than_one_silo(self):
    """POSSE to more than one silo should not trip the already published check"""
    class FauxSource(FakeSource):
      SHORT_NAME = 'faux'

    publish.SOURCES['faux'] = FauxSource
    FauxSource(
      id='foo.com', features=['publish'], domains=['foo.com'],
      domain_urls=['http://foo.com/']).put()

    html = self.post_html % 'foo'
    self.mock_get.side_effect = [
      self._get_response('http://foo.com/bar', html),
      self._get_response('http://foo.com/bar', html,
                         backlink='\n<a href="http://localhost/publish/faux"></a>'),
    ]


    self.assert_created('')
    self.assert_created('', target='https://brid.gy/publish/faux')

  def test_bad_target_url(self):
    for target in (
        'foo',
        'https://brid.gy/publish/googleplus',
        'https://brid.gy/publish/instagram',
    ):
      self.assert_error('Target must be brid.gy/publish/', target=target)

  def test_source_url_redirects(self):
    self.mock_head.side_effect = [
      requests_response(url='http://will/redirect',
                        redirected_url='http://foo.com/1'),
    ]
    self.mock_get.return_value = self._get_response('http://foo.com/1', self.post_html % 'foo')
    # check that we include the original link, not the resolved one
    self.assert_created('foo - http://will/redirect', source='http://will/redirect')

  def test_source_url_redirects_with_refresh_header(self):
    self.mock_head.side_effect = [
      requests_response(url='http://will/redirect',
                        headers={'refresh': '0; url=http://foo.com/1'}),
      requests_response(url='http://foo.com/1'),
    ]
    self.mock_get.return_value = self._get_response('http://foo.com/1',
                                                    self.post_html % 'foo')
    # check that we include the original link, not the resolved one
    self.assert_created('foo - http://will/redirect', #url='http://foo.com/1',
                        source='http://will/redirect')

  def test_link_rel_shortlink(self):
    self._test_shortlink("""\
<html>
<head><link rel="shortlink" href="http://foo.com/short" /></head>
<body>
""" + self.post_html % 'foo' + """\
</body>
</html>""")

  def test_expand_link_rel_shortlink(self):
    self._test_shortlink("""\
<html>
<head><link rel="shortlink" href="/short" /></head>
<body>
""" + self.post_html % 'foo' + """\
</body>
</html>""")

  def test_a_rel_shortlink(self):
    self._test_shortlink(self.post_html % """\
foo
<a rel="shortlink" href="http://foo.com/short"></a>""")

  def _test_shortlink(self, html):
    self.mock_get.return_value = self._get_response('http://foo.com/bar', html)
    self.assert_created('foo - http://foo.com/short')

  def test_rel_shortlink_overrides_redirect(self):
    self.mock_head.side_effect = [
      requests_response('http://will/redirect', redirected_url='http://foo.com/1'),
    ]
    self.mock_get.return_value = self._get_response('http://foo.com/1', self.post_html % """\
foo
<a rel="shortlink" href="http://foo.com/short"></a>""")
    self.assert_created('foo - http://foo.com/short', source='http://will/redirect')

  def test_error_escapes_source_url(self):
    source = 'foo:<img src=x onerror=alert(1)>'
    escaped = 'foo:&lt;img src=x onerror=alert(1)&gt;'

    resp = self.get_response(source=source, preview=True)
    self.assertEqual(400, resp.status_code)
    body = resp.get_data(as_text=True)
    self.assertIn(f'Unsupported source URL {escaped}', body)
    self.assertNotIn('<img', body)

    FakeSend.oauth_state['source_url'] = source
    self.get_response(interactive=True)
    self.assertEqual([f'Unsupported source URL {escaped}'], get_flashed_messages())

  def test_preview_wrong_source_escapes_label(self):
    self.source.name = '<b>x</b>'
    self.source.put()
    other = FakeSource(id='bar.com', features=['publish'], domains=['bar.com'],
                       auth_entity=self.auth_entity.key)
    other.put()
    self.mock_get.return_value = self._get_response(
      'http://foo.com/bar', self.post_html % 'foo')

    resp = self.client.post('/publish/preview', data={
      'source': 'http://foo.com/bar',
      'target': 'https://brid.gy/publish/fake',
      'source_key': other.key.urlsafe().decode(),
    })
    body = resp.get_data(as_text=True)
    self.assertIn('Try publishing that page from', body)
    self.assertIn('&lt;b&gt;x&lt;/b&gt;', body)
    self.assertNotIn('<b>x</b>', body)

  def test_bad_source(self):
    # no source
    self.source.key.delete()
    self.assert_error('Could not find <b>FakeSource</b> account for <b>foo.com</b>.')

    # source without publish feature
    self.source.features = ['listen']
    self.source.put()
    msg = 'Publish is not enabled'
    self.assert_error(msg)
    self.assert_error(msg, interactive=True)

    # status disabled
    self.source.features = ['publish']
    self.source.status = 'disabled'
    self.source.put()
    self.assert_error(msg)
    self.assert_error(msg, interactive=True)

    # two bad sources with same domain
    source_2 = self.source = FakeSource(id='z', **self.source.to_dict())
    source_2.status = 'enabled'
    source_2.features = ['listen']
    source_2.put()
    self.assert_error(msg)
    self.assert_error(msg, interactive=True)

    # one bad source, one good source, same domain. should automatically use the
    # good source.
    source_2.features.append('publish')
    source_2.put()
    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % 'xyz')
    self.assert_created('xyz - http://foo.com/bar')
    self.assertEqual(source_2.key, Publish.query().get().source)

  def test_source_with_multiple_domains(self):
    """Publish domain is second in source's domains list."""
    self.source.domains = ['baj.com', 'foo.com']
    self.source.domain_urls = ['http://baj.com/', 'http://foo.com/']
    self.source.put()
    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % 'xyz')
    self.assert_created('xyz - http://foo.com/bar')
    self.assertEqual(self.source.key, Publish.query().get().source)

  def test_source_bridgy_domain(self):
    """Source domain is brid.gy."""
    for domain in 'brid.gy', 'foo.brid.gy', 'bridgy.org':
      self.assert_error(f'Source URL should be on your own site, not {domain}',
                        source=f'http://{domain}/post')

  def test_source_missing_mf2(self):
    self.mock_get.return_value = self._get_response('http://foo.com/bar', '')
    self.assert_error('No microformats2 data found in http://foo.com/')

    self.assertTrue(PublishedPage.get_by_id('http://foo.com/bar'))
    publish = Publish.query().get()
    self.assertEqual('failed', publish.status)
    self.assertEqual(self.source.key, publish.source)

  def test_h_feed_no_items(self):
    self.mock_get.return_value = self._get_response('http://foo.com/bar', '<div class="h-feed"></div>')
    self.assert_error('No content')
    self.assertEqual('failed', Publish.query().get().status)

  def test_no_content(self):
    self.mock_get.return_value = self._get_response('http://foo.com/bar',
                             '<article class="h-entry"></article>')

    self.assert_error('No content')
    self.assertEqual('failed', Publish.query().get().status)

  def test_no_content_ignore_formatting(self):
    self.mock_get.return_value = self._get_response('http://foo.com/bar',
                             '<article class="h-entry"></article>')

    self.assert_error('No content', params={'bridgy_ignore_formatting': ''})
    self.assertEqual('failed', Publish.query().get().status)

  def test_multiple_items_chooses_first_that_works(self):
    html = ('<a class="h-card" href="http://mic.lim.com/">Mic Lim</a>\n' +
            self.post_html % 'foo')
    self.mock_get.return_value = self._get_response('http://foo.com/bar', html)
    self.assert_created('foo - http://foo.com/bar')

  def test_unpublishable_type(self):
    html = ('<p class="h-breadcrumb"><span class="e-content">not publishable</span></p>\n' +
            self.post_html % 'foo')
    self.mock_get.return_value = self._get_response('http://foo.com/bar', html)
    self.assert_created('foo - http://foo.com/bar')

  def test_type_not_implemented(self):
    self.mock_get.side_effect = [
      self._get_response('http://foo.com/bar', """
<article class="h-entry"><a class="u-like-of" href="xyz">W</a></article>"""),
      self._get_response('http://foo.com/xyz', ''),
    ]

    # FakeSource.create() raises NotImplementedError on likes
    self.assert_error('Cannot publish likes')
    self.assertEqual('failed', Publish.query().get().status)

  def test_source_url_is_domain_url(self):
    self.source.put()
    self.assert_error("Looks like that's your home page.", source='http://foo.com#')

    # query params alone shouldn't trigger this
    self.mock_get.return_value = self._get_response('http://foo.com/?p=123', self.post_html % 'foo')
    self.assert_created('foo - http://foo.com/?p=123',
                        source='http://foo.com/?p=123')

  def test_source_url_redirects_to_domain_url(self):
    self.mock_head.side_effect = [
      requests_response('http://will/redirect', redirected_url='http://foo.com'),
    ]
    self.source.put()
    self.assert_error("Looks like that's your home page.",
                      source='http://will/redirect')

  def test_source_url_is_silo(self):
    self.source.put()
    self.assert_error(
      "Looks like that's a FakeSource URL. Try one from your web site instead!",
      source='http://fa.ke/post/123')

  def test_embedded_type_not_implemented(self):
    self.mock_get.return_value = self._get_response('http://foo.com/bar', """
<article class="h-entry">
  <div class="p-like-of">
    foo <a class="u-url" href="http://url">bar</a>
  </div>
</article>""")

    # FakeSource.create() returns an error message for verb='like'
    self.assert_error("Cannot publish likes")
    self.assertEqual('failed', Publish.query().get().status)

  def test_mf1_backward_compatibility_inside_hfeed(self):
    """This is based on Blogger's default markup, e.g.
    http://daisystanton.blogspot.com/2014/06/so-elections.html
    """
    self.mock_get.return_value = self._get_response('http://foo.com/bar', """
<div class="blog-posts hfeed">
<div class="post hentry uncustomized-post-template">
<div class="post-body entry-content">
this is my article
</div></div></div>""")
    self.assert_created('this is my article - http://foo.com/bar')

  def test_ignore_hfeed_contents(self):
    """Background in https://github.com/snarfed/bridgy/issues/219"""
    self.mock_get.return_value = self._get_response('http://foo.com/bar', """
<div class="blog-posts hfeed">
<div class="e-content">my feed</div>
<div class="h-entry">
<div class="e-content">my article</div>
</div>""")
    self.assert_created('my article - http://foo.com/bar')

  def test_tumblr_markup(self):
    """This is based on Tumblr's default markup, e.g.
    http://snarfed.tumblr.com/post/84623272717/stray-cat
    """
    self.mock_get.return_value = self._get_response('http://foo.com/bar', """
<body>
<div id="content">
  <div class="post">
    <div class="copy"><p>this is my article</p></div>
    <div class="footer for_permalink"></div>
  </div>
</div>
</body>
""")
    self.assert_created('this is my article - http://foo.com/bar')

  def test_tumblr_markup_with_photo(self):
    """A tumblr post with a picture but no text.
    Based on http://require.aorcsik.com/post/98159554316/whitenoisegirl-the-clayprofessor-chris """
    self.mock_get.return_value = self._get_response('http://foo.com/bar', """
<body>
<section id="content">
  <section class="post">
    <figure>
      <div class="photo-wrapper">
        <div class="photo-wrapper-inner">
          <a href="http://my/photo/download">
            <img src="http://my/photo/url">
          </a>
        </div>
      </div>
    </figure>
  </section>
</section>
</body>
""")
    self.assert_error('No content')

  def test_tumblr_special_case_does_not_override_mf1(self):
    """Tumblr's special case should not add "h-entry" on a class
    that already has mf1 microformats on it (or it will cause the parser
    to ignore the mf2 properties).
    """
    self.mock_get.return_value = self._get_response('http://foo.com/bar', """
<!DOCTYPE html>
<html>
<head></head>
<body>
  <div id="content">
    <div class="post hentry">
      <div class="entry-content">blah</div>
      <img class="photo" src="http://baz.org/img.jpg"/>
      <a rel="bookmark" href="http://foo.com/bar"></a>
    </div>
  </div>
</body>
</html>
""")
    self.assert_created('blah - http://foo.com/bar')

  def test_tumblr_backlink_in_t_umblr_com_url(self):
    """Tumblr now rewrites links in t.umblr.com wrapper. Handle that.

    https://github.com/snarfed/bridgy/issues/609"""
    link = '<a href="http://t.umblr.com/redirect?z=http%3A%2F%2Flocalhost%2Fpublish%2Ffake&amp;t=YmZkMzQyODJmYjQ5ZmEzNDNlMWI5YmZhYmQ2MWI4NDcyNDNlMjNhOCxCOE9JaXhYUQ%3D%3D"></a>'
    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % 'foo',
                             backlink=link)
    self.assert_created('foo - http://foo.com/bar', interactive=False)

  def test_returned_type_overrides(self):
    # FakeSource returns type 'post' when it sees 'rsvp'
    self.mock_get.return_value = self._get_response('http://foo.com/bar', """
<article class="h-entry">
<p class="e-content">
<data class="p-rsvp" value="yes"></data>
<a class="u-in-reply-to" href="http://fa.ke/event"></a>
</p></article>""")
    self.assert_created('')
    self.assertEqual('post', Publish.query().get().type)

  def test_in_reply_to_domain_allows_subdomains(self):
    """(The code that handles this is in granary.Source.base_object.)"""
    subdomains = 'www.', 'mobile.', ''
    self.mock_get.side_effect = [
      self._get_response(f'http://foo.com/{i}',
f"""<div class="h-entry"><p class="e-content">
<a class="u-in-reply-to" href="http://{subdomain}fa.ke/a/b/d">foo</a>
</p></div>""")
      for i, subdomain in enumerate(subdomains)
    ]

    for i in range(len(subdomains)):
      resp = self.get_response(source=f'http://foo.com/{i}')
      self.assertEqual(201, resp.status_code, resp.get_data(as_text=True))

  def test_relative_u_url(self):
    """mf2py expands urls; this just check that we give it the source URL."""
    html = """<article class="h-entry">
<a class="u-url" href="/foo/bar"></a>
<p class="e-content">foo</p></article>"""
    self.mock_get.return_value = self._get_response('http://foo.com/bar', html)
    self.assert_created('foo - http://foo.com/foo/bar')

  @patch.object(util, 'DEBUG', new=False)
  @patch.object(util, 'LOCAL_SERVER', new=False)
  @patch.object(FakeSource.gr_source, 'preview_create',
      side_effect=requests.HTTPError(response=util.Struct(status_code='429', text='fooey')))
  @patch.object(FakeSource.gr_source, 'create',
      side_effect=requests.HTTPError(response=util.Struct(status_code='429', text='fooey')))
  @patch.object(error_reporting_client, 'report')
  def test_report_error(self, mock_report, _create, _preview_create):
    """Should report most errors from create() or preview_create()."""
    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % 'foo')

    self.assert_error('fooey', status=429)
    self.assertEqual(429, self.get_response(preview=True).status_code)

    self.assertCountEqual(
      ['Webmention None failed', 'Preview preview failed'],
      [c.args[0] for c in mock_report.call_args_list])
    for c in mock_report.call_args_list:
      self.assertEqual('https://brid.gy/fake/foo.com', c.kwargs['user'])

  def test_silo_500_returns_502_webmention(self):
    self._test_silo_500_returns_502(interactive=False)

  def test_silo_500_returns_502_interactive(self):
    self._test_silo_500_returns_502(interactive=True)

  @patch.object(FakeSource.gr_source, 'create',
      side_effect=requests.HTTPError(response=util.Struct(status_code='500', text='foooey bar')))
  def _test_silo_500_returns_502(self, _, **kwargs):
    # kwargs are passed to assert_error
    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % 'xyz')
    self.assert_error('Error: foooey bar', status=502, **kwargs)
    self.assertEqual('failed', Publish.query().get().status)

  @patch.object(FakeSource.gr_source, 'create',
               side_effect=socket.timeout('foooey bar'))
  def test_connection_error_returns_504(self, _):
    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % 'xyz')
    self.assert_error('Error: foooey bar', status=504)
    self.assertEqual('failed', Publish.query().get().status)

  @patch.object(FakeSource.gr_source, 'create',
      side_effect=requests.HTTPError(response=requests_response('orig', status=401)))
  def test_auth_error_disables_source(self, _):
    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % 'xyz')
    self.assert_error('orig', status=401)
    self.assertEqual('disabled', self.source.key.get().status)

  @patch.object(FakeSource.gr_source, 'create',
                side_effect=InvalidGrant(requests_response('orig'), 'foo', 'bar'))
  def test_oauth_invalid_grant_doesnt_disable_source(self, _):
    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % 'xyz')
    self.assert_error('orig', status=401)
    self.assertEqual('enabled', self.source.key.get(use_cache=False).status)

  @patch.object(FakeSource.gr_source, 'create', side_effect=RuntimeError('baz'))
  def test_non_http_exception(self, _):
    """If we crash, we shouldn't blame the silo or the user's site."""
    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % 'xyz')
    self.assert_error('Internal Server Error', status=500)
    self.assertEqual('failed', Publish.query().get().status)

  @patch.object(FakeSource.gr_source, 'create', side_effect=ValueError('baz'))
  def test_value_error(self, _):
    """For example, Twitter raises ValueError on invalid in-reply-to URL....

    ...eg https:/twitter.com/, which matches domain but isn't a tweet.
    """
    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % 'xyz')
    self.assert_error('baz', status=400)
    self.assertEqual('failed', Publish.query().get().status)

  @patch.object(FakeSource.gr_source, 'create')
  def test_preview(self, mock_create):
    html = self.post_html % 'foo'
    self.mock_get.return_value = self._get_response('http://foo.com/bar', html)
    self.assert_success('preview of foo', preview=True)
    mock_create.assert_not_called()

    publish = Publish.query().get()
    self.assertEqual(self.source.key, publish.source)
    self.assertEqual('complete', publish.status)
    self.assertEqual('preview', publish.type)
    self.assertEqual(html + self.backlink, publish.html)

  def test_preview_escapes_text(self):
    self.mock_get.return_value = self._get_response(
      'http://foo.com/bar', self.post_html % 'foo &lt;script&gt;')
    resp = self.get_response(preview=True)
    self.assertEqual(200, resp.status_code)
    body = resp.get_data(as_text=True)
    self.assertIn('will preview of foo &lt;script&gt;', body)
    self.assertNotIn('<script>', body)

  def test_bridgy_omit_link_query_param(self):
    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % 'foo')
    resp = self.assert_created('foo', params={'bridgy_omit_link': 'True'})
    self.assertEqual('foo', json_loads(resp.get_data(as_text=True))['content'])

  def test_bridgy_omit_link_target_query_param(self):
    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % 'foo')

    target = 'https://brid.gy/publish/fake?bridgy_omit_link=true'
    resp = self.assert_created('foo', target=target)
    self.assertEqual('foo', json_loads(resp.get_data(as_text=True))['content'])

  def test_bridgy_omit_link_mf2(self):
    html = self.post_html % 'foo <a class="u-bridgy-omit-link" href=""></a>'
    self.mock_get.return_value = self._get_response('http://foo.com/bar', html)
    resp = self.assert_created('foo')
    self.assertEqual('foo', json_loads(resp.get_data(as_text=True))['content'])

  def test_preview_omit_link_no_query_param_overrides_mf2(self):
    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % 'foo')

    resp = self.assert_success('preview of foo', preview=True)
    self.assertIn(
      '<input type="hidden" name="state" value="%7B%22include_link%22%3A%22include%22',
      resp.get_data(as_text=True))

  def test_preview_omit_link_query_param_overrides_mf2(self):
    html = """\
<article class="h-entry">
<div class="e-content">foo</div>
<a class="u-bridgy-omit-link" href=""></a>
</article>"""
    self.mock_get.return_value = self._get_response('http://foo.com/bar', html)

    resp = self.assert_success('preview of foo - http://foo.com/bar',
                               preview=True,
                               params={'bridgy_omit_link': 'false'})
    self.assertIn(
      '<input type="hidden" name="state" value="%7B%22include_link%22%3A%22include%22',
      resp.get_data(as_text=True))

  @patch.object(FakeSource.gr_source, 'create',
                return_value=gr_source.creation_result({
                  'url': 'http://fake/url',
                  'id': 'http://fake/url',
                  'content': 'foo',
                }))
  def test_create_bridgy_omit_link_maybe_query_param(self, mock_create):
    """Test that ?bridgy_omit_link=maybe query parameter is interpreted
    properly.
    """
    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % 'foo')
    self.assert_created('foo', params={'bridgy_omit_link': 'maybe'})
    self.assertEqual(gr_source.INCLUDE_IF_TRUNCATED,
                     mock_create.call_args.kwargs['include_link'])

  @patch.object(FakeSource.gr_source, 'create',
                return_value=gr_source.creation_result({
                  'url': 'http://fake/url',
                  'id': 'http://fake/url',
                  'content': 'foo',
                }))
  def test_create_bridgy_omit_link_maybe_mf2(self, mock_create):
    """Test that bridgy-omit-link=maybe is parsed properly from mf2
    """
    content = '<data class="p-bridgy-omit-link" value="maybe">foo</data>'
    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % content)
    self.assert_created('foo')
    self.assertEqual(gr_source.INCLUDE_IF_TRUNCATED,
                     mock_create.call_args.kwargs['include_link'])

  def test_bridgy_ignore_formatting_query_param(self):
    self.mock_get.return_value = self._get_response('http://foo.com/bar', """\
<article class="h-entry"><div class="e-content">
foo<br /> <blockquote>bar</blockquote>
</div></article>""")
    self.assert_created('foo bar', params={'bridgy_ignore_formatting': ''})

  def test_bridgy_ignore_formatting_target_query_param(self):
    self.mock_get.return_value = self._get_response('http://foo.com/bar', """\
<article class="h-entry"><div class="e-content">
foo<br /> <blockquote>bar</blockquote>
</div></article>""")
    target = 'https://brid.gy/publish/fake?bridgy_ignore_formatting=true'
    self.assert_created('foo bar', target=target)

  def test_bridgy_ignore_formatting_mf2(self):
    self.mock_get.return_value = self._get_response('http://foo.com/bar', """\
<article class="h-entry"><div class="e-content">
foo<br /> <blockquote>bar</blockquote>
<a class="u-bridgy-ignore-formatting" href=""></a>
</div></article>""")
    self.assert_created('foo bar')

  def test_bridgy_content_query_param_unsupported(self):
    """We originally supported this, then disabled it since it's a security hole.

    https://github.com/snarfed/bridgy/issues/560#issuecomment-161691819
    """
    params = {'bridgy_fake_content': 'use this'}
    self.assert_error('bridgy_fake_content parameter is not supported',
                      params=params)
    self.assert_error('bridgy_fake_content parameter is not supported',
                      preview=True, params=params)

  def test_bridgy_content_mf2(self):
    self.mock_get.return_value = self._get_response('http://foo.com/bar', """\
<article class="h-entry">
<div class="e-content">unused</div>
<div class="p-bridgy-fake-content">use this</div>
</article>""")

    params = {'bridgy_omit_link': 'false',
              'bridgy_ignore_formatting': 'true'}
    self.assert_success('use this - http://foo.com/bar', preview=True, params=params)
    self.assert_created('use this - http://foo.com/bar', params=params)

  @patch.object(FakeSource.gr_source, 'create',
               return_value=gr_source.creation_result({
                 'url': 'http://fake/url',
                 'id': 'http://fake/url',
                 'content': 'This is a reply',
               }))
  def test_expand_target_urls_u_syndication(self, mock_create):
    """Comment on a post with a u-syndication value"""
    self.mock_get.side_effect = [
      self._get_response('http://foo.com/bar', """
      <article class="h-entry">
        <a class="u-url" href="http://foo.com/bar"></a>
        <a class="u-in-reply-to" href="http://orig.domain/baz">In reply to</a>
      </article>
      """),
      self._get_response('http://orig.domain/baz', """
      <article class="h-entry">
        <span class="p-name e-content">Original post</span>
        <a class="u-syndication" href="https://fa.ke/a/b">syndicated</a>
      </article>
      """),
    ]

    self.assert_created('')
    mock_create.assert_called_once_with({
      'inReplyTo': [{'url': 'http://orig.domain/baz'},
                    {'url': 'https://fa.ke/a/b'}],
      'displayName': 'In reply to',
      'url': 'http://foo.com/bar',
      'objectType': 'comment',
    }, include_link=gr_source.INCLUDE_LINK, ignore_formatting=False)

  @patch.object(FakeSource.gr_source, 'create',
               return_value=gr_source.creation_result({
                 'url': 'http://fake/url',
                 'id': 'http://fake/url',
                 'content': 'liked this',
               }))
  def test_expand_target_urls_rel_syndication(self, mock_create):
    """Publishing a like of a post with two rel=syndication values"""
    self.mock_get.side_effect = [
      self._get_response('http://foo.com/bar', """
      <article class="h-entry">
        <a class="u-url" href="http://foo.com/bar"></a>
        <a class="u-like-of" href="http://orig.domain/baz">liked this</a>
      </article>
      """),
      self._get_response('http://orig.domain/baz', """
      <link rel="syndication" href="https://fa.ke/a/b">
      <link rel="syndication" href="https://flic.kr/c/d">
      <article class="h-entry">
        <span class="p-name e-content">Original post</span>
      </article>
      """),
    ]

    self.assert_created('')
    mock_create.assert_called_once_with({
      'verb': 'like',
      'displayName': 'liked this',
      'url': 'http://foo.com/bar',
      'object': [{'url': 'http://orig.domain/baz'},
                 {'url': 'https://fa.ke/a/b'},
                 {'url': 'https://flic.kr/c/d'}],
      'objectType': 'activity',
    }, include_link=gr_source.INCLUDE_LINK, ignore_formatting=False)

  @patch.object(FakeSource.gr_source, 'create',
               return_value=gr_source.creation_result({
                 'url': 'http://fake/url',
                 'id': 'http://fake/url',
                 'content': 'reposted this',
               }))
  def test_expand_target_urls_h_cite(self, mock_create):
    """Repost a post with a p-syndication h-cite value (syndication
    property is a dict rather than a string)
    """
    self.mock_get.side_effect = [
      self._get_response('http://foo.com/bar', """
      <article class="h-entry">
        <a class="u-url" href="http://foo.com/bar"></a>
        <a class="u-repost-of" href="http://orig.domain/baz">reposted this</a>
      </article>
      """),
      self._get_response('http://orig.domain/baz', """
      <article class="h-entry">
        <span class="p-name e-content">Original post</span>
        <a class="p-syndication h-cite" href="https://fa.ke/a/b">On Fa.ke</a>
      </article>
      """),
    ]

    self.assert_created('')
    mock_create.assert_called_once_with({
      'verb': 'share',
      'displayName': 'reposted this',
      'url': 'http://foo.com/bar',
      'object': [{'url': 'http://orig.domain/baz'},
                 {'url': 'https://fa.ke/a/b'}],
      'objectType': 'activity',
    }, include_link=gr_source.INCLUDE_LINK, ignore_formatting=False)

  @patch.object(FakeSource.gr_source, 'create',
               return_value=gr_source.creation_result({
                 'url': 'http://fake/url',
                 'id': 'http://fake/url',
                 'content': 'RSVPd yes',
               }))
  def test_expand_target_urls_h_event_in_h_feed(self, mock_create):
    """RSVP to an event is a single element inside an h-feed; we should handle
    it just like a normal post permalink page.
    """
    self.mock_get.side_effect = [
      self._get_response('http://foo.com/bar', """
      <article class="h-entry">
        <a class="u-url" href="http://foo.com/bar"></a>
        <a class="u-in-reply-to" href="http://orig.domain/baz"></a>
        <span class="p-rsvp">yes</span>
      </article>
      """),
      self._get_response('http://orig.domain/baz', """
      <html class="h-feed">
        <article class="h-event">
          <span class="p-name e-content">Original post</span>
          <a class="u-syndication" href="https://fa.ke/a/b">On Fa.ke</a>
        </article>
      </html>
      """),
    ]

    self.assert_created('')
    mock_create.assert_called_once_with({
      'url': 'http://foo.com/bar',
      'verb': 'rsvp-yes',
      'object': [{'url': 'http://orig.domain/baz'},
                 {'url': 'https://fa.ke/a/b'}],
      'objectType': 'activity',
    }, include_link=gr_source.INCLUDE_LINK, ignore_formatting=False)

  @patch.object(FakeSource.gr_source, 'create',
               return_value=gr_source.creation_result({
                 'url': 'http://fake/url',
                 'id': 'http://fake/url',
                 'content': 'This is a reply',
               }))
  def test_expand_target_urls_fetch_failure(self, mock_create):
    """Fetching the in-reply-to URL fails, but that shouldn't prevent us
    from publishing the post itself.
    """
    self.mock_get.side_effect = [
      self._get_response('http://foo.com/bar', """
      <article class="h-entry">
        <a class="u-url" href="http://foo.com/bar"></a>
        <a class="u-in-reply-to" href="http://orig.domain/baz">In reply to</a>
      </article>
      """),
      self._get_response('http://orig.domain/baz', '', status=404),
    ]

    self.assert_created('')
    mock_create.assert_called_once_with({
      'inReplyTo': [{'url': 'http://orig.domain/baz'}],
      'displayName': 'In reply to',
      'url': 'http://foo.com/bar',
      'objectType': 'comment',
    }, include_link=gr_source.INCLUDE_LINK, ignore_formatting=False)

  @patch.object(FakeSource.gr_source, 'create',
               return_value=gr_source.creation_result({
                 'url': 'http://fake/url',
                 'id': 'http://fake/url',
                 'content': 'liked this',
               }))
  def test_expand_target_urls_no_microformats(self, mock_create):
    """Publishing a like of a post that has no microformats; should have no
    problems posting the like anyway.
    """
    self.mock_get.side_effect = [
      self._get_response('http://foo.com/bar', """
      <article class="h-entry">
        <a class="u-url" href="http://foo.com/bar"></a>
        <a class="u-like-of" href="http://orig.domain/baz">liked this</a>
      </article>
      """),
      self._get_response('http://orig.domain/baz', """
      <article>
        A fantastically well-written article
      </article>
      """),
    ]

    self.assert_created('')
    mock_create.assert_called_once_with({
      'verb': 'like',
      'displayName': 'liked this',
      'url': 'http://foo.com/bar',
      'object': [{'url': 'http://orig.domain/baz'}],
      'objectType': 'activity',
    }, include_link=gr_source.INCLUDE_LINK, ignore_formatting=False)

  @patch.object(FakeSource.gr_source, 'create',
               return_value=gr_source.creation_result({
                 'url': 'http://fake/url',
                 'id': 'http://fake/url',
                 'content': 'RSVPd yes',
               }))
  def test_expand_target_urls_blocklisted_target(self, mock_create):
    """RSVP to a domain in the webmention blocklist should not trigger a fetch.
    """
    self.mock_get.return_value = self._get_response('http://foo.com/bar', """
    <article class="h-entry">
     <div class="e-content">
      <span class="p-rsvp" value="yes">yes</span>
      <a class="u-in-reply-to" href="http://fa.ke/homebrew-website-club"></a>
     </div>
      <a class="u-url" href="http://foo.com/bar"></a>
    </article>
    """)

    self.assert_created('')
    mock_create.assert_called_once_with({
      'url': 'http://foo.com/bar',
      'verb': 'rsvp-yes',
      'object': [{'url': 'http://fa.ke/homebrew-website-club'}],
      'objectType': 'activity',
      'content': '<span class="p-rsvp" value="yes">yes</span>\n<a class="u-in-reply-to" href="http://fa.ke/homebrew-website-club"></a>',
    }, include_link=gr_source.INCLUDE_LINK, ignore_formatting=False)

  def test_bluesky_reply_omits_non_post_at_uris(self):
    """Bluesky.preprocess_for_publish should see expand_target_urls's output.

    https://github.com/snarfed/bridgy/issues/2248
    """
    auth_entity = oauth_bluesky.BlueskyAuth(
      id='did:plc:alice',
      pds_url='https://pds.com',
      password='password',
      user_json=json_dumps({'handle': 'alice.com'}),
      session={
        'handle': 'alice.com',
        'did': 'did:plc:alice',
        'accessJwt': 'towkin',
        'refreshJwt': 'reephrush',
      },
    )
    auth_entity.put()
    self.source = Bluesky.new(auth_entity=auth_entity, features=['publish'],
                              domains=['foo.com'], domain_urls=['http://foo.com/'])
    self.source.put()

    self.mock_get.side_effect = [
      self._get_response('http://foo.com/bar', """
      <article class="h-entry">
        <a class="u-url" href="http://foo.com/bar"></a>
        <p class="e-content">A reply</p>
        <a class="u-in-reply-to" href="http://foo.com/orig"></a>
      </article>
      """, backlink='<a href="http://localhost/publish/bluesky"></a>'),
      self._get_response('http://foo.com/orig', """
      <article class="h-entry">
        <p class="e-content">Original post</p>
        <a class="u-syndication" href="at://did:plc:alice/site.standard.document/123"></a>
        <a class="u-syndication" href="at://did:plc:alice/app.bsky.feed.post/456"></a>
      </article>
      """),
      requests_response({
        'uri': 'at://did:plc:alice/app.bsky.feed.post/456',
        'cid': 'bafyorig',
        'value': {
          '$type': 'app.bsky.feed.post',
          'text': 'Original post',
          'createdAt': '2022-01-02T03:04:05.000Z',
        },
      }),
    ]
    self.mock_post.return_value = requests_response({
      'uri': 'at://did:plc:alice/app.bsky.feed.post/789',
      'cid': 'bafyreply',
    })

    resp = self.get_response(target='https://brid.gy/publish/bluesky')
    self.assertEqual(201, resp.status_code, resp.get_data(as_text=True))
    self.assertEqual({
      'id': 'at://did:plc:alice/app.bsky.feed.post/789',
      'url': 'https://bsky.app/profile/alice.com/post/789',
    }, resp.json)

    self.assert_requests_get('https://pds.com/xrpc/com.atproto.repo.getRecord?repo=did%3Aplc%3Aalice&collection=app.bsky.feed.post&rkey=456')
    parent = {
      'uri': 'at://did:plc:alice/app.bsky.feed.post/456',
      'cid': 'bafyorig',
    }
    self.assert_requests_post(
      'https://pds.com/xrpc/com.atproto.repo.createRecord',
      json={
        'repo': 'did:plc:alice',
        'collection': 'app.bsky.feed.post',
        'record': {
          '$type': 'app.bsky.feed.post',
          'text': 'A reply',
          'createdAt': '2022-01-02T03:04:05.000Z',
          'embed': {
            '$type': 'app.bsky.embed.external',
            'external': {
              '$type': 'app.bsky.embed.external#external',
              'uri': 'http://foo.com/bar',
              'title': 'Original post on foo.com',
              'description': '',
            },
          },
          'reply': {
            '$type': 'app.bsky.feed.post#replyRef',
            'root': parent,
            'parent': parent,
          },
        },
      })

  def test_in_reply_to_no_target(self):
    """in-reply-to an original that does not syndicate to the silo should
    fail with a helpful error message. The error message is generated by
    granary.
    """
    self.mock_get.side_effect = [
      self._get_response('http://foo.com/bar', """
      <article class="h-entry">
        <a class="u-url" href="http://foo.com/bar"></a>
        In reply to a post on <a class="u-in-reply-to" href="http://original.domain/baz">original</a>
        <div class="p-name e-content">
          Great post about an important subject
        </div>
      </article>
      """),
      self._get_response('http://original.domain/baz', """
      <article class="h-entry">
        <div class="p-name e-content">
          boop
        </div>
        <a class="u-syndication" href="http://not-fake/2014">syndicated here</a>
      </article>
      """),
    ]

    self.assert_error('no fa.ke url to reply to')

  def test_dont_expand_home_page_target_url(self):
    """Replying to a home page shouldn't expand syndication etc. URLs."""
    self.mock_get.return_value = self._get_response('http://foo.com/bar', """
    <article class="h-entry">
      <div class="p-name e-content">
        Reply to a <a class="u-in-reply-to" href="http://ho.me/">home page</a>
      </div>
    </article>
    """)
    # shouldn't fetch http://ho.me/

    self.assert_error('no fa.ke url to reply to')

  def test_html2text(self):
    """Test that using html2text renders whitespace ok in publish content."""
    # based on https://snarfed.org/2014-01-15_homebrew-website-club-tonight
    self.mock_get.return_value = self._get_response('http://foo.com/bar', """\
    <article class="h-entry"><div class="e-content">
      <p class="h-event">
      <a class="u-url p-name" href="http://h.w/c">
        Homebrew Website Club</a>
      is <em>tonight</em>!
      <img class="shadow" src="/pour_over_coffee_stand.jpg" /></p>
      <time>6:30pm PST</time> at

      <a href="https://wiki.mozilla.org/SF">Mozilla SF</a> and
      <a href="https://twitter.com/esripdx">Esri Portland</a>.<br />Join us!
    </p></div></article>
    """)

    expected = """\
Homebrew Website Club is _tonight_!

6:30pm PST at Mozilla SF and Esri Portland.
Join us!"""

    self.assert_success(expected, preview=True)
    expected += ' - http://foo.com/bar'
    resp = self.assert_created(expected, preview=False)
    self.assertEqual(expected, json_loads(resp.get_data(as_text=True))['content'])

  def test_unicode(self):
    """Test that we pass through unicode chars correctly."""
    text = 'Démo pour les développeur. Je suis navrée de ce problème.'
    self.mock_get.return_value = self._get_response(
      'http://foo.com/bår', self.post_html % text,
      content_type='text/html; charset=utf-8')

    url = 'http://foo.com/bår'.encode()
    self.assert_created(text, preview=False, source=url, params={'bridgy_omit_link': ''})
    self.assert_success(text, preview=True, source=url, params={'bridgy_omit_link': ''})

  def test_utf8_meta_tag(self):
    self._test_charset_in_meta_tag('utf-8')

  def test_iso8859_meta_tag(self):
    """https://github.com/snarfed/bridgy/issues/385"""
    self._test_charset_in_meta_tag('iso-8859-1')

  def _test_charset_in_meta_tag(self, charset):
    """Test that we support charset in meta tag as well as HTTP header."""
    text = 'Démo pour les développeur. Je suis navrée de ce problème.'

    resp = requests.Response()
    resp._content = f"""\
<html>
<head><meta charset="{charset}"></head>
<body><article class="h-entry"><p class="e-content">{text}</p></article></body>
<a href="http://localhost/publish/fake"></a>
</html>
""".encode(charset)
    resp._text = "shouldn't use this! " + text
    resp.url = 'http://foo.com/bar'
    resp.status_code = 200
    self.mock_get.return_value = resp

    self.assert_created(text, params={'bridgy_omit_link': ''})

  def test_missing_backlink(self):
    # build the response directly to skip _get_response's backlink injection
    self.mock_get.return_value = requests_response(self.post_html % 'foo')
    self.assert_error("Couldn't find link to localhost/publish/fake")

  def test_require_like_of_repost_of(self):
    """We only trigger on like-of and repost-of, not like or repost."""
    self.mock_get.side_effect = [
      self._get_response(f'http://foo.com/{prop}', f"""
      <article class="h-entry">
        <p class="e-content">foo</p>
        <a class="u-url" href="http://foo.com/{prop}"></a>
        <a class="u-{prop}" href="http://a/like"></a>
      </article>
      """)
      for prop in ('like', 'repost')
    ]

    for prop in 'like', 'repost':
      url = f'http://foo.com/{prop}'
      self.assert_created(f'foo - {url}', source=url)

  def test_unescape(self):
    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % 'abc &amp; xyz')
    self.assert_created('abc & xyz - http://foo.com/bar')

  @patch.object(FakeSource.gr_source, 'create')
  def test_multi_rsvp(self, mock_create):
    """Test RSVP that replies to multiple event URLs like
    http://tantek.com/2015/308/t1/homebrew-website-club-mozsf
    """
    html = """<div class="h-entry">
    <data class="p-rsvp" value="yes">RSVP yes</data> to:
    <a class="u-in-reply-to h-cite" rel="in-reply-to"
      href="https://kylewm.com/2015/11/sf-homebrew-website-club">
        https://kylewm.com/2015/11/sf-homebrew-website-club
    </a>
    <a class="u-in-reply-to h-cite" rel="in-reply-to"
      href="https://www.facebook.com/events/1510849812560015/">
        https://www.facebook.com/events/1510849812560015/
    </a>
    <p class="p-name e-content">going to Homebrew Website Club 17:30</p>
    <input class="u-url" type="url"
      value="http://tantek.com/2015/308/t1/homebrew-website-club-mozsf" />
    </div>"""

    self.mock_get.side_effect = [
      self._get_response('http://foo.com/bar', html),
      self._get_response('https://kylewm.com/2015/11/sf-homebrew-website-club', ''),
    ]

    self.assert_success('going to Homebrew', preview=True)
    mock_create.assert_not_called()

  def test_multiple_users_on_domain(self):
    source_2 = FakeSource(
      id='foo.com/b', features=['publish'], domains=['foo.com'],
      domain_urls=['http://foo.com/b'], auth_entity=self.auth_entity.key)
    source_2.put()
    source_3 = FakeSource(
      id='foo.com/c', features=['publish'], domains=['foo.com'],
      domain_urls=['http://foo.com/c'], auth_entity=self.auth_entity.key)
    source_3.put()

    self.mock_get.return_value = self._get_response('http://foo.com/bar', self.post_html % 'foo')
    self.assert_created('foo - http://foo.com/bar', interactive=False)
    self.assertEqual(source_2.key, Publish.query().get().source)

  def test_multiple_users_on_domain_no_path_matches(self):
    self.source.domain_urls = ['http://foo.com/a']
    self.source.put()
    source_2 = FakeSource(
      id='foo.com/c', features=['publish'], domains=['foo.com'],
      domain_urls=['http://foo.com/c'], auth_entity=self.auth_entity.key)
    source_2.put()

    self.assert_error('No account found that matches')

  def test_multiple_users_only_one_registered(self):
    self.source.key.delete()
    source_2 = FakeSource(
      id='foo.com/b', features=['publish'], domains=['foo.com'],
      auth_entity=self.auth_entity.key)
    source_2.put()
    source_3 = FakeSource(
      id='foo.com/c', features=['publish'], domains=['foo.com'],
      domain_urls=['http://foo.com/c'], auth_entity=self.auth_entity.key)
    source_3.put()

    self.assert_error('No account found that matches')

  def test_single_user_on_domain_with_wrong_path(self):
    self.source.domain_urls = ['http://foo.com/x']
    self.source.put()
    self.assert_error('No account found that matches')

  def test_dont_escape_period_in_content(self):
    """Odd bug triggered by specific combination of leading <span> and trailing #.

    Root cause was html2text escaping markdown sequences it emits.

    https://github.com/snarfed/bridgy/issues/656
    """
    self.mock_get.return_value = self._get_response('http://foo.com/bar',
                             self.post_html % '<span /> 2016. #')
    self.assert_created('2016. # - http://foo.com/bar', interactive=False)
    self._check_entity(content='2016. #', html_content='<span /> 2016. #')

  def test_ignore_nested_uphoto(self):
    """We should only use u-photo directly inside the published item.

    ...not u-photos in children, e.g. h-cards.
    """
    self.mock_get.return_value = self._get_response('http://foo.com/bar', """
<div class="h-entry">
  <div class="e-content">
    blah
    <div class="h-card">
      <img class="u-photo" src="http://baz.org/img.jpg" />
    </div>
  </div>
</div>
""")

    resp = self.assert_created('blah - http://foo.com/bar')
    self.assertNotIn('images', json_loads(resp.get_data(as_text=True)))

    resp = self.assert_success('blah - http://foo.com/bar', preview=True)
    self.assertNotIn('with images', resp.get_data(as_text=True))

  def test_ignore_jetpack_lazy_loaded_imgs(self):
    """https://github.com/snarfed/bridgy/issues/798"""
    self.mock_get.return_value = self._get_response('http://foo.com/bar', """
<div class="h-entry">
<img src="http://example.com/wp-content/plugins/jetpack/modules/lazy-images/images/1x1.trans.gif"
  class="photo u-photo" data-lazy-src="http://example.com/real">
<noscript>
  <img src='http://example.com/real' class='photo u-photo' />
</noscript>
<div class="e-content">blah</div>
</div>
""")

    resp = self.assert_created("blah - http://foo.com/bar")
    self.assertEqual(['http://example.com/real'], json_loads(resp.get_data(as_text=True))['images'])

    resp = self.assert_success('blah - http://foo.com/bar', preview=True)
    self.assertIn('with images http://example.com/real', resp.get_data(as_text=True))

  def test_nested_h_as_entry(self):
    """https://github.com/snarfed/bridgy/issues/735"""
    self.mock_get.return_value = self._get_response('http://foo.com/bar', """
<div class="h-as-entry">
<div class="h-entry">
<p class="e-content">I'M CONTENT</p>
</div></div>
""")
    self.assert_error('No content')
    self.assertEqual('failed', Publish.query().get().status)

  def test_nested_object_without_url(self):
    """p-repost-of creates an inner object, this one without a u-url.

    From https://dougbeal.com/2017/09/23/instagram-post-by-murbers-%e2%80%a2-sep-23-2017-at-107am-utc/"""
    self.mock_get.return_value = self._get_response('http://foo.com/bar', """
<div class="h-entry">
<div class="e-content">

<section class="h-cite p-repost-of">
<blockquote class="e-summary">
<a href="https://www.instagram.com/p/BZXVGQIg_u6/">Doug (@murderofcro.ws) is SOOPER excited about #pelikanhubs2017</a>
</blockquote>
</section>

</div></div>
""")
    self.assert_created('Doug (@murderofcro.ws) is SOOPER excited about #pelikanhubs2017')

  def test_fragment(self):
    """If we get a fragment, just publish the element with that id."""
    html = """
<div id="xyz" class="h-entry"></div>
<div id="baz" class="h-entry"><div class="e-content">foo</div></div>
<div id="abc" class="h-entry"></div>
"""
    self.mock_get.return_value = self._get_response('http://foo.com/bar#baz', html)
    resp = self.assert_created('foo - http://foo.com/bar#baz',
                               source='http://foo.com/bar#baz')
    self._check_entity(url='http://foo.com/bar#baz', expected_html=html)

  def test_fragment_not_found(self):
    """If we get a fragment but there's no element with that id, return error."""
    self.mock_get.return_value = self._get_response('http://foo.com/bar#baz', """
<div class="h-entry" id="123">
<div class="e-content" id="abc">
</div></div>
""")
    self.assert_error('Got fragment baz but no element found with that id.',
                      source='http://foo.com/bar#baz')

  def test_delete_not_published_error(self):
    self.mock_get.return_value = self._get_response('http://foo.com/bar', status=410)
    self.assert_error("Can't delete this post from FakeSource because Bridgy Publish didn't originally POSSE it there")

  def test_delete(self):
    page = PublishedPage(id='http://foo.com/bar')
    Publish(parent=page.key, source=self.source.key, status='complete',
            published={'id': 'the_id'}).put()

    self.mock_get.return_value = self._get_response('http://foo.com/bar', status=410)

    resp = self.assert_success('delete the_id', preview=True)
    resp = self.assert_response('', status=302, interactive=True)
    self.assertEqual('http://localhost/fake/foo.com', resp.headers['Location'])
    self.assertEqual(['Done! <a href="http://fake/url">Click here to view.</a>'],
                     get_flashed_messages())

    delete = Publish.query().order('-created').get()
    self.assertEqual(delete.key.parent(), page.key)
    self.assertEqual('deleted', delete.status)
    self.assertEqual('delete', delete.type)
    self.assertEqual({
      'id': 'the_id',
      'url': 'http://fake/url',
      'msg': 'delete the_id',
    }, delete.published)

  @patch.object(FakeSource.gr_source, 'preview_delete',
               side_effect=NotImplementedError())
  def test_preview_delete_unsupported_silo(self, _):
    page = PublishedPage(id='http://foo.com/bar')
    Publish(parent=page.key, source=self.source.key, status='complete',
            published={'id': 'the_id'}).put()

    self.mock_get.return_value = self._get_response('http://foo.com/bar', status=410)
    self.assert_error("Sorry, deleting isn't supported for FakeSource yet",
                      preview=True)
