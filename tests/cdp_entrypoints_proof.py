"""Exercise searxNcrawl's unchanged Python entry points with an injected CDP config."""
from __future__ import annotations

import asyncio
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlsplit

import crawler
import crawler.site as site_crawler
import tldextract
from crawl4ai import AsyncWebCrawler, BrowserConfig
from playwright.async_api import async_playwright


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        path = urlsplit(self.path).path
        if path not in {'/owner', '/page', '/root', '/child'}:
            self.send_error(404)
            return
        cookies = self.headers.get('Cookie', '')
        marker = 'explicit state' if 'reader_token=fixture' in cookies else 'no explicit state'
        if 'owner_token=fixture' in cookies:
            marker += ', owner state present'
        next_page = '<p><a href="/child">Child fixture</a></p>' if path == '/root' else ''
        body = f'<!doctype html><title>Controlled fixture</title><main><h1>Fixture {path}</h1><p>Read from the controlled fixture: {marker}. The access marker above is synthetic test data served by a local fixture. The fixture verifies which context sent each request and checks that the sample survives Markdown extraction.</p>{next_page}</main>'
        encoded = body.encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


async def endpoint_from_chrome(profile):
    info = profile / 'DevToolsActivePort'
    for _ in range(100):
        if info.is_file():
            port, target = info.read_text().splitlines()
            return f'ws://127.0.0.1:{port}{target}'
        await asyncio.sleep(0.1)
    raise RuntimeError('The disposable Chrome did not report a debug endpoint')


async def run(profile, base_url, endpoint):
    def use_borrowed_browser(config=None):
        options = config.to_dict() if config is not None else {}
        options.update(cdp_url=endpoint, create_isolated_context=True, verbose=False)
        return AsyncWebCrawler(config=BrowserConfig.from_kwargs(options), base_directory=str(profile))

    async def no_local_install():
        return None

    crawler.AsyncWebCrawler = use_borrowed_browser
    site_crawler.AsyncWebCrawler = use_borrowed_browser
    crawler.ensure_chromium = no_local_install
    site_crawler.ensure_chromium = no_local_install
    site_crawler.tldextract.extract = tldextract.TLDExtract(suffix_list_urls=())
    state = profile / 'reader-state.json'
    state.write_text(json.dumps({
        'cookies': [{'name': 'reader_token', 'value': 'fixture', 'domain': '127.0.0.1',
                     'path': '/', 'expires': -1, 'httpOnly': False, 'secure': False,
                     'sameSite': 'Lax'}], 'origins': [],
    }))
    async with async_playwright() as owner_client:
        owner_browser = await owner_client.chromium.connect_over_cdp(endpoint)
        owner_context = owner_browser.contexts[0]
        await owner_context.add_cookies([{'name': 'owner_token', 'value': 'fixture', 'url': base_url}])
        owner_tab = await owner_context.new_page()
        await owner_tab.goto(base_url + '/owner')
        before_count = len(owner_context.pages)
        single = await crawler.crawl_page_async(base_url + '/page', timeout=12)
        site = await crawler.crawl_site_async(base_url + '/root', max_depth=1,
            max_pages=2, timeout=18, auth={'storage_state': str(state)})
        assert single.status == 'success' and 'no explicit state' in single.markdown
        assert 'owner state present' not in single.markdown
        pages = sorted(urlsplit(page.request_url).path for page in site.documents)
        assert pages == ['/child','/root'] and not site.errors
        assert all('explicit state' in page.markdown and 'no explicit state' not in page.markdown
                   and 'owner state present' not in page.markdown for page in site.documents)
        assert owner_tab.url == base_url + '/owner' and not owner_tab.is_closed()
        assert 'owner state present' in await owner_tab.locator('main').inner_text()
        assert len(owner_context.pages) == before_count
        await owner_browser.close()
        print(json.dumps({'cdp': 'disposable local Chrome', 'singlePageReceivedOwnerState': False,
              'authenticatedSitePages': pages, 'siteUsedExplicitState': True,
              'ownerTabUnchanged': True, 'ownerTabCountUnchanged': True}))


def main():
    fixture = ThreadingHTTPServer(('127.0.0.1', 0), FixtureHandler)
    Thread(target=fixture.serve_forever, daemon=True).start()
    try:
        with TemporaryDirectory(prefix='searxncrawl-cdp-') as directory:
            profile = Path(directory)
            async def verify():
                async with async_playwright() as launcher:
                    options = {}
                    if chrome_path := os.environ.get('CHROME_EXECUTABLE'):
                        options['executable_path'] = chrome_path
                    else:
                        options['channel'] = 'chrome'
                    owner_profile = await launcher.chromium.launch_persistent_context(
                        str(profile), headless=True, **options,
                        args=['--remote-debugging-port=0', '--remote-debugging-address=127.0.0.1'],
                    )
                    try:
                        endpoint = await endpoint_from_chrome(profile)
                        await run(profile, f'http://127.0.0.1:{fixture.server_port}', endpoint)
                        assert not owner_profile.pages[0].is_closed()
                    finally:
                        await owner_profile.close()
            asyncio.run(verify())
    finally:
        fixture.shutdown()
        fixture.server_close()


if __name__ == '__main__':
    main()
