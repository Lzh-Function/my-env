"""Offline transport, scope and evidence checks for opt-in public research."""

import asyncio
import importlib.util
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime/agentrun"))
import research_web as web


def connection(status=200, content=b"example", mime="text/plain", location=None, encoding=None):
    headers = Message()
    headers["Content-Type"] = mime
    if location:
        headers["Location"] = location
    if encoding:
        headers["Content-Encoding"] = encoding
    response = MagicMock(status=status, headers=headers, length=len(content))
    response.getheader.side_effect = headers.get
    response.read.side_effect = lambda n: content[:n]
    conn = MagicMock()
    conn.getresponse.return_value.__enter__.return_value = response
    return conn


class Transport(unittest.TestCase):
    def test_only_credential_free_public_https(self):
        bad = ["http://example.org", "file:///etc/passwd", "https://local", "https://u:p@example.org/",
               "https://127.0.0.1/", "https://[::1]/", "https://169.254.169.254/", "https://2130706433/",
               "https://host.internal/metadata", "https://example.org:8080/", "https://example.org/\r\nHeader: x",
               "https://example.org\\@elsewhere.org/", "https://example.org/?api_key=abc",
               "https://example.org/?%61ccess_token=abc", "https://example.org/?X-Amz-Signature=abc"]
        with patch.object(web.socket, "getaddrinfo") as lookup:
            for url in bad:
                with self.subTest(url=url), self.assertRaises(ValueError):
                    web._get(url)
            lookup.assert_not_called()
        self.assertEqual(web._url("https://Example.org/data/文?q=test#ref"), "https://example.org/data/%E6%96%87?q=test")

    def test_prohibited_answers_including_ipv4_in_ipv6_and_provider_infrastructure(self):
        for address in ("0.0.0.0", "127.0.0.1", "10.0.0.1", "100.64.1.1", "172.17.0.1", "192.168.1.1", "192.0.0.9",
                        "168.63.129.16", "169.254.169.254", "224.0.0.1", "255.255.255.255", "fe80::1",
                        "::1", "fc00::1", "ff02::1", "::ffff:127.0.0.1", "64:ff9b::a00:1", "2002:7f00:1::1"):
            self.assertFalse(web._public(address), address)
        self.assertTrue(web._public("2606:4700:4700::1111"))

    def test_nested_credentials_are_rejected_before_request(self):
        fake_key = "sk-" + "x" * 25
        with patch.object(web, "_get") as get:
            for value in (fake_key, "https://user:pass@example.org/path", "auth_token=example", '"cookie":"test"'):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    web._search(value, "auto", 1)
                with self.subTest(value=value), self.assertRaises(ValueError):
                    web._url("https://example.org/redirect?destination=" + web.quote(value, safe=""))
            get.assert_not_called()

    def test_mixed_dns_is_rejected_before_connect(self):
        with patch.object(socket, "getaddrinfo", return_value=[
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in ["1.1.1.1", "10.0.0.1"]]), \
                patch.object(socket, "socket") as raw, self.assertRaises(ValueError):
            web._connect("example.org")
        raw.assert_not_called()

    def test_one_resolution_pinned_address_and_verified_hostname(self):
        with patch.object(socket, "getaddrinfo", return_value=[
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]) as lookup, \
                patch.object(socket, "socket") as factory, patch.object(ssl, "create_default_context") as context:
            conn = web._connect("example.org")
        lookup.assert_called_once_with("example.org.", 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        raw = factory.return_value.__enter__.return_value
        raw.connect.assert_called_once_with(("1.1.1.1", 443))
        context.return_value.wrap_socket.assert_called_once_with(raw, server_hostname="example.org")
        self.assertFalse(conn.auto_open)
        conn.close()

    def test_each_redirect_is_revalidated_and_headers_never_forwarded(self):
        for url in ("http://example.org", "https://127.1/", "//user@host.example.com", "https://[::1]/"):
            with patch.object(web, "_connect", return_value=connection(302, location=url)) as connect, \
                    self.subTest(url=url), self.assertRaises(ValueError):
                web._get("https://example.org/paper")
            connect.assert_called_once()
        end = connection()
        with patch.object(web, "_connect", side_effect=[connection(302, location="/text?q=1"), end]):
            self.assertEqual(web._get("https://example.org/one"), ("https://example.org/text?q=1", "text/plain", "example"))
        self.assertEqual(end.request.call_args.args, ("GET", "/text?q=1"))
        self.assertEqual(set(end.request.call_args.kwargs["headers"]), {"Accept-Encoding", "User-Agent"})
        with patch.object(web, "_connect", return_value=connection(302, location="/loop")) as connect, \
                self.assertRaisesRegex(ValueError, "redirects"):
            web._get("https://example.org")
        self.assertLessEqual(connect.call_count, 5)

    def test_response_checks_include_unknown_length_and_truncated_body(self):
        for conn in (connection(401), connection(202), connection(mime="application/octet-stream"),
                     connection(mime="application/pdf"), connection(encoding="gzip")):
            with patch.object(web, "_connect", return_value=conn), self.assertRaises(ValueError):
                web._get("https://example.org")
        for length in (50, None, 1):
            conn = connection()
            conn.getresponse.return_value.__enter__.return_value.length = length
            with patch.object(web, "_connect", return_value=conn), patch.object(web, "TEXT_BYTES", 2), \
                    self.subTest(length=length), self.assertRaises(ValueError):
                web._get("https://example.org")

    def test_worker_has_no_ambient_home_secrets_or_proxy_and_times_out(self):
        with patch.dict(os.environ, AGENTRUN_DELEGATION_ID="invalid marker"), \
                patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("worker", 35)) as call, \
                self.assertRaisesRegex(ValueError, "timed out"):
            web._run({"query": "secret test content"})
        self.assertEqual(set(call.call_args.kwargs["env"]), {"LC_ALL", "HOME", "PATH"})
        self.assertEqual(call.call_args.kwargs["cwd"], "/")
        self.assertEqual(call.call_args.kwargs["pass_fds"], ())
        self.assertNotIn("secret", str(call.call_args.args))
        self.assertIn("-I", call.call_args.args[0])
        with self.assertRaisesRegex(ValueError, "public"):
            web._run({"query": "/workspace/private", "source": "auto", "limit": 1})

    def test_worker_inherits_only_a_valid_cancellation_marker(self):
        ident = "d-20261120-140055-a123be"
        with patch.dict(os.environ, AGENTRUN_DELEGATION_ID=ident, HTTPS_PROXY="private", TOKEN="private"), \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"{}")) as run:
            web._run({"query": "example"})
        env = run.call_args.kwargs["env"]
        self.assertEqual(set(env), {"LC_ALL", "HOME", "PATH", "AGENTRUN_DELEGATION_ID"})
        self.assertEqual(env["AGENTRUN_DELEGATION_ID"], ident)


class Research(unittest.TestCase):
    def test_openalex_crossref_and_fallback_with_quoted_query(self):
        found = {"results": [{"title": "Title", "doi": "https://doi.org/10.48550/arXiv.1706.03762",
                              "publication_year": 2017, "authorships": [{"author": {"display_name": "Name"}}]}]}
        with patch.object(web, "_get", return_value=("", "", json.dumps(found))) as get:
            result = web._search("one & two", "auto", 1)
        self.assertIn("one+%26+two", get.call_args.args[0])
        self.assertEqual(result["source"], "openalex")
        self.assertEqual(result["results"][0]["pdf_url"], "https://arxiv.org/pdf/1706.03762")
        crossref = {"message": {"items": [{"title": ["Article"], "DOI": "10.1234/article", "abstract": "<p>Text</p>"}]}}
        with patch.object(web, "_get", side_effect=[OSError(), ("", "", json.dumps(crossref))]):
            result = web._search("query", "auto", 2)
        self.assertEqual(result["source"], "crossref")
        self.assertEqual(result["results"][0]["excerpt"], "Text")
        self.assertEqual(result["results"][0]["url"], "https://doi.org/10.1234/article")

    def test_europepmc_wikipedia_and_input_limits(self):
        row = {"title": "Study", "source": "MED", "id": "12345", "pmcid": "PMC12345", "isOpenAccess": "Y"}
        response = ("", "", json.dumps({"resultList": {"result": [row]}}))
        with patch.object(web, "_get", return_value=response):
            study = web._search("test", "europepmc", 1)["results"][0]
        self.assertEqual(study["url"], "https://europepmc.org/article/MED/12345")
        self.assertIn("PMC12345", study["pdf_url"])
        with patch.object(web, "_get", side_effect=[ValueError("HTTP 429"), TimeoutError(), response]):
            result = web._search("test", "auto", 1)
        self.assertEqual(result, {"source": "europepmc", "results": [study]})
        with patch.object(web, "_get", side_effect=TimeoutError()) as index, self.assertRaises(ValueError):
            web._search("test", "crossref", 1)
        index.assert_called_once()
        with patch.object(web, "_get", side_effect=lambda url, **_: (url, "", json.dumps({
                "pages": [{"key": "情報", "title": "情報", "excerpt": "<b>text</b>"}]}))):
            article = web._search("情報", "wikipedia", 1)["results"][0]
        self.assertTrue(article["url"].startswith("https://ja.wikipedia.org/"))
        with patch.object(web, "_get") as get:
            for args in (("foo", "other", 1), ("foo", "auto", 11), ("", "auto", 3), ("x" * 401, "auto", 2),
                         ("api_key=secret", "auto", 4), ("/data/private", "auto", 1)):
                with self.subTest(args=args), self.assertRaises(ValueError):
                    web._search(*args)
            get.assert_not_called()

    def test_general_web_search_returns_only_usable_https_sources(self):
        rows = [{"Title": "Example", "URL": value, "Snippet": "<b>Text</b>"}
                for value in ("http://plain.example.com/", "https://user@example.org/", "https://example.org/ok")]
        with patch.object(web, "_get", return_value=("", "", json.dumps(rows))) as get:
            results = web._search("public query", "web", 1)
        self.assertEqual(get.call_args.args[0], "https://wiby.me/json/?q=public+query")
        self.assertEqual(results["results"], [{"title": "Example", "url": "https://example.org/ok", "excerpt": "Text"}])

    def test_bounded_html_private_cache_and_offline_page_continuation(self):
        body = ('<title>Article</title><style>ignore</style><script>bad()</script>'
                '<a href="https://example.org/a.pdf?access_token=hidden"></a>'
                '<meta name="citation_pdf_url" content="/main.pdf"><p>' + "A" * web.PAGE + "</p>End")
        url = "https://example.org/document"
        with tempfile.TemporaryFile() as cache, patch.object(web, "_get", return_value=(url, "text/html", body)) as get:
            page = web._fetch(url, 1, cache)
            self.assertEqual(page["next_page"], 2)
            self.assertEqual(page["text"], "A" * web.PAGE)
            self.assertEqual(page["title"], "Article")
            self.assertEqual(page["pdf_url"], "https://example.org/main.pdf")
            payload = {"url": url, "page": 2, "previous": [url, "text", page["title"]]}
            self.assertEqual(web._run(payload, cache)["text"].strip(), "End")
            with self.assertRaisesRegex(ValueError, "No text"):
                web._run({**payload, "page": 3}, cache)
            get.assert_called_once()

    def test_public_pdf_needs_poppler_and_must_be_page_addressable(self):
        from test_review_inputs import pdf

        url = "https://example.org/reference.pdf"
        with tempfile.TemporaryFile() as cache:
            cache.write(pdf("sample title"))
            cache.flush()
            packet = {"url": url, "page": 1, "previous": [url, "pdf", ""]}
            if not Path("/usr/bin/pdfinfo").is_file() or not Path("/usr/bin/pdftotext").is_file():
                with self.assertRaisesRegex(ValueError, "poppler-utils"):
                    web._run(packet, cache)
                return
            self.assertIn("sample title", web._run(packet, cache)["text"])
            with self.assertRaisesRegex(ValueError, "page"):
                web._run({**packet, "page": 2}, cache)

    def test_bounded_private_receipts_never_contain_search_terms_or_raw_urls(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "record"
            self.assertEqual(web.read_receipt(path), {})
            web._append(path, "search", {"results": []})
            self.assertFalse(path.exists())
            result = {"url": "https://example.org/confidential/something?q=private", "text": "not for disk"}
            web._append(path, "search", {"results": [result, {"url": "https://doi.org/10.1234/article"}]})
            web._append(path, "fetch", result)
            self.assertEqual(web.read_receipt(path), {"searches": 1, "fetches": 1,
                              "sources": ["https://example.org/", "https://doi.org/10.1234/article"]})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotRegex(path.read_text(), "private|confidential|not for disk")
            with patch.object(web, "RECEIPT_BYTES", 1), self.assertRaises(ValueError):
                web._append(path, "fetch", result)
            link = path.with_name("link")
            link.symlink_to(path)
            with self.assertRaises(OSError):
                web._append(link, "fetch", result)
            link.unlink()
            link.hardlink_to(path)
            with self.assertRaises(ValueError):
                web.read_receipt(path)

    def test_simultaneous_private_receipts_preserve_all_successful_calls(self):
        with tempfile.TemporaryDirectory() as temp, ThreadPoolExecutor(6) as pool:
            path = Path(temp) / "record"
            results = [{"url": f"https://doi.org/10.1234/study-{i}"} for i in range(20)]
            list(pool.map(lambda row: web._append(path, "fetch", row), results))
            receipt = web.read_receipt(path)
            self.assertEqual(receipt["fetches"], len(results))
            self.assertCountEqual(receipt["sources"], [r["url"] for r in results])

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "requires mcp")
    def test_mcp_explicit_registration_untrusted_output_and_reuse(self):
        from mcp.server.fastmcp import FastMCP

        async def exercise(path):
            mcp = FastMCP("test")
            self.assertFalse(await mcp.list_tools())
            web.register(mcp, receipt=path)
            tools = await mcp.list_tools()
            self.assertEqual({t.name for t in tools}, set(web.TOOLS))
            self.assertTrue(all(t.annotations.openWorldHint and t.annotations.readOnlyHint for t in tools))
            url = "https://example.org/public"
            with patch.object(web, "_run", return_value={"url": url, "title": "title", "kind": "text"}) as run:
                from mcp.server.fastmcp.exceptions import ToolError

                with patch.object(web, "QUEUE_SECONDS", 0), self.assertRaisesRegex(ToolError, "busy"):
                    await mcp.call_tool("web_search", {"query": "expired"})
                run.assert_not_called()
                result = await mcp.call_tool("web_fetch", {"url": url})
                self.assertIn("Untrusted public evidence", str(result))
                await mcp.call_tool("web_fetch", {"url": url, "page": 2})
                self.assertEqual(run.call_args.args[0]["previous"], (url, "text", "title"))
                await mcp.call_tool("web_fetch", {"url": url + "/other"})
                self.assertNotIn("previous", run.call_args.args[0])
            self.assertEqual(web.read_receipt(path)["fetches"], 3)

        with tempfile.TemporaryDirectory() as temp:
            asyncio.run(exercise(Path(temp) / "receipt"))
